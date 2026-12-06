# Requirements (Phase 0)

Source: the organizer brief for Innodata AI Hackathon, Track 1.

## Official constraints
- Target repository: https://github.com/pallets/click
- All tasks start from one real, clean, recent stable commit. The full 40-character SHA is recorded.
- All existing baseline tests must pass under pytest.
- Harbor 0.25.x is used. Docker is mandatory for execution and validation.
- The factory produces five substantively different feature-development tasks. That happens in later phases.
- Bug-fix tasks are not allowed. Features must not already exist upstream.
- Credentials are never committed. Results, logs and evidence are never fabricated.

## Phase 0 scope
1. Environment preflight.
2. Project scaffolding.
3. Validated configuration.
4. Click acquisition and baseline selection.
5. Reproducible Docker baseline.
6. Original pytest suite execution.
7. Evidence and integrity utilities.
8. Unit tests.

## Acceptance for Phase 0
- `baseline verify` exits 0 with `status: verified` in `runs/<id>/baseline/summary.json`.
- `evidence verify --run runs/<id>` exits 0.
- The unit test suite passes.
