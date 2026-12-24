"""A project's own working rules (CLAUDE.md, AGENTS.md) for its hands, and what its .claude holds.

With `project_rules: true` in a rig file, the instruction files found in its project folders
are added to every hand's role, so hands follow the same rules people and Claude Code follow
there. `rig serve` shows what it found for the selected rig, and turns the setting on and off.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

# Looked for directly in each project folder, in this order.
RULE_FILES = ("CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md")
MAX_CHARS = 20_000  # per file; a longer one is cut, with a note


def _read(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        return path.read_bytes()[: MAX_CHARS * 4].decode("utf-8", errors="replace")
    except OSError:
        return None


def found(dirs: dict[str, Path]) -> list[dict[str, Any]]:
    """The instruction files in the rig's project folders: workspace name ("" for one), file, size."""
    out = []
    for name, d in dirs.items():
        for rel in RULE_FILES:
            text = _read(d / rel)
            if text is not None and text.strip():
                out.append({"workspace": "" if name == "." else name, "file": rel, "chars": len(text)})
    return out


def claude_dir(dirs: dict[str, Path]) -> dict[str, int]:
    """How many skills, commands and agents the projects' .claude folders hold (shown, not used by hands)."""
    counts = {"skills": 0, "commands": 0, "agents": 0}
    for d in dirs.values():
        base = d / ".claude"
        try:
            counts["skills"] += sum(1 for p in (base / "skills").glob("*/SKILL.md") if p.is_file())
            counts["commands"] += sum(1 for p in (base / "commands").glob("*.md") if p.is_file())
            counts["agents"] += sum(1 for p in (base / "agents").glob("*.md") if p.is_file())
        except OSError:
            continue
    return counts


def preamble(dirs: dict[str, Path]) -> str:
    """The block added after each hand's role; empty without instruction files."""
    parts = []
    several = len(dirs) > 1 or "." not in dirs
    for name, d in dirs.items():
        for rel in RULE_FILES:
            text = _read(d / rel)
            if text is None or not text.strip():
                continue
            cut = len(text) > MAX_CHARS
            text = text[:MAX_CHARS].rstrip() + ("\n[… cut: the file is longer]" if cut else "")
            shown = f"{name}/{rel}" if several else rel
            parts.append(f'<file path="{shown}">\n{text.strip()}\n</file>')
    if not parts:
        return ""
    return ("<project_rules>\nThe project's own working rules, from its instruction files. Follow them where "
            "they apply to your role; your role above comes first where they disagree.\n"
            + "\n".join(parts) + "\n</project_rules>")
