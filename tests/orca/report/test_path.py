"""Shared execution output filtering for IRC and NEB reports."""

import pytest

from orca_auto.orca.report.path import execution_text_and_marker


@pytest.mark.parametrize(
    ("source", "expected", "found"),
    [
        ("", "", False),
        ("# MARK\n| 1> MARK", "", False),
        ("a\n# MARK\n| 2> MARK\nb\n", "a\nb\n", False),
        ("# skip\r\nα\rMARK\r\n\n| 3> skip\rβ", "α\nMARK\n\nβ", True),
        ("a\nMARK\n# skip", "a\nMARK\n", True),
        ("a\n# skip\nb\n# skip\nMARK", "a\nb\nMARK", True),
        ("MARK\n* O R C A *\n# MARK\na", "* O R C A *\na", False),
    ],
)
def test_execution_filter_keeps_only_final_run_lines(
    source: str, expected: str, found: bool
) -> None:
    assert execution_text_and_marker(source, lambda line: "MARK" in line) == (expected, found)
