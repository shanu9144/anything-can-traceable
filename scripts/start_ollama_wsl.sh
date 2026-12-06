#!/usr/bin/env bash
# Start the user-local WSL Ollama server using the existing Windows model store.
set -euo pipefail
BIN="${OLLAMA_BIN:-$HOME/.local/bin/ollama}"
MODELS="${OLLAMA_MODELS:-/mnt/c/Users/shantassharma2/.ollama/models}"
LOG="${OLLAMA_LOG:-$HOME/.local/state/ollama/ollama.log}"
PID="${OLLAMA_PID:-$HOME/.local/state/ollama/ollama.pid}"
mkdir -p "$(dirname "$LOG")"
if curl -fsS -m 2 http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
  echo "Ollama already listening on 127.0.0.1:11434"
else
  test -x "$BIN" || { echo "missing Ollama binary: $BIN" >&2; exit 1; }
  nohup env OLLAMA_HOST=127.0.0.1:11434 OLLAMA_MODELS="$MODELS" "$BIN" serve >"$LOG" 2>&1 &
  echo $! >"$PID"
  echo "started pid=$!; log=$LOG"
fi
for _ in $(seq 1 50); do
  if curl -fsS -m 2 http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    break
  fi
  python3 -c 'import time; time.sleep(.2)'
done
curl -fsS http://127.0.0.1:11434/api/tags | OLLAMA_MODELS="$MODELS" "$BIN" list
