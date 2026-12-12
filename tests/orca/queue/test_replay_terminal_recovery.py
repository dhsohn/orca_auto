"""Owner selection among generations of one reaction directory.

Settlement, retry, and stall warnings are pinned by
``tests/contracts/test_rule_pins_replay_retry.py`` and ``tests/orca/queue/test_replay.py``.
"""

from __future__ import annotations

import pytest

from orca_auto.core.statuses import STATUS_CANCELLED, STATUS_RUNNING
from orca_auto.orca.queue.replay import ReactionGenerationRow, _select_generation_owner
from orca_auto.orca.queue.terminal_marker import StateGenerationFingerprint

_RUN = STATUS_RUNNING


def _row(
    owner: str,
    task_id: str,
    *,
    status: str = STATUS_CANCELLED,
    transition: bool = False,
    pending: bool = False,
    new: bool = False,
) -> ReactionGenerationRow:
    return ReactionGenerationRow(owner, task_id, status, transition, pending, new)


_LIVE_TIE = [_row("b", "t", status=_RUN), _row("a", "t", status=_RUN)]
_LIVE_AND_CLOSED = [_row("live", "live", status=_RUN), _row("closed", "closed", transition=True)]
_STALE_JOB = [_row("old", "old"), _row("new", "new", transition=True)]
_TWO_TRANSITIONS = [_row("b", "b", transition=True), _row("a", "a", transition=True)]
_NEWER_OWNS = [_row("old", "old", transition=True), _row("new", "new", new=True)]
_TWO_NEWER = [
    _row("trans", "old", transition=True),
    _row("b", "new", new=True),
    _row("a", "new", new=True),
]
_NAMED_TRANSITION = [_row("old", "b", transition=True), _row("new", "b", new=True)]
_TWO_CLOSED = [_row("old", "old"), _row("other", "other")]
_ONLY = [_row("only", "task")]
_ONLY_TRANSITION = [_row("only", "task", transition=True)]
_PENDING_MISS = [_row("only", "other", pending=True)]
_NAMED_ONLY = [_row("only", "only")]
_PENDING_WINS = [_row("pend", "p", pending=True), _row("other", "o")]
_SHARED = [_row("b", "t"), _row("a", "t")]
_BLANK_ONE = [_row("only", "")]
_BLANK_TWO = [_row("b", ""), _row("a", "")]
_PENDING_TIE = [_row("b", "b", pending=True), _row("a", "a", pending=True)]

# id, rows, previous, previous_active, job_id, readable, expected
_CASES = (
    ("live-tie", _LIVE_TIE, "a", True, "", True, None),
    ("live-fences", _LIVE_AND_CLOSED, None, False, "closed", True, "live"),
    ("transition-beats-stale-job", _STALE_JOB, None, False, "old", True, "new"),
    ("transition-tie", _TWO_TRANSITIONS, None, False, "", True, None),
    ("newer-owns-named-job", _NEWER_OWNS, None, False, "new", True, "new"),
    ("newer-tie-lowest-id", _TWO_NEWER, None, False, "new", True, "a"),
    ("named-transition-beats-newer", _NAMED_TRANSITION, None, False, "b", True, "old"),
    ("previous-active", _TWO_CLOSED, "old", True, "", True, "old"),
    ("previous-inactive", _TWO_CLOSED, "old", False, "", True, None),
    ("unreadable", _ONLY, None, False, "", False, None),
    ("unreadable-transition", _ONLY_TRANSITION, None, False, "", False, "only"),
    ("named-job-no-fallthrough", _PENDING_MISS, None, False, "missing", True, None),
    ("named-job-matches", _NAMED_ONLY, None, False, "only", True, "only"),
    ("pending-wins", _PENDING_WINS, None, False, "", True, "pend"),
    ("shared-keeps-previous", _SHARED, "b", False, "", True, "b"),
    ("shared-lowest-id", _SHARED, None, False, "", True, "a"),
    ("blank-only-row", _BLANK_ONE, None, False, "", True, "only"),
    ("blank-tie", _BLANK_TWO, None, False, "", True, None),
    ("pending-tie", _PENDING_TIE, None, False, "", True, None),
)


@pytest.mark.parametrize(
    ("rows", "previous", "previous_active", "job_id", "readable", "expected"),
    [case[1:] for case in _CASES],
    ids=[case[0] for case in _CASES],
)
def test_select_generation_owner(
    rows: list[ReactionGenerationRow],
    previous: str | None,
    previous_active: bool,
    job_id: str,
    readable: bool,
    expected: str | None,
) -> None:
    selected = _select_generation_owner(
        rows,
        previous_owner=previous,
        previous_owner_was_active=previous_active,
        artifacts=StateGenerationFingerprint(present=True, readable=readable, job_id=job_id),
    )
    assert selected == expected
