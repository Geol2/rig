"""rig.remote: sharing finished shifts' summaries through a server, here a small fake of it."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from rig import remote
from rig.claude_code import child_env
from rig.cli import main
from rig.serve import App
from rig.tools import run_env


@pytest.fixture
def api(monkeypatch):
    """The server's /api/rig/shifts: `rows` it holds, `seen` requests, `status` to answer with instead."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _answer(self, body):
            data = json.dumps(body).encode()
            self.send_response(state.status or 200)
            if state.status == 302:
                self.send_header("Location", f"http://127.0.0.1:{srv.server_address[1]}/elsewhere")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_PUT(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.seen.append(("PUT", self.path, self.headers["Authorization"], body))
            if not state.status:
                state.rows[(body["machine"], body["shiftId"])] = body
            self._answer(body)

        def do_GET(self):
            state.seen.append(("GET", self.path, self.headers["Authorization"], None))
            self._answer(list(state.rows.values()))

    class State:
        rows, seen, status = {}, [], None

    state = State()
    state.rows, state.seen = {}, []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    monkeypatch.setenv("RIG_SYNC_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    monkeypatch.setenv("RIG_SYNC_TOKEN", "tok")
    monkeypatch.setenv("RIG_MACHINE", "win")
    yield state
    srv.shutdown()
    srv.server_close()


def shift(root, shift_id, turns=3, **extra):
    d = root / ".rig" / "shifts" / shift_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "shift.json").write_text(json.dumps({
        "rig": "rig-self-dev", "task": "\nTODO 처리\nD:/secret/path", "title": "serve: 제목", "ok": True,
        "workspaces": [{"name": "", "dir": "D:/secret/path"}], "hands": {"coder": {"turns": turns}},
        "totals": {"cost_usd": 1.5}, "prs": [{"url": "https://github.com/o/r/pull/7", "number": 7, "repo": "D:/secret/path"},
                                             {"url": None}], **extra}), encoding="utf-8")
    return d


def test_only_a_summary_is_sent_and_only_once(tmp_path, api):
    d = shift(tmp_path, "20261016-172015")
    (d / "coder.md").write_text("SECRET CODE", encoding="utf-8")
    shifts = tmp_path / ".rig" / "shifts"
    assert remote.push(shifts) == 1
    method, path, auth, body = api.seen[0]
    assert (method, path, auth) == ("PUT", "/api/rig/shifts", "Bearer tok")
    assert set(body) == {"machine", "shiftId", "rig", "title", "task", "status", "costUsd", "prUrls", "startedAt"}
    assert body["machine"] == "win" and body["task"] == "TODO 처리" and body["status"] == "ok"
    assert body["prUrls"] == ["https://github.com/o/r/pull/7"] and body["startedAt"].endswith("Z")
    assert "secret" not in json.dumps(body).lower()  # no folder paths, no hand output
    assert remote.push(shifts) == 0  # the server has it
    shift(tmp_path, "20261016-172015", ok=False, error="boom")  # changed since: sent again
    assert remote.push(shifts) == 1 and api.seen[-1][3]["status"] == "error"


def test_unfinished_and_dry_shifts_are_not_sent(tmp_path, api):
    shift(tmp_path, "20261016-172015", turns=0)  # --dry
    (tmp_path / ".rig" / "shifts" / "20261016-172016").mkdir()  # no shift.json yet
    shift(tmp_path, "notes")
    assert remote.push(tmp_path / ".rig" / "shifts") == 0 and api.seen == []


def test_off_without_a_token(tmp_path, api, monkeypatch):
    monkeypatch.delenv("RIG_SYNC_TOKEN")
    shift(tmp_path, "20261016-172015")
    assert remote.push(tmp_path / ".rig" / "shifts") == 0
    assert App(tmp_path).sync_state() == {"enabled": False, "machine": None, "error": None}
    assert len(App(tmp_path).history()) == 1 and api.seen == []


@pytest.mark.parametrize("status, why", [(401, "토큰"), (404, "백엔드 배포"), (500, "서버 응답 500"), (302, "서버 응답 302")])
def test_failure_is_said_and_sent_next_time(tmp_path, api, status, why):
    shift(tmp_path, "20261016-172015")
    shifts = tmp_path / ".rig" / "shifts"
    api.status = status
    with pytest.raises(remote.RemoteError, match=why):
        remote.push(shifts)
    assert len(api.seen) == 1  # a redirect isn't followed: the token stays with this server
    api.status = None
    assert remote.push(shifts) == 1


def test_token_is_never_sent_over_plain_http(tmp_path, monkeypatch):
    monkeypatch.setenv("RIG_SYNC_TOKEN", "tok")
    monkeypatch.setenv("RIG_SYNC_URL", "http://api.example.com")
    with pytest.raises(remote.RemoteError, match="https"):
        remote.fetch()


def test_hands_cannot_read_the_token(monkeypatch):
    monkeypatch.setenv("RIG_SYNC_TOKEN", "tok")
    assert "RIG_SYNC_TOKEN" not in child_env()
    assert "RIG_SYNC_TOKEN" not in run_env({"RIG_SYNC_TOKEN": "tok", "PATH": "x"}, [])


def test_history_shows_the_other_pcs(tmp_path, api, monkeypatch):
    shift(tmp_path, "20261016-172015")
    other = {"machine": "mac", "rig": "rig-self-dev", "title": "tools: 고침", "task": "t", "status": "incomplete",
             "costUsd": None, "startedAt": "2026-10-16T09:00:00Z"}
    api.rows[("mac", "20261016-180000")] = {**other, "shiftId": "20261016-180000",
                                            "prUrls": ["https://github.com/o/r/pull/8", "javascript:alert(1)"]}
    api.rows[("mac", "x")] = {**other, "shiftId": "../x"}  # not a shift: dropped
    app = App(tmp_path)
    monkeypatch.setattr(app.pr_states, "fetch", lambda url: "merged")
    app.history()  # starts the sync; the page isn't kept waiting for it
    for _ in range(250):
        if len(app.history()) == 2 and app.history()[0]["prs"][0]["state"] == "merged":
            break
        time.sleep(0.02)
    first, second = app.history()
    assert (first["machine"], first["id"], first["status"], first["title"]) == ("mac", "20261016-180000", "incomplete", "tools: 고침")
    assert [p["number"] for p in first["prs"]] == [8] and not first["resumable"] and not first["log"]
    assert "machine" not in second and second["id"] == "20261016-172015"  # this PC's own, not twice
    assert app.sync_state() == {"enabled": True, "machine": "win", "error": None}

    api.status = 500  # the server goes away: what was read stays, and the page says why
    app.remote.refresh(now=True)
    for _ in range(250):
        if app.sync_state()["error"]:
            break
        time.sleep(0.02)
    assert "500" in app.sync_state()["error"] and len(app.history()) == 2


def test_run_goes_on_when_the_server_is_down(tmp_path, api, monkeypatch, capsys):
    shift(tmp_path, "20261016-172015")
    (tmp_path / "rig.yaml").write_text("name: t\nhands:\n  a: {role: A}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    api.status = 500
    main(["run", "hello", "--dry"])
    assert "다음 실행 때 다시 보냄" in capsys.readouterr().err


@pytest.mark.parametrize("scoped", [True, False])
def test_new_token_is_for_the_history_only(monkeypatch, scoped):
    calls = []

    def call(method, path, body=None, token=None):
        calls.append((method, path, token))
        if path == "/api/auth/login":
            return {"token": "login"}
        return {"id": 5, "token": "dev", **({"scope": "rig"} if scoped else {})} if method == "POST" else None

    monkeypatch.setattr(remote, "_call", call)
    if scoped:
        assert remote.create_token("me@example.com", "pw") == "dev" and len(calls) == 2
    else:  # a server that doesn't know scopes gave a token for the whole account: it's revoked again
        with pytest.raises(remote.RemoteError, match="먼저 배포"):
            remote.create_token("me@example.com", "pw")
        assert calls[-1] == ("DELETE", "/api/devices/5", "login")
