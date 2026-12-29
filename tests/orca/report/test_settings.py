"""Driver-specific settings boundaries in synthetic output."""

import pytest

from orca_auto.orca.report.irc import parse_irc_output_text
from orca_auto.orca.report.neb import parse_neb_output_text
from orca_auto.orca.report.settings import ReportSetting


@pytest.mark.parametrize(
    "separator",
    ["\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"],
)
def test_settings_preserve_driver_specific_blank_line_rules(separator: str) -> None:
    rows = [
        "Method .... first",
        "",
        "Direction .... second",
        "Starting iterations",
        "Extra .... ignored",
    ]
    irc = parse_irc_output_text(
        separator.join(["Intrinsic Reaction Coordinate Calculation", *rows])
    )
    neb = parse_neb_output_text(separator.join(["NEB settings", *rows]))

    assert irc.settings == (ReportSetting("Method", "first"),)
    assert neb.settings == (ReportSetting("Method", "first"), ReportSetting("Direction", "second"))


def test_settings_keep_unterminated_final_row() -> None:
    text = "NEB settings\nMethod .... first"
    assert parse_neb_output_text(text).settings == (ReportSetting("Method", "first"),)
