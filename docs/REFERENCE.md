# Command and Runtime Reference

**English** | [한국어](REFERENCE.ko.md)

CLI commands, flags, lifecycle states, and output artifacts for ORCA_auto.
For formal runtime guarantees, refer to [Public Contracts (PUBLIC_CONTRACTS.md)](PUBLIC_CONTRACTS.md).

---

## 1. CLI Commands

`queue list`, `queue list clear`, `queue cancel`, `index prune`/`rebuild` and `scratch list`/`clear` read one config (`--config`, then `ORCA_AUTO_CONFIG`, then `~/orca_auto/config/orca_auto.yaml`), load it once and need an existing `runs_root`. A missing config, a config that does not load, a missing or invalid `runs_root` and a `runs_root` that is not a directory print the same `error:` line in each of them (for example `runs_root does not exist: PATH`) and exit 1 without creating anything. `queue worker` finds its config the same way.

For the prepared parent’s next child build and rollback, use `python -I -B -m orca_auto.core.child_runtime` as described in [Prepared runtimes](RUNTIME.md).

### `orca_auto init`
Creates or updates the shared configuration file (`orca_auto.yaml`).
```bash
orca_auto init [--config PATH] [--force]
```
- `--config PATH`: Path for the configuration file (default: `~/orca_auto/config/orca_auto.yaml`).
- `--force`: Overwrite existing configuration if present.
- Notifications: the wizard can keep the existing `messenger` settings. Otherwise it asks about Discord first and, only when Discord is declined, offers Slack (new in 10.0.0); only the chosen provider's section is written, and declining both writes the disabled Discord default. Tokens are read without echo and the file is written with mode `0600`. See [Discord Setup](DISCORD_SETUP.md) and [Slack Setup](SLACK_SETUP.md).

---

### `orca_auto run-dir`
Validates an ORCA input directory and enqueues it atomically.
```bash
orca_auto run-dir <PATH> [--input NAME.inp] [--config PATH] [--force] [--priority N] [--json]
```
- `<PATH>`: Target directory containing an ORCA `.inp` file.
- `--input NAME.inp`: Select a regular input file inside the job directory (paths and symlinks are rejected; default: most recently modified eligible `.inp`).
- `--force`: Force resubmission in a new generation even if an earlier attempt succeeded.
- `--priority N`: Queue scheduling priority (default: 10; lower values = higher priority, run earlier).
- `--json`: Output submission metadata in structured JSON format.
- A config that does not load (`invalid_config`) or a corrupt `queue.json` (`queue_store_corrupt`) is reported as one `error:` line with exit 1, also with `--log-file`.

---

### `orca_auto queue list`
Inspects queued jobs, worker activity, and global active simulation counts.
```bash
orca_auto queue list [--config PATH] [--status STATUS] [--limit N] [--json]
```
- `--status STATUS`: Filter by state (`pending`, `running`, `completed`, `failed`, `cancelled`).
- `--limit N`: Limit the number of returned entries.
- `--json`: Structured JSON output for downstream automation and tooling.
- Each row carries `worker_log` (`<runs_root>/logs/<queue_id>.log`); the text view lists it under the table for running and failed rows.
- Rows are the jobs in `queue.json`, each read with its own directory's root `job_state.json`. A run state without a queue row is not listed; `index rebuild` records such runs in `job_locations.json`.
- Exits 1 without a discoverable config or an existing `runs_root`, creating nothing. A corrupt `admission_slots.json` is reported as an `admission_blockers` entry (scope `admission_store`, queue id `*`) while `active_simulations` falls back to the listing's count. `admission_blockers` lists blocked rows in `queue.json` order, then that entry.
- Until its terminal replay marker clears, a row keeps its execution status (`completed`, `failed` or `cancelled`) and shows `result publication pending` in Detail. JSON metadata adds `publication_blocked_reason`, `publication_blocked_scope=orca_terminal_publication`, `publication_blocked_action` and `publication_owner=orca_queue_worker`, and the per-directory fence stays in `admission_blockers` even outside the requested filter or page. An invalid marker is reported for inspection rather than treated as published.

---

### `orca_auto queue cancel`
Cancels a pending or running job.
```bash
orca_auto queue cancel <TARGET> [--config PATH] [--json]
```
- `<TARGET>`: Queue ID (`q_...`), Run ID (`run_...`, including a running job's), or job directory path or name. A directory resolves to its active generation even when older finished rows of it remain. A queue ID or run ID wins over a directory name. A path is also resolved from the working directory, and a name that is an existing directory there without a queue row of its own is refused as ambiguous instead of naming another directory's job.
- `--json`: Prints `activity_id`, `kind`, `engine`, `source`, `label`, `status` and `cancel_target` of the resolved row and `result` (`status`, `reason`, `queue_id`, `job_id`, `reaction_dir`). A failure exits 1 with `reason` `target_not_found`, `ambiguous`, `already_terminal` or `cancel_failed` and an `error` message; the row fields are empty when the target names no single row.
- Exits 1 without a discoverable config or an existing `runs_root`, with the same `error:` line as `queue list`.

---

### `orca_auto queue list clear`
Cleans up terminal entries (`completed`, `failed`, `cancelled`) from the queue view.
```bash
orca_auto queue list clear [--config PATH] [--json]
```
> **Note**: Clears terminal queue records and unlinks job-root terminal `job_state.json` metadata (resetting duplicate submission guards so subsequent submissions do not require `--force`). All generation subdirectories, calculation artifacts, and output files remain untouched on disk. The worker log and publication lock file of every cleared row are removed; `--json` reports the log count as `removed_worker_logs`.

A terminal row with unfinished publication retains its replay marker and is excluded from clearing and force resubmission. Its execution slot may already be free; the worker retries index publication and marker removal without rerunning ORCA.

---

### `orca_auto index rebuild`
Re-derives `job_locations.json` from the run states on disk; `index prune` owns removal.
```bash
orca_auto index rebuild [--config PATH] [--dry-run] [--json]
```
- Walks every `job_state.json` under `runs_root` (`report.json` outranks the state for identity) and adds or updates rows by job id; rows are never removed. A state that names neither a job id nor a run id is reported as skipped.
- A job id found in several directories is never chosen silently: the row keeps the directory it already points at while that directory still holds the job's state, a finished (`completed`/`failed`/`cancelled`) row is never turned back into a running one, and otherwise a terminal state beats a non-terminal one, then the newest `job_state.json`. Each such case is printed as a `conflict:` line naming the kept and ignored directories.
- `--dry-run`: Report the rows that would be added or updated without writing the index.
- `--json`: Emits `index_path`, `scanned`, `total`, `added_count`, `updated_count`, `unchanged_count`, `skipped_count`, `applied`, the `added`, `updated` and `skipped` lists and the `conflicts` list (`job_id`, `kept_path`, `ignored_paths`).
- Exit code is 0 also when nothing changes; 1 when `runs_root` is unconfigured, the config is damaged, `runs_root` is missing, the index is corrupt or an OS error occurs (nothing is written).

---

### `orca_auto scratch list` & `scratch clear`
Inspects and clears RAM-scratch workspaces under `orca.runtime.scratch_root`. One stale, unverifiable or invalid-manifest workspace blocks every later scratch launch until it is removed.
```bash
orca_auto scratch list [--config PATH] [--json]
orca_auto scratch clear NAME [--config PATH] [--json]
orca_auto scratch clear --all-stale [--config PATH] [--json]
```
- `list`: Prints each workspace with its state (`live`, `stale`, `unverifiable`, `invalid-manifest`, `unsafe`, `tombstone`), owner PID and size, and names the workspaces that block new launches. Exits 0 even when blockers exist; exits 1 when scratch is not configured or the root is unreadable.
- `clear NAME`: Removes the named workspace as printed by `scratch list` (`attempt-...`). Live workspaces are refused.
- `--all-stale`: Removes every `stale`, `unverifiable` or `invalid-manifest` workspace. Exactly one of `NAME` or `--all-stale` is required.
- Publication temp files of the durable generation are cleaned only when the manifest was valid and the generation lies under the configured `runs_root`; otherwise the path is left alone and the reason is printed as a `note:` (`durable_note` in `--json`).
- Exit code is 1 when any target was refused; `--all-stale` with nothing to remove exits 0 with `removed_count` 0.

---

### `orca_auto service status` & `service restart`
Inspects background workers and controls systemd services.
```bash
orca_auto service status [--json]
orca_auto service restart [--force]
```
- `status`: Verifies that running worker processes match the checkout HEAD or the installed runtime build. Exits 1 (`ok: false` under `--json`) when a unit is unhealthy or a worker is stale or undetermined.
- `restart`: Refuses to restart while calculations are active unless `--force` is passed. A failed `sudo`/`systemctl` step exits 1 with an `error:` line naming the command.

---

## 2. Queue Lifecycle States

| State | Description |
| :--- | :--- |
| `pending` | Job is durably recorded in the queue, awaiting worker admission and an available slot. (If admission is temporarily deferred due to transient host constraints like RAM scratch capacity, the job remains in `pending` with `metadata.admission_deferral_reason` set and display detail showing resource deferral). |
| `running` | Worker has claimed an execution slot and ORCA is running inside an isolated generation directory. |
| `completed` | ORCA terminated normally (`ORCA TERMINATED NORMALLY`) with no unresolved failure marker, and the required evidence is present: a finite final single-point energy, an explicit final optimization convergence verdict for Opt/TS, and a final frequency section when Freq is requested or for TS (a TS also needs exactly one imaginary mode). Since 10.0; see [PUBLIC_CONTRACTS](PUBLIC_CONTRACTS.md). Runs completed under earlier versions are not reclassified. |
| `failed` | Calculation terminated with an error, SCF or geometry non-convergence, missing completion evidence (for example `energy_evidence_missing`) or a non-zero exit code (no automatic retries). |
| `cancelled` | Calculation was explicitly aborted by the user. |

---

## 3. Directory Artifacts

Each calculation writes to a generation-isolated directory:
```text
water/
├── water.inp                  # Target input file
├── job_state.json             # Current execution and parent notification bookkeeping
└── 20260921-022823-b43c48b7/     # Generation-isolated execution directory
    ├── water.inp              # Staged input copy
    ├── water.out              # Raw ORCA standard output (stem matches input)
    ├── job_state.json         # Execution evidence; updates only when execution facts change
    ├── machine.json           # Structured observation artifact (v1 envelope schema)
    ├── execution_provenance.json # Captured submission/execution identities, when recorded
    ├── job_report.html        # (Optional) Supporting Information and web summary report
    └── si_block.md            # (Optional) Supporting Information markdown block
```

---

## 4. Live Log Inspection

Inspect real-time worker scheduling and execution logs using systemd journal:
```bash
journalctl -u "orca_auto-queue-worker@$(id -un)" -f
```
- The journal carries the worker's INFO lifecycle lines (`Queue worker started`/`stopped`, orphan reconciliation, intent sweeps) plus its warnings and errors; each child's INFO lines go to its own `worker_log` file (`<runs_root>/logs/<queue_id>.log`, shown by `queue list`).
- A failed startup reconciliation is one `Queue worker startup failed: <reason>` line; the worker removes its pid file and exits 1, and the supervisor restarts it up to its cap.
- A failed poll pass (for example a queue-lock timeout during admission or the periodic reconcile) logs `Queue worker poll pass failed; retrying after the poll interval` with its traceback. Running calculations continue, and a persistent cause repeats the line every poll interval. An admission slot that such a pass left reserved is released at the next periodic reconcile with a `Released admission slot … never attached to a job` WARNING.
- When `max_concurrent` × `resources.max_cores_per_task` exceeds the CPUs the worker may use (`sched_getaffinity`), the worker logs one WARNING naming both numbers at start. It does not refuse to start and there is no option to silence it.
