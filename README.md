# Anything Can Traceable

Anything Can Traceable is a traceable coding-task factory for the Innodata AI Hackathon, Track 1. It targets Click
8.5.1 and packages benchmark tasks for Harbor 0.25.x. The project combines repository intelligence, model-assisted
task generation, isolated test runs, Harbor verification, semantic review, mutation analysis, and sealed evidence.

## Current status

The Phase 5 workflow is implemented in the repository. Production acceptance is still open: no generated task has
yet passed the complete mechanical, mutation, and semantic acceptance path, so there are no generated tasks eligible
for publication. Historical fixture results below are infrastructure demonstrations and do not count as submissions.

| Evidence | Recorded result |
|---|---|
| Click 8.5.1 baseline | Verified at `cf19179e8e2fd54c601378cec9e0d21bb12b6fb1` |
| Positive development fixture | `MECHANICAL_PASS`; NOP 0.0, Oracle 1.0; G01–G18 pass |
| Negative development fixture | `MECHANICAL_FAIL`; G12 and G13 fail; semantic audit blocked before model calls |
| Real positive-fixture audit | `PENDING_AUDIT`; local `qwen3.5:4b` returned invalid dimension IDs |
| Latest recorded generation attempt | 0 of 1 requested tasks passed mechanical verification |
| Phase 5 acceptance | No generated task is yet fully `VERIFIED`; five verified, distinct tasks remain the target |

See [prototype status](docs/prototype-status.md) for run IDs, test results, and current execution limits.

## Workflow

1. Pin and verify the upstream baseline, then build the deterministic repository index.
2. Discover candidate behaviours and screen them for scope, novelty, and diversity.
3. Generate a specification, independent tests, and bounded source edits. Generated code is only executed in Docker.
4. Build a Harbor task from the original baseline and run the complete mechanical verifier with gates G01–G18.
5. For mechanical passes, run configured mutation checks, then the independent semantic audit.
6. Count only fully `VERIFIED` generated tasks toward `generate --count`.
7. Aggregate sealed evidence with `report`; export eligible packages with `publish`.

Fixtures never count as generated tasks and cannot be published. A mechanical pass is reported separately from full
semantic acceptance. Mutation quality is an additional configured policy, separate from Harbor gates. `VERIFIED`
requires a valid audit; publication rechecks package hashes and all configured evidence requirements.

## Requirements

- Python 3.11 or newer and Git.
- Docker or Podman with Linux containers.
- Harbor 0.25.x for real task verification.
- A configured OpenAI-compatible model endpoint for generation and semantic review. Ollama is supported.
- WSL Ubuntu is the primary execution environment on Windows. The Windows checkout is synced to the WSL project
  directory by `scripts/wsl.sh`; WSL keeps its own `.venv`, repositories, cache, and runs.

## Install

In Linux or WSL, from the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev,harbor]"
cp config.example.toml config.toml
```

Configure `config.toml` with a verified Phase 0 run and your local provider. Keep API credentials in environment
variables or an ignored `.env` file. Never place secrets in TOML, task packages, or evidence. For this Click
prototype, `configs/click-8.5.1.toml` is preconfigured with the project baseline run and local Ollama model. It is
intended for this checkout; a fresh checkout must establish its own baseline and update the path.

## Commands

Run commands from the project root with the project environment active. Use the project-specific configuration for
the Click prototype:

```bash
CONFIG=configs/click-8.5.1.toml

# Check tools and container runtime
python -m anything_can_traceable preflight --json

# Repository intelligence
python -m anything_can_traceable repo index --config "$CONFIG"
python -m anything_can_traceable repo context --config "$CONFIG" --query "parameter validation" --summary

# Generate one fully verified task. Profiles: constrained, standard, advanced.
python -m anything_can_traceable generate --config "$CONFIG" --profile constrained --count 1

# Continue an interrupted generation run or explicitly revisit rejected proposals
python -m anything_can_traceable generate --config "$CONFIG" --resume runs/<generation-run-id> --count 1
python -m anything_can_traceable generate --config "$CONFIG" --resume runs/<generation-run-id> --revisit-rejected

# Run mutation analysis for a sealed mechanically passing verification run
python -m anything_can_traceable mutate --config "$CONFIG" --run <verification-run-id>

# Aggregate one or more sealed generation/verification runs
python -m anything_can_traceable report --config "$CONFIG" --run <generation-run-id>

# Verify a run's manifest and publish only fully verified generated tasks
python -m anything_can_traceable evidence verify --run runs/<run-id>
python -m anything_can_traceable publish --config "$CONFIG" --run <generation-run-id> --out exports/<name>

# Run the complete unit suite
python -m pytest -q -p no:cacheprovider
```

The requested generation count means `VERIFIED` tasks. Candidate attempts, model requests, repairs, and total runtime
are bounded by profile/configuration and can be overridden through CLI options. If the budget ends early, the run is
sealed as incomplete and can be resumed. Exact options are available with `python -m anything_can_traceable --help`.

On Windows, run commands through the WSL wrapper so the checkout is synced before execution:

```powershell
wsl.exe -d Ubuntu -e bash "./scripts/wsl.sh" python -m anything_can_traceable repo context --config configs/click-8.5.1.toml --query "parameter validation" --summary
```

If that command reports that the verified Phase 0 run is missing, check that `configs/click-8.5.1.toml` points to a
baseline run present in the WSL-owned `runs/` directory. Run `baseline verify` in WSL to create a baseline there, then
update the project config path. The wrapper intentionally does not overwrite WSL-owned runs or local config.

## Development fixtures

Fixtures exercise the infrastructure; they are not benchmark submissions. With Docker and Harbor available in WSL:

```bash
bash scripts/phase1_integration.sh
```

The positive fixture should pass and the incorrect Oracle fixture should fail. Never use fixture outcomes as generated
task production metrics.

## Evidence and security limits

Every execution writes a run under `runs/<run-id>/` and seals it with `manifest.json`. Reports verify source manifests
before aggregation and record their IDs and hashes. Reports include JSON, standalone HTML, CSV, failure analysis,
model usage, and reproduction instructions. Missing or invalid evidence is surfaced rather than counted as a success.

Generated code is treated as untrusted. It is parsed and written as text on the host, then executed in Docker
containers with network isolation. This is not a claim of adversarial sandbox security: the Harbor verifier shares
the agent container, and Harbor-side network isolation is configured but not independently verified. The model does
not receive credentials or permission to run host shell commands.

## Submission hygiene

Keep source, tests, fixtures, scripts, example configuration, and documentation. Do not submit `.env`, `config.toml`,
`.venv/`, `runs/`, `repositories/`, `cache/`, `jobs/`, or build outputs. These local artifacts are ignored by Git.

## Credits

The evidence-gate and isolated audit design takes architectural inspiration from
[VeriLoop](https://github.com/shangliy/VeriLoop). This project is independently implemented; no VeriLoop code was
copied.
