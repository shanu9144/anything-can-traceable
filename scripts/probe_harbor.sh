#!/usr/bin/env bash
# Records the actual Harbor/Docker integration facts of this host (used for Phase 1 Step 1).
set -uo pipefail
echo "python: $(python --version 2>&1)"
echo "harbor package: $(python -c 'import importlib.metadata as m; print(m.version("harbor"))')"
echo "harbor cli: $(harbor --version 2>&1)"
echo "harbor path: $(command -v harbor)"
echo "docker server: $(docker version --format '{{.Server.Version}} {{.Server.Os}}/{{.Server.Arch}}' 2>&1)"
echo "docker compose: $(docker compose version --short 2>&1)"
echo "--- harbor run --help (selected options) ---"
COLUMNS=200 harbor run --help 2>&1 | grep -E -- '-p, --path|-a, --agent|-k, --n-attempts|-o, --jobs-dir|--no-delete|-y, --yes|--job-name|-e, --env |--agent-timeout|--verifier-timeout' | sed 's/  */ /g'
