import json
from pathlib import Path

from anything_can_traceable.generation.test_generator import criteria_from_source, source_from_reply

root = Path("runs/20261206T150130Z-bc04932f")
spec = {"acceptance_criteria": [{"id": value} for value in ("AC1", "AC2", "AC3", "AC4", "AC5")]}
for path in sorted((root / "generation/llm-calls").glob("*tests.json")):
    data = json.loads(path.read_text())
    try:
        source = source_from_reply(data.get("response_text") or "")
        mapping = criteria_from_source(source, spec)
        print(path.name, "MAPPED", {key: len(value) for key, value in mapping.items()}, len(source))
    except Exception as exc:
        print(path.name, "FAIL", type(exc).__name__, str(exc)[:100])
