"""이어서 진행: an agent chooses the next task once a run ends (rig.nextup, serve's _choose_next)."""

import asyncio
import json
import time

import pytest

from rig import nextup
from rig.hand import HandResult
from rig.nextup import Candidate, NoChoice, choose
from rig.serve import App
from rig.spec import Rig

RIG = "name: t\nworkspace: proj\nhands:\n  c: {role: C}\n"
TODO = "## Backlog\n\n- [ ] **first**: a\n- [ ] **second**: b\n- [ ] **third**: c\n"


class Agent:
    """A worker whose hands do nothing and whose `next` hand answers with what the test says."""

    def __init__(self, picks=(), ok=True, delay=0.0):
        self.picks, self.ok, self.delay, self.asked, self.tasks = list(picks), ok, delay, [], []
        self.meter = None

    async def run(self, hand, prompt, toolbox, check=None):
        if hand.name != "next":
            self.tasks.append(prompt)
            return HandResult(hand.name, "TITLE: did it\nleft: write docs", "end_turn" if self.ok else "error", 1)
        self.asked.append((hand, prompt, toolbox.definitions))
        for _ in range(int(self.delay * 100)):
            await asyncio.sleep(0.01)
        pick = self.picks.pop(0)
        return HandResult("next", pick if isinstance(pick, str) else json.dumps(pick), "end_turn", 1)


def answer(choice, reason="이유", request=""):
    return {"choice": choice, "reason": reason, "request": request}


def pick(reply, candidates=(Candidate("a", "do a"), Candidate("b", "do b")), result="r"):
    rig = Rig.model_validate({"name": "t", "hands": {"c": {"role": "C"}}})
    return asyncio.run(choose(rig, Agent([reply]), list(candidates), result))


def test_agent_picks_a_candidate_or_a_follow_up_of_the_result():
    assert pick(answer(2)) == (Candidate("b", "do b"), "이유")
    got, _ = pick(answer(0, request="문서를 써줘\n자세히"))
    assert got == Candidate("문서를 써줘", "문서를 써줘\n자세히")


@pytest.mark.parametrize("reply", [answer(-1), answer(3), answer(0), "not json", '{"choice": 1}', "[]"])
def test_no_choice_is_said_not_guessed(reply):
    with pytest.raises(NoChoice):
        pick(reply)


@pytest.fixture
def app(tmp_path, monkeypatch):
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "TODO.md").write_text(TODO, encoding="utf-8")
    (tmp_path / "t.rig.yaml").write_text(RIG, encoding="utf-8")
    return App(tmp_path)


def go(app, monkeypatch, agent, auto, task="hello"):
    monkeypatch.setattr(app, "_worker", lambda run: agent)
    app.start("t.rig.yaml", task, {}, dry=False, use_worktree=False, auto=auto)
    return settle(app)


def settle(app):
    for _ in range(1000):
        c = app.choosing.get("t.rig.yaml")
        if not app.running() and not (c and c.active):
            return app.run_state(0, "t.rig.yaml")
        time.sleep(0.01)
    raise AssertionError("still going")


def test_chain_runs_what_the_agent_picks_and_ends_at_the_limit(app, monkeypatch):
    agent = Agent([answer(2, "둘째가 급함"), answer(1, "남은 것 중 첫째")])
    state = go(app, monkeypatch, agent, auto=2)
    assert len(agent.tasks) == 3 and "second" in agent.tasks[1] and "first" in agent.tasks[2]
    # What the chain already did isn't offered again; the last result goes along; no tools to act with.
    assert "second" in agent.asked[0][1] and "second" not in agent.asked[1][1]
    assert "left: write docs" in agent.asked[0][1] and agent.asked[0][2] == []
    assert state["auto"] == 0 and state["chosen"] == "남은 것 중 첫째" and state["status"] == "done"
    rows = app.shifts()  # newest first, with the reason kept for the conversation
    assert [r["chosen"] for r in rows] == ["남은 것 중 첫째", "둘째가 급함", ""]
    assert app.answer(rows[0]["id"])["answer"] == "left: write docs" and "first" in app.answer(rows[0]["id"])["task"]


def test_without_auto_nothing_follows(app, monkeypatch):
    agent = Agent()
    state = go(app, monkeypatch, agent, auto=0)
    assert len(agent.tasks) == 1 and agent.asked == [] and state["next"] is None


def test_agent_may_stop_the_chain(app, monkeypatch):
    state = go(app, monkeypatch, Agent([answer(-1, "사람이 정해야 함")]), auto=3)
    assert "사람이 정해야 함" in state["next"]["note"] and len(app.shifts()) == 1


def test_two_misses_in_a_row_end_the_chain(app, monkeypatch):
    agent = Agent([answer(1), answer(1), answer(1)], ok=False)
    state = go(app, monkeypatch, agent, auto=5)
    assert len(agent.tasks) == 2 and "두 번 연속" in state["next"]["note"]


def test_stop_while_choosing_starts_nothing(app, monkeypatch):
    agent = Agent([answer(1)], delay=0.5)
    monkeypatch.setattr(app, "_worker", lambda run: agent)
    app.next_run("t.rig.yaml", False, False, None, "api", auto=0)
    with pytest.raises(ValueError, match="choosing"):
        app.start("t.rig.yaml", "mine", {}, dry=False, use_worktree=False)
    app.stop("t.rig.yaml")
    state = settle(app)
    assert agent.tasks == [] and state["next"] == {"choosing": False, "note": "중지했습니다"}


def test_choose_now_from_the_backlog(app, monkeypatch):
    agent = Agent([answer(3)])
    monkeypatch.setattr(app, "_worker", lambda run: agent)
    app.next_run("t.rig.yaml", False, False, None, "api", auto=0)
    settle(app)
    assert len(agent.tasks) == 1 and "third" in agent.tasks[0]


def test_failed_ci_comes_before_the_backlog(app, monkeypatch):
    d = app.shifts_dir / "20261016-172015"
    d.mkdir(parents=True)
    (d / "shift.json").write_text(json.dumps({
        "rig": "t", "task": "x", "title": "serve: 고침", "ok": True, "hands": {},
        "worktrees": [{"repo": "x", "branch": "b", "base": "b", "commit": "c", "changed": True}],
        "prs": [{"url": "https://github.com/o/r/pull/7", "number": 7, "note": "not merged: CI failed: pytest"}]}), encoding="utf-8")
    monkeypatch.setattr(app.pr_states, "fetch", lambda url: None)
    path = app.root / "t.rig.yaml"
    from rig.serve import Run
    from rig.spec import load
    run = Run(file="t.rig.yaml", task="", dry=True)
    found, _ = app.candidates(run, path, load(path))
    assert found[0] == Candidate("CI 고치기 (pytest): serve: 고침", resume="20261016-172015") and found[1].title == "할 일: first"
    run.done = ("20261016-172015", nextup.todo_task("first").splitlines()[0])
    assert [c.title for c in app.candidates(run, path, load(path))[0]] == ["할 일: second", "할 일: third"]


@pytest.mark.parametrize("auto", [-1, 11])
def test_auto_is_limited(app, auto):
    with pytest.raises(ValueError, match="auto"):
        app.start("t.rig.yaml", "x", {}, dry=True, use_worktree=False, auto=auto)
