"""rig.rules: a project's CLAUDE.md / AGENTS.md added to its hands' roles (project_rules: true)."""

import asyncio

from rig import rules
from rig.hand import HandResult
from rig.runner import run_shift
from rig.spec import Rig


def test_found_preamble_and_claude_dir(tmp_path):
    (tmp_path / ".claude" / "skills" / "docs").mkdir(parents=True)
    (tmp_path / ".claude" / "skills" / "docs" / "SKILL.md").write_text("x", encoding="utf-8")
    (tmp_path / ".claude" / "commands").mkdir()
    (tmp_path / ".claude" / "commands" / "deploy.md").write_text("x", encoding="utf-8")
    assert rules.found({".": tmp_path}) == [] and rules.preamble({".": tmp_path}) == ""
    (tmp_path / "CLAUDE.md").write_text("커밋 메시지는 한국어로.\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("Run tests before you finish.\n", encoding="utf-8")
    assert [f["file"] for f in rules.found({".": tmp_path})] == ["CLAUDE.md", "AGENTS.md"]
    text = rules.preamble({".": tmp_path})
    assert text.startswith("<project_rules>") and text.endswith("</project_rules>")
    assert '<file path="CLAUDE.md">\n커밋 메시지는 한국어로.\n</file>' in text and 'path="AGENTS.md"' in text
    assert rules.claude_dir({".": tmp_path}) == {"skills": 1, "commands": 1, "agents": 0}


def test_several_projects_are_named_and_long_files_cut(tmp_path):
    (tmp_path / "api").mkdir()
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "CLAUDE.md").write_text("x" * (rules.MAX_CHARS + 50), encoding="utf-8")
    found = rules.found({"api": tmp_path / "api", "web": tmp_path / "web"})
    assert found == [{"workspace": "web", "file": "CLAUDE.md", "chars": rules.MAX_CHARS + 50}]
    text = rules.preamble({"api": tmp_path / "api", "web": tmp_path / "web"})
    assert 'path="web/CLAUDE.md"' in text and "[… cut: the file is longer]" in text


class Seen:
    meter = None

    def __init__(self):
        self.roles = {}

    async def run(self, hand, prompt, toolbox, check=None):
        self.roles[hand.name] = hand.role
        return HandResult(name=hand.name, output="done", stop_reason="end_turn", turns=1, model=hand.model)


def shift_roles(tmp_path, project_rules):
    rig = Rig.model_validate({"name": "t", "project_rules": project_rules,
                              "hands": {"a": {"role": "You are a."}, "b": {"role": "You are b."}}, "lines": ["a -> b"]})
    worker = Seen()
    asyncio.run(run_shift(rig, "task", worker, root=tmp_path, verbose=False, on_event=lambda line: None))
    return worker.roles


def test_hands_get_the_rules_only_when_turned_on(tmp_path):
    (tmp_path / "CLAUDE.md").write_text("Always answer in Korean.\n", encoding="utf-8")
    on = shift_roles(tmp_path, True)
    assert all(role.startswith(f"You are {n}.\n\n<project_rules>") and "Always answer in Korean." in role
               for n, role in on.items())
    assert shift_roles(tmp_path, False) == {"a": "You are a.", "b": "You are b."}
