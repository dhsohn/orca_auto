from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from orca_auto import activity_labels, cli_handlers, cli_queue, terminal, terminal_table
from orca_auto.cli import main as cli_main
from orca_auto.cli_handlers import CommandConfig
from orca_auto.core.config.files import SharedConfig
from orca_auto.core.indexing import JobLocationIndexError
from orca_auto.core.queue import QueueStoreCorruptError
from orca_auto.orca.config import OrcaConfigSections

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_STUB_CONFIG = CommandConfig(
    path="/tmp/orca_auto.yaml",
    runs_root=Path("/tmp/runs"),
    shared=SharedConfig(),
    orca_sections=OrcaConfigSections(),
)


@pytest.fixture(autouse=True)
def _stub_command_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Commands here read a fixed config; ``_use_real_config`` restores resolution."""
    monkeypatch.setattr(
        cli_queue, "load_command_config_or_report", lambda args, *, json_output: _STUB_CONFIG
    )


def _use_real_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli_queue, "load_command_config_or_report", cli_handlers.load_command_config_or_report
    )


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def test_layout_interactive_requires_terminal_and_color(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # FORCE_COLOR on a pipe must not enable the human layout, and a real terminal
    # keeps the released plain layout when ANSI painting is disabled.
    monkeypatch.setattr(cli_queue, "_stdout_isatty", lambda: False)
    terminal.set_color_override(True)
    try:
        assert cli_queue._layout_interactive() is False
    finally:
        terminal.set_color_override(None)

    monkeypatch.setattr(cli_queue, "_stdout_isatty", lambda: True)
    terminal.set_color_override(True)
    try:
        assert cli_queue._layout_interactive() is True
    finally:
        terminal.set_color_override(None)

    terminal.set_color_override(False)
    try:
        assert cli_queue._layout_interactive() is False
    finally:
        terminal.set_color_override(None)


def test_queue_list_stays_plain_under_force_color_pipe(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Regression: FORCE_COLOR on a pipe (color on, not a TTY) must keep the
    # machine-readable plain layout — the ``active_simulations:`` line, no summary
    # band / tree glyphs / rail — while still emitting color codes.
    monkeypatch.setattr(cli_queue, "_stdout_isatty", lambda: False)
    monkeypatch.setattr(
        activity_labels, "queue_table_now", lambda: datetime(2026, 4, 26, 3, 0, 0, tzinfo=UTC)
    )
    monkeypatch.setattr(
        cli_queue,
        "list_activities",
        lambda **kwargs: {
            "count": 3,
            "activities": [
                {
                    "activity_id": "orca-history-1",
                    "kind": "job",
                    "engine": "orca",
                    "status": "running",
                    "label": "screen",
                    "source": "orca_auto_orca",
                    "submitted_at": "2026-04-26T00:47:00+00:00",
                    "updated_at": "2026-04-26T00:47:00+00:00",
                },
                {
                    "activity_id": "orca-1",
                    "kind": "job",
                    "engine": "orca",
                    "status": "running",
                    "label": "opt",
                    "source": "orca_auto_orca",
                    "metadata": {},
                    "submitted_at": "2026-04-26T02:00:00+00:00",
                    "updated_at": "2026-04-26T02:00:00+00:00",
                },
                {
                    "activity_id": "orca-2",
                    "kind": "job",
                    "engine": "orca",
                    "status": "running",
                    "label": "freq",
                    "source": "orca_auto_orca",
                    "metadata": {},
                    "submitted_at": "2026-04-26T02:57:00+00:00",
                    "updated_at": "2026-04-26T02:57:00+00:00",
                },
            ],
            "sources": {},
        },
    )
    terminal.set_color_override(True)  # FORCE_COLOR-like: color on, not a TTY
    try:
        result = cli_queue.cmd_queue_list(
            SimpleNamespace(
                config=None,
                limit=0,
                status=None,
                json=False,
            )
        )
    finally:
        terminal.set_color_override(None)
    assert result == 0
    stdout = capsys.readouterr().out
    plain = _strip_ansi(stdout)
    assert "active_simulations:" in plain  # plain layout kept
    assert "orca_auto queue" not in plain  # no summary band
    assert "▎" not in plain  # no rail
    assert "\x1b[" in stdout  # color codes are still emitted


def test_queue_header_band_respects_terminal_width() -> None:
    rows = [
        {"status": status}
        for status in ("running", "queued", "completed", "repair_blocked", "cancelled", "unknown")
    ]
    terminal.set_color_override(True)
    try:
        lines = cli_queue._queue_header_band_lines(
            rows,
            active_simulations=3,
            max_width=40,
        )
        narrow_title = cli_queue._queue_header_band_lines(
            rows,
            active_simulations=3,
            max_width=20,
        )[0]
    finally:
        terminal.set_color_override(None)
    plain_lines = [_strip_ansi(line) for line in lines]
    assert all(terminal_table.display_width(line) <= 40 for line in plain_lines)
    summary = " ".join(plain_lines[1:])
    assert all(
        label in summary for label in ("running", "queued", "done", "failed", "cancelled", "other")
    )
    assert "3 active" in _strip_ansi(narrow_title)


def test_queue_header_wraps_only_when_a_bucket_exceeds_the_line() -> None:
    rows = [{"status": "running"}, {"status": "queued"}]
    running = f"{terminal.status_icon('running')} 1 running"
    queued = f"{terminal.status_icon('queued')} 1 queued"
    combined = f"  {running} · {queued}"
    width = terminal_table.display_width(combined)

    def summary(limit: int) -> list[str]:
        lines = cli_queue._queue_header_band_lines(rows, active_simulations=1, max_width=limit)
        return [_strip_ansi(line) for line in lines[1:]]

    assert summary(width) == [combined]
    assert summary(width - 1) == [f"  {running}", f"  {queued}"]
    assert summary(4) == [" ...", " ..."]


def test_queue_elapsed_prefers_attempt_anchor_metadata() -> None:
    now = datetime(2026, 4, 26, 3, 0, 0, tzinfo=UTC)

    assert (
        activity_labels.queue_elapsed_text(
            {
                "status": "running",
                "submitted_at": "2026-04-26T01:00:00+00:00",
                "updated_at": "2026-04-26T02:00:00+00:00",
                "metadata": {"elapsed_started_at": "2026-04-26T02:45:00+00:00"},
            },
            now=now,
        )
        == "00:15:00"
    )
    assert (
        activity_labels.queue_elapsed_text(
            {
                "status": "completed",
                "submitted_at": "2026-04-26T01:00:00+00:00",
                "updated_at": "2026-04-26T02:20:00+00:00",
                "metadata": {"last_restarted_at": "2026-04-26T02:00:00+00:00"},
            },
            now=now,
        )
        == "00:20:00"
    )


def _fake_listing(
    monkeypatch: pytest.MonkeyPatch,
    activities: list[dict[str, Any]],
    *,
    active_simulations: int,
    blockers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Stand in for ``list_activities`` with an already filtered and paged payload.

    The CLI renders that payload as is; the captured keyword arguments show
    what it asked the listing for.
    """
    captured: dict[str, Any] = {}

    def fake(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "count": len(activities),
            "active_simulations": active_simulations,
            "activities": activities,
            "sources": {"orca_config": "/tmp/orca_auto.yaml"},
            **({"admission_blockers": blockers} if blockers else {}),
        }

    monkeypatch.setattr(cli_queue, "list_activities", fake)
    return captured


def test_cmd_queue_list_filters_text_output(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        activity_labels, "queue_table_now", lambda: datetime(2026, 4, 26, 3, 0, 0, tzinfo=UTC)
    )
    # The status filter is the listing's job: the CLI forwards it and prints
    # exactly the page it gets back, so the page holds only the running row.
    captured = _fake_listing(
        monkeypatch,
        [
            {
                "activity_id": "orca-opt-q-1",
                "kind": "job",
                "engine": "orca",
                "status": "running",
                "label": "rxn-a",
                "source": "orca_auto_orca",
                "submitted_at": "2026-04-26T02:00:00+00:00",
                "updated_at": "2026-04-26T02:30:00+00:00",
                "metadata": {"task_kind": "opt"},
            },
        ],
        active_simulations=1,
    )

    result = cli_queue.cmd_queue_list(
        SimpleNamespace(
            config=None,
            limit=0,
            status=["running"],
            json=False,
        )
    )

    assert result == 0
    assert captured["statuses"] == ["running"]
    assert captured["limit"] == 0
    stdout = capsys.readouterr().out
    assert "active_simulations: 1" in stdout
    assert (
        "Status" in stdout
        and "Name" in stdout
        and "Detail" in stdout
        and "ID" in stdout
        and "Elapsed" in stdout
    )
    assert "▶" in stdout
    assert "orca-opt-q-1" in stdout
    assert "Opt" in stdout
    assert "01:00:00" in stdout


def test_cmd_queue_list_tty_renders_styled_view(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli_queue, "_stdout_isatty", lambda: True)
    monkeypatch.setattr(
        activity_labels, "queue_table_now", lambda: datetime(2026, 4, 26, 3, 0, 0, tzinfo=UTC)
    )
    monkeypatch.setattr(
        cli_queue,
        "list_activities",
        lambda **kwargs: {
            "count": 3,
            "activities": [
                {
                    "activity_id": "orca-history-1",
                    "kind": "job",
                    "engine": "orca",
                    "status": "running",
                    "label": "screen",
                    "source": "orca_auto_orca",
                    "submitted_at": "2026-04-26T00:47:00+00:00",
                    "updated_at": "2026-04-26T00:47:00+00:00",
                },
                {
                    "activity_id": "orca-1",
                    "kind": "job",
                    "engine": "orca",
                    "status": "completed",
                    "label": "opt",
                    "source": "orca_auto_orca",
                    "metadata": {},
                    "submitted_at": "2026-04-26T02:00:00+00:00",
                    "updated_at": "2026-04-26T02:41:00+00:00",
                },
                {
                    "activity_id": "orca-2",
                    "kind": "job",
                    "engine": "orca",
                    "status": "running",
                    "label": "freq",
                    "source": "orca_auto_orca",
                    "metadata": {},
                    "submitted_at": "2026-04-26T02:57:00+00:00",
                    "updated_at": "2026-04-26T02:57:00+00:00",
                },
            ],
            "sources": {},
        },
    )

    # ``set_color_override`` is process-global, so always restore it.
    terminal.set_color_override(True)
    try:
        result = cli_queue.cmd_queue_list(
            SimpleNamespace(
                config=None,
                limit=0,
                status=None,
                json=False,
            )
        )
    finally:
        terminal.set_color_override(None)

    assert result == 0
    stdout = capsys.readouterr().out
    plain = _strip_ansi(stdout)

    # The styled summary band replaces the plain ``active_simulations:`` line on
    # a TTY, and reports the status breakdown.
    assert "orca_auto queue" in plain
    assert "active" in plain and "running" in plain
    assert "active_simulations:" not in plain
    # Each row carries the status-colored rail.
    assert "▎" in plain
    # Real ANSI SGR codes were emitted (not just the plain fallback).
    assert "\x1b[" in stdout


def test_cmd_queue_list_tty_rail_never_overflows_terminal(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from orca_auto.terminal_table import display_width

    monkeypatch.setattr(
        activity_labels, "queue_table_now", lambda: datetime(2026, 4, 26, 3, 0, 0, tzinfo=UTC)
    )
    monkeypatch.setattr(
        cli_queue,
        "list_activities",
        lambda **kwargs: {
            "count": 3,
            "activities": [
                {
                    "activity_id": "orca-history-1",
                    "kind": "job",
                    "engine": "orca",
                    "status": "running",
                    "label": "screen",
                    "source": "orca_auto_orca",
                    "submitted_at": "2026-04-26T00:47:00+00:00",
                    "updated_at": "2026-04-26T00:47:00+00:00",
                },
                {
                    "activity_id": "orca-1",
                    "kind": "job",
                    "engine": "orca",
                    "status": "completed",
                    "label": "opt",
                    "source": "orca_auto_orca",
                    "metadata": {},
                    "submitted_at": "2026-04-26T02:00:00+00:00",
                    "updated_at": "2026-04-26T02:41:00+00:00",
                },
                {
                    "activity_id": "orca-2",
                    "kind": "job",
                    "engine": "orca",
                    "status": "running",
                    "label": "freq",
                    "source": "orca_auto_orca",
                    "metadata": {},
                    "submitted_at": "2026-04-26T02:57:00+00:00",
                    "updated_at": "2026-04-26T02:57:00+00:00",
                },
            ],
            "sources": {},
        },
    )

    args = SimpleNamespace(
        config=None,
        limit=0,
        status=None,
        json=False,
    )

    def _render(width: int, *, color: bool) -> str:
        monkeypatch.setattr(terminal_table, "terminal_max_width", lambda: width)
        # Interactive layout needs a real terminal; color alone (e.g. FORCE_COLOR)
        # must not restructure. color=False stays plain via color_enabled anyway.
        monkeypatch.setattr(cli_queue, "_stdout_isatty", lambda: True)
        terminal.set_color_override(color)
        try:
            assert cli_queue.cmd_queue_list(args) == 0
        finally:
            terminal.set_color_override(None)
        return capsys.readouterr().out

    def _table_lines(out: str) -> list[str]:
        lines = _strip_ansi(out).split("\n")
        # The table starts at the header row; the band above it is not
        # width-bounded and is excluded.
        header = next(i for i, line in enumerate(lines) if "Status" in line and "Name" in line)
        return [line for line in lines[header:] if line.strip()]

    def _table_width(out: str) -> int:
        # The divider is a run of dashes exactly as wide as the table, before any
        # rail/gutter, so it recovers the intrinsic width regardless of the rail.
        divider = next(line for line in _strip_ansi(out).split("\n") if "─" in line)
        return divider.count("─")

    # Fully shrink the styled table to learn its (tree-glyph) column floor.
    min_width = _table_width(_render(1, color=True))

    # At a terminal exactly as wide as that floor the rail cannot be absorbed, so
    # it must be dropped and the block must not overflow. The original code added
    # the rail unconditionally and overflowed by the rail width here.
    tight = _table_lines(_render(min_width, color=True))
    assert max(display_width(line) for line in tight) <= min_width
    assert not any(line.startswith("▎") for line in tight)

    # With just enough extra room the rail returns and still fits.
    roomy = _table_lines(_render(min_width + 2, color=True))
    assert any(line.startswith("▎") for line in roomy)
    assert max(display_width(line) for line in roomy) <= min_width + 2


def test_cmd_queue_list_reports_empty_filtered_results(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # An empty page still carries the catalog-wide active count.
    captured = _fake_listing(monkeypatch, [], active_simulations=1)

    result = cli_queue.cmd_queue_list(
        SimpleNamespace(
            config=None,
            limit=0,
            status=["failed"],
            json=False,
        )
    )

    assert result == 0
    assert captured["statuses"] == ["failed"]
    stdout = capsys.readouterr().out
    assert "active_simulations: 1" in stdout
    assert "No matching activities." in stdout
    assert "Status" not in stdout


def test_cmd_queue_list_json_emits_the_listing_payload_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    page = [
        {
            "activity_id": "orca-q-1",
            "kind": "job",
            "engine": "orca",
            "status": "running",
            "label": "ts-1",
            "source": "orca_auto_orca",
        },
    ]
    blockers = [
        {
            "queue_id": "blocked-row",
            "allowed_root": "/runs",
            "scope": "orca_queue",
            "reason": "index unavailable",
            "next_action": "Restore index access.",
        }
    ]
    captured = _fake_listing(monkeypatch, page, active_simulations=1, blockers=blockers)

    result = cli_queue.cmd_queue_list(
        SimpleNamespace(
            config=None,
            limit=0,
            status=["running"],
            json=True,
        )
    )

    assert result == 0
    assert captured["statuses"] == ["running"]
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "ok": True,
        "count": 1,
        "active_simulations": 1,
        "activities": page,
        "sources": {"orca_config": "/tmp/orca_auto.yaml"},
        "admission_blockers": blockers,
    }


def test_cmd_queue_list_reports_the_listing_active_count_not_the_page(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A one-row page cannot shrink the global count: the CLI never recounts.
    captured = _fake_listing(
        monkeypatch,
        [
            {
                "activity_id": "orca-opt-q-1",
                "kind": "job",
                "engine": "orca",
                "status": "running",
                "label": "rxn-a",
                "source": "orca_auto_orca",
            },
        ],
        active_simulations=7,
    )

    result = cli_queue.cmd_queue_list(
        SimpleNamespace(
            config=None,
            limit=1,
            status=["running"],
            json=True,
        )
    )

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 1
    assert payload["active_simulations"] == 7
    assert payload["activities"][0]["activity_id"] == "orca-opt-q-1"
    assert captured["limit"] == 1
    assert captured["config_path"] == "/tmp/orca_auto.yaml"
    assert captured["runs_root"] == Path("/tmp/runs")


def test_cmd_queue_list_forwards_limit_and_statuses_to_the_listing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured = _fake_listing(monkeypatch, [], active_simulations=3)

    result = cli_queue.cmd_queue_list(
        SimpleNamespace(
            config=None,
            limit=1,
            status=["Running", "running", " FAILED "],
            json=True,
        )
    )

    assert result == 0
    # The listing normalizes the status values; the CLI forwards them as given.
    assert captured == {
        "limit": 1,
        "statuses": ["Running", "running", " FAILED "],
        "config_path": "/tmp/orca_auto.yaml",
        "runs_root": Path("/tmp/runs"),
    }
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 0
    assert payload["active_simulations"] == 3


def test_cmd_queue_list_clear_text_output(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        cli_queue,
        "clear_activities",
        lambda **kwargs: {
            "total_cleared": 2,
            "cleared": {
                "orca_queue_entries": 1,
                "orca_run_states": 1,
            },
            "sources": {},
        },
    )

    result = cli_queue.cmd_queue_list(
        SimpleNamespace(
            action="clear",
            config="/tmp/orca_auto.yaml",
            limit=0,
            status=None,
            json=False,
        )
    )

    assert result == 0
    stdout = capsys.readouterr().out
    assert "Cleared 2 completed/failed/cancelled entries." in stdout
    assert "ORCA queue entries: 1" in stdout
    assert "ORCA run states: 1" in stdout


def test_cmd_queue_list_clear_json_output(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        cli_queue,
        "clear_activities",
        lambda **kwargs: {
            "total_cleared": 0,
            "cleared": {
                "orca_queue_entries": 0,
                "orca_run_states": 0,
            },
            "sources": {"orca_config": "/tmp/orca_auto.yaml"},
        },
    )

    result = cli_queue.cmd_queue_list(
        SimpleNamespace(
            action="clear",
            config="/tmp/orca_auto.yaml",
            limit=0,
            status=None,
            json=True,
        )
    )

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["total_cleared"] == 0
    assert payload["sources"]["orca_config"] == "/tmp/orca_auto.yaml"


def test_cmd_queue_list_text_names_the_worker_log_of_running_and_failed_rows_only(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def row(activity_id: str, status: str, worker_log: str) -> dict[str, Any]:
        return {
            "activity_id": activity_id,
            "kind": "job",
            "engine": "orca",
            "status": status,
            "label": activity_id,
            "source": "orca_auto_orca",
            "worker_log": worker_log,
            "metadata": {},
        }

    _fake_listing(
        monkeypatch,
        [
            row("q-run", "running", "/runs/logs/q-run.log"),
            row("q-failed", "failed", "/runs/logs/q-failed.log"),
            row("q-done", "completed", "/runs/logs/q-done.log"),
            row("q-pending", "pending", ""),
        ],
        active_simulations=1,
    )

    result = cli_queue.cmd_queue_list(
        SimpleNamespace(config=None, limit=0, status=None, json=False)
    )

    assert result == 0
    out = capsys.readouterr().out
    assert "worker_log: q-run /runs/logs/q-run.log" in out
    assert "worker_log: q-failed /runs/logs/q-failed.log" in out
    assert "q-done.log" not in out
    # The note sits under the table, never inside a width-capped cell.
    assert out.index("q-pending") < out.index("worker_log: q-run")


@pytest.mark.parametrize(
    "listing_filter",
    [
        {"status": ["completed"]},
        {"limit": 1},
        {"limit": -1},
    ],
    ids=["status", "positive-limit", "negative-limit"],
)
def test_cmd_queue_list_clear_rejects_each_listing_filter_before_clearing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    listing_filter: dict[str, Any],
) -> None:
    monkeypatch.setattr(
        cli_queue,
        "clear_activities",
        lambda **kwargs: pytest.fail("clear_activities should not run"),
    )
    args = {
        "action": "clear",
        "config": "/tmp/orca_auto.yaml",
        "limit": 0,
        "status": None,
        "json": False,
        **listing_filter,
    }

    result = cli_queue.cmd_queue_list(SimpleNamespace(**args))

    assert result == 1
    assert (
        capsys.readouterr().err
        == "error: `orca_auto queue list clear` does not support --status/--limit filters.\n"
    )


@pytest.mark.parametrize(
    ("action", "failure"),
    [
        (None, FileNotFoundError("configured file is missing")),
        (None, yaml.YAMLError("configuration YAML is invalid")),
        ("clear", FileNotFoundError("configured file is missing")),
        ("clear", yaml.YAMLError("configuration YAML is invalid")),
        ("clear", QueueStoreCorruptError("queue store is invalid")),
        ("clear", JobLocationIndexError("job location index is invalid")),
    ],
)
def test_cmd_queue_list_reports_expected_config_and_store_errors_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str | None,
    failure: Exception,
) -> None:
    monkeypatch.setattr(
        cli_queue,
        "list_activities" if action is None else "clear_activities",
        lambda **_kwargs: (_ for _ in ()).throw(failure),
    )

    result = cli_queue.cmd_queue_list(
        SimpleNamespace(
            action=action,
            config="/tmp/missing-or-corrupt.yaml",
            limit=0,
            status=None,
            json=True,
        )
    )

    captured = capsys.readouterr()
    assert result == 1
    # --json keeps the human line on stderr and adds the error document on stdout.
    assert json.loads(captured.out) == {"ok": False, "error": str(failure)}
    assert captured.err.startswith("error: ")
    assert "hint: Check the config path" in captured.err
    assert "Traceback" not in captured.err


class _ClosedPipe:
    """A stdout whose reader has gone away: every write and flush raises EPIPE."""

    def write(self, text: str) -> int:
        raise BrokenPipeError("downstream closed")

    def flush(self) -> None:
        raise BrokenPipeError("downstream closed")


def test_queue_list_treats_a_closed_output_pipe_as_success(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    listed: list[dict[str, Any]] = []

    def fake_list_activities(**kwargs: Any) -> dict[str, Any]:
        listed.append(kwargs)
        return {"activities": [], "sources": {}}

    monkeypatch.setattr(cli_queue, "list_activities", fake_list_activities)
    monkeypatch.setattr(sys, "stdout", _ClosedPipe())

    # cli.main's stdout guard is the one place a closed pipe is swallowed.
    assert cli_main(["queue", "list"]) == 0
    assert len(listed) == 1
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("reason", "hint"),
    [
        (
            "target_not_found",
            "Check the configured runtime state, then run `orca_auto queue list` "
            "to see valid targets.",
        ),
        (
            "ambiguous",
            "Check the configured runtime state, then run `orca_auto queue list` "
            "to see valid targets.",
        ),
        ("already_terminal", "Run `orca_auto queue list` to inspect the current target state."),
        ("cancel_failed", "Run `orca_auto queue list` to inspect the current target state."),
    ],
)
@pytest.mark.parametrize("json_output", [False, True])
def test_cmd_queue_cancel_reports_each_failure_reason(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
    hint: str,
    json_output: bool,
) -> None:
    payload = {"activity_id": "", "status": "failed", "result": {"reason": reason}}
    monkeypatch.setattr(
        cli_queue, "cancel_activity", lambda **kwargs: (payload, f"{reason}: missing")
    )

    result = cli_queue.cmd_queue_cancel(
        SimpleNamespace(target="missing", config=None, json=json_output)
    )

    assert result == 1
    captured = capsys.readouterr()
    assert captured.err == f"error: {reason}: missing\nhint: {hint}\n"
    if json_output:
        assert json.loads(captured.out) == {"ok": False, **payload, "error": f"{reason}: missing"}
    else:
        assert captured.out == ""


def test_queue_cancel_treats_a_closed_pipe_as_success_after_a_durable_cancel(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cancel_calls: list[dict[str, Any]] = []

    def fake_cancel_activity(**kwargs: Any) -> tuple[dict[str, str], str]:
        cancel_calls.append(kwargs)
        return {"activity_id": "job-1"}, ""

    monkeypatch.setattr(cli_queue, "cancel_activity", fake_cancel_activity)
    monkeypatch.setattr(sys, "stdout", _ClosedPipe())

    assert cli_main(["queue", "cancel", "job-1", "--json"]) == 0
    assert len(cancel_calls) == 1
    assert capsys.readouterr().err == ""


def test_cli_main_silences_closed_pipe_before_interpreter_shutdown() -> None:
    script = """
from types import SimpleNamespace

from orca_auto import cli


class FakeParser:
    def parse_args(self, _argv):
        return SimpleNamespace(no_color=False, func=emit)

    def print_help(self):
        raise AssertionError("unexpected help")


def emit(_args):
    try:
        for _ in range(4096):
            print("x" * 4096)
    except BrokenPipeError:
        return 0
    return 0


cli.build_parser = FakeParser
raise SystemExit(cli.main([]))
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert process.stderr is not None
    assert process.stdout.readline().startswith("x")
    process.stdout.close()
    stderr = process.stderr.read()
    return_code = process.wait(timeout=10)

    assert return_code == 0
    assert stderr == ""


def test_cmd_queue_cancel_reports_timeout_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fake_cancel_activity(**kwargs: Any) -> dict[str, Any]:
        raise TimeoutError(
            "ORCA queue is busy and could not be locked for cancellation within 5s: /tmp/orca_busy"
        )

    monkeypatch.setattr(cli_queue, "cancel_activity", fake_cancel_activity)

    result = cli_queue.cmd_queue_cancel(
        SimpleNamespace(
            target="wf_busy",
            config=None,
            json=False,
        )
    )

    assert result == 1
    assert capsys.readouterr().err == (
        "error: ORCA queue is busy and could not be locked for cancellation within 5s: /tmp/orca_busy\n"
        "hint: Check the configured runtime state, then run `orca_auto queue list` "
        "to see valid targets.\n"
    )


@pytest.mark.parametrize(
    "failure",
    [
        FileNotFoundError("configured file is missing"),
        yaml.YAMLError("configuration YAML is invalid"),
        QueueStoreCorruptError("queue store is invalid"),
    ],
)
def test_cmd_queue_cancel_reports_expected_state_errors_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: Exception,
) -> None:
    monkeypatch.setattr(
        cli_queue,
        "cancel_activity",
        lambda **_kwargs: (_ for _ in ()).throw(failure),
    )

    result = cli_queue.cmd_queue_cancel(
        SimpleNamespace(
            target="anything",
            config="/tmp/missing-or-corrupt.yaml",
            json=True,
        )
    )

    captured = capsys.readouterr()
    assert result == 1
    assert json.loads(captured.out) == {"ok": False, "error": str(failure)}
    assert captured.err.startswith("error: ")
    assert "hint: Check the configured runtime state" in captured.err
    assert "Traceback" not in captured.err


def test_cmd_queue_cancel_json_output(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        cli_queue,
        "cancel_activity",
        lambda **kwargs: (
            {
                "activity_id": "orca-pending-q-1",
                "kind": "job",
                "engine": "orca",
                "source": "orca_auto_orca",
                "label": "mol-a",
                "status": "cancel_requested",
                "cancel_target": "orca-pending-q-1",
            },
            "",
        ),
    )

    result = cli_queue.cmd_queue_cancel(
        SimpleNamespace(
            target="orca-pending-q-1",
            config="/tmp/orca_auto.yaml",
            json=True,
        )
    )

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "cancel_requested"
    assert payload["engine"] == "orca"


def test_cmd_queue_list_reports_a_missing_runs_root_instead_of_an_empty_queue(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _use_real_config(monkeypatch)
    config = tmp_path / "orca_auto.yaml"
    config.write_text(f"runs_root: {tmp_path / 'does_not_exist_root'}\n", encoding="utf-8")
    monkeypatch.setattr(
        cli_queue,
        "list_activities",
        lambda **kwargs: pytest.fail("a missing runs_root must not be listed"),
    )

    result = cli_queue.cmd_queue_list(
        SimpleNamespace(
            action=None,
            config=str(config),
            limit=0,
            status=None,
            json=True,
        )
    )

    assert result == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "ok": False,
        "error": f"runs_root does not exist: {tmp_path / 'does_not_exist_root'}",
    }
    assert "runs_root does not exist" in captured.err
    assert "does_not_exist_root" in captured.err


def test_cmd_queue_list_clear_rejects_a_missing_runs_root_without_creating_it(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _use_real_config(monkeypatch)
    missing_root = tmp_path / "typo_runs"
    config = tmp_path / "orca_auto.yaml"
    config.write_text(f"runs_root: {missing_root}\n", encoding="utf-8")

    result = cli_queue.cmd_queue_list(
        SimpleNamespace(
            action="clear",
            config=str(config),
            limit=0,
            status=None,
            json=False,
        )
    )

    assert result == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "runs_root does not exist" in captured.err
    assert not missing_root.exists()


def test_cmd_queue_cancel_rejects_a_missing_runs_root_with_the_listing_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _use_real_config(monkeypatch)
    missing_root = tmp_path / "typo_runs"
    config = tmp_path / "orca_auto.yaml"
    config.write_text(f"runs_root: {missing_root}\n", encoding="utf-8")
    monkeypatch.setattr(
        cli_queue,
        "cancel_activity",
        lambda **kwargs: pytest.fail("a missing runs_root must not be searched"),
    )

    result = cli_queue.cmd_queue_cancel(
        SimpleNamespace(target="orca-q-1", config=str(config), json=True)
    )

    assert result == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "ok": False,
        "error": f"runs_root does not exist: {missing_root}",
    }
    assert captured.err.startswith(f"error: runs_root does not exist: {missing_root}\n")
    assert not missing_root.exists()


@pytest.mark.parametrize("action", [None, "clear"])
def test_cmd_queue_list_fails_when_no_config_is_discoverable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    action: str | None,
) -> None:
    _use_real_config(monkeypatch)
    result = cli_queue.cmd_queue_list(
        SimpleNamespace(
            action=action,
            config=None,
            limit=0,
            status=None,
            json=False,
        )
    )

    assert result == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("error: No orca_auto.yaml found: pass --config, set ")
    assert "ORCA_AUTO_CONFIG" in captured.err
    assert "~/orca_auto/config/orca_auto.yaml" in captured.err


def test_cmd_queue_cancel_fails_when_no_config_is_discoverable(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _use_real_config(monkeypatch)
    result = cli_queue.cmd_queue_cancel(SimpleNamespace(target="orca-q-1", config=None, json=False))

    assert result == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("error: No orca_auto.yaml found: pass --config, set ")
    assert "Activity target not found" not in captured.err


def test_cmd_queue_list_reports_a_corrupt_admission_store_as_a_blocker(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _use_real_config(monkeypatch)
    root = tmp_path / "runs"
    admission_root = root / ".admission"
    admission_root.mkdir(parents=True)
    slots_file = admission_root / "admission_slots.json"
    slots_file.write_text("{not json", encoding="utf-8")
    config = tmp_path / "orca_auto.yaml"
    config.write_text(f"runs_root: {root}\n", encoding="utf-8")
    monkeypatch.setattr(cli_queue, "_layout_interactive", lambda: False)

    result = cli_queue.cmd_queue_list(
        SimpleNamespace(
            action=None,
            config=str(config),
            limit=0,
            status=None,
            json=False,
        )
    )

    assert result == 0
    stdout = capsys.readouterr().out
    assert f"admission_blocked: ORCA queue {root} (queue_id=*)" in stdout
    assert f"Admission slot file is not valid JSON: {slots_file}" in stdout

    result = cli_queue.cmd_queue_list(
        SimpleNamespace(
            action=None,
            config=str(config),
            limit=0,
            status=None,
            json=True,
        )
    )

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert [blocker["scope"] for blocker in payload["admission_blockers"]] == ["admission_store"]
    assert str(slots_file) in payload["admission_blockers"][0]["reason"]


#: One transition in the shape `_stored_cancellation_transitions` accepts.
_STORED_CANCEL_TRANSITION = {
    "event_id": "wf_evt_1",
    "occurred_at": "2026-08-11T05:10:00+00:00",
    "previous_status": "running",
    "status": "cancelled",
}


def test_queue_list_clear_treats_a_closed_output_pipe_after_clearing_as_success(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cleared: list[dict[str, Any]] = []

    def fake_clear_activities(**kwargs: Any) -> dict[str, Any]:
        cleared.append(kwargs)
        return {"total_cleared": 1, "cleared": {"orca": 1}, "sources": {}}

    monkeypatch.setattr(cli_queue, "clear_activities", fake_clear_activities)
    monkeypatch.setattr(sys, "stdout", _ClosedPipe())

    assert cli_main(["queue", "list", "clear", "--json"]) == 0
    assert len(cleared) == 1
    assert capsys.readouterr().err == ""
