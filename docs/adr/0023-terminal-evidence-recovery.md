# ADR 0023. Recover a committed run before publishing an outcome

- Status: Proposed

## Problem

The [state writer](../../src/orca_auto/orca/state.py) saves a generation before
refreshing the job root. The [child](../../src/orca_auto/orca/attempt/reporting.py)
publishes reports after both writes. An interruption in the first interval can
leave a successful calculation with a running root. An interruption in the second
can leave a completed root without a machine observation.

## Decision

The generation remains the source of execution evidence. The root holds the
current operational state and notification claims. For a bound run, the worker
checks the queue identity, run identity and generation ownership before using
a saved outcome. The terminal writer rechecks under the run lock. A matching
terminal result takes precedence over a synthetic failure or cancellation.
Conflicting evidence stops settlement for that run.

The [publisher](../../src/orca_auto/orca/report/publication.py) handles the
missing observation during replay. A publication error keeps the replay marker.
Re-entry preserves the bytes of an existing terminal report. Recovery does not
scan unrelated history, migrate old receipts or launch ORCA to rebuild a report.

## Verification

[Fault-injection tests](../../tests/orca/queue/test_terminal_publication_recovery.py)
interrupt the root write and report publication independently. They check the
queue, both state files, output bytes and observation receipts, including a
second worker pass and deliberately mismatched identities. The tests use a
recorded output. They do not simulate physical disk failure.
