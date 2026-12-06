#!/usr/bin/env bash
# Stop only this project's still-running `generate` processes (never anything else).
pids=$(pgrep -f "python -m anything_can_traceable generate" || true)
if [[ -z "$pids" ]]; then echo "no running generate process"; exit 0; fi
echo "stopping generate process(es): $pids"
kill $pids
