#!/usr/bin/env bash
set -euo pipefail

pids="$(pgrep -f '[p]ython -m anything_can_traceable generate' || true)"
if [[ -n "$pids" ]]; then
  kill -INT $pids
  echo "sent SIGINT to generation process(es): $pids"
else
  echo "no generation process is running"
fi
