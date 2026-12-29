from __future__ import annotations

import pytest

from orca_auto.orca.report.render import ChartSeries, line_chart_svg


def test_line_chart_svg_uses_marker_legend_for_single_point_series() -> None:
    svg = line_chart_svg(
        (
            ChartSeries(label="selected point", color="#158a72", dash="", points=((0.5, 0.5),)),
            ChartSeries(label="path", color="#2f6fb2", dash="", points=((0.0, 0.0), (1.0, 1.0))),
        ),
        x_label="image",
        y_label="energy",
    )

    assert '<circle cx="90" cy="24" r="3.5" fill="#158a72"/>' in svg
    assert '<line x1="76" y1="24" x2="104" y2="24" stroke="#158a72"' not in svg


@pytest.mark.parametrize("points", [(), ((1.0, 1.0),)])
def test_chart_requires_two_points_across_all_series(
    points: tuple[tuple[float, float], ...],
) -> None:
    series = (ChartSeries("", "red", "", ()), ChartSeries("", "blue", "", points))
    assert line_chart_svg(series, x_label="x", y_label="y") == ""


def test_chart_centers_equal_x_values_across_separate_markers() -> None:
    series = (
        ChartSeries("", "red", "", ()),
        ChartSeries("", "red", "", ((2.0, -1.0),)),
        ChartSeries("", "blue", "", ((2.0, 3.0),)),
    )
    svg = line_chart_svg(series, x_label="x", y_label="y")

    assert '<circle cx="402.0" cy="278.0" r="3.2" fill="red"/>' in svg
    assert '<circle cx="402.0" cy="30.8" r="3.2" fill="blue"/>' in svg


def test_chart_preserves_coincident_points_at_zero_energy() -> None:
    series = (ChartSeries("", "red", "", ((4.0, 0.0), (4.0, 0.0))),)
    svg = line_chart_svg(series, x_label="x", y_label="y")

    assert '<polyline points="402.0,278.0 402.0,278.0"' in svg
    assert svg.count('<circle cx="402.0" cy="278.0"') == 2
