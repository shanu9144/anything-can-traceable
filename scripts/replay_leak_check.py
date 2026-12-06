"""Replay the (fixed) verbatim-leak heuristic on recorded generation evidence. Read-only diagnostic."""
import sys
from pathlib import Path

from anything_can_traceable.packaging.integrity import patch_added_lines

run = Path(sys.argv[1])
for cand in sorted((run / "generation" / "candidates").iterdir()):
    instruction = cand / "rev-1" / "instruction.md"
    patches = sorted((cand / "rev-1" / "solution").glob("attempt-*/feature.patch")) if instruction.exists() else []
    if not patches:
        continue
    text = instruction.read_text(encoding="utf-8")
    leaks = [line for line in patch_added_lines(patches[-1].read_text(encoding="utf-8")) if line in text]
    print(f"{cand.name}: {patches[-1].parent.name} leaks={leaks}")
