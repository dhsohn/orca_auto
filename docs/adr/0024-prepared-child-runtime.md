# ADR 0024: Select a prepared runtime at child launch

- Status: Proposed
- Date: 2026-12-23

## Problem

The [idle cutover](../RUNTIME.md) replaces the worker. Long calculations can
delay a compatible reporting patch. Changing an interpreter in place also changes
what an existing child can import when it reaches reporting.

## Decision

The releases owner publishes one atomic selection per base build through
`core/child_runtime.py`. The parent holds a shared releases-directory lock from
verification through spawn. Publication takes the exclusive lock, so a successful
switch cannot overtake an already selected launch. No child retains the lock.
`OrcaQueueWorker._admit_next` verifies before reserving a slot. The child runs
the concrete isolated interpreter for the lifetime of the attempt. The base
continues to own admission, cancellation, recovery and terminal settlement.

## Verification and limits

[Child runtime tests](../../tests/orca/queue/test_child_runtime.py) cover
overlapping real interpreters with delayed reporting, invalid selections,
incompatible releases and reset. The fixture substitutes the calculation body.
The release owner must trust the wheels, Python prefixes and directory ancestry.
The protocol is a compatibility promise by the publisher. A new parent, changed
state contracts or incompatible releases still require an idle cutover.
