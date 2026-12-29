"""Read-only ORCA structure evidence; independent of report rendering and publication."""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TypeVar, cast

from .completion_rules import geometry_scope
from .frequencies import FrequencyAnalysis, parse_frequency_analysis_text
from .orca_opt_progress import OptProgress, parse_opt_progress_text
from .parser import OrcaResult, parse_orca_output_text
from .parser.io import read_orca_text
from .route_rules import RouteFacts
from .statuses import RunStatus


class OrcaEvidenceError(Exception):
    """The job is missing its final output, energy, or geometry."""


# What the HTML report and the SI block say about a TS search whose geometry is
# restricted (completion_rules.is_constrained_ts_search). It stays a TS search,
# but machine.json never labels it a first_order_saddle, and neither may they.
CONSTRAINED_TS_SEARCH_NOTE = "constrained TS search: first-order saddle unverified"


def final_out_path(state: Mapping[str, Any]) -> Path | None:
    """Output file of the run's recorded final result.

    A recorded final ``last_out_path`` is authoritative: when it is absent on
    disk the run has no trustworthy output, and an earlier attempt's numbers
    must never stand in for it. The attempt scan remains only for records
    that never captured a final result path.
    """
    final_result = state.get("final_result")
    if isinstance(final_result, Mapping):
        last_out = str(final_result.get("last_out_path") or "").strip()
        if last_out:
            path = Path(last_out)
            return path if path.exists() else None
    attempts = state.get("attempts")
    attempts = attempts if isinstance(attempts, list) else []
    for attempt in reversed(attempts):
        if not isinstance(attempt, Mapping):
            continue
        out_raw = str(attempt.get("out_path") or "").strip()
        if out_raw and Path(out_raw).exists():
            return Path(out_raw)
    return None


def final_out_name(state: Mapping[str, Any]) -> str:
    """Basename of :func:`final_out_path` for report headers; ``""`` without one.

    Report collectors that show a "last output" name should take it from
    here rather than from ``final_result.last_out_path or attempts[-1]``: that
    weaker rule names a file the run no longer has, or an earlier attempt's,
    as if it were the final output.
    """
    path = final_out_path(state)
    return path.name if path is not None else ""


def structure_kind(route: RouteFacts) -> str | None:
    """``"ts"`` / ``"min"`` / ``"sp"``; ``None`` for non-stationary jobs.

    A plain relaxed scan (any optimization route + scan coordinate), IRC,
    plain NEB paths, and MD end on non-stationary geometries that must never
    enter the stationary-structure SI path; IRC has a separate summary-only
    writer. TS routes (OptTS/NEB-TS) are TS searches and full optimizations
    search a minimum; a constrained TS search stays ``"ts"`` (never ``"sp"``)
    while its :func:`~orca_auto.orca.completion_rules.geometry_scope` is
    ``"partial"``, so its record warns that the saddle is unverified.
    Everything else (single points, bare Freq, partial optimizations such as
    OptH or MECP-Opt) is reported without a minimum/TS claim.
    """
    if not route.route_lines or route.is_irc:
        return None
    if route.is_ts:
        return "ts"
    if route.is_non_stationary or route.is_relaxed_scan:
        return None
    if route.is_full_opt:
        return "min"
    return "sp"


T = TypeVar("T")

_PARSED_OUTPUT_CACHE_SIZE = 32


@dataclass(frozen=True, eq=False)
class _ParsedOutput:
    """Facts parsed from one decoded output snapshot; never the text itself.

    ``derived`` memoizes report-specific facts (see :func:`parsed_output_facts`)
    keyed by the parser that produced them, so a job report decodes each
    output once for structure evidence, progress, frequencies, and its own
    path/settings tables alike.
    """

    final_output: tuple[OrcaResult, FrequencyAnalysis | None]
    optimization: OptProgress
    derived: dict[Callable[[str], object], object] = field(default_factory=dict)


# One version of one output file: path, device, inode, size, mtime_ns, ctime_ns.
# Size and mtime alone can survive a replacement (a rewrite that keeps the
# length, then ``os.utime`` back); the inode and ctime cannot be set that way.
_OutputVersion = tuple[str, int, int, int, int, int]


def _output_version(out_path: Path) -> _OutputVersion:
    stat = out_path.stat()
    return (
        str(out_path),
        stat.st_dev,
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
    )


def _read_output_version(out_path: Path) -> tuple[_OutputVersion | None, str]:
    """Decoded output and the file version it was read from.

    The version is ``None`` when the file changed while it was read (its
    version before and after differ), so the text is used once but never
    cached under either version.
    """
    before = _output_version(out_path)
    text = read_orca_text(before[0])
    return (before if _output_version(out_path) == before else None), text


class OutputChangedDuringPublication(RuntimeError):
    """An output file changed while one report publication was reading it."""


@dataclass
class _PublicationVersions:
    """The output versions one publication has read, by path."""

    pinned: dict[str, _OutputVersion] = field(default_factory=dict)
    changed: set[str] = field(default_factory=set)

    def observe(self, path: str, version: _OutputVersion | None) -> None:
        """Pin ``path`` to its first version; a later different (or unstable) one marks a change."""
        if version is None:
            self.changed.add(path)
        elif self.pinned.setdefault(path, version) != version:
            self.changed.add(path)

    def verify(self) -> None:
        """Raise unless every output read in this publication is still the version it read."""
        changed = set(self.changed)
        for path, version in self.pinned.items():
            try:
                current = _output_version(Path(path))
            except OSError:
                changed.add(path)
                continue
            if current != version:
                changed.add(path)
        if changed:
            raise OutputChangedDuringPublication(
                "ORCA output changed while its reports were published: "
                + ", ".join(sorted(changed))
            )


_publication_versions: ContextVar[_PublicationVersions | None] = ContextVar(
    "orca_auto_report_publication_versions", default=None
)


@contextmanager
def output_publication_scope() -> Iterator[Callable[[], None]]:
    """One report publication's view of its outputs: every read must see one file version.

    Inside the scope the first read of each output pins its version, and the
    yielded ``verify`` raises :class:`OutputChangedDuringPublication` when any
    output read in the scope was read in another version, changed while read,
    or no longer is the pinned version. The publisher calls it right before
    it writes the machine observation, so HTML, SI and ``machine.json`` either
    describe one output version or the publication is abandoned and retried.
    The report writers turn their own exceptions into a ``failed`` outcome,
    which is why the check is this explicit call and not an exception raised
    inside them.
    """
    versions = _PublicationVersions()
    token = _publication_versions.set(versions)
    try:
        yield versions.verify
    finally:
        _publication_versions.reset(token)


def _observe_output_version(out_path: Path, version: _OutputVersion | None) -> None:
    versions = _publication_versions.get()
    if versions is not None:
        versions.observe(str(out_path), version)


class _ParsedOutputCache:
    """Bounded LRU keyed by the output file version (:data:`_OutputVersion`).

    A hand-rolled LRU rather than ``functools.lru_cache`` because a derived
    parser requested on a cache miss must run on the same decoded text as the
    base facts, which needs a lookup that is separate from the store.
    """

    def __init__(self, maxsize: int) -> None:
        self._maxsize = maxsize
        self._entries: OrderedDict[_OutputVersion, _ParsedOutput] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: _OutputVersion) -> _ParsedOutput | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
            return entry

    def put(self, key: _OutputVersion, entry: _ParsedOutput) -> _ParsedOutput:
        """Store ``entry`` unless a concurrent reader stored one first; return the kept one."""
        with self._lock:
            existing = self._entries.get(key)
            if existing is not None:
                self._entries.move_to_end(key)
                return existing
            self._entries[key] = entry
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)
            return entry

    def cache_clear(self) -> None:
        with self._lock:
            self._entries.clear()


_parsed_output_cache = _ParsedOutputCache(_PARSED_OUTPUT_CACHE_SIZE)


def _parse_output_text(
    text: str, out_path_text: str, derive: Callable[[str], object] | None
) -> _ParsedOutput:
    result = parse_orca_output_text(text, source_path=out_path_text)
    analysis = parse_frequency_analysis_text(text)
    if (
        analysis is not None
        and analysis.mode_matrix
        and analysis.atoms != tuple(result.coordinates)
    ):
        # Never label displacements with a partial or differently ordered table.
        analysis = replace(analysis, mode_matrix={})
    snapshot = _ParsedOutput(
        final_output=(result, analysis),
        optimization=parse_opt_progress_text(text, source_path=out_path_text),
    )
    if derive is not None:
        snapshot.derived[derive] = derive(text)
    return snapshot


def parsed_final_output(out_path: Path) -> tuple[OrcaResult, FrequencyAnalysis | None]:
    """Parsed (result, frequency analysis), cached per output file version.

    Report sections reuse the same final output facts. Callers must treat both
    returned objects as read-only because they are shared across cache hits.
    """
    return _parsed_output(out_path).final_output


def _parsed_output(out_path: Path, derive: Callable[[str], object] | None = None) -> _ParsedOutput:
    return _versioned_parsed_output(out_path, derive)[1]


def _versioned_parsed_output(
    out_path: Path, derive: Callable[[str], object] | None = None
) -> tuple[_OutputVersion | None, _ParsedOutput]:
    """The parsed facts of the current file version, and that version.

    A version that changed while it was read is parsed for this call only and
    reported as ``None``, so no later call reuses facts of a file that is gone.
    """
    current = _output_version(out_path)
    snapshot = _parsed_output_cache.get(current)
    if snapshot is not None:
        _observe_output_version(out_path, current)
        return current, snapshot
    version, text = _read_output_version(out_path)
    _observe_output_version(out_path, version)
    parsed = _parse_output_text(text, str(out_path), derive)
    if version is None:
        return None, parsed
    return version, _parsed_output_cache.put(version, parsed)


def parsed_optimization_progress(out_path: Path) -> OptProgress:
    """Read-only progress from the same decoded snapshot as final evidence.

    The bounded cache retains parsed facts, never the full output text.
    """
    return _parsed_output(out_path).optimization


def parsed_frequency_analysis(out_path: Path) -> FrequencyAnalysis | None:
    """Reuse even an absent frequency section; read failures remain retryable."""
    return parsed_final_output(out_path)[1]


def parsed_output_facts(out_path: Path, parse_text: Callable[[str], T]) -> T:
    """``parse_text(decoded output)`` memoized on the same snapshot as the base facts.

    For report parsers (IRC/NEB settings, iterations, path summaries) that
    would otherwise decode the output again per attempt. ``parse_text`` must be
    a module-level function: it is the memo key, and a fresh lambda per call
    would defeat the cache. The result is shared across cache hits, so callers
    treat it as read-only. A snapshot cached before this parser was asked for
    decodes the text once more and remembers the result.
    """
    version, snapshot = _versioned_parsed_output(out_path, derive=parse_text)
    try:
        return cast(T, snapshot.derived[parse_text])
    except KeyError:
        read_version, text = _read_output_version(out_path)
        _observe_output_version(out_path, read_version)
        facts = parse_text(text)
        if version is None or read_version != version:
            # The file changed since its base facts were cached: these facts
            # belong to another version and must not be attached to that one.
            return facts
        return cast(T, snapshot.derived.setdefault(parse_text, facts))


@dataclass(frozen=True)
class OrcaStructureEvidence:
    """Final structure facts shared by job reports and SI blocks."""

    name: str
    kind: str
    result: OrcaResult
    analysis: FrequencyAnalysis | None
    imaginary_count: int | None
    last_out_name: str = ""
    # completion_rules.geometry_scope of the job's route; None when unknown.
    geometry_scope: str | None = None


def collect_structure_evidence(
    reaction_dir: Path, state: Mapping[str, Any], route: RouteFacts
) -> OrcaStructureEvidence | None:
    """Structure evidence for a completed job; ``None`` for non-stationary jobs.

    ``route`` classifies the job's ``selected_inp``.

    Raises:
        OrcaEvidenceError: for a job that should have structure evidence but is missing its
            output, final energy, or coordinates.
    """
    if str(state.get("status") or "") != RunStatus.COMPLETED.value:
        return None
    # An unreadable input is an error, not "this job type has no structure evidence":
    # every valid ORCA input has at least one route line, so an empty read
    # means the file is gone (archived / moved stage dir).
    if not route.route_lines:
        raise OrcaEvidenceError(f"cannot read route lines from input {route.inp_path}")
    kind = structure_kind(route)
    if kind is None:
        return None

    out_path = final_out_path(state)
    if out_path is None:
        raise OrcaEvidenceError(f"no output file found for {reaction_dir}")
    result, analysis = parsed_final_output(out_path)
    if result.energy_hartree is None or not result.coordinates:
        raise OrcaEvidenceError(f"output {out_path} lacks a final energy or geometry")

    imaginary_count = analysis.imaginary_count() if analysis is not None else None
    return OrcaStructureEvidence(
        name=reaction_dir.name,
        kind=kind,
        result=result,
        analysis=analysis,
        imaginary_count=imaginary_count,
        last_out_name=out_path.name,
        geometry_scope=geometry_scope(route),
    )
