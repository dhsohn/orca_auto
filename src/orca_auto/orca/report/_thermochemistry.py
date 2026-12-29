"""Thermochemistry labels and values shared by HTML and SI reports."""

from __future__ import annotations

from ..parser import OrcaResult


def thermochemistry_rows(result: OrcaResult) -> tuple[tuple[str, float | None], ...]:
    """Keep missing values so the SI renderer can measure every label before filtering."""
    # A job may override the temperature with %freq Temp. Only label a reported value.
    temperature = result.thermo_temperature_k
    suffix = f" ({temperature:.2f} K)" if temperature is not None else ""
    return (
        ("ZPE correction", result.zpe_correction),
        (f"H{suffix}", result.enthalpy),
        (f"G{suffix}", result.gibbs_energy),
        ("G-E(el)", result.gibbs_correction),
    )
