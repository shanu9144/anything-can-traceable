#!/usr/bin/env bash
# Phase 1 integration: unit tests, fixture build, real Harbor verification of the dev fixtures.
# Expected: dev-fixture-001 -> MECHANICAL_PASS (exit 0); dev-fixture-001-wrong-oracle -> MECHANICAL_FAIL (exit 1).
set -uo pipefail
python -m pytest -q -p no:cacheprovider || exit 1
bash scripts/build_fixtures.sh || exit 1

python -m anything_can_traceable verify --task build/tasks/dev-fixture-001 --config fixtures/dev/verify.toml
positive=$?
python -m anything_can_traceable verify --task build/tasks/dev-fixture-001-wrong-oracle --config fixtures/dev/verify.toml
negative=$?

echo "dev-fixture-001 exit=$positive (expected 0); dev-fixture-001-wrong-oracle exit=$negative (expected 1)"
[[ $positive -eq 0 && $negative -eq 1 ]]
