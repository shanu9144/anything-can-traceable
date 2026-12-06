#!/bin/bash
# Harbor verifier entry point. The reward is written by verifier.py to /logs/verifier/reward.txt.
set -uo pipefail
cd /app
python /tests/verifier.py
