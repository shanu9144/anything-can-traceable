#!/usr/bin/env bash
# Phase 2 on the real Click baseline: tests, indexing (twice, to show caching), verified context retrievals.
set -uo pipefail
CFG="${ACT_CONFIG:-configs/click-8.5.1.toml}"
act() { python -m anything_can_traceable "$@"; }

python -m pytest -q -p no:cacheprovider || exit 1
echo "=== repo index (1) ==="; act repo index --config "$CFG" | head -12 || exit 1
echo "=== repo index (2: expect cache hit) ==="; act repo index --config "$CFG" | head -12 || exit 1
echo "=== context: category options ==="
act repo context --config "$CFG" --category options --summary --record
echo "=== context: query 'parameter validation' ==="
act repo context --config "$CFG" --query "parameter validation" --summary --record
echo "=== context: symbol click.Context ==="
act repo context --config "$CFG" --symbol click.Context --summary --record
echo "=== context: module click.shell_completion, 6000-char budget ==="
act repo context --config "$CFG" --module click.shell_completion --max-chars 6000 --summary --record
echo "=== inspect click.Context (no source) ==="
act repo inspect --config "$CFG" --symbol click.Context | python -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps({k: (len(v) if isinstance(v, list) else v) for k, v in d.items() if k != "symbol"}, indent=1)); print("lines", d["symbol"]["path"], d["symbol"]["start_line"], d["symbol"]["end_line"])'
echo "=== screen upstream: 'deprecated' ==="
act repo screen --config "$CFG" --query "deprecated" | python -c 'import json,sys; d=json.load(sys.stdin); print(d["access"], d["upstream_sha"], d["status"]); [print(" ", s["state"], s["id"], s["path"], s["lines"]) for s in d["symbols"][:5]]'
