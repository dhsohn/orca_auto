# Public Contracts

**English** | [한국어](PUBLIC_CONTRACTS.ko.md)

This document defines the stable public contracts, runtime behaviors, configuration rules, and artifact schemas for ORCA_auto.
ORCA_auto operates on Linux and WSL2 with Python 3.11+ and systemd supervision, using absolute Linux paths.

---

## 1. Public CLI Commands

| Command | Behavior and Guarantees |
| :--- | :--- |
| `init` | Creates or updates the shared configuration (`orca_auto.yaml`). Custom paths are specified via `--config`. |
| `run-dir PATH` | Validates and durably enqueues an ORCA input directory, returning immediately upon acceptance. A config that does not load (`invalid_config`) or a corrupt `queue.json` (`queue_store_corrupt`) is one `error:` line with exit 1. |
| `queue list` | Queries queued/active jobs and the global active simulation count. Supports `--json` for automation. Lists the rows of `queue.json`, each with its own directory's root `job_state.json`; a run state without a queue row is not listed ([ADR 0010](adr/0010-queue-commands-read-queue-rows.md)). Exits 1 without a discoverable config or an existing `runs_root`, creating nothing. A corrupt `admission_slots.json` is reported as an `admission_blockers` entry (scope `admission_store`) while `active_simulations` falls back to the listing's count; each row carries `worker_log`. |
| `queue list clear` | Clears terminal queue records and unlinks job-root run states while preserving generation artifacts on disk; also removes each cleared row's worker log and publication lock file. Exits 1 without a discoverable config or an existing `runs_root`. |
| `queue cancel TARGET` | Cancels a job by queue ID, run ID, or unambiguous directory path alias. A directory path or name resolves to that directory's active generation, or to its newest finished row when none is active; a name shared by different directories, or two active generations, is ambiguous. A queue ID or run ID wins over a directory name, and a name that is an existing directory in the working directory without a queue row of its own is ambiguous too. Under `--json`, `result` is `{status, reason, queue_id, job_id, reaction_dir}`; a failure exits 1 with `reason` `target_not_found`, `ambiguous`, `already_terminal` or `cancel_failed`, and the row fields stay empty when no single row was named. Exits 1 without a discoverable config or an existing `runs_root`. |
| `index prune` | Previews indexed rows whose disk paths no longer exist. Removes them only when `--apply` is passed. |
| `index rebuild` | Re-derives `job_locations.json` rows from every `job_state.json` under `runs_root`, adding or updating rows by job id and never removing one. `--dry-run` reports without writing. |
| `systemd install` | Installs packaged systemd unit templates for the specified user using the current isolated virtual environment, or an explicit checkout/prepared runtime (`--repo`). A config that exists but does not load exits 1 and writes no units; `TimeoutStopSec` is rendered from `scheduler.max_active_simulations` and `ReadWritePaths` names only `runs_root`. A failed `sudo`/`systemctl` step exits 1 with an `error:` line naming the command. |
| `service status` | Inspects systemd units and verifies worker process freshness against the checkout HEAD or the installed runtime build. Exits 1 (`ok: false` under `--json`) when a unit is unhealthy or a worker is stale or undetermined. |
| `service restart` | Refuses restart when active calculations or reservations exist unless `--force` is passed. A failed `sudo`/`systemctl` step exits 1 with an `error:` line naming the command. |
| `scratch list` | Lists RAM-scratch workspaces under `orca.runtime.scratch_root` and whether any non-live workspace blocks new scratch launches. Exits 0 even when blockers exist; supports `--json`. |
| `scratch clear NAME` / `--all-stale` | Removes non-live (`stale`, `unverifiable`, `invalid-manifest`) scratch workspaces. Live workspaces are refused; exits 1 when a target was refused, while `--all-stale` with nothing to remove exits 0. Publication temp files of the durable generation are cleaned only when the manifest was valid and the generation lies under `runs_root`; otherwise the path is left alone and named in `durable_note`. |

### Prepared child runtime

From the [prepared base](RUNTIME.md), `python -I -B -m orca_auto.core.child_runtime`
accepts `activate PATH`, `status` and `reset` to select, verify or restore the next
child build. Success exits 0 with JSON fields `base_root`, `base_build`,
`runtime_root`, `build_id`, `version`, `protocol` and `receipt_sha256`. Refusal exits
1 and usage errors exit 2. Only verified siblings matching X.Y and the child
protocol qualify. Invalid selection blocks new launches before reservation and
claim. Running children retain their build through reporting. Parent identity
and service freshness stay unchanged ([ADR 0024](adr/0024-prepared-child-runtime.md)).

### JSON output and exit codes
- Every `--json` document carries `ok`, `true` exactly when the command exits 0. A failed command prints `{"ok": false, "error": "<message>"}` on stdout and still writes the `error:` line to stderr.
- Exit code 0 means success or nothing to do; 1 means the command was refused, failed or was invalid; 2 is an argparse usage error. Raw exit codes of `sudo`/`systemctl` are never passed through.

### `queue list` Detail column
- The Detail label comes from, in order: a specific queue `task_kind` that names an operation (never generic `orca` or `orca_run_inp`); the row's `detail_kind` when it is a supported normalized value; the row's coarse `job_type` when it names a known operation; otherwise `Unknown`. Publication and resource-wait suffixes are appended unchanged. The engine field stays `orca`.
- `detail_kind` is an additive, presentation-only queue metadata key, also shown in `queue list --json` row metadata. `run-dir` records it from the same single read of the selected input whenever that input has a route line. Normalized values use lowercase tokens joined by `+` for requested combinations (not execution order); when several operations are present the canonical token order is primary run type, then `freq`, then `irc`, then plain `neb`. Supported values and their fixed labels are: `sp` (`SP`), `irc` (`IRC`), `neb` (`NEB`), `opt` (`Opt`), `ts` (`TS`), `freq` (`Freq`), `neb-ts` (`NEB-TS`), `neb-idpp` (`NEB-IDPP`), `neb-mmfts` (`NEB-MMFTS`), `opt+freq` (`Opt+Freq`), `ts+freq` (`TS+Freq`), `ts+irc` (`TS+IRC`), `ts+freq+irc` (`TS+Freq+IRC`), `neb-ts+freq` (`NEB-TS+Freq`), `neb-ts+irc` (`NEB-TS+IRC`), `neb-ts+freq+irc` (`NEB-TS+Freq+IRC`), `unsupported` (`Other`) and `unknown` (`Unknown`). A missing, unrecognized or legacy `other` value is no evidence and keeps the `Unknown` fallback. The coarse `job_type` and every completion, report and result classification are unchanged ([ADR 0018](adr/0018-queue-detail-other-and-unknown.md)).
- `unsupported` / `Other` means the classifier has positive evidence of a requested operation outside its specific Detail vocabulary: an active unquoted run-type keyword such as EnGrad/EnergyGrad, NumGrad, MD, a known GOAT keyword, CIM, EDA, PrintThermoChem, PropertiesOnly or the normal-mode/mode-trajectory run types; a complete known ESD mode (`ESD(ABS)`, `ESD(FLUOR)`, `ESD(PHOSP)`, `ESD(ISC)`, `ESD(IC)`, `ESD(RR)`, `ESD(RRAMAN)`); a closed `%md`, `%goat`, `%docker`, `%solvator` or `%esd` block; a closed `%geom Scan` with nonempty scan rows; a closed `%geom TS_search EF` or `%method RunTyp` with `Gradient`, `EnGrad`, `EnergyGrad` or `NumGrad`; a unique unquoted `AnFreq`/`NumFreq true` inside a closed `%freq` block; a complete compound file directive; or `$new_job` with route-bearing segments on both sides. This records a requested operation, not option validity or scientific success.
- `unknown` / `Unknown` means the classifier lacks sufficient operation evidence, including missing, quoted, unrecognized or duplicate operation values, unclosed operation blocks, incomplete or unknown ESD modes, unrecognized NEB aliases and ambiguous combinations such as `SP IRC` or plain `NEB IRC`. Quoted and commented route names never request an operation. A route line with no active unquoted tokens records `unknown`; no route line records no Detail kind. A method-only input of one job still records `sp`, including closed `%freq` switches set to an unquoted `false`. Existing supported combinations such as `OptTS Freq IRC` remain `TS+Freq+IRC`.
- `NEB` / `NEB-CI` and their `ZOOM-` aliases retain `NEB`; `NEB-TS` and its `FAST-`, `LOOSE-`, `TIGHT-`, `ZOOM-` and existing `FLAT-` aliases retain `NEB-TS`. Exact standalone `NEB-IDPP` and `NEB-MMFTS` requests retain their names; arbitrary prefix/suffix combinations are not aliases, and conflicting named NEB requests stay `Unknown`. Requested route or block frequencies combined with a named NEB request also stay `Unknown`; false block switches and quoted or commented names preserve the standalone label. Additional positive markers do not resolve already-uncertain operation evidence. `NEB-IDPP` names non-quantum path initialization only: its Detail label adds no energy or scientific-completion guarantee.
- File and directory names are never evidence of what an input runs. Rows admitted before `detail_kind` existed show `Unknown` unless their `job_type` or `task_kind` names the job; `queue list` does not backfill them, reopen their inputs or rewrite any row.

### `run-dir` Behavior
- `--input NAME.inp` selects a confined regular input within the job directory; when omitted, `run-dir` selects the most recently modified eligible `.inp` file in the target directory (ties use ascending case-folded names, then the exact filename).
- Binds inputs, referenced coordinate files, and the verified ORCA executable into a fresh execution generation.
- Files named by recognized ORCA file keywords (coordinate files, `%moinp`, `%pointcharges`, Hessian inputs including ESD `GSHessian`/`ESHessian`, NEB endpoint and restart paths) are bound into the generation. Any other quoted keyword value that looks like a file path (absolute, starting with `~`, `./` or `../` relative with either slash, or with a filename extension) is rejected at submission with `Unsupported ORCA file reference`. File names ORCA writes (`%plots` file arguments, a `%md` `Filename`) must be plain basenames.
- Referenced inputs must not use the report names `machine.json`, `job_report.html` or `si_block.md`. Rename the dependency and update its reference before submitting.
- The single-structure keys `Product_XYZFile`, `NEB_End_XYZFile` and `NEB_TS_XYZFile` use the same XYZ atom limits as `%neb Product` and `%neb TS`. This check excludes multi-image restart files.
- On NEB-family routes, a referenced file whose basename matches a file ORCA writes for the input stem (for example `<stem>_MEP.allxyz`, and `<stem>_reactant*`/`<stem>_product*` when `%neb` enables end-point preoptimization or contains `Monitor_Internals`) is rejected at submission; rename the restart or endpoint file before resubmitting.
- An active `%method RunTyp` is accepted only with `Energy`/`SP` or a gradient value (`Gradient`, `EnGrad`, `EnergyGrad`, `NumGrad`); a gradient value also reserves `<stem>.engrad` as an output. Any other value, including the optimization spellings `Opt`, `Geom`, `Geometry` and `GeometryOpt`, and a missing or quoted value is rejected at submission, because the job would otherwise be verified as a single point. Request those jobs with a route keyword such as `! Opt`.
- The route keywords alone state the job. A block setting that would change it is rejected at submission: `%geom TS_search` on a non-TS optimization route (request the TS search with `! OptTS`), and any `%method RunTyp` together with a route optimization, TS search, IRC, NEB or MD. `TS_search` with a TS route or on a route that optimizes nothing, `RunTyp` on a single-point route, and frequency requests stay accepted.
- Re-submitting an active calculation directory is rejected to prevent duplicate execution.
- Passing `--force` triggers a new execution generation even if an earlier attempt succeeded.
- Computational resources strictly honor `%pal` and `%maxcore` directives inside the `.inp` file; configuration values fill in missing defaults.
- An active `%maxcore` requires a positive decimal integer in MB per process. Comments and a trailing semicolon are allowed. `%maxcore 4096` requests 4096 MB per process. Missing values, zero, `=512`, `4GB`, `4.5` and `1e4` fail submission without changing the input. The configured default applies only when the directive is absent or commented out.

---

## 2. Configuration Precedence & Validation

Configuration files are resolved in the following priority order:
1. Explicit CLI argument (`--config PATH`)
2. Environment variable `ORCA_AUTO_CONFIG`
3. User home default (`~/orca_auto/config/orca_auto.yaml`)

A source checkout is not probed.

> **Validation Policy**:
> Invalid mappings, explicit nulls and unrecognized keys (including a `workflow` section) are rejected before default values are applied. See [config/orca_auto.yaml.example](../config/orca_auto.yaml.example) for accepted settings.

Admission state always lives in `<runs_root>/.admission`, and its limit is `scheduler.max_active_simulations`. The removed `scheduler.admission_root` key is rejected with a hint to delete it ([ADR 0007](adr/0007-one-admission-store-under-runs-root.md)). A worker recovers engine records and removes dead-owner slots only for slots whose work directory lies inside its own `runs_root`; any other record in the store is left unchanged and still counts toward the limit ([ADR 0015](adr/0015-admission-recovery-scoped-to-own-runs-root.md)).

---

## 3. Execution & Recovery Guarantees

1. **Atomic Submission**: A successful submission (`status: queued`) guarantees that the input snapshot is created and the job is permanently recorded on disk.
2. **Generation Isolation**: Calculations run within versioned, generation-isolated directories to prevent state contamination across repeated attempts.
3. **Explicit Failure Handling**: Failed runs record clear diagnostic exit reasons without attempting automatic retries.
4. **Capacity Deferral**: When RAM Scratch is enabled, temporary host memory constraints defer launching (job remains in `pending` with `metadata.admission_deferral_reason` set) rather than failing the calculation.
5. **Publication Failure Isolation**: A queued location-index publication that is busy or fails keeps that submission pending while unrelated eligible jobs may use available capacity. The worker retries publication on subsequent admission passes; persisted failure details remain visible through `queue list` and its `admission_blockers`. Those publication blockers identify individual queue rows. Path/generation checks still apply, and an unreadable queue stops admission.

6. **State Ownership**: Job-root `job_state.json` serves current execution control and parent notification bookkeeping. Generation `job_state.json` records execution evidence for result verification. The state writer saves changed generation facts before refreshing root; notification-only and identical-state saves preserve generation bytes and timestamps. Historical notification fields stay readable. If root refresh fails, the saved generation remains and the error is reported; retrying the same execution does not rewrite that evidence. The `queue_generation` recorded in `job_state.json` is an opaque digest of the queue generation identity, comparable only within one major version.

7. **Terminal Completion Ownership**: The parent confirms child/engine termination and prepares the actual terminal run evidence before returning execution capacity. A zero exit code still requires a matching terminal state. Index publication and replay-marker removal can retry without an execution slot, including after worker restart. The durable marker fences subsequent submissions in the same directory until publication completes; unrelated eligible jobs may proceed. State preparation and slot-release failures retain supervised retry ownership. Notification delivery remains best effort. If a root update fails after the execution directory has saved its terminal result, the worker checks run and queue identities against the bound generation before restoring that result. If interrupted between the state and report writes, replay finishes the missing `machine.json` for the verified execution. It preserves existing terminal reports and leaves unrelated historical runs alone.

8. **Advisory Notification Ownership**: The parent claims queued notifications from a newly submitted durable row after queued publication completes; the child dispatches its captured start event after saving attempt state. Bounded background delivery does not hold publication completion or runner launch. Claim/send failures and process exit can lose advisory messages. Historical rows are not backfilled, and notification delivery never changes execution evidence. Messages go only to the selected `messenger.provider`: Discord (the default) or Slack (new in 10.0.0) ([ADR 0016](adr/0016-slack-notification-provider.md)); an incomplete selected provider sends nothing.

9. **Terminal Publication Visibility**: A terminal replay marker preserves the row's execution status and adds `result publication pending` detail. Metadata identifies `publication_blocked_scope=orca_terminal_publication` and `publication_owner=orca_queue_worker`, with reason and next action. These directory-specific fences also appear in `admission_blockers` across status filters and pagination; they do not imply an occupied execution slot.

---

Automatic recovery orbitals require affirmative completed-GUESS evidence after the immediate predecessor's latest recognized phase boundary. Explicit reuse, fresh guesses, AutoStart opt-outs and state controls are preserved; ambiguous SCF policy suppresses automatic seeding. Missing or ineligible optional evidence falls back to the existing geometry policy, with a `checkpoint_decision` reason in new recovery metadata. This is eligibility evidence, not GBW validation. Dependency mode stays 0400, and prior generations and already-bound inputs are preserved ([ADR 0020](adr/0020-recovery-orbital-eligibility-and-guess-intent.md)).

Recognized ORCA 6.1.1 final-energy evaluation, numerical-frequency, displaced-gradient and IRC starts invalidate earlier GUESS evidence. Reduced-output notices also invalidate it; reuse requires a fresh completed GUESS after the latest boundary in the captured output. Redirected `.lastscf` contents and reduced IRC convergence summaries are not substitutes for that evidence.

MOInp uses a private engine-time copy in execution snapshot version 4. The bound `.inp` names `orca_auto_moinp_<bound-dependency-basename>`; the immutable dependency keeps its original basename, bytes, identity and 0400 mode. The runner creates a new single-link 0600 copy immediately before launch, in RAM scratch when enabled or in the same generation when scratch is disabled. Existing targets and symlink/hardlink aliases are refused. The `orca_auto_moinp_` prefix is reserved for engine copies. Scratch capacity includes the extra copy; publication verifies the immutable inputs separately and handles the engine-mutated copy as a runtime artifact under the existing transient-file filter. This applies to explicit top-level/SCF MOInp and automatic recovery seeds without changing guess policy, method, geometry or state. Older pending snapshots require explicit resubmission; historical receipts are preserved ([ADR 0021](adr/0021-private-engine-moinp-copies.md), [upgrade procedure](RELEASE.md)).

## 4. Machine Observation (`machine.json`) Schema

Upon completion, each job publishes a structured `machine.json` artifact in its generation directory:

- **Envelope Schema**: Conforms to the standard `factory/machine-observation` v1 contract.
- **Bundled Validator**: The package ships `orca_auto.machine_contracts`, byte copies of the v1 envelope and `chemistry/results-bundle` v1 schemas from `dhsohn/machine-contracts` at `bc252035d01edddf1314e6641689c6d5cb88af92` with their MIT notice and provenance, and a validator for the ORCA_auto routes. `validate_machine_path` checks the envelope, route, payload and every available artifact's bytes and SHA-256; it does not judge scientific validity. It needs the optional `validation` extra (`pip install 'orca_auto[validation]'`, which adds `jsonschema`); running jobs never needs it, and without it validation raises `ImportError` rather than passing ([ADR 0014](adr/0014-source-owned-machine-observation-validator.md)).
- **Operation & Payload**: Emits `chemistry/orca-run` with a `chemistry/results-bundle` v1 payload.
- **Input Provenance**: When submission source identities are recorded, `payload.data.results.execution_provenance_artifact` references the required `execution-provenance` artifact (`execution_provenance.json`, `application/json`). It preserves the captured original input/dependency identities, bound input and materialized-copy identities, resolved resource request, executable identity and any crash-recovery origin. `artifacts.input` refers to the execution `.inp`, which can differ from the original after resource normalization and reference rewriting. The provenance file records identities, not an archive of original file contents. Its filename is reserved; referenced input files with that basename are rejected before execution. Any reader can verify its receipt without reopening source paths; the release smoke checks agreement with generation state. Historical reports lacking this evidence remain readable and are not backfilled; terminal publication and replay do not rewrite it.
- **Verification**: Standalone NEB-TS with an explicit final TS optimization convergence banner may complete with reason `neb_ts_candidate_converged` when no frequency analysis was requested or printed. The handoff carries a candidate structure. A saddle claim still requires the appropriate frequency evidence. NEB-TS with Freq or IRC and plain OptTS retain their frequency requirements.

Completion requires normal termination, no unresolved failure, finite final energy (an energy annotated with SCF nonconvergence is null), plus Opt/TS convergence and requested Freq evidence as defined under Scientific evidence and compatibility below.
- **Scope Boundary**: ORCA_auto supervises process lifecycle and structures output artifacts; scientific acceptance and chemical validity remain the researcher's responsibility.

---

## 5. No Workflow Support

- **Standalone ORCA only**: Conformer search orchestration, scaffolds and the internal xTB/CREST engines were removed in 7.0 ([7.0 Upgrade Guide](RELEASE.md#upgrading-to-70)).
- **Leftover workflow files have no meaning**: A directory that holds `flow.yaml` or `workflow.json`, or lies under one, is an ordinary directory for `run-dir`, the worker, `queue cancel`, `queue list clear`, cleanup and `index rebuild`. A queue row's `workflow_id` metadata is ignored, and an `admission_slots.json` row carrying `workflow_id` is rejected as corrupt ([ADR 0005](adr/0005-remove-retired-workflow-support.md)).

## Scientific evidence and compatibility

Frequency requests include `AnFreq true` or `NumFreq true` in a `%freq` block as well as route keywords.

For NEB-TS, only frequencies after final TS refinement can characterize the candidate in `machine.json`, HTML and SI. A numbered mode table may start at a nonzero index. Gaps, duplicates and reversals invalidate the section. Consecutive indices alone cannot prove that the first and last rows are present.

Completion requires normal termination, no unresolved failure and a finite final single-point energy. Opt/TS additionally require an explicit final optimization convergence verdict; requested Freq requires a final frequency section. A later explicit SCF convergence clears an earlier SCF failure. Missing evidence yields an incomplete analysis and a failed run without retry. The last `VIBRATIONAL FREQUENCIES` section decides: if it prints no supported value, or prints `cm**-1` without a supported finite decimal value (such as `NaN cm**-1` or `Inf cm**-1`), the entire section is discarded rather than truncated or replaced by an earlier one. The run fails with `frequency_evidence_missing` (analysis incomplete, machine science `unknown`, handoff blocked, `lifecycle.outcome: "failed"`); `lifecycle.outcome` is `uncertain` only when a recorded state is `completed` while science is `unknown`.

In 10.0 ([ADR 0012](adr/0012-positive-scientific-completion-evidence.md)), runs that terminated normally without the required completion evidence changed from `completed` (9.0.x) to `failed`. Consumers filtering for `completed` receive fewer runs, and external resubmission scripts see evidence-missing failures; ORCA_auto never retries them automatically, and runs finished under earlier versions are not reclassified.

In 10.1 ([upgrade notes](RELEASE.md#upgrading-to-101)), the last-frequency-section rule corrects 10.0.0, which could complete on an earlier or truncated section (now failed with `frequency_evidence_missing`), and adds `payload.data.results.report_generation`. Runs finished under 10.0.x are not reclassified.

`payload.data.results.science` includes `status` (`verified`/`unknown`/`failed`), `reason`, `energy_hartree`, `scf_converged`, `optimization_converged`, `frequencies_available`, `imaginary_frequency_count`, `geometry_scope`, `stationary_point`, `output_artifact` and 1-based `evidence_lines` for energy/SCF/optimization without changing the v1 envelope. Missing measurements are `null`, including `imaginary_frequency_count` when no frequency section exists. Parsed bytes must match input/output artifact receipts; non-successful runs cannot produce `verified` science, and insufficient science blocks successful handoff. The HTML report (`human-report`) and SI block (`supporting-information`) remain optional (`required: false`) and never affect delivery or handoff. Job types without one omit its receipt. If an applicable optional artifact fails during initial terminal publication, its receipt is omitted and `payload.data.results.report_generation` maps both optional artifact IDs to `produced`, `not-applicable` or `generation-failed` (present only on failure, without error details; earlier observations are not backfilled; since 10.1.0).

`minimum` requires an unconstrained full Opt and zero imaginary frequencies; `first_order_saddle` requires an unconstrained TS optimization and one imaginary frequency. These labels reflect local harmonic evidence, not global stability. Constrained geometries, SP-only jobs and paths remain `unverified` stationary points. A constrained TS search keeps TS completion criteria, its TS report title (which names the operation only) and its TS SI record, with `geometry_scope: "partial"` and `"constrained TS search: first-order saddle unverified"` in the HTML report and SI block (since 10.1.0).

IRC evidence checks driver and path-summary presence, not full path convergence or endpoint certification. The HTML report's `"IRC path found"` badge, setup, iterations and path profile come only from execution lines of the run's final output, ignoring input echoes, comments and other attempts (since 10.1.0). MD, NEB and compound/multi-job outputs are not covered by full scientific validation. Unknown values must not be treated as `0` or `true`.

Historical terminal observations are immutable and may omit `science`; consumers must check field presence and verification status. Public JSON additions are additive; breaking removals or field-meaning changes require an ADR, migration notes and a major release. The package classifier is Beta, with real-engine acceptance on ORCA 6.1.1 only. Atom-to-normal-mode association is characterized only on supported ORCA 6.1.1 outputs without dummy/ghost/embedded atoms or numerical/partial Hessians.

Inputs requesting `EnGrad` (alias `EnergyGrad`) without an optimization use the `other` job category. Their HTML report is labeled `EnGrad` and summarizes energy; gradient values and completeness are not validated, so `completed` reflects only the energy and termination checks above.
