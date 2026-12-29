from pathlib import Path

import pytest

from orca_auto.core.queue.types import QueueStatus
from orca_auto.orca.queue.entries import TERMINAL_REPLAY_METADATA_KEY
from orca_auto.orca.queue.terminal_marker import terminal_replay_metadata_update_fn
from tests.conftest import make_queue_entry


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        (None, "current.inp"),
        ({}, "current.inp"),
        ({"selected_inp": "new.inp"}, "new.inp"),
        ({"selected_inp": ""}, "legacy.inp"),
    ],
)
def test_replay_marker_uses_merged_input_without_mutating_entry(
    tmp_path: Path, overrides: dict[str, str] | None, expected: str
) -> None:
    entry = make_queue_entry(
        reaction_dir=tmp_path,
        metadata={"selected_inp": "current.inp", "selected_input_path": "legacy.inp"},
    )
    original = dict(entry.metadata)
    update = terminal_replay_metadata_update_fn(
        status=QueueStatus.COMPLETED, error="", metadata_update=overrides
    )

    changes = update(entry)

    assert changes is not None
    assert changes[TERMINAL_REPLAY_METADATA_KEY]["selected_inp"] == expected
    assert entry.metadata == original
