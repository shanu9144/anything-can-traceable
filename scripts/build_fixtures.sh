#!/usr/bin/env bash
# Build and statically validate the development fixtures (no Harbor execution).
set -euo pipefail
RUN="${ACT_BASELINE_RUN:-runs/20261206T074828Z-ecaf5279}"
mkdir -p build/tasks
for spec in fixtures/dev/*/spec.toml; do
  id="$(python -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["task_id"])' "$spec")"
  rm -rf "build/tasks/$id"   # build/ is scratch output; verification always runs on a frozen copy
  python -m anything_can_traceable task build --spec "$spec" --baseline-run "$RUN" --out build/tasks
  python -m anything_can_traceable task validate --task "build/tasks/$id" --baseline-run "$RUN"
done
