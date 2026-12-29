from __future__ import annotations

import errno
import json
from dataclasses import replace
from pathlib import Path

import pytest

from orca_auto.core.admission import persistence as admission_persistence
from orca_auto.core.admission import store
from orca_auto.core.admission.records import slot_from_dict, slot_to_dict
from orca_auto.core.utils import persistence as persistence_utils
from orca_auto.core.utils import process as process_utils


def _patch_deterministic_liveness(
    monkeypatch: pytest.MonkeyPatch,
    *,
    current_pid: int = 4242,
    live_pids: set[int] | None = None,
    ticks: dict[int, int] | None = None,
    patch_token: bool = True,
) -> None:
    live = live_pids or {current_pid}
    tick_map = {current_pid: 12345}
    if ticks:
        tick_map.update(ticks)

    monkeypatch.setattr(store.os, "getpid", lambda: current_pid)

    def fake_kill(pid: int, sig: int) -> None:
        if pid not in live:
            raise ProcessLookupError("process is not alive")

    monkeypatch.setattr(store.os, "kill", fake_kill)
    monkeypatch.setattr(process_utils, "process_start_ticks", lambda pid: tick_map.get(pid))
    monkeypatch.setattr(process_utils, "linux_boot_id", lambda: "test-boot-id")
    if patch_token:
        monkeypatch.setattr(
            persistence_utils, "timestamped_token", lambda prefix: f"{prefix}_fixed"
        )
    monkeypatch.setattr(store, "now_utc_iso", lambda: "2026-04-19T00:00:00+00:00")


def _read_slots_file(root: Path) -> list[dict[str, object]]:
    return json.loads((root / store.ADMISSION_FILE_NAME).read_text(encoding="utf-8"))


def test_normalize_work_dir_handles_none_blank_and_resolve_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert store._normalize_work_dir_lenient(None) == ""
    assert store._normalize_work_dir_lenient("   ") == ""

    class ExplodingPath:
        def __init__(self, value: str) -> None:
            self.value = value

        def expanduser(self) -> ExplodingPath:
            return self

        def resolve(self) -> str:
            raise OSError("cannot resolve")

    monkeypatch.setattr(store, "Path", ExplodingPath)

    assert store._normalize_work_dir_lenient(" relative/run ") == "relative/run"


def test_slot_owner_alive_handles_dead_pid_and_unreadable_current_ticks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (
        store._slot_owner_alive(
            store.AdmissionSlot(
                token="slot",
                owner_pid=0,
                process_start_ticks=1,
                owner_boot_id="test-boot-id",
                source="test",
                acquired_at="2026-04-19T00:00:00+00:00",
            )
        )
        is False
    )

    monkeypatch.setattr(store.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(process_utils, "process_start_ticks", lambda pid: None)
    monkeypatch.setattr(process_utils, "linux_boot_id", lambda: "test-boot-id")

    assert (
        store._slot_owner_alive(
            store.AdmissionSlot(
                token="slot",
                owner_pid=4242,
                process_start_ticks=777,
                owner_boot_id="test-boot-id",
                source="test",
                acquired_at="2026-04-19T00:00:00+00:00",
            )
        )
        is True
    )


def test_slot_owner_alive_treats_permission_denied_as_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_kill(_pid: int, _sig: int) -> None:
        raise PermissionError("permission denied")

    monkeypatch.setattr(store.os, "kill", fake_kill)
    monkeypatch.setattr(process_utils, "process_start_ticks", lambda _pid: None)
    monkeypatch.setattr(process_utils, "linux_boot_id", lambda: "test-boot-id")

    assert (
        store._slot_owner_alive(
            store.AdmissionSlot(
                token="slot",
                owner_pid=4242,
                process_start_ticks=777,
                owner_boot_id="test-boot-id",
                source="test",
                acquired_at="2026-04-19T00:00:00+00:00",
            )
        )
        is True
    )


def test_slot_owner_alive_still_rejects_permission_denied_pid_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_kill(_pid: int, _sig: int) -> None:
        raise PermissionError("permission denied")

    monkeypatch.setattr(store.os, "kill", fake_kill)
    monkeypatch.setattr(process_utils, "process_start_ticks", lambda _pid: 888)
    monkeypatch.setattr(process_utils, "linux_boot_id", lambda: "test-boot-id")

    assert (
        store._slot_owner_alive(
            store.AdmissionSlot(
                token="slot",
                owner_pid=4242,
                process_start_ticks=777,
                owner_boot_id="test-boot-id",
                source="test",
                acquired_at="2026-04-19T00:00:00+00:00",
            )
        )
        is False
    )


def test_slot_owner_identity_is_scoped_to_the_current_boot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_deterministic_liveness(monkeypatch)
    token = store.reserve_slot(tmp_path, 1, source="queue")
    assert token is not None
    slot = store.get_slot(tmp_path, token)
    assert slot is not None and slot.owner_boot_id == "test-boot-id"

    monkeypatch.setattr(process_utils, "linux_boot_id", lambda: "later-boot-id")
    monkeypatch.setattr(
        store.os,
        "kill",
        lambda *_args: pytest.fail("cross-boot owner PID must not be probed"),
    )

    assert store._slot_owner_alive(slot) is False


@pytest.mark.parametrize(
    ("boot_id", "ticks", "kill_error", "retained", "expected_probes"),
    [
        (None, 12345, None, True, ["boot"]),
        ("test-boot-id", None, None, True, ["boot", "pid", "ticks"]),
        ("test-boot-id", 12345, PermissionError(), True, ["boot", "pid", "ticks"]),
        ("test-boot-id", 54321, PermissionError(), False, ["boot", "pid", "ticks"]),
        ("test-boot-id", 54321, OSError(errno.EIO, "unknown"), True, ["boot", "pid"]),
        ("test-boot-id", 12345, ProcessLookupError(), False, ["boot", "pid"]),
        ("later-boot-id", 12345, None, False, ["boot"]),
    ],
)
def test_admission_cleanup_preserves_conservative_owner_identity_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boot_id: str | None,
    ticks: int | None,
    kill_error: OSError | None,
    retained: bool,
    expected_probes: list[str],
) -> None:
    _patch_deterministic_liveness(monkeypatch)
    token = store.reserve_slot(tmp_path, 1, source="queue")
    assert token is not None
    path = tmp_path / store.ADMISSION_FILE_NAME
    recorded = path.read_bytes()
    probes: list[str] = []

    def observed_boot_id() -> str | None:
        probes.append("boot")
        return boot_id

    def observed_ticks(_pid: int) -> int | None:
        probes.append("ticks")
        return ticks

    def probe_pid(pid: int, signum: int) -> None:
        assert (pid, signum) == (4242, 0)
        probes.append("pid")
        if kill_error is not None:
            raise kill_error

    monkeypatch.setattr(process_utils, "linux_boot_id", observed_boot_id)
    monkeypatch.setattr(process_utils, "process_start_ticks", observed_ticks)
    monkeypatch.setattr(store.os, "kill", probe_pid)

    assert [slot.token for slot in store.list_slots(tmp_path)] == ([token] if retained else [])
    assert probes == expected_probes
    if retained:
        assert path.read_bytes() == recorded
    else:
        assert _read_slots_file(tmp_path) == []


def test_normalize_work_dir_handles_none_and_oserror_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_resolve(self: Path) -> Path:
        raise OSError("cannot resolve")

    monkeypatch.setattr(store.Path, "resolve", fake_resolve)

    assert store._normalize_work_dir_lenient(None) == ""
    assert store._normalize_work_dir_lenient("relative/path") == "relative/path"


def test_slot_owner_alive_handles_non_positive_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_kill(_pid: int, _sig: int) -> None:
        raise AssertionError("kill should not be called for non-positive pids")

    monkeypatch.setattr(store.os, "kill", fake_kill)

    assert (
        store._slot_owner_alive(
            store.AdmissionSlot(
                token="t-1",
                owner_pid=0,
                process_start_ticks=123,
                owner_boot_id="test-boot-id",
                source="source",
                acquired_at="2026-04-19T00:00:00+00:00",
            )
        )
        is False
    )


def test_activate_reserved_slot_returns_none_when_token_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_deterministic_liveness(monkeypatch)

    assert store.activate_reserved_slot(tmp_path, "missing-token") is None


def test_reconcile_stale_slots_removes_dead_entries_and_keeps_live_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_deterministic_liveness(
        monkeypatch,
        live_pids={4242, 1111},
        ticks={1111: 111},
    )

    slots = [
        slot_to_dict(
            store.AdmissionSlot(
                token="live",
                owner_pid=1111,
                process_start_ticks=111,
                owner_boot_id="test-boot-id",
                source="live-source",
                acquired_at="2026-04-19T00:00:00+00:00",
            )
        ),
        slot_to_dict(
            store.AdmissionSlot(
                token="dead",
                owner_pid=2222,
                process_start_ticks=222,
                owner_boot_id="test-boot-id",
                source="dead-source",
                acquired_at="2026-04-19T00:00:00+00:00",
            )
        ),
    ]
    (tmp_path / store.ADMISSION_FILE_NAME).write_text(json.dumps(slots), encoding="utf-8")

    removed = store.reconcile_stale_slots(tmp_path)

    assert removed == 1
    assert store.list_slots(tmp_path) == [
        store.AdmissionSlot(
            token="live",
            owner_pid=1111,
            process_start_ticks=111,
            owner_boot_id="test-boot-id",
            source="live-source",
            acquired_at="2026-04-19T00:00:00+00:00",
        )
    ]
    assert _read_slots_file(tmp_path) == [
        {
            "token": "live",
            "owner_pid": 1111,
            "process_start_ticks": 111,
            "owner_boot_id": "test-boot-id",
            "source": "live-source",
            "acquired_at": "2026-04-19T00:00:00+00:00",
            "app_name": "",
            "task_id": "",
            "state": "active",
            "work_dir": "",
            "queue_id": "",
            "engine_process_state": "idle",
            "engine_launch_gated": False,
            "engine_pid": None,
            "engine_pgid": None,
            "engine_process_start_ticks": None,
            "engine_process_boot_id": None,
        }
    ]


def test_legacy_admission_record_defaults_to_direct_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_deterministic_liveness(monkeypatch)
    token = store.reserve_slot(
        tmp_path,
        1,
        source="legacy-source",
        engine_process_state="pending",
    )
    assert token is not None
    path = tmp_path / store.ADMISSION_FILE_NAME
    payload = _read_slots_file(tmp_path)
    del payload[0]["engine_launch_gated"]
    path.write_text(json.dumps(payload), encoding="utf-8")

    [slot] = store.list_all_slots(tmp_path)

    assert slot.engine_launch_gated is False
    assert slot.engine_process_state == "pending"


def test_admission_record_rejects_non_boolean_launch_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_deterministic_liveness(monkeypatch)
    token = store.reserve_slot(tmp_path, 1, source="invalid-gate")
    assert token is not None
    path = tmp_path / store.ADMISSION_FILE_NAME
    payload = _read_slots_file(tmp_path)
    payload[0]["engine_launch_gated"] = 1
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(store.AdmissionStoreCorruptError):
        store.list_all_slots(tmp_path)


def test_read_active_slot_count_does_not_prune_or_rewrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_deterministic_liveness(monkeypatch, live_pids={4242})
    admission_persistence.save_slots(
        tmp_path,
        [
            store.AdmissionSlot(
                token="dead",
                owner_pid=2222,
                process_start_ticks=222,
                owner_boot_id="test-boot-id",
                source="queue",
                acquired_at="2026-04-19T00:00:00+00:00",
            )
        ],
    )
    path = tmp_path / store.ADMISSION_FILE_NAME
    before = path.read_bytes()

    assert store.read_active_slot_count(tmp_path) == 0
    assert path.read_bytes() == before


def test_reserve_slot_honors_capacity_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_deterministic_liveness(
        monkeypatch,
        live_pids={4242, 5151},
        ticks={5151: 5151},
        patch_token=False,
    )

    first = store.reserve_slot(tmp_path, 1, source="queue-1", owner_pid=5151)
    second = store.reserve_slot(tmp_path, 1, source="queue-2")

    assert first is not None and first.startswith("slot_")
    assert second is None
    assert len(store.list_slots(tmp_path)) == 1
    [stored] = _read_slots_file(tmp_path)
    assert stored["owner_pid"] == 5151
    assert stored["process_start_ticks"] == 5151
    monkeypatch.setattr(persistence_utils, "timestamped_token", lambda prefix: f"{prefix}_second")
    assert store.reserve_slot(tmp_path, 2, source="queue-4") == "slot_second"
    assert store.reserve_slot(tmp_path, 1, source="queue-3") is None


def test_reserve_slot_retries_collision_and_mutates_only_selected_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_deterministic_liveness(monkeypatch)
    generated = iter(["slot_same", "slot_same", "slot_unique"])
    monkeypatch.setattr(persistence_utils, "timestamped_token", lambda _prefix: next(generated))

    first = store.reserve_slot(tmp_path, 2, source="first", state="reserved")
    second = store.reserve_slot(tmp_path, 2, source="second", state="reserved")

    assert first == "slot_same"
    assert second == "slot_unique"
    assert [slot.token for slot in store.list_all_slots(tmp_path)] == [first, second]

    activated = store.activate_reserved_slot(tmp_path, second, source="activated-second")
    assert activated is not None and activated.token == second
    slots = store.list_all_slots(tmp_path)
    assert [(slot.token, slot.source, slot.state) for slot in slots] == [
        (first, "first", "reserved"),
        (second, "activated-second", "active"),
    ]

    assert store.release_slot(tmp_path, first) is True
    [remaining] = store.list_all_slots(tmp_path)
    assert remaining.token == second
    assert remaining.source == "activated-second"


def test_reserve_slot_permanent_collision_preserves_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_deterministic_liveness(monkeypatch)
    assert store.reserve_slot(tmp_path, 2, source="first") == "slot_fixed"
    admission_path = tmp_path / store.ADMISSION_FILE_NAME
    original = admission_path.read_bytes()

    with pytest.raises(RuntimeError, match="unique slot token"):
        store.reserve_slot(tmp_path, 2, source="second")

    assert admission_path.read_bytes() == original
    [remaining] = store.list_all_slots(tmp_path)
    assert remaining.token == "slot_fixed"
    assert remaining.source == "first"


def test_save_slots_rejects_duplicate_tokens_before_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_deterministic_liveness(monkeypatch)
    token = store.reserve_slot(tmp_path, 2, source="first")
    assert token == "slot_fixed"
    admission_path = tmp_path / store.ADMISSION_FILE_NAME
    original = admission_path.read_bytes()
    [slot] = store.list_all_slots(tmp_path)

    with pytest.raises(store.AdmissionStoreCorruptError, match="duplicate token"):
        admission_persistence.save_slots(tmp_path, [slot, replace(slot, source="wrong-owner")])

    assert admission_path.read_bytes() == original
    [remaining] = store.list_all_slots(tmp_path)
    assert remaining.source == "first"


def test_reserve_activate_and_release_slot_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_deterministic_liveness(
        monkeypatch,
        live_pids={4242, 5151},
        ticks={5151: 5151},
    )

    token = store.reserve_slot(
        tmp_path,
        2,
        source="reserve-source",
        state="reserved",
        work_dir="subdir/run",
        queue_id="queue-a",
    )
    assert token == "slot_fixed"

    activated = store.activate_reserved_slot(
        tmp_path,
        token,
        state="active",
        work_dir=".",
        queue_id="queue-b",
        owner_pid=5151,
        source="activate-source",
        app_name="chem-app",
        task_id="task-7",
    )
    assert activated == store.AdmissionSlot(
        token="slot_fixed",
        owner_pid=5151,
        process_start_ticks=5151,
        source="activate-source",
        acquired_at="2026-04-19T00:00:00+00:00",
        app_name="chem-app",
        task_id="task-7",
        state="active",
        work_dir=str(Path(".").resolve()),
        queue_id="queue-b",
        owner_boot_id="test-boot-id",
    )

    assert store.release_slot(tmp_path, token) is True
    assert store.release_slot(tmp_path, token) is False
    assert store.list_slots(tmp_path) == []


def test_update_slot_metadata_updates_reserved_identity_and_reports_missing_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_deterministic_liveness(
        monkeypatch,
        live_pids={4242, 5151},
        ticks={5151: 5151},
    )
    token = store.reserve_slot(tmp_path, 1, source="queue-worker", state="reserved")
    assert token == "slot_fixed"

    assert store.update_slot_metadata(tmp_path, "slot_missing", queue_id="q_missing") is None
    updated = store.update_slot_metadata(
        tmp_path,
        token,
        state="active",
        queue_id="q_123",
        app_name="orca_auto_orca",
        task_id="orca_task_123",
        work_dir=tmp_path / "rxn",
        owner_pid=5151,
    )

    assert updated == store.AdmissionSlot(
        token="slot_fixed",
        owner_pid=5151,
        process_start_ticks=5151,
        source="queue-worker",
        acquired_at="2026-04-19T00:00:00+00:00",
        app_name="orca_auto_orca",
        task_id="orca_task_123",
        state="active",
        work_dir=str((tmp_path / "rxn").resolve()),
        queue_id="q_123",
        owner_boot_id="test-boot-id",
    )
    assert store.get_slot(tmp_path, token) == updated


def test_metadata_preserves_the_owner_until_activation_by_another_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_deterministic_liveness(monkeypatch, live_pids={4242, 5151}, ticks={5151: 111})
    token = store.reserve_slot(
        tmp_path, 1, source="worker", owner_pid=5151, state="reserved", work_dir=tmp_path
    )
    assert token is not None
    reserved = store.get_slot(tmp_path, token)
    assert reserved is not None
    updated = store.update_slot_metadata(tmp_path, token, queue_id=" q ")
    assert updated == replace(reserved, queue_id="q")
    activated = store.activate_reserved_slot(tmp_path, token, source=" child ")
    assert activated == replace(
        updated, owner_pid=4242, process_start_ticks=12345, state="active", source="child"
    )


def test_missing_token_only_prunes_owned_dead_slots_on_metadata_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_deterministic_liveness(monkeypatch)
    assert store.reserve_slot(tmp_path, 1, source="worker") == "slot_fixed"
    [live] = store.list_all_slots(tmp_path)
    stale = replace(live, token="stale", owner_pid=2222)
    foreign = replace(stale, token="foreign", source="other")
    admission_persistence.save_slots(tmp_path, [foreign, stale, live])

    def owned(slot: store.AdmissionSlot) -> bool:
        return slot.source == "worker"

    path = tmp_path / store.ADMISSION_FILE_NAME
    before = path.stat()
    assert store.activate_reserved_slot(tmp_path, "stale", owned=owned) is None
    assert path.stat().st_ino == before.st_ino
    assert store.list_all_slots(tmp_path) == [foreign, stale, live]

    assert store.update_slot_metadata(tmp_path, "stale", owned=owned) is None
    assert store.list_all_slots(tmp_path) == [live, foreign]


def test_missing_slot_mutations_and_blank_activation_work_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_deterministic_liveness(monkeypatch)

    assert store.reserve_slot(tmp_path, 1, source="reserve-source") == "slot_fixed"
    assert store.activate_reserved_slot(tmp_path, "missing-token") is None
    assert store.release_slot(tmp_path, "missing-token") is False
    assert store.update_slot_metadata(tmp_path, "missing-token", queue_id="missing") is None

    activated = store.activate_reserved_slot(
        tmp_path,
        "slot_fixed",
        work_dir="   ",
        source="activate-source",
    )
    assert activated is not None
    assert activated.work_dir == ""


@pytest.mark.parametrize("bad_payload", ["{not json", json.dumps({"token": "oops"})])
def test_invalid_admission_store_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_payload: str
) -> None:
    _patch_deterministic_liveness(monkeypatch)

    (tmp_path / store.ADMISSION_FILE_NAME).write_text(bad_payload, encoding="utf-8")

    with pytest.raises(store.AdmissionStoreCorruptError):
        store.list_slots(tmp_path)

    with pytest.raises(store.AdmissionStoreCorruptError):
        store.reserve_slot(tmp_path, 1, source="fresh-source")

    assert (tmp_path / store.ADMISSION_FILE_NAME).read_text(encoding="utf-8") == bad_payload


def test_list_slots_does_not_rewrite_an_unchanged_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_deterministic_liveness(monkeypatch, live_pids={4242})
    admission_persistence.save_slots(
        tmp_path,
        [
            store.AdmissionSlot(
                token="live",
                owner_pid=4242,
                process_start_ticks=12345,
                owner_boot_id="test-boot-id",
                source="queue",
                acquired_at="2026-04-19T00:00:00+00:00",
            )
        ],
    )
    path = tmp_path / store.ADMISSION_FILE_NAME
    before = path.stat()

    assert [slot.token for slot in store.list_slots(tmp_path)] == ["live"]

    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_list_slots_still_drops_a_dead_owner_from_the_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_deterministic_liveness(monkeypatch, live_pids={4242})
    admission_persistence.save_slots(
        tmp_path,
        [
            store.AdmissionSlot(
                token="live",
                owner_pid=4242,
                process_start_ticks=12345,
                owner_boot_id="test-boot-id",
                source="queue",
                acquired_at="2026-04-19T00:00:00+00:00",
            ),
            store.AdmissionSlot(
                token="dead",
                owner_pid=2222,
                process_start_ticks=222,
                owner_boot_id="test-boot-id",
                source="queue",
                acquired_at="2026-04-19T00:00:00+00:00",
            ),
        ],
    )

    assert [slot.token for slot in store.list_slots(tmp_path)] == ["live"]
    assert [slot.token for slot in store._load_slots(tmp_path)] == ["live"]


def test_reserve_slot_at_capacity_does_not_rewrite_the_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_deterministic_liveness(monkeypatch, live_pids={4242})
    admission_persistence.save_slots(
        tmp_path,
        [
            store.AdmissionSlot(
                token="live",
                owner_pid=4242,
                process_start_ticks=12345,
                owner_boot_id="test-boot-id",
                source="queue",
                acquired_at="2026-04-19T00:00:00+00:00",
            )
        ],
    )
    path = tmp_path / store.ADMISSION_FILE_NAME
    before = path.stat()

    assert store.reserve_slot(tmp_path, 1, source="queue", owner_pid=4242) is None

    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_slot_row_with_a_field_outside_the_schema_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_deterministic_liveness(monkeypatch)
    token = store.reserve_slot(tmp_path, 1, source="orca_auto.orca.queue_worker")
    assert token is not None
    [current] = store.list_all_slots(tmp_path)
    raw = {**slot_to_dict(current), "workflow_id": "legacy"}
    (tmp_path / store.ADMISSION_FILE_NAME).write_text(json.dumps([raw]), encoding="utf-8")
    with pytest.raises(store.AdmissionStoreCorruptError):
        store.list_slots(tmp_path)


@pytest.mark.parametrize("legacy", [False, True])
def test_slot_schema_reports_missing_and_unknown_fields_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    _patch_deterministic_liveness(monkeypatch)
    assert store.reserve_slot(tmp_path, 1, source="worker") == "slot_fixed"
    [raw] = _read_slots_file(tmp_path)
    if legacy:
        del raw["engine_launch_gated"]
    del raw["queue_id"]
    raw["extra"] = "unexpected"
    with pytest.raises(ValueError) as error:
        slot_from_dict(raw)
    assert "missing=['queue_id'] unknown=['extra']" in str(error.value)
