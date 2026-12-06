"""Deterministic documentation and changelog indexing (MyST Markdown as used by Click)."""

from __future__ import annotations

import re

HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
FENCE_RE = re.compile(r"^(`{3,}|~{3,})\s*(\{[\w-]+\}|[\w+-]*)\s*(.*)$")
AUTODOC_RE = re.compile(r"^\s*\.\.\s+(auto\w+|currentmodule|module|function|class|method|data)::\s*(\S+)")
ROLE_RE = re.compile(r"\{(class|meth|func|exc|data|attr|mod|obj)\}`~?([\w.]+)(?:\(\))?`")
CURRENTMODULE_FENCE_RE = re.compile(r"^```\{currentmodule\}\s+(\S+)")
INLINE_CODE_RE = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
ISSUE_RE = re.compile(r"\{(issue|pr)\}`(\d+)`")
OPTION_TOKEN_RE = re.compile(r"^--?[A-Za-z][\w-]*$")


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def index_markdown(path: str, text: str, default_module: str | None = None) -> list[dict]:
    """One record per heading section with verbatim line ranges; content inside code fences isn't a heading."""
    lines = text.splitlines()
    sections: list[dict] = []
    stack: list[dict] = []
    fence: str | None = None
    current_module = default_module
    current: dict | None = None
    preamble = {"title": "(preamble)", "level": 0, "start_line": 1}

    def open_section(title: str, level: int, line_no: int) -> dict:
        while stack and stack[-1]["level"] >= level:
            stack.pop()
        anchor_path = [s["title"] for s in stack] + [title]
        section = {"id": f"{path}#{_slug('/'.join(anchor_path))}@{line_no}", "path": path, "title": title,
                   "level": level, "heading_path": anchor_path, "start_line": line_no, "end_line": line_no,
                   "code_examples": [], "api_refs": [], "role_refs": [], "inline_code": [], "options": [],
                   "issues": [], "_text": [], "current_module": current_module}
        stack.append(section)
        sections.append(section)
        return section

    current = None
    code_start = code_lang = None
    for i, line in enumerate(lines, start=1):
        if fence is not None:
            if line.startswith(fence) and line.strip() == fence:
                if current is not None:
                    current["code_examples"].append({"language": code_lang, "start_line": code_start, "end_line": i})
                fence = None
            elif current is not None:
                m = AUTODOC_RE.match(line)
                if m:
                    directive, target = m.groups()
                    if directive in ("currentmodule", "module"):
                        current_module = target
                        current["current_module"] = target
                    else:
                        current["api_refs"].append({"directive": directive, "target": target, "line": i,
                                                    "module": current_module})
            continue
        m = CURRENTMODULE_FENCE_RE.match(line)
        if m:
            current_module = m.group(1)
        fm = FENCE_RE.match(line)
        if fm:
            fence, code_lang, code_start = fm.group(1), fm.group(2) or None, i
            continue
        hm = HEADING_RE.match(line)
        if hm:
            current = open_section(hm.group(2).strip(), len(hm.group(1)), i)
            continue
        if current is None:
            current = open_section(preamble["title"], 0, 1)
        current["_text"].append((i, line))
        for role, target in ROLE_RE.findall(line):
            current["role_refs"].append({"role": role, "target": target, "line": i, "module": current_module})
        for code in INLINE_CODE_RE.findall(ROLE_RE.sub("", line)):
            token = code.strip()
            if OPTION_TOKEN_RE.match(token):
                current["options"].append({"token": token, "line": i})
            current["inline_code"].append({"token": token, "line": i})
        for kind, number in ISSUE_RE.findall(line):
            current["issues"].append(f"{kind}:{number}")

    # Close ranges: a section ends just before the next heading of the same or higher level.
    for idx, section in enumerate(sections):
        end = len(lines)
        for later in sections[idx + 1:]:
            if later["level"] <= section["level"] and later["level"] > 0:
                end = later["start_line"] - 1
                break
        section["end_line"] = max(section["start_line"], end)
        own_end = sections[idx + 1]["start_line"] - 1 if idx + 1 < len(sections) else len(lines)
        section["own_end_line"] = max(section["start_line"], own_end)
        paragraph = []
        for _, text in section.pop("_text"):
            if text.strip():
                paragraph.append(text.strip())
            elif paragraph:
                break
        summary = " ".join(paragraph)
        section["summary"] = summary if len(summary) <= 400 else summary[:400] + " [...truncated]"
    return sections


def index_changelog(path: str, text: str) -> list[dict]:
    """Bullet entries under `## Version X` headings, each with its verbatim line range."""
    entries: list[dict] = []
    version = released = None
    lines = text.splitlines()
    current: dict | None = None
    for i, line in enumerate(lines, start=1):
        hm = re.match(r"^##\s+Version\s+(\S+)", line)
        if hm:
            version, released, current = hm.group(1), None, None
            continue
        rm = re.match(r"^(Released|Unreleased)\b(.*)$", line.strip())
        if rm and version:
            released = line.strip()
            continue
        if line.startswith("- ") and version:
            current = {"id": f"{path}#{version}@{i}", "path": path, "version": version, "released": released,
                       "start_line": i, "end_line": i, "text": line[2:].strip(), "role_refs": [], "issues": []}
            entries.append(current)
        elif current is not None and line.startswith("  ") and line.strip():
            current["end_line"] = i
            current["text"] += " " + line.strip()
        elif not line.strip():
            current = None
    for entry in entries:
        entry["role_refs"] = [{"role": r, "target": t} for r, t in ROLE_RE.findall(entry["text"])]
        entry["issues"] = [f"{k}:{n}" for k, n in ISSUE_RE.findall(entry["text"])]
    return entries
