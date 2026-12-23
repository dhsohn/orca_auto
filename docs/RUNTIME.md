# Prepared production runtimes

Prepare each production version in its own directory, using wheels rather than
an editable checkout. Development and verification remain in an isolated source
worktree. Preparation does not install units, restart workers, or access queues.

## Keep a dedicated production Python

The preparer uses the Python that runs it. Create its development or preparation
virtual environment from a dedicated, versioned Python installation whose
executable, standard library and bundled libraries will stay at that exact path.
A virtual environment created from a shared Conda base or an automatically
upgraded Python still reads that installation's standard library.

Use a separate installation directory outside the package manager's upgrade and
cleanup paths. If copying a relocatable Python distribution, copy the whole
prefix, without hardlinks or symlinks back to the original. Confirm that
`sys.base_prefix`, imported standard-library files and loaded libraries resolve
to the dedicated prefix or the intended operating-system libraries. Compile its
standard-library bytecode before making the prefix read-only. Keep it read-only
for the service account, and retain it while any current or rollback runtime
uses it. Python updates use a new prefix and a new prepared runtime, followed by
the same idle cutover below.

The receipt records `base_python_sha256` when preparing the runtime; runtime
verification does not rehash that external interpreter or its standard library.
Protecting and retaining the dedicated Python prefix is an operator responsibility.
Operating-system shared libraries remain host dependencies.

## Prepare an offline installation

From the matching, validated source worktree and its development environment,
supply the core wheel and every dependency wheel explicitly. The current core
runtime dependency is PyYAML. Choose a PyYAML wheel compatible with the host
Python and platform. Obtain or build these artifacts before preparation; the
preparer never contacts a package index.

```bash
.venv/bin/python -m scripts.prepare_runtime \
  --wheel "$CORE_WHEEL" \
  --wheel "$PYYAML_WHEEL" \
  --releases-root "$HOME/.local/share/orca_auto/releases"
```

Preparation creates the releases directory with mode `0755` subject to umask.
Preparation and worker startup reject a directory with the wrong owner or group
or other write access, even before the first selection. Review existing contents
and permissions before upgrading. During publication, child runtime `status`
waits and the worker retries admission on its next poll.

The runtime holds the ORCA package and its dependencies. Follow
[the 7.0 cutover](RELEASE.md#upgrading-to-70) when replacing a 6.x or older
installation.
`--templates` optionally selects the matching `systemd/` template directory.

The command prints JSON containing `runtime_root` and the full SHA-256 `build_id`.
Set `RUNTIME_ROOT` to that exact returned absolute path for the commands below.
The path is `<releases-root>/<version>-<build-id-prefix>` and contains:

- the original wheels and their matching unit templates;
- `.venv`, installed offline with dependency consistency and import checks;
- `orca_auto_runtime.json`, containing build inputs and an inventory of installed
  bytes, permissions, directories, and internal symbolic links.

Build identity includes wheel and template digests, Python version, host platform,
and the base interpreter path/digest. Ready files and directories have all write
bits removed. The installer, worker startup, and status checks reject changed
bytes, writable paths, external symlinks, moved installations, and incomplete
preparations. Identical preparation inputs reuse a verified existing directory.

The removed write bits do not stop root, so preparation also compiles
checked-hash bytecode for every installed module at the default optimization
level. It stays valid while the sources match the receipt, and an interpreter
started without `-B`, even as root, writes no `__pycache__` into the runtime.
An optimization level from `-O`, `-OO` or, without `-I`, `PYTHONOPTIMIZE` would
still write optimized bytecode. The build identity records the bytecode mode, so
preparing the same wheels again creates a new directory instead of reusing one
prepared without bytecode. Such older runtimes have no `bytecode` identity field.
As root, run their interpreter with `-B` as the commands below do, not their
`.venv/bin/orca_auto` script, which passes neither `-I` nor `-B`.

Preparation never replaces an existing directory. An interrupted attempt remains
marked incomplete and cannot be used or automatically retried in place. Inspect
the failure and prepare under another releases root. Remove an abandoned partial
directory only after confirming its ownership and that no service uses it.

## Switch during an idle maintenance window

Keep configuration, `runs_root` (whose `.admission` directory holds the admission
state), logs, and scratch outside the prepared runtime. Preserve the currently
deployed configuration and state during the switch. Configure the chemical
engine executables separately.

1. Check the current installation's `queue list --json` and wait for
   `active_simulations: 0`. Keep the existing source, environment, and configuration
   intact until the maintenance window.
2. Install units pinned to the returned runtime path, without starting services:

   ```bash
   "$RUNTIME_ROOT/.venv/bin/python" -I -B -m orca_auto.cli systemd install \
     --user "$(id -un)" --repo "$RUNTIME_ROOT" \
     --config "$EXISTING_CONFIG" --no-start
   ```

   Preserve `--worker-only` when that is the intended service mode. A managed
   runtime requires explicit configuration outside its directory. The unit uses
   isolated Python imports, pins the build identity in its environment, and mounts
   the runtime read-only through `ReadOnlyPaths`. The queue worker, each job child
   and the ORCA launch gate inherit `-I`, so none of them reads `PYTHONPATH`, the
   user site or its working directory.
3. Restart through the existing admission guard:

   ```bash
   "$RUNTIME_ROOT/.venv/bin/python" -I -B -m orca_auto.cli service restart
   "$RUNTIME_ROOT/.venv/bin/python" -I -B -m orca_auto.cli service status --json
   ```

   The restart holds the lock of `<runs_root>/.admission` and refuses active or
   unresolved engine reservations. Initial `queue list` output is an observation;
   this guard checks again at the actual restart. Installing unit files or
   restarting only a target does not replace an already running member worker.

For a running managed worker, status reports `runtime_build_id`, `runtime_version`,
and `source_root`, and compares them with the installed unit's
`expected_runtime_build_id` and `expected_runtime_root`. A different process build
or root is `stale`, including the first switch from editable code. Unreadable or
inconsistent evidence is `undetermined`. Both exit nonzero even if unit health
alone is `ok: true`. A switch is complete only after status verifies the active
worker against the desired installation.

## Roll back and retain evidence

Keep the old runtime while any process uses it. To roll back, select its original
verified path and repeat the same idle install/restart/status sequence. Do not
redirect a symlink beneath running workers, move directories, edit installed
files, or run pip inside a prepared runtime. Rebuild into a new directory instead.

The prepared virtual environment depends on the host Python standard library and operating-system shared libraries. Configuration and calculation data stay mutable and are excluded from the build receipt; the receipt has no publisher signature.

`make check-packages` verifies real wheel preparation, idempotent reuse, a fake ORCA worker using the installed interpreter, rendering the pinned service plan, and that an interpreter started without `-B` writes nothing into a writable copy of the runtime whose source timestamps were moved. Unit tests cover byte/permission rejection, idle/busy restart, old-process/new-unit mismatch, and rejection of missing or timestamp-validated bytecode.

## Switch the next job child

Once, during an idle window, install and restart a prepared base that includes
this selector using the procedure above. Verify its build with `service status`.
Keep `RUNTIME_ROOT` set to that **parent** path throughout. Prepare the patch
separately and set `PATCH_ROOT` to its exact absolute sibling path. As the owner
of both installations and the releases directory, run the first two commands.
Use the last command to roll back to the base, or activate a previous patch.

```bash
base_python="$RUNTIME_ROOT/.venv/bin/python"
"$base_python" -I -B -m orca_auto.core.child_runtime activate "$PATCH_ROOT"
"$base_python" -I -B -m orca_auto.core.child_runtime status
"$base_python" -I -B -m orca_auto.core.child_runtime reset
```

Keep releases and `runs_root` in disjoint trees. Protect the releases directory
and its ancestors from job writers, disable group and other writes on releases,
and give the service read and traversal access. Use a local filesystem supporting
directory flock and atomic rename. The owner publishes a read-only
`.<base-directory>.worker-child/selection.json` beside the installations. Never edit or
delete it. Absence initially selects the base. Reset publishes an explicit base
selection and can replace a damaged selector. All workers sharing a base share
its selection, including after restart.

Only trusted stable X.Y.Z wheels with matching X.Y and explicit
`orca-auto-worker-child-v1` support qualify. The protocol covers argv, admission
handoff, cancellation, exit codes and shared state including reporting and
recovery. Validate compatibility before deployment. Verification runs installed
code in an isolated probe and hashes the runtime inventory before admission,
adding launch latency. Receipts are unsigned. Retain every in-use installation
and Python prefix unchanged through reporting and for rollback.

Activation waits for a launch already in progress. Later launches, including
pending and requeued work, use the selected build. Existing children keep their
interpreter. Check the parent log for queue ID, build and path. Selector status
shows the next choice. Service freshness still describes the parent.
An invalid selection pauses new claims until repaired. Check status and reset
or reactivate a verified build. Parent logic, submission, terminal replay,
configuration, systemd and incompatible upgrades still need idle maintenance.
