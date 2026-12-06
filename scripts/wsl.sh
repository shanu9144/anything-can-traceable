#!/usr/bin/env bash
# Sync the Windows checkout into the WSL project copy, then run a command there.
#   wsl.exe -d Ubuntu -e bash "<windows-project>/scripts/wsl.sh" python -m pytest -q
#   wsl.exe -d Ubuntu -e bash "<windows-project>/scripts/wsl.sh" pull-runs   # copy runs/ back to Windows
#   wsl.exe -d Ubuntu -e bash "<windows-project>/scripts/wsl.sh" pull-run <run-id> # copy one sealed run only
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="${ACT_WSL_PROJECT:-$HOME/projects/anything-can-traceable}"

if [[ "${1:-}" == "pull-runs" ]]; then
  mkdir -p "$SRC/runs"
  rsync -a --no-perms --no-owner --no-group --chmod=ugo=rwX "$DEST/runs/" "$SRC/runs/"
  echo "pulled $DEST/runs -> $SRC/runs"
  exit 0
fi

if [[ "${1:-}" == "pull-run" ]]; then
  RUN_ID="${2:-}"
  if [[ ! "$RUN_ID" =~ ^[A-Za-z0-9_-]+$ ]]; then
    echo "usage: $0 pull-run <run-id>" >&2
    exit 2
  fi
  SOURCE_RUN="$DEST/runs/$RUN_ID"
  TARGET_RUN="$SRC/runs/$RUN_ID"
  [[ -d "$SOURCE_RUN" ]] || { echo "WSL run not found: $RUN_ID" >&2; exit 1; }
  [[ ! -e "$TARGET_RUN" ]] || { echo "refusing to overwrite existing Windows run: $RUN_ID" >&2; exit 1; }
  "$DEST/.venv/bin/python" -m anything_can_traceable evidence verify --run "$SOURCE_RUN" >/dev/null || {
    echo "refusing to copy unverified WSL run: $RUN_ID" >&2
    exit 1
  }
  mkdir -p "$SRC/runs"
  rsync -a --no-perms --no-owner --no-group --chmod=ugo=rwX "$SOURCE_RUN/" "$TARGET_RUN/"
  echo "pulled sealed run $RUN_ID -> $TARGET_RUN"
  exit 0
fi

mkdir -p "$DEST"
# Never --delete: WSL-side runs/, repositories/ and .venv are owned by WSL and must survive.
rsync -a --exclude .venv --exclude repositories --exclude runs --exclude jobs --exclude build --exclude cache --exclude config.toml \
  --exclude .env --exclude '.env.*' \
  --exclude __pycache__ --exclude '*.egg-info' --exclude .pytest_cache --exclude '.pytest-tmp*' --exclude .git \
  "$SRC/" "$DEST/"
find "$DEST" -path "$DEST/.pytest-tmp*" -prune -o -type f \( -name '*.py' -o -name '*.sh' -o -name 'Dockerfile' -o -name '*.toml' \
  -o -name '*.json' -o -name '*.md' -o -name '*.patch' -o -name '*.txt' \) \
  -not -path "$DEST/.venv/*" -not -path "$DEST/runs/*" -not -path "$DEST/repositories/*" \
  -exec sed -i 's/\r$//' {} +

cd "$DEST"
# Secrets stay in the Windows checkout's git-ignored .env; it is read in place, never copied.
[[ -f "$SRC/.env" ]] && export ACT_LLM_ENV_FILE="$SRC/.env"
[[ -f config.toml ]] || cp config.example.toml config.toml
# shellcheck disable=SC1091
source .venv/bin/activate
python -m pip install -q -e ".[dev]" >/dev/null
exec "$@"
