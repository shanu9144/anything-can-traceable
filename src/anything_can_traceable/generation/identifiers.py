"""Deterministic host-assigned opaque IDs for repository evidence."""
import hashlib


def evidence_id(kind: str, value: str) -> str:
    if kind not in {"symbol", "file", "test", "criterion"}:
        raise ValueError(f"unsupported evidence kind {kind!r}")
    return f"{kind[:1].upper()}-{hashlib.sha256((kind + ':' + value).encode()).hexdigest()[:12]}"


def evidence_maps(bundle: dict) -> dict:
    symbols = {evidence_id("symbol", s["id"]): s for s in bundle.get("symbols", [])}
    files = sorted({s["path"] for s in bundle.get("symbols", [])})
    file_ids = {evidence_id("file", p): p for p in files}
    tests = {evidence_id("test", t["node_id"]): t for t in bundle.get("tests", [])}
    return {"symbols": symbols, "files": file_ids, "tests": tests}
