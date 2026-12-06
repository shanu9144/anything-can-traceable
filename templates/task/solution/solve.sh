#!/bin/bash
# Oracle: apply only the reference patch to the clean baseline.
set -euo pipefail
cd /app
git apply --verbose /solution/feature.patch
