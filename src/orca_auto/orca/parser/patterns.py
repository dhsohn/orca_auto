"""Shared regex patterns and keyword tables for ORCA output parsing."""

from __future__ import annotations

import math
import re

# Input line: "! B3LYP def2-TZVP Opt Freq ..." or "|  1> ! B3LYP ...". A route
# line starts with exactly one "!": ORCA's error banners ("!!!!!!!!" rules and
# "!!! FATAL ERROR ENCOUNTERED !!!") start with two or more and must not be
# read as a route.
_INPUT_LINE_RE = re.compile(r"^(?:\s*\|\s*\d+>\s*)?!(?!!)\s*(.+)$", re.MULTILINE)

# Energy. ORCA prints the total energy on its own line; near-converged SCF
# runs append a parenthesized annotation such as "(SCF not fully converged!)"
# on that same line, so the pattern captures it as group 2 for consumers that
# must distinguish annotated values. The value group accepts the full
# floating-point syntax including Fortran D exponents, and the line anchors
# reject the phrase embedded mid-line as well as malformed number fragments
# that float() would crash on.
ORCA_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[EeDd][-+]?\d+)?"
FINAL_SINGLE_POINT_ENERGY_PATTERN = (
    r"(?m)^[ \t]*FINAL SINGLE POINT ENERGY[ \t]+"
    rf"({ORCA_NUMBER})"
    r"[ \t]*(\([^)\r\n]*\))?[ \t]*\r?$"
)
FINAL_SINGLE_POINT_ENERGY_RE = re.compile(FINAL_SINGLE_POINT_ENERGY_PATTERN)


def final_single_point_energy_value(text: str) -> float:
    """Parse one captured energy value, accepting Fortran D exponents.

    Raises ValueError for a value that is not finite, so every consumer
    shares the same rejection of overflowed exponent forms.
    """
    value = float(text.replace("D", "E").replace("d", "e"))
    if not math.isfinite(value):
        raise ValueError(f"non-finite ORCA energy value: {text!r}")
    return value


# Thermodynamic measurements belong to one line. Never match diagnostic prose.
def _thermo_energy(label: str) -> re.Pattern[str]:
    return re.compile(rf"^[ \t]*{label}[ \t]*\.{{3,}}[ \t]*({ORCA_NUMBER})[ \t]*Eh\b", re.MULTILINE)


ENTHALPY_RE = _thermo_energy(r"Total [Ee]nthalpy")
GIBBS_RE = _thermo_energy("Final Gibbs free energy")
ZPE_RE = _thermo_energy("Zero point energy")
GIBBS_CORRECTION_RE = _thermo_energy(r"G-E\(el\)")
THERMO_TEMPERATURE_RE = re.compile(
    r"^[ \t]*THERMOCHEMISTRY AT[ \t]+([\d.]+)[ \t]*K\b", re.MULTILINE
)

# Program header: "Program Version 5.0.4 -  RELEASE  -"
_PROGRAM_VERSION_RE = re.compile(r"Program Version\s+([\w.]+)")

# Geometry count evidence is local to one engine job. These anchored output
# markers deliberately exclude echoed input and comments.
_COORD_JOB_BOUNDARY_RE = re.compile(
    r"^[ \t]*(?:\*[ \t]+O[ \t]+R[ \t]+C[ \t]+A[ \t]+\*|"
    r"\*{4}ORCA TERMINATED NORMALLY\*{4})[ \t]*\r?$",
    re.MULTILINE,
)
_ATOM_COUNT_RE = re.compile(
    r"^[ \t]*Number of atoms\b[ \t]*"
    r"(?:\.{3,}[ \t]+([0-9]+)[ \t]*|[^\r\n]*)\r?$",
    re.MULTILINE,
)

# Coordinate line including the xyz values (Å)
_COORD_XYZ_LINE_RE = re.compile(
    r"^\s*([A-Z][a-z]?)\s+(-?\d+\.?\d*)\s+(-?\d+\.?\d*)\s+(-?\d+\.?\d*)",
    re.MULTILINE,
)

# Implicit solvation: CPCM(...) route token, SMD flags in the echoed %cpcm block
_CPCM_TOKEN_RE = re.compile(r"^CPCM(?:\(([^)]*)\))?$", re.IGNORECASE)
_SMD_TRUE_RE = re.compile(r"\bsmd\s+true\b", re.IGNORECASE)
_SMD_SOLVENT_RE = re.compile(r'\bsmdsolvent\s+"([^"]+)"', re.IGNORECASE)

# Runtime
_RUNTIME_RE = re.compile(
    r"TOTAL RUN TIME:\s*(\d+)\s*days?\s+(\d+)\s*hours?\s+"
    r"(\d+)\s*minutes?\s+(\d+)\s*seconds?",
)

# charge / multiplicity: inline, echoed, or file-form geometry directives
# such as "* xyzfile 0 1 input.xyz" (the trailing path is ignored).
CHARGE_MULT_RE = re.compile(
    r"^[ \t]*(?:\|[ \t]*\d+>[ \t]*)?\*[ \t]+xyz(?:file)?[ \t]+(-?\d+)[ \t]+(\d+)\b",
    re.IGNORECASE | re.MULTILINE,
)

# Optimization cycle header
_OPT_CYCLE_RE = re.compile(r"Geometry Optimization Cycle\s+(\d+)", re.IGNORECASE)

# Known method keywords
_METHOD_KEYWORDS: tuple[str, ...] = (
    "CCSD(T)",
    "CCSD",
    "MP2",
    "RI-MP2",
    "DLPNO-CCSD(T)",
    "B3LYP",
    "PBE0",
    "PBE",
    "BP86",
    "TPSS",
    "M06-2X",
    "M06",
    "ωB97X-D3",
    "wB97X-D3",
    "ωB97X-D",
    "wB97X-D",
    "ωB97X",
    "wB97X",
    "ωB97M-V",
    "wB97M-V",
    "ωB97M-D4",
    "wB97M-D4",
    "B2PLYP",
    "REVPBE",
    "BLYP",
    "CAM-B3LYP",
    "LC-BLYP",
    "BHandHLYP",
    "HF",
    "RHF",
    "UHF",
    "ROHF",
    "CASSCF",
    "NEVPT2",
    "MRCI",
    "B97-3c",
    "r2SCAN-3c",
    "PBEh-3c",
)

# Known basis set keywords
_BASIS_KEYWORDS: tuple[str, ...] = (
    "def2-QZVPP",
    "def2-QZVP",
    "def2-TZVPP",
    "def2-TZVP",
    "def2-SVP",
    "def2-SV(P)",
    "ma-def2-TZVPP",
    "ma-def2-TZVP",
    "ma-def2-SVP",
    "cc-pVQZ",
    "cc-pVTZ",
    "cc-pVDZ",
    "aug-cc-pVQZ",
    "aug-cc-pVTZ",
    "aug-cc-pVDZ",
    "6-311++G(d,p)",
    "6-311+G(d,p)",
    "6-311G(d,p)",
    "6-311++G(d)",
    "6-311+G(d)",
    "6-311G(d)",
    "6-31++G(d,p)",
    "6-31+G(d,p)",
    "6-31G(d,p)",
    "6-31++G(d)",
    "6-31+G(d)",
    "6-31G(d)",
    "6-31G*",
    "6-31G**",
    "STO-3G",
)
