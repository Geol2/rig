"""rig.rules: working rules for hands from ~/.claude, the project, or a GitHub repository."""

import asyncio

import pytest

from rig import rules
from rig.hand import HandResult
from rig.runner import run_shift
from rig.spec import Rig
from rig.worktree import git


def test_project_files_preamble_and_claude_dir(tmp_path):
    (tmp_path / ".claude" / "skills" / "docs").mkdir(parents=True)
    (tmp_path / ".claude" / "skills" / "docs" / "SKILL.md").write_text("x", encoding="utf-8")
    (tmp_path / ".claude" / "commands").mkdir()
    (tmp_path / ".claude" / "commands" / "deploy.md").write_text("x", encoding="utf-8")
    assert rules.found({".": tmp_path}) == [] and rules.preamble({".": tmp_path}) == ""
    (tmp_path / "CLAUDE.md").write_text("커밋 메시지는 한국어로.\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("Run tests before you finish.\n", encoding="utf-8")
    assert [f["file"] for f in rules.found({".": tmp_path})] == ["CLAUDE.md", "AGENTS.md"]
    text = rules.preamble({".": tmp_path}, "project folder")
    assert text.startswith("<working_rules (project folder)>") and text.endswith("</working_rules>")
    assert '<file path="CLAUDE.md">\n커밋 메시지는 한국어로.\n</file>' in text and 'path="AGENTS.md"' in text
    assert rules.claude_dir({".": tmp_path}) == {"skills": 1, "commands": 1, "agents": 0}


def test_several_projects_are_named_and_long_files_cut(tmp_path):
    (tmp_path / "api").mkdir()
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "CLAUDE.md").write_text("x" * (rules.MAX_CHARS + 50), encoding="utf-8")
    dirs = {"api": tmp_path / "api", "web": tmp_path / "web"}
    assert rules.found(dirs) == [{"file": "web/CLAUDE.md", "chars": rules.MAX_CHARS + 50}]
    assert "[… cut: the file is longer]" in rules.preamble(dirs)


def test_home_source_reads_the_users_claude_folder(tmp_path, monkeypatch):
    home = tmp_path / "home-claude"
    (home / "skills" / "a").mkdir(parents=True)
    (home / "skills" / "a" / "SKILL.md").write_text("x", encoding="utf-8")
    (home / "CLAUDE.md").write_bytes("내 규칙\n".encode())  # no newline translation on Windows
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    folders = rules.folders(Rig.model_validate({"name": "t", "hands": {"a": {"role": "r"}}, "rules": {"from": "home"}}).rules,
                            {".": tmp_path}, tmp_path)
    assert rules.found(folders) == [{"file": "~/.claude/CLAUDE.md", "chars": 5}]
    assert rules.claude_dir(folders) == {"skills": 1, "commands": 0, "agents": 0}


@pytest.fixture
def shared(tmp_path, monkeypatch):
    """A repository like one someone put their Claude settings in, at <base>/owner/claude-settings.git."""
    base = tmp_path / "github"
    src = tmp_path / "src"
    src.mkdir()
    (src / "CLAUDE.md").write_text("v1\n", encoding="utf-8")
    git("init", "-q", "-b", "main", cwd=src)
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A", cwd=src)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "v1", cwd=src)
    (base / "owner").mkdir(parents=True)
    git("clone", "-q", "--bare", str(src), str(base / "owner" / "claude-settings.git"), cwd=tmp_path)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=base / "owner" / "claude-settings.git")
    monkeypatch.setattr(rules, "GITHUB", (base).as_uri())
    return src, base / "owner" / "claude-settings.git"


def test_git_source_is_fetched_and_pinned(tmp_path, shared):
    src, bare = shared
    root = tmp_path / "root"
    root.mkdir()
    first = rules.fetch(root, "owner/claude-settings")
    assert (rules.clone_dir(root, "owner/claude-settings") / "CLAUDE.md").read_text(encoding="utf-8") == "v1\n"
    (src / "CLAUDE.md").write_text("v2\n", encoding="utf-8")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", "v2", cwd=src)
    git("push", "-q", str(bare), "main", cwd=src)
    # Pinned: still v1, even though the repository moved on.
    assert rules.fetch(root, "owner/claude-settings", commit=first) == first
    assert (rules.clone_dir(root, "owner/claude-settings") / "CLAUDE.md").read_text(encoding="utf-8") == "v1\n"
    assert rules.fetch(root, "owner/claude-settings", "main") != first  # looked at again: the newest


@pytest.mark.parametrize("repo, ref", [("../etc", None), ("owner", None), ("owner/name", "-x"), ("owner/name", "a..b")])
def test_bad_repo_names_are_refused(tmp_path, repo, ref):
    with pytest.raises(rules.RulesError):
        rules.fetch(tmp_path, repo, ref)


class Seen:
    meter = None

    def __init__(self):
        self.roles = {}

    async def run(self, hand, prompt, toolbox, check=None):
        self.roles[hand.name] = hand.role
        return HandResult(name=hand.name, output="done", stop_reason="end_turn", turns=1, model=hand.model)


def shift_roles(tmp_path, extra):
    rig = Rig.model_validate({"name": "t", **extra, "hands": {"a": {"role": "You are a."}, "b": {"role": "You are b."}},
                              "lines": ["a -> b"]})
    worker = Seen()
    lines = []
    asyncio.run(run_shift(rig, "task", worker, root=tmp_path, verbose=False, on_event=lines.append))
    return worker.roles, lines


def test_hands_get_the_rules_only_with_a_source(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("Always answer in Korean.\n", encoding="utf-8")
    roles, lines = shift_roles(tmp_path, {"rules": {"from": "project"}})
    assert all(role.startswith(f"You are {n}.\n\n<working_rules (project folder)>") and "Always answer in Korean." in role
               for n, role in roles.items())
    assert any("working rules (project folder): CLAUDE.md" in line for line in lines)
    assert shift_roles(tmp_path, {"project_rules": True})[0] == roles  # the older setting means the same
    assert shift_roles(tmp_path, {})[0] == {"a": "You are a.", "b": "You are b."}
