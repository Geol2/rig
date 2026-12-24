"""Working rules for a rig's hands, from one source: the user's ~/.claude, the project's own
instruction files, or a GitHub repository someone shared.

A rig file says where with `rules: {from: home | project | git, repo: owner/name, ref: …, commit: …}`.
The instruction files found there (CLAUDE.md, .claude/CLAUDE.md, AGENTS.md) are added after
every hand's role, so hands follow the same rules people and Claude Code follow. A git source is
cloned under .rig/rules/ and pinned to the commit the user looked at (`commit`), so what hands
read doesn't change behind their back. `rig serve` shows what a source holds and changes it.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

# Looked for directly in a source folder, in this order.
RULE_FILES = ("CLAUDE.md", ".claude/CLAUDE.md", "AGENTS.md")
MAX_CHARS = 20_000  # per file; a longer one is cut, with a note
SOURCES = ("home", "project", "git")
REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")
REF = re.compile(r"[A-Za-z0-9._/][A-Za-z0-9._/-]{0,199}")
COMMIT = re.compile(r"[0-9a-f]{40}")
GITHUB = "https://github.com"  # where `repo` is fetched from (tests point it at local repositories)


class RulesError(ValueError):
    pass


def home_dir() -> Path:
    """The user's Claude Code folder: CLAUDE_CONFIG_DIR if set (as Claude Code reads it), else ~/.claude."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".claude"


def clone_dir(root: Path, repo: str) -> Path:
    """Where a git source is kept: .rig/rules/<hash of owner/name>, so the name never forms a path."""
    return root / ".rig" / "rules" / hashlib.sha256(repo.lower().encode()).hexdigest()[:16]


def check_repo(repo: str, ref: str | None = None) -> None:
    if not REPO.fullmatch(repo or ""):
        raise RulesError(f"not a GitHub repository name: {repo!r} (use owner/name)")
    if ref and (not REF.fullmatch(ref) or ".." in ref):
        raise RulesError(f"not a branch or tag name: {ref!r}")


def folders(source: Any, project_dirs: dict[str, Path], root: Path) -> dict[str, Path]:
    """The folders a source reads instruction files from, by the name shown for them."""
    kind = getattr(source, "from_", None)
    if kind == "home":
        return {"~/.claude": home_dir()}
    if kind == "project":
        return project_dirs
    if kind == "git":
        return {source.repo: clone_dir(root, source.repo)}
    return {}


def _read(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        return path.read_bytes()[: MAX_CHARS * 4].decode("utf-8", errors="replace")
    except OSError:
        return None


def _shown(name: str, rel: str, dirs: dict[str, Path]) -> str:
    if name == "~/.claude":  # ~/.claude/CLAUDE.md, not ~/.claude/.claude/CLAUDE.md
        return f"~/.claude/{rel.removeprefix('.claude/')}"
    if name == "." and len(dirs) == 1:
        return rel
    return f"{name}/{rel}"


def _files(dirs: dict[str, Path]):
    for name, d in dirs.items():
        names = ("CLAUDE.md",) if name == "~/.claude" else RULE_FILES
        for rel in names:
            text = _read(d / rel)
            if text is not None and text.strip():
                yield _shown(name, rel, dirs), text


def found(dirs: dict[str, Path]) -> list[dict[str, Any]]:
    """The instruction files in the folders: shown path and size."""
    return [{"file": shown, "chars": len(text)} for shown, text in _files(dirs)]


def claude_dir(dirs: dict[str, Path]) -> dict[str, int]:
    """How many skills, commands and agents the folders' .claude holds (shown, not used by hands)."""
    counts = {"skills": 0, "commands": 0, "agents": 0}
    for name, d in dirs.items():
        base = d if name == "~/.claude" else d / ".claude"
        try:
            counts["skills"] += sum(1 for p in (base / "skills").glob("*/SKILL.md") if p.is_file())
            counts["commands"] += sum(1 for p in (base / "commands").glob("*.md") if p.is_file())
            counts["agents"] += sum(1 for p in (base / "agents").glob("*.md") if p.is_file())
        except OSError:
            continue
    return counts


def preamble(dirs: dict[str, Path], origin: str = "") -> str:
    """The block added after each hand's role; empty without instruction files."""
    parts = []
    for shown, text in _files(dirs):
        cut = len(text) > MAX_CHARS
        text = text[:MAX_CHARS].rstrip() + ("\n[… cut: the file is longer]" if cut else "")
        parts.append(f'<file path="{shown}">\n{text.strip()}\n</file>')
    if not parts:
        return ""
    where = f" ({origin})" if origin else ""
    return (f"<working_rules{where}>\nWorking rules to follow where they apply to your role; your role above "
            "comes first where they disagree.\n" + "\n".join(parts) + "\n</working_rules>")


def fetch(root: Path, repo: str, ref: str | None = None, commit: str | None = None) -> str:
    """Clone or update a git source under .rig/rules/ and check out `commit` (fetched if needed), or
    else the newest commit of `ref` (default branch). Returns the commit checked out."""
    from rig.worktree import GitError, git

    check_repo(repo, ref)
    if commit and not COMMIT.fullmatch(commit):
        raise RulesError(f"not a commit id: {commit!r}")
    dest = clone_dir(root, repo)
    url = f"{GITHUB}/{repo}.git"
    try:
        if not (dest / ".git").is_dir():
            dest.mkdir(parents=True, exist_ok=True)
            git("init", "-q", cwd=dest)
            git("remote", "add", "origin", url, cwd=dest)
        target = commit or ref or "HEAD"
        git("fetch", "-q", "--depth", "1", "origin", target, cwd=dest)
        git("checkout", "-q", "--detach", "FETCH_HEAD", cwd=dest)
        return git("rev-parse", "HEAD", cwd=dest).strip()
    except GitError as e:
        raise RulesError(f"couldn't get {repo}{'@' + ref if ref else ''}: {e}") from None


def describe(source: Any) -> str:
    """A few words for logs: where the rules come from."""
    kind = getattr(source, "from_", None)
    if kind == "home":
        return "~/.claude"
    if kind == "project":
        return "project folder"
    if kind == "git":
        return f"{source.repo}@{(source.commit or source.ref or 'default branch')[:12]}"
    return ""
