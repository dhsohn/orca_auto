# Standalone NEB-TS candidate handoff

Status: Accepted.

Version 11.0.1 required a frequency section for every TS route. Separate search and frequency inputs therefore blocked a converged candidate.

Standalone NEB-TS with an explicit final TS optimization convergence banner may complete with reason `neb_ts_candidate_converged` when no frequency analysis was requested or printed. The handoff carries a candidate structure. A saddle claim still requires the appropriate frequency evidence. NEB-TS with Freq or IRC and plain OptTS retain their frequency requirements.

The machine observation tests exercise candidate completion and missing requested evidence. IRC endpoint connectivity remains a separate downstream check.
