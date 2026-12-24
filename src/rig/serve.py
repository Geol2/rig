"""`rig serve`: a local web page to pick a rig, run it, watch progress and open reports.

Built on the standard library's HTTP server. It listens on 127.0.0.1 only, answers only
requests addressed to localhost, and requires an `X-Rig` header on every POST, so other
websites open in the same browser can't start a (paid) run.
"""

from __future__ import annotations

import asyncio
import errno
import itertools
import json
import os
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from importlib import resources
from urllib.parse import parse_qs, quote, unquote, urlparse

import yaml
from pydantic import ValidationError

from rig import nextup, publish, remote, report, rules, todo
from rig.cost import Meter, price_warnings, usd
from rig.graph import layers
from rig.runner import (CI_FAILED, PROGRESS_LOG, Resume, ShiftEvent, ci_failed_pr, live, load_resume,
                        recorded_start)
from rig.spec import InputError, RigFileError, check_yaml_syntax, load, parse_yaml, read_rig_text
from rig.tools import crlf
from rig.worktree import GitError, git, identity_problems

LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
# The error shown for a shift whose process died before writing shift.json.
KILLED = "rig이 실행 도중 꺼져서 중단됨 (웹 페이지나 터미널을 닫았거나 다시 켬)"
# How long a PR state read from GitHub is trusted before it's asked again.
PR_STATE_TTL = 120
PR_URL = re.compile(r"https://[\w.-]+/[\w.-]+/[\w.-]+/pull/\d+")


class PrStates:
    """Current state of PRs that shift.json recorded as open: they may have been merged or
    closed since (by hand, or by a later shift). Read with `gh pr view` in a background thread,
    so the history (polled every few seconds) never waits on GitHub; until then, and when gh
    isn't there, the recorded state is shown."""

    def __init__(self, cwd: Path):
        self.cwd = cwd
        self.known: dict[str, tuple[str, float]] = {}  # url -> (merged | closed | open, when read)
        self.lock = threading.Lock()
        self.pending: set[str] = set()
        self.busy = False

    def state(self, url: str) -> str | None:
        with self.lock:
            hit = self.known.get(url)
            return hit[0] if hit else None

    def refresh(self, urls: list[str]) -> None:
        """Queue the stale ones; one background thread asks GitHub until the queue is empty."""
        now = time.monotonic()
        with self.lock:
            for u in urls:
                hit = self.known.get(u)
                if hit is None or (hit[0] == "open" and now - hit[1] > PR_STATE_TTL):
                    self.pending.add(u)
            if not self.pending or self.busy:
                return
            self.busy = True
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        while True:
            with self.lock:
                if not self.pending:
                    self.busy = False
                    return
                url = self.pending.pop()
            try:
                state = self.fetch(url)
            except Exception:
                state = None
            with self.lock:
                # Unknown (no gh, offline, ...): remembered as "open" too, so it's asked again only after the TTL.
                self.known[url] = (state or "open", time.monotonic())

    def fetch(self, url: str) -> str | None:
        code, out = publish.run_cmd(["gh", "pr", "view", url, "--json", "state", "--jq", ".state"], self.cwd, timeout=20)
        return {"MERGED": "merged", "CLOSED": "closed", "OPEN": "open"}.get(out.strip()) if code == 0 else None


# How hands talk to Claude: the API (ANTHROPIC_API_KEY, billed per use) or the locally installed
# Claude Code signed in with the user's subscription (rig.claude_code).
WORKERS = ("api", "claude-code")


CHOSEN = "chosen.txt"  # in a shift folder: why an agent chose to run it


@dataclass
class Choosing:
    """An agent is picking the next run of a rig file, or why it ended without one."""
    meter: Meter
    active: bool = True
    note: str = ""


@dataclass
class Run:
    file: str
    task: str
    dry: bool
    worker: str = "api"  # api | claude-code (WORKERS)
    status: str = "running"  # running | done | stopped | incomplete | failed
    shift_id: str | None = None
    lines: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    meter: Meter = field(default_factory=Meter)
    # The project folders it works in, and whether it leaves them alone (a worktree, read-only
    # hands or --dry): two runs that both change files in the same folder aren't started together.
    dirs: frozenset[str] = frozenset()
    isolated: bool = True
    # 이어서 진행: how many more runs an agent may choose and start after this one, and what the
    # chain has already done (titles, shifts continued), so it doesn't pick the same thing again.
    auto: int = 0
    done: tuple[str, ...] = ()
    misses: int = 0  # runs of the chain in a row that didn't end ok
    seq: int = field(default_factory=itertools.count(1).__next__)  # tells the page a new run took over
    chosen: str | None = None  # why an agent chose this run; None when a person asked for it
    inputs: dict[str, str] = field(default_factory=dict)
    use_worktree: bool = False
    # The thread running the shift: App.shutdown waits for it so the shift can save its work.
    thread: threading.Thread | None = field(default=None, repr=False, compare=False)

    def log(self, line: str) -> None:
        with self.lock:
            self.lines.append(line)

    def status_event(self, ev: ShiftEvent) -> None:
        with self.lock:
            if ev.kind == "started":
                self.shift_id = ev.shift_id
                if self.chosen and ev.dir:
                    (ev.dir / CHOSEN).write_text(self.chosen, encoding="utf-8", errors="replace")


class App:
    def __init__(self, root: Path):
        self.root = root.resolve()
        # One run per rig file: the page shows the selected rig's. `run` is the last one started
        # (what a request without a file means).
        self.runs: dict[str, Run] = {}
        self._last: Run | None = None
        self.choosing: dict[str, Choosing] = {}  # by rig file: the last pick of a next run
        # Held from the "already running" check until the new run is started, so two POSTs can't both start one.
        self._lock = threading.Lock()
        self.pr_states = PrStates(self.root)
        self.remote = remote.Remote(self.shifts_dir)  # the other PCs' history, when it's set up

    @property
    def run(self) -> Run | None:
        return self._last

    @run.setter
    def run(self, run: Run | None) -> None:
        if run is not None:
            self.runs[run.file] = run
        self._last = run

    def _run_of(self, file: str | None) -> Run | None:
        return self.runs.get(file) if file else self._last

    def running(self) -> list[Run]:
        return [r for r in self.runs.values() if r.status == "running"]

    @property
    def shifts_dir(self) -> Path:
        return self.root / ".rig" / "shifts"

    # --- rigs ------------------------------------------------------------------------------------

    def rig_files(self) -> list[Path]:
        files = []
        for p in sorted([*self.root.glob("*.yaml"), *self.root.glob("*.yml")]):
            try:
                raw = p.read_bytes()
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:  # still listed if it's a rig, so load() can say what's wrong
                    text = raw.decode("utf-8", errors="replace")
            except OSError:
                continue
            try:
                data = yaml.safe_load(text)
            except yaml.YAMLError:  # still listed if it looks like a rig, so load() can say where the error is
                if p.name in ("rig.yaml", "rig.yml") or p.name.endswith((".rig.yaml", ".rig.yml")) \
                        or re.search(r"^hands:", text, re.M):
                    files.append(p)
                continue
            if isinstance(data, dict) and "hands" in data:
                files.append(p)
        return files

    def rigs(self) -> list[dict[str, Any]]:
        out = []
        for p in self.rig_files():
            entry: dict[str, Any] = {"file": p.name}
            try:
                rig = load(p)
            except (ValidationError, yaml.YAMLError, RigFileError) as e:
                entry["error"] = str(e)
                out.append(entry)
                continue
            dirs = rig.workspace_dirs(p.parent)
            folders = [
                {"name": "" if n == "." else n, "path": rig.workspace if n == "." else rig.workspaces[n],
                 "dir": d.as_posix(), "ok": d.is_dir()}
                for n, d in dirs.items()
            ]
            stages = [rig.crew] if rig.foreman else layers(list(rig.hands), rig.edges)
            writes = _writes(rig)
            entry.update({
                "name": rig.name,
                "description": rig.description,
                "mode": "foreman" if rig.foreman else "lines",
                "stages": stages,
                "workspaces": folders,
                "max_cost_usd": rig.max_cost_usd,
                "rules": self._rules_entry(rig, dirs, p.parent),
                "publish": {"pr": rig.publish.pr, "auto_merge": rig.publish.auto_merge,
                            "can_merge": bool(rig.publish.approver or _approver(rig))},
                "workspace_ok": all(f["ok"] for f in folders),
                "writes": writes,
                "warnings": [*rig.hand_warnings(), *price_warnings(rig.models(), rig.max_cost_usd)],
                "inputs": [
                    {"name": n, "description": s.description, "required": s.required and s.default is None,
                     "default": s.default_text() if s.default is not None else ""}
                    for n, s in rig.inputs.items()
                ],
            })
            out.append(entry)
        return out

    @staticmethod
    def _rules_entry(rig: Any, dirs: dict[str, Path], root: Path) -> dict[str, Any]:
        """The rig's rules source and what it holds, for the page (a git source as last fetched)."""
        src = rig.rules
        folders = rules.folders(src, dirs, root) if src else {}
        return {"from": src.from_ if src else "", "repo": src.repo if src else None,
                "ref": src.ref if src else None, "commit": src.commit if src else None,
                "files": rules.found(folders), "claude": rules.claude_dir(folders)}

    def _rig_path(self, name: str) -> Path:
        """The rig file called `name`, taken from the folder's own listing: a name from a request
        is never used to build a path."""
        for path in self.rig_files():
            if path.name == name:
                return path
        raise ValueError(f"no rig file {name!r}")

    def set_workspaces(self, name: str, entries: list[dict[str, str]]) -> None:
        """Rewrite the rig file's `workspace` / `workspaces`, keeping the rest of the file as written.

        One unnamed entry becomes `workspace: path`; otherwise every entry needs a name and they
        become a `workspaces:` block.
        """
        path = self._rig_path(name)
        rows = [((e.get("name") or "").strip(), (e.get("path") or "").strip().replace("\\", "/")) for e in entries]
        rows = [(n, p) for n, p in rows if p]
        if not rows:
            raise ValueError("add at least one project folder")
        if len(rows) == 1 and not rows[0][0]:
            block = f"workspace: {json.dumps(rows[0][1], ensure_ascii=False)}\n"
        else:
            names = [n for n, _ in rows]
            if not all(names):
                raise ValueError("with several projects, give each one a name (e.g. backend, frontend)")
            if len(set(names)) < len(names):
                raise ValueError("project names must be different")
            block = "workspaces:\n" + "".join(
                f"  {n}: {json.dumps(p, ensure_ascii=False)}\n" for n, p in rows
            )
        text = read_rig_text(path)
        # A syntax error is reported at its line in the file, not in the rewritten text; a repeated
        # `workspace:` key is fine, the rewrite below replaces both.
        check_yaml_syntax(text)
        if crlf(text.encode("utf-8")):
            block = block.replace("\n", "\r\n")  # keep the file's line ends; the patterns below take \r as line content
        # The current setting: a `workspace:` line and/or a `workspaces:` line with its indented entries.
        current = re.compile(r"^workspaces?:[^\n]*\n?(?:[ \t]+[^\n]*\n?)*", re.M)
        m = current.search(text)
        if m:
            new = text[: m.start()] + block + current.sub("", text[m.end():])
        else:
            new = re.sub(r"^(name:[^\n]*\n)", lambda mm: mm.group(1) + block, text, count=1, flags=re.M)
        load_check = parse_yaml(new)
        from rig.spec import Rig

        Rig.model_validate(load_check)  # never write a file rig can't load
        path.write_bytes(new.encode("utf-8"))  # no newline translation: Windows would turn \r\n into \r\r\n

    # --- runs ------------------------------------------------------------------------------------

    def start(self, name: str, task: str, inputs: dict[str, str], dry: bool, use_worktree: bool,
              max_cost: float | None = None, resume: str | None = None, worker: str = "api", auto: int = 0,
              after: Run | None = None, chosen: str | None = None) -> Run:
        """Start a run in the background; with `resume` (`last` or a shift id), continue that
        stopped shift like `rig run --resume`: its task and inputs, always in a worktree.
        `worker` is one of WORKERS. `auto`: how many more runs an agent may choose and start once this
        one ends (_choose_next); it passes the run it follows as `after` and its reason as `chosen`."""
        from rig.claude_code import INSTALL_HELP, find_claude

        if worker not in WORKERS:
            raise ValueError(f"unknown worker {worker!r}; use one of: {', '.join(WORKERS)}")
        if worker == "claude-code" and not dry and not find_claude():
            raise ValueError(INSTALL_HELP)
        if resume and (task.strip() or any(v != "" for v in inputs.values())):
            raise ValueError("resume reuses the old shift's task and inputs; don't send a task or inputs")
        with self._lock:
            if name in self.runs and self.runs[name].status == "running":
                raise ValueError("this setting is already running; stop it or wait for it to finish")
            if not resume and not task.strip():
                raise ValueError("enter a task")
            path = self._rig_path(name)
            rig = load(path)
            missing = [n for n, d in rig.workspace_dirs(path.parent).items() if not d.is_dir()]
            if missing:
                raise ValueError("project folder not found; fix it first" + ("" if missing == ["."] else f": {', '.join(missing)}"))
            if max_cost is not None and max_cost <= 0:
                raise ValueError("the cost limit must be more than 0")
            if not 0 <= auto <= nextup.MAX_AUTO:
                raise ValueError(f"auto must be between 0 and {nextup.MAX_AUTO}")
            if after is None and name in self.choosing and self.choosing[name].active:
                raise ValueError("an agent is choosing the next task; stop it first")
            if not dry:
                problems = publish.check_rig(rig, path.parent)  # before any hand spends money
                if problems:
                    raise ValueError("can't open PRs (publish.pr):\n" + "\n".join(f"- {p}" for p in problems))
            res = None
            if resume:
                try:
                    res = load_resume(path.parent, rig, resume)  # ResumeError is a ValueError: shown as 400
                except GitError as e:
                    raise ValueError(str(e)) from None
                task, inputs, use_worktree = res.task, res.inputs, True
            if not dry and (use_worktree or rig.publish.pr):
                # The worktree is committed only after the shift; make sure git can do it.
                problems = identity_problems(rig.workspace_dirs(path.parent).values())
                if problems:
                    raise ValueError("git can't commit the shift's changes:\n" + "\n".join(f"- {p}" for p in problems))
            rig.resolve_inputs({k: v for k, v in inputs.items() if v != ""})  # raises InputError
            dirs = frozenset(d.resolve().as_posix() for d in rig.workspace_dirs(path.parent).values())
            writes = any({"write_file", "edit_file"} & set(h.tools) for h in [*rig.hands.values(), rig.foreman] if h)
            isolated = dry or not writes or use_worktree or rig.publish.pr
            for other in self.running():
                if other.dirs & dirs and not other.isolated and not isolated:
                    raise ValueError(f"{other.file} is running in the same project folder and both change files there "
                                     "directly; wait for it, or turn on worktree")
            first = next((line.strip() for line in task.splitlines() if line.strip()), "")
            run = Run(file=name, task=task, dry=dry, worker=worker, meter=Meter(max_cost), dirs=dirs, isolated=isolated,
                      auto=auto, chosen=chosen, inputs=dict(inputs), use_worktree=use_worktree,
                      done=(*(after.done if after else ()), res.shift_id if res else first),
                      misses=after.misses if after else 0)
            if after is None:
                self.choosing.pop(name, None)
            self.run = run
            # A daemon thread, so a second Ctrl+C in `rig serve` still quits at once (see shutdown).
            run.thread = threading.Thread(target=self._work, args=(run, path, inputs, use_worktree, res), daemon=True)
            run.thread.start()
            return run

    def _work(self, run: Run, path: Path, inputs: dict[str, str], use_worktree: bool,
              resume: Resume | None = None) -> None:
        from rig.runner import run_shift

        status = "failed"
        try:
            rig = load(path)
            worker = self._worker(run)
            shift = asyncio.run(run_shift(
                rig, run.task, worker, root=path.parent, on_event=run.log, use_worktree=use_worktree,
                inputs={k: v for k, v in inputs.items() if v != ""}, meter=run.meter, on_status=run.status_event,
                resume=resume,
            ))
            run.shift_id = shift.id
            for wt, _ in shift.committed():
                where = f" in {wt.repo}" if len(shift.worktrees) > 1 else ""
                run.log(f"changes are on branch {wt.branch}{where}")
            if not shift.error:  # else the "✗ shift failed" line is already in the log
                status = "done" if shift.ok else "stopped" if run.meter.stop_reason else "incomplete"
        except Exception as e:  # shown in the page; the server keeps running
            run.log(f"✗ {type(e).__name__}: {e}")
        run.misses = 0 if status == "done" else run.misses + 1
        # A stop (by the person or the cost limit) ends the chain too, and so do two misses in a row.
        choosing = Choosing(Meter(run.meter.limit)) if run.auto > 0 and not run.meter.stop_reason else None
        if choosing and run.misses >= 2:
            choosing.active, choosing.note = False, "두 번 연속 끝까지 하지 못해서 이어서 진행을 멈췄습니다"
        if choosing:
            self.choosing[run.file] = choosing  # before the status: the page keeps asking while it's active
        run.status = status
        self.remote.refresh(now=True)
        if choosing and choosing.active:
            self._choose_next(run, path, choosing)

    @staticmethod
    def _worker(run: Run) -> Any:
        from rig.claude_code import ClaudeCodeWorker
        from rig.hand import ClaudeWorker, EchoWorker

        return EchoWorker() if run.dry else ClaudeCodeWorker() if run.worker == "claude-code" else ClaudeWorker()

    def next_run(self, name: str, dry: bool, use_worktree: bool, max_cost: float | None, worker: str, auto: int) -> None:
        """Have an agent pick the next task of a rig file now, and start it with `auto` more to follow."""
        from rig.claude_code import INSTALL_HELP, find_claude

        if worker not in WORKERS:
            raise ValueError(f"unknown worker {worker!r}; use one of: {', '.join(WORKERS)}")
        if worker == "claude-code" and not dry and not find_claude():
            raise ValueError(INSTALL_HELP)
        if max_cost is not None and max_cost <= 0:
            raise ValueError("the cost limit must be more than 0")
        if not 0 <= auto <= nextup.MAX_AUTO:
            raise ValueError(f"auto must be between 0 and {nextup.MAX_AUTO}")
        path = self._rig_path(name)
        load(path)
        with self._lock:
            last = self.runs.get(name)
            if last and last.status == "running" or name in self.choosing and self.choosing[name].active:
                raise ValueError("this setting is already running; stop it or wait for it to finish")
            # Not a run itself: what the first pick follows.
            ask = Run(file=name, task="", dry=dry, status="done", worker=worker, meter=Meter(max_cost), auto=auto + 1,
                      inputs=dict(last.inputs) if last else {}, use_worktree=use_worktree)
            choosing = self.choosing[name] = Choosing(Meter(max_cost))
        threading.Thread(target=self._choose_next, args=(ask, path, choosing), daemon=True).start()

    def candidates(self, run: Run, path: Path, rig: Any) -> tuple[list[nextup.Candidate], str]:
        """What could be run next for a rig, and the last shift's answer: that shift itself when its
        PR's CI failed or it stopped half-way, then the open backlog, without what the chain did."""
        out = []
        answer = ""
        row = next((r for r in self.shifts() if r["rig"] == rig.name and not r["running"]), None)
        if row:
            d = self.shifts_dir / row["id"]
            answer = report.answer_of(d, report.read_summary(d)[0])
            if row["resumable"] and row["resume_file"] == run.file and row["reason"] != "user" and row["id"] not in run.done:
                what = row["title"] or row["task"]
                out.append(nextup.Candidate(
                    f"CI 고치기 ({row['ci_failed']['checks']}): {what}" if row["ci_failed"] else f"멈춘 작업 이어 하기: {what}",
                    resume=row["id"]))
        dirs = rig.workspace_dirs(path.parent)
        hit = todo.find(dirs)
        if hit and not run.dry:
            try:  # a merged PR ticked its item on the remote; see that before listing
                git("fetch", "-q", cwd=hit[1].parent)
            except (GitError, OSError):
                pass
        for item in todo.read(dirs).get("backlog", []):
            task = nextup.todo_task(item["title"])
            if task.splitlines()[0] not in run.done:
                out.append(nextup.Candidate(f"할 일: {item['title']}", task, detail=item["detail"]))
        return out[:12], answer

    def _choose_next(self, run: Run, path: Path, choosing: Choosing) -> None:
        """Pick what follows `run` and start it; how it ended without one goes in `choosing.note`."""
        try:
            rig = load(path)
            candidates, answer = self.candidates(run, path, rig)
            worker = self._worker(run)
            worker.meter = choosing.meter
            pick, reason = asyncio.run(nextup.choose(rig, worker, candidates, answer, run.dry))
            if choosing.meter.stop_reason:
                raise nextup.NoChoice("중지했습니다")
            nxt = self.start(run.file, pick.task if not pick.resume else "", {} if pick.resume else run.inputs, run.dry,
                             run.use_worktree, run.meter.limit, pick.resume, run.worker, run.auto - 1, run, reason or pick.title)
            nxt.log(f"다음 작업으로 고름: {pick.title}")
        except nextup.NoChoice as e:
            choosing.note = "중지했습니다" if choosing.meter.stop_reason else str(e)
        except Exception as e:  # shown in the page; the server keeps running
            choosing.note = f"이어서 진행하지 못했습니다: {e}"
        finally:
            choosing.active = False

    def set_auto(self, name: str, auto: int) -> None:
        """Change how many runs may still follow the one that's going (0: stop after it)."""
        if not 0 <= auto <= nextup.MAX_AUTO:
            raise ValueError(f"auto must be between 0 and {nextup.MAX_AUTO}")
        run = self.runs.get(name)
        if run and run.status == "running":
            run.auto = auto

    def stop(self, file: str | None = None) -> None:
        run = self._run_of(file)
        choosing = self.choosing.get(file or (run.file if run else ""))
        if choosing and choosing.active:
            choosing.meter.stop()
            if not run or run.status != "running":
                return
        if not run or run.status != "running":
            raise ValueError("nothing is running")
        run.auto = 0
        _request_stop(run)

    def shutdown(self, timeout: float | None = None) -> bool:
        """Stop every running shift like the Stop button and wait for their threads, so each one
        commits its worktree and writes shift.json. False if `timeout` seconds pass first."""
        for choosing in self.choosing.values():
            choosing.meter.stop()
        runs = self.running()
        for run in runs:
            run.auto = 0
            _request_stop(run)
        deadline = None if timeout is None else time.monotonic() + timeout
        for run in runs:
            while run.thread and run.thread.is_alive():
                if deadline is not None and time.monotonic() >= deadline:
                    return False
                # Short joins rather than one blocking join(): a Ctrl+C in the main thread gets
                # through between them (on Windows a blocking join() can't be interrupted).
                run.thread.join(0.2 if deadline is None else max(0.0, min(0.2, deadline - time.monotonic())))
        return True

    def _prs(self, summary: dict[str, Any]) -> list[dict[str, Any]]:
        """_prs, with PRs recorded as open shown as they are on GitHub now (PrStates)."""
        prs = _prs(summary)
        self.pr_states.refresh([p["url"] for p in prs if p["state"] == "open"])
        for p in prs:
            if p["state"] == "open":
                p["state"] = self.pr_states.state(p["url"]) or "open"
        return prs

    def run_state(self, since: int, file: str | None = None) -> dict[str, Any]:
        """The run of `file` (default: the last one started), and which other rig files are running."""
        run = self._run_of(file)
        others = [r.file for r in self.running() if r is not run]
        c = self.choosing.get(file or (run.file if run else ""))
        nxt = {"choosing": c.active, "note": c.note} if c else None
        if not run:
            return {"status": "idle", "file": file, "others": others, "next": nxt}
        m = run.meter
        with run.lock:
            return {"status": run.status, "file": run.file, "seq": run.seq, "others": others, "next": nxt, "auto": run.auto, "chosen": run.chosen, "task": run.task, "dry": run.dry, "worker": run.worker,
                    "shift_id": run.shift_id, "lines": run.lines[since:], "total": len(run.lines),
                    "cost": {"spent": usd(m.spent), "limit": usd(m.limit) if m.limit is not None else None,
                             "unpriced": m.unpriced, "stopping": m.stop_reason}}

    # --- history ---------------------------------------------------------------------------------

    @staticmethod
    def _chosen(shift_dir: Path) -> str:
        try:
            return (shift_dir / CHOSEN).read_text(encoding="utf-8", errors="replace")[:1000]
        except OSError:
            return ""

    def answer(self, shift_id: str) -> dict[str, Any]:
        """The shift as a conversation turn: the whole request and what it answered."""
        d = self._shift_dir(shift_id)
        s, _ = report.read_summary(d)
        return {"task": str(s.get("task") or "").strip(), "answer": report.answer_of(d, s)}

    def history(self) -> list[dict[str, Any]]:
        """This PC's shifts and, when it's set up, the other PCs' (summaries only), newest first."""
        self.remote.refresh()
        others = [self._remote_row(r) for r in (self.remote.rows if remote.enabled() else [])]
        return sorted([*self.shifts(), *others], key=lambda r: r["id"], reverse=True)

    def _remote_row(self, r: dict[str, Any]) -> dict[str, Any]:
        """Another PC's shift in the shape of a `shifts` row, without what only that PC has."""
        urls = [m for m in (remote.PR_URL.fullmatch(str(u)) for u in r.get("prUrls") or []) if m]
        cost = r.get("costUsd")
        return {
            "id": str(r["shiftId"]), "rig": str(r.get("rig") or ""), "ok": r.get("status") == "ok",
            "task": str(r.get("task") or ""), "title": str(r.get("title") or ""),
            "cost": usd(cost) if isinstance(cost, (int, float)) else "", "findings": 0, "running": False,
            "status": str(r.get("status") or ""), "reason": None, "log": False,
            "prs": self._prs({"prs": [{"url": m.group(0), "number": int(m.group(1))} for m in urls]}),
            "ci_failed": None, "workspaces": [], "resumable": False, "resume_file": None,
            "resume_problem": None, "resume_task": "", "chosen": "", "machine": str(r["machine"]),
        }

    def sync_state(self) -> dict[str, Any]:
        """Whether the shared history is on, this PC's name in it, and what went wrong last."""
        on = remote.enabled()
        return {"enabled": on, "machine": remote.machine() if on else None, "error": self.remote.error if on else None}

    def shifts(self) -> list[dict[str, Any]]:
        if not self.shifts_dir.is_dir():
            return []
        out = []
        to_resume: list[tuple[dict[str, Any], Any]] = []  # resumable rows and their shift.json `rig`
        for d in sorted(self.shifts_dir.iterdir(), reverse=True):
            if not d.is_dir():
                continue
            s, unreadable = report.read_summary(d)  # a broken shift.json reads as {}: ok None, not a success
            info = live(d)  # started here or by `rig run` in a terminal
            running = bool(info) or any(r.shift_id == d.name for r in self.running())
            if not running and not s and unreadable is None:
                # No shift.json and nobody running it: the process was killed (the page or its
                # terminal closed mid-run) before it could record anything. Say so, with what it was doing.
                info = recorded_start(d)
                if info:
                    s = {"error": KILLED}
            status = report.status(s, running, unreadable is not None)
            task = (s.get("task") or (info or {}).get("task") or "").strip().splitlines()
            findings = s.get("findings")
            if not isinstance(findings, int):  # older shift.json: count from the outputs
                findings = sum(len(h["findings"] or []) for h in report.collect(d)["hands"]) if s else 0
            prs = self._prs(s)
            resumable = (not running and status in ("error", "stopped", "incomplete")
                         and bool(report.committed_worktrees(s)))
            # A shift that finished ok but whose PR was left open because CI failed: it can be continued
            # to fix the checks (load_resume tells the hands which ones), unless the PR has since been
            # merged or closed on GitHub (by hand, or by a later shift).
            ci_failed = None
            failed = ci_failed_pr(s) if status == "ok" and not running else None
            if failed and next((p["state"] for p in prs if p["url"] == failed.get("url")), "open") == "open":
                ci_failed = {"checks": failed["note"][len(CI_FAILED):], "number": failed.get("number")}
                resumable = bool(report.committed_worktrees(s))
            out.append({
                "id": d.name, "rig": s.get("rig") or (info or {}).get("rig", ""), "ok": s.get("ok"),
                "task": task[0] if task else "",
                "title": report.title_of(d, s) or "", "chosen": self._chosen(d),
                "cost": usd(s["totals"].get("cost_usd")) if "totals" in s else "", "findings": findings,
                "running": running, "status": status, "reason": report.status_reason(status, s, unreadable),
                "log": (d / PROGRESS_LOG).exists(),
                "prs": prs, "ci_failed": ci_failed,
                "workspaces": _workspaces(s) or _workspaces(info or {}),
                "resumable": resumable, "resume_file": None, "resume_problem": None,
                "resume_task": (s.get("task") or "").strip() if resumable else "",
            })
            if resumable:
                to_resume.append((out[-1], s.get("rig")))
        # The rig file to resume with: the one with the shift's rig name. rigs() loads every rig
        # file and the page polls this every 5s, so only when some row needs it.
        if to_resume:
            names = [(r["file"], r.get("name")) for r in self.rigs() if "error" not in r]
            for row, rig_name in to_resume:
                files = [f for f, n in names if n == rig_name]
                if len(files) == 1:
                    row["resume_file"] = files[0]
                else:
                    row["resume_problem"] = "many_rigs" if files else "no_rig"
        return out

    # --- folder picker -----------------------------------------------------------------------

    def dirs(self, path: str) -> dict[str, Any]:
        """Subfolders of `path` (default: the home folder) for the page's folder picker.

        Only names are listed, and only to this machine's own browser (the server answers
        localhost only). Hidden folders (starting with ".") are left out.
        """
        start = Path(path).expanduser() if path.strip() else Path.home()
        if not start.is_absolute():
            start = self.root / start
        try:
            here = start.resolve()
            if not here.is_dir():
                raise ValueError(f"not a folder: {path}")
            names = sorted((c.name for c in here.iterdir() if not c.name.startswith(".") and _is_dir(c)),
                           key=str.lower)
        except PermissionError as e:
            raise ValueError(f"can't open {path}: permission denied") from e
        except OSError as e:
            raise ValueError(f"can't open {path}: {e.strerror or e}") from e
        parent = here.parent if here.parent != here else None
        return {"path": here.as_posix(), "parent": parent.as_posix() if parent else None,
                "dirs": names[:DIR_LIMIT], "more": len(names) > DIR_LIMIT, "roots": _roots()}

    def _shift_dir(self, shift_id: str) -> Path:
        d = (self.shifts_dir / shift_id).resolve()
        if d.parent != self.shifts_dir.resolve() or not d.is_dir():
            raise ValueError(f"no shift {shift_id}")
        return d

    def shift_log(self, shift_id: str, since: int) -> dict[str, Any]:
        """A shift's progress lines from `since` on, and whether it's still running."""
        d = self._shift_dir(shift_id)
        p = d / PROGRESS_LOG
        text = p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
        lines = text.splitlines()
        if text and not text.endswith("\n"):
            lines.pop()  # half-written; it comes with the next poll
        running = bool(live(d))
        summary, unreadable = report.read_summary(d)
        ok = None if running else summary.get("ok")
        status = report.status(summary, running, unreadable is not None)
        return {"lines": lines[since:], "total": len(lines), "running": running, "ok": ok, "prs": self._prs(summary),
                "status": status, "reason": report.status_reason(status, summary, unreadable)}

    def report_html(self, shift_id: str) -> str:
        return report.render(report.collect(self._shift_dir(shift_id)),
                             fix_link=lambda i: f"/?fix={quote(shift_id)}&n={i}")

    # --- fixing a finding ------------------------------------------------------------------------

    def finding(self, shift_id: str, n: int) -> dict[str, Any]:
        """A fix task for finding n of a shift, plus the project folders that review looked at."""
        data = report.collect(self._shift_dir(shift_id))
        if not 0 <= n < len(data["findings"]):
            raise ValueError(f"no finding {n} in shift {shift_id}")
        task = report.fix_task(data["findings"][n])
        recorded = _workspaces(data["summary"])
        if recorded:
            return {"task": task, "workspaces": [{"name": w["name"], "path": w["dir"], "dir": w["dir"]} for w in recorded],
                    "ambiguous": False}
        # Older shift.json without `workspaces`: guess from the rig files with that name.
        matches = [r for r in self.rigs() if "error" not in r and r.get("name") == data["summary"].get("rig")]
        if not matches:
            return {"task": task, "workspaces": None, "ambiguous": False}
        folders = [{(w["name"], w["dir"]) for w in r["workspaces"]} for r in matches]
        if any(f != folders[0] for f in folders[1:]):
            return {"task": task, "workspaces": None, "ambiguous": True}
        return {"task": task, "workspaces": [{"name": w["name"], "path": w["path"], "dir": w["dir"]}
                                             for w in matches[0]["workspaces"]], "ambiguous": False}

    def todo(self, name: str) -> dict[str, Any]:
        """The open backlog of the TODO.md in the rig's project folder(s), for the page's 할 일 list."""
        path = self._rig_path(name)
        try:
            rig = load(path)
        except (ValidationError, yaml.YAMLError, RigFileError):
            return {"found": False}
        return todo.read(rig.workspace_dirs(path.parent))

    def create_rig(self, title: str, kind: str, workspaces: list[dict[str, str]]) -> str:
        """Write a new rig file from a bundled template (KINDS), named after `title` and pointed
        at `workspaces`; returns its file name. Nothing is left behind if any step fails."""
        title = " ".join(title.split())
        if not title:
            raise ValueError("enter a name for the setting")
        if len(title) > 60:
            raise ValueError("the name is too long (60 characters at most)")
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}; use one of: {', '.join(KINDS)}")
        # Looked up by comparison, so the template file name is one of KINDS' own values.
        template, publish_mode, description = next(
            (t, m, KIND_DESCRIPTIONS[k]) for k, (t, m) in KINDS.items() if k == kind)
        # Numbered, not named after the title: what the user typed never becomes a path. The
        # page shows the rig's name (the title) anyway.
        n = 1
        while (self.root / f"rig-{n}.rig.yaml").exists():
            n += 1
        path = self.root / f"rig-{n}.rig.yaml"
        text = resources.files("rig").joinpath(template).read_bytes().decode("utf-8")
        text = re.sub(r"^name:[^\n]*", lambda m: f"name: {json.dumps(title, ensure_ascii=False)}", text, count=1, flags=re.M)
        text = re.sub(r"^description:[^\n]*", lambda m: f"description: {json.dumps(description, ensure_ascii=False)}",
                      text, count=1, flags=re.M)
        path.write_bytes(text.encode("utf-8"))  # as shipped, no newline translation
        try:
            self.set_workspaces(path.name, workspaces)
            if publish_mode != "branch":
                self.set_publish(path.name, publish_mode)
        except (ValueError, ValidationError):
            path.unlink()
            raise
        return path.name

    def set_rules(self, name: str, source: str, repo: str = "", ref: str = "") -> dict[str, Any]:
        """Set where the rig's working rules come from (rig.rules): "" (none), home, project or git.
        A git source is fetched now and pinned to the commit fetched, so hands later read what was
        shown here. Writes a `rules:` block (dropping the older `project_rules:` line), keeping the
        rest of the file as written."""
        if source not in ("", *rules.SOURCES):
            raise ValueError(f"unknown rules source {source!r}")
        path = self._rig_path(name)
        settings: dict[str, str] = {"from": source} if source else {}
        if source == "git":
            repo, ref = repo.strip(), ref.strip()
            rules.check_repo(repo, ref or None)  # RulesError is a ValueError: shown as 400
            settings.update({"repo": repo, **({"ref": ref} if ref else {}),
                             "commit": rules.fetch(path.parent, repo, ref or None)})
        text = read_rig_text(path)
        check_yaml_syntax(text)
        eol = "\r\n" if crlf(text.encode("utf-8")) else "\n"
        block = ("rules:" + eol + "".join(f"  {k}: {json.dumps(v)}{eol}" for k, v in settings.items())) if settings else ""
        old = re.compile(r"^(?:rules:[^\n]*\n?(?:[ \t]+[^\n]*\n?)*|project_rules:[^\n]*\n?)", re.M)
        stripped = old.sub("", text)
        # After `name:` (or at the top), so it reads with the rig's other top-level settings.
        m = re.search(r"^name:[^\n]*\n", stripped, re.M)
        at = m.end() if m else 0
        new = stripped[:at] + block + stripped[at:]
        from rig.spec import Rig

        Rig.model_validate(parse_yaml(new))  # never write a file rig can't load
        # `path` is one of rig_files(), the folder's own listing (see _rig_path), not built from the request.
        path.write_bytes(new.encode("utf-8"))  # NOSONAR
        return {"ok": True, "commit": settings.get("commit")}

    def rules_text(self, name: str) -> dict[str, Any]:
        """What hands would get from the rig's rules source, to read before relying on it."""
        path = self._rig_path(name)
        rig = load(path)
        if not rig.rules:
            return {"text": ""}
        folders = rules.folders(rig.rules, rig.workspace_dirs(path.parent), path.parent)
        return {"text": rules.preamble(folders, rules.describe(rig.rules))}

    def delete_rig(self, name: str) -> str:
        """Take a rig file off the page: moved to .rig/deleted/, not deleted, so it can be put back."""
        path = self._rig_path(name)
        if any(r.file == path.name for r in self.running()):
            raise ValueError("this setting is running; stop it first")
        trash = self.root / ".rig" / "deleted"
        trash.mkdir(parents=True, exist_ok=True)
        dest = trash / f"{time.strftime('%Y%m%d-%H%M%S')}-{path.name}"
        # `path` is one of rig_files() (see _rig_path); dest is under .rig/deleted with that same name.
        path.replace(dest)  # NOSONAR
        return dest.relative_to(self.root).as_posix()

    def set_publish(self, name: str, mode: str) -> None:
        """What happens to a code-changing rig's result (PUBLISH_MODES): left on a branch, a PR,
        or a PR merged once the approver approves and CI passes. Other `publish` keys are kept."""
        if mode not in PUBLISH_MODES:
            raise ValueError(f"unknown mode {mode!r}; use one of: {', '.join(PUBLISH_MODES)}")
        path = self._rig_path(name)
        rig = load(path)
        if not _writes(rig):
            raise ValueError("this setting only reads files; there is nothing to publish")
        text = read_rig_text(path)
        check_yaml_syntax(text)
        current = (parse_yaml(text) or {}).get("publish") or {}
        settings = dict(current) if isinstance(current, dict) else {}
        settings["pr"] = mode != "branch"
        settings["auto_merge"] = mode == "merge"
        if mode == "merge" and not settings.get("approver"):
            approver = _approver(rig)
            if not approver:
                raise ValueError("automatic merging needs a hand that reviews the change (e.g. reviewer); "
                                 "this setting has none")
            settings["approver"] = approver
        if mode == "branch":
            settings = {k: v for k, v in settings.items() if k not in ("pr", "auto_merge")}
        block = ("publish:\n" + "".join(f"  {k}: {json.dumps(v, ensure_ascii=False)}\n" for k, v in settings.items())
                 if settings else "")
        eol = "\r\n" if crlf(text.encode("utf-8")) else "\n"
        block = block.replace("\n", eol)
        current_block = re.compile(r"^publish:[^\n]*\n?(?:[ \t]+[^\n]*\n?|[ \t]*\r?\n)*", re.M)
        m = current_block.search(text)
        if m:
            new = text[: m.start()] + block + text[m.end():]
        else:
            new = text + ("" if text.endswith("\n") or not block else eol) + block
        from rig.spec import Rig

        Rig.model_validate(parse_yaml(new))  # never write a file rig can't load
        # `path` is one of rig_files(), the folder's own listing (see _rig_path), not built from the request.
        path.write_bytes(new.encode("utf-8"))  # NOSONAR

    def init_fix(self, workspaces: list[dict[str, str]]) -> str:
        """Write fix.rig.yaml from the fix template, pointed at `workspaces`."""
        path = self.root / "fix.rig.yaml"
        if path.exists():
            raise ValueError("fix.rig.yaml already exists")
        path.write_bytes(resources.files("rig").joinpath("template-fix.yaml").read_bytes())  # as shipped, no newline translation
        try:
            self.set_workspaces(path.name, workspaces)
        except (ValueError, ValidationError):
            path.unlink()
            raise
        return path.name


# New settings from the page: kind -> (bundled template, what happens to the result).
KINDS = {
    "review": ("template-review.yaml", "branch"),   # read-only: reviews and reports, changes nothing
    "edit": ("template-foreman.yaml", "branch"),    # changes code; the result stays on a branch / in place
    "merge": ("template-foreman.yaml", "merge"),    # changes code, opens a PR and merges it when approved
}
KIND_DESCRIPTIONS = {
    "review": "프로젝트를 읽고 버그·보안·DB 문제를 리뷰합니다. 파일은 바꾸지 않습니다.",
    "edit": "foreman이 계획하고 coder가 고치고 reviewer가 검토합니다.",
    "merge": "foreman이 계획하고 coder가 고치고 reviewer가 검토한 뒤, PR을 열어 승인과 CI 통과 시 병합합니다.",
}
PUBLISH_MODES = ("branch", "pr", "merge")


def _writes(rig: Any) -> bool:
    return any({"write_file", "edit_file"} & set(h.tools) for h in [*rig.hands.values(), rig.foreman] if h)


def _approver(rig: Any) -> str | None:
    """The hand that should approve a PR before it's merged: one the foreman must call, else a
    read-only hand called like a reviewer."""
    if rig.foreman and rig.foreman.require:
        return rig.foreman.require[0]
    for name in ("reviewer", "checker", "review"):
        if name in rig.hands:
            return name
    return None


# The page's icon: a foreman joined to two hands (src/rig/favicon.svg, and .ico for older browsers).
ICONS = {"/favicon.ico": ("favicon.ico", "image/x-icon"), "/favicon.svg": ("favicon.svg", "image/svg+xml")}


def _workspaces(summary: dict[str, Any]) -> list[dict[str, str]]:
    """The project folders a shift worked on (shift.json / running.json `workspaces`); [] for older shifts."""
    recorded = summary.get("workspaces")
    if not isinstance(recorded, list):
        return []
    return [{"name": w.get("name") if isinstance(w.get("name"), str) else "", "dir": w["dir"]}
            for w in recorded if isinstance(w, dict) and isinstance(w.get("dir"), str)]


DIR_LIMIT = 500


def _is_dir(p: Path) -> bool:
    try:
        return p.is_dir()
    except OSError:
        return False


def _roots() -> list[str]:
    """Drive letters on Windows ("C:/", "D:/", ...); "/" elsewhere."""
    if os.name != "nt":
        return ["/"]
    import string

    return [f"{c}:/" for c in string.ascii_uppercase if os.path.isdir(f"{c}:/")]


def _prs(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """The shift's pull requests from shift.json: number, url and merged / closed / open."""
    out = []
    for pr in summary.get("prs") or []:
        # Only a PR link: it's shown as a link and passed to `gh pr view`.
        if isinstance(pr, dict) and isinstance(pr.get("url"), str) and PR_URL.fullmatch(pr["url"]):
            state = "merged" if pr.get("merged") else "closed" if pr.get("closed") else "open"
            out.append({"number": pr.get("number"), "url": pr["url"], "state": state})
    return out


def make_handler(app: App) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:  # keep the terminal for rig's own output
            pass

        def _local(self) -> bool:
            # Rejecting other Host names blocks DNS-rebinding pages from reaching the server.
            host = self.headers.get("Host") or ""
            if not host.endswith("]"):  # strip the port, but not from a bare "[::1]"
                host = host.rsplit(":", 1)[0]
            return host in LOCAL_HOSTS

        def _send(self, code: int, body: str | bytes, ctype: str = "application/json; charset=utf-8") -> None:
            # errors="replace": a lone surrogate in a log line or task becomes "?" instead of breaking the response.
            data = body.encode("utf-8", errors="replace") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _json(self, code: int, obj: Any) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False))

        def do_GET(self) -> None:
            if not self._local():
                return self._send(403, "forbidden", "text/plain")
            url = urlparse(self.path)
            try:
                if url.path == "/":
                    return self._send(200, PAGE, "text/html; charset=utf-8")
                if url.path in ICONS:
                    name, ctype = ICONS[url.path]
                    return self._send(200, resources.files("rig").joinpath(name).read_bytes(), ctype)
                if url.path == "/api/dirs":
                    return self._json(200, app.dirs(parse_qs(url.query).get("path", [""])[0]))
                if url.path == "/api/workers":
                    from rig.claude_code import find_claude

                    return self._json(200, {"claude_code": find_claude() is not None})
                if url.path == "/api/rules":
                    return self._json(200, app.rules_text(parse_qs(url.query).get("file", [""])[0]))
                if url.path == "/api/todo":
                    return self._json(200, app.todo(parse_qs(url.query).get("file", [""])[0]))
                if url.path == "/api/rigs":
                    return self._json(200, app.rigs())
                if url.path == "/api/run":
                    q = parse_qs(url.query)
                    return self._json(200, app.run_state(int(q.get("since", ["0"])[0]), q.get("file", [""])[0] or None))
                if url.path == "/api/shifts":
                    return self._json(200, app.history())
                if url.path == "/api/sync":
                    return self._json(200, app.sync_state())
                if url.path == "/api/finding":
                    q = parse_qs(url.query)
                    return self._json(200, app.finding(q.get("shift", [""])[0], int(q.get("n", ["-1"])[0])))
                m = re.fullmatch(r"/shifts/([^/]+)/answer", url.path)
                if m:
                    return self._json(200, app.answer(unquote(m.group(1))))
                m = re.fullmatch(r"/shifts/([^/]+)/log", url.path)
                if m:
                    since = int(parse_qs(url.query).get("since", ["0"])[0])
                    return self._json(200, app.shift_log(unquote(m.group(1)), since))
                m = re.fullmatch(r"/shifts/([^/]+)/report", url.path)
                if m:
                    return self._send(200, app.report_html(unquote(m.group(1))), "text/html; charset=utf-8")
            except ValueError as e:
                return self._json(404, {"error": str(e)})
            self._send(404, "not found", "text/plain")

        def do_POST(self) -> None:
            if not self._local() or self.headers.get("X-Rig") != "1":
                return self._send(403, "forbidden", "text/plain")
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(length, 1_000_000)) or b"{}")
                if self.path == "/api/workspaces":
                    app.set_workspaces(body["file"], body["workspaces"])
                    return self._json(200, {"ok": True})
                if self.path == "/api/stop":
                    app.stop(body.get("file") or None)
                    return self._json(200, {"ok": True})
                if self.path == "/api/rig":
                    return self._json(200, {"file": app.create_rig(body.get("title") or "", body.get("kind") or "",
                                                                   body.get("workspaces") or [])})
                if self.path == "/api/next":
                    limit = body.get("max_cost")
                    app.next_run(body["file"], bool(body.get("dry")), bool(body.get("worktree")),
                                 float(limit) if limit not in (None, "") else None, body.get("worker") or "api",
                                 int(body.get("auto") or 0))
                    return self._json(200, {"ok": True})
                if self.path == "/api/auto":
                    app.set_auto(body["file"], int(body.get("auto") or 0))
                    return self._json(200, {"ok": True})
                if self.path == "/api/rules":
                    return self._json(200, app.set_rules(body["file"], body.get("from") or "",
                                                         body.get("repo") or "", body.get("ref") or ""))
                if self.path == "/api/delete-rig":
                    return self._json(200, {"moved_to": app.delete_rig(body["file"])})
                if self.path == "/api/publish":
                    app.set_publish(body["file"], body.get("mode") or "")
                    return self._json(200, {"ok": True})
                if self.path == "/api/init-fix":
                    return self._json(200, {"file": app.init_fix(body["workspaces"])})
                if self.path == "/api/run":
                    limit = body.get("max_cost")
                    run = app.start(body["file"], body.get("task", ""), body.get("inputs") or {},
                                    bool(body.get("dry")), bool(body.get("worktree")),
                                    float(limit) if limit not in (None, "") else None, body.get("resume") or None,
                                    worker=body.get("worker") or "api", auto=int(body.get("auto") or 0))
                    return self._json(200, {"ok": True, "file": run.file})
            except (ValueError, KeyError, InputError, ValidationError, yaml.YAMLError) as e:
                return self._json(400, {"error": str(e)})
            self._send(404, "not found", "text/plain")

    return Handler


class _Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second server bind a port that's already listening, and requests
    # then go to either one; take the port exclusively there instead. On POSIX SO_REUSEADDR doesn't allow
    # two listeners and lets rig serve restart right after a stop, so keep the default.
    if os.name == "nt":
        allow_reuse_address = False

        def server_bind(self) -> None:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            # Plain HTTP on 127.0.0.1 only (see serve()); nothing leaves the machine.
            super().server_bind()  # NOSONAR


def _bind_error(port: int, e: OSError) -> str:
    # Windows: 10048 is WSAEADDRINUSE; with SO_EXCLUSIVEADDRUSE a taken port can also give 10013 (WSAEACCES),
    # but 10013 also comes for ports reserved by Hyper-V/WSL/Docker, so that one says both.
    suggest = 8000 if port == 65535 else port + 1
    winerror = getattr(e, "winerror", None)
    if e.errno == errno.EADDRINUSE or winerror == 10048:
        return (f"rig: port {port} is already in use (another `rig serve`? stop it or use "
                f"`rig serve --port {suggest}`)")
    if winerror == 10013:
        return (f"rig: port {port} is in use or reserved by Windows (another `rig serve`? stop it or use "
                f"`rig serve --port {suggest}`; to see reserved ports: "
                f"`netsh interface ipv4 show excludedportrange protocol=tcp`)")
    return f"rig: can't listen on port {port}: {e.strerror or e} (try another port, e.g. `rig serve --port 8000`)"


def serve(root: Path, port: int = 8000, open_browser: bool = True) -> None:
    app = App(root)
    try:
        server = _Server(("127.0.0.1", port), make_handler(app))
    except OSError as e:
        sys.exit(_bind_error(port, e))
    # Plain HTTP on purpose: the server only listens on 127.0.0.1 and this is the address the browser opens.
    url = f"http://localhost:{server.server_address[1]}/"  # NOSONAR
    print(f"rig serve → {url}  (folder {app.root}; Ctrl+C to stop)")
    if open_browser:
        import webbrowser

        webbrowser.open(url)
    try:
        # Plain HTTP on purpose: the server only listens on loopback, where there's no network to
        # protect and no certificate to serve HTTPS with.
        server.serve_forever()  # NOSONAR
    except KeyboardInterrupt:
        try:
            _shutdown(app)
        except KeyboardInterrupt:  # the second Ctrl+C: quit now, the shift threads die with the process
            print("rig serve: quit without waiting; unfinished shifts may lack their final commit", flush=True)
    finally:
        server.server_close()


def _request_stop(run: Run) -> None:
    if not run.meter.stop_reason:
        run.meter.stop()
        run.log("■ stop requested; hands finish the request they're on, then stop")


def _shutdown(app: App, out=print) -> None:
    """After Ctrl+C: stop the running shifts and wait for them to save their work, saying so
    (nothing when none is running). A KeyboardInterrupt while waiting is left to the caller."""
    runs = app.running()
    if not runs:
        return
    names = ", ".join(f"{r.file} {r.shift_id}" if r.shift_id else r.file for r in runs)
    out(f"rig serve: stopping {len(runs)} running {'shift' if len(runs) == 1 else 'shifts'} ({names}): "
        "hands finish their current request first; Ctrl+C again to quit now", flush=True)
    app.shutdown(None)
    ids = [r.shift_id for r in runs if r.status == "stopped" and r.shift_id]
    if ids:
        out(f"rig serve: stopped {', '.join(ids)}: continue with `rig run --resume <id>` "
            "or the page's \"이어 하기\" button", flush=True)


PAGE = r"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>rig</title>
<script>try { const s = localStorage.getItem('rig.skin'); if (s) document.documentElement.dataset.skin = s; } catch (e) {}</script>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="icon" href="/favicon.ico" sizes="any">
<style>
:root{--bg:#f6f7f5;--surface:#fff;--fg:#1c2420;--muted:#5f6a64;--line:#dde2dc;--accent:#2e6b5a;--accent-fg:#fff;--soft:#e2eee9;
--ok:#2e6b5a;--warn:#a06b0b;--bad:#b3401c;--code:#eef0ec;
--font:"Segoe UI","Apple SD Gothic Neo","Malgun Gothic",system-ui,sans-serif;--mono:Consolas,"SFMono-Regular",ui-monospace,monospace;color-scheme:light}
@media (prefers-color-scheme:dark){:root{--bg:#131815;--surface:#1a201d;--fg:#e3e8e4;--muted:#9aa69f;--line:#2c3530;--accent:#7cc2ab;--accent-fg:#10201a;
--soft:#1f2f29;--ok:#7cc2ab;--warn:#e6c068;--bad:#f29a6e;--code:#222924;color-scheme:dark}}
/* 터미널 skin: black with phosphor-green text, chosen at the top right (data-skin on <html>). */
:root[data-skin=terminal]{--bg:#000;--surface:#030803;--fg:#3dff6e;--muted:#22b04b;--line:#124a22;--accent:#39ff14;--accent-fg:#000;
--soft:#0b2a12;--ok:#39ff14;--warn:#ffd23f;--bad:#ff5f5f;--code:#08170b;--font:var(--mono);color-scheme:dark}
:root[data-skin=terminal] body{text-shadow:0 0 4px rgba(57,255,20,.35)}
:root[data-skin=terminal] .panel,:root[data-skin=terminal] .todo-item{box-shadow:0 0 0 1px rgba(57,255,20,.08),0 0 14px rgba(57,255,20,.06)}
:root[data-skin=terminal] input,:root[data-skin=terminal] textarea,:root[data-skin=terminal] select{background:#000;color:var(--fg);border-color:var(--line)}
:root[data-skin=terminal] button.primary{text-shadow:none}
.skin{margin-left:auto;font-size:13px;color:var(--muted);display:inline-flex;align-items:center;gap:6px}
.skin select{font:inherit;padding:3px 6px;border-radius:6px;border:1px solid var(--line);background:var(--surface);color:var(--fg)}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.6 var(--font);padding:20px 16px}
main{max-width:900px;margin:0 auto;display:grid;gap:14px}
h1{font-size:22px;margin:0}h2{font-size:16px;margin:0 0 10px}
.muted{color:var(--muted)}.small{font-size:13px}
a{color:var(--accent)}
code{font-family:var(--mono);font-size:.9em;background:var(--code);padding:1px 4px;border-radius:3px}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
.chip{padding:4px 12px!important;border-radius:999px!important;max-width:280px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
dialog.sheet{border:1px solid var(--line);border-radius:10px;background:var(--surface);color:var(--fg);padding:0;width:min(620px,calc(100vw - 24px));max-height:calc(100dvh - 32px);overflow:auto}
dialog.sheet.wide{width:min(1080px,calc(100vw - 24px))}
dialog.sheet::backdrop{background:rgba(0,0,0,.4)}
.sheet-body{padding:18px 20px;display:grid;gap:12px;min-width:0}
.sheet-head{justify-content:space-between}.sheet-head h2{margin:0}.sheet-x{justify-self:end;align-self:start;margin-bottom:-50px;z-index:1}
.panel.chat{display:flex;flex-direction:column;height:calc(100dvh - 100px);min-height:460px;padding:0;gap:0}
.messages{flex:1;min-height:0;overflow:auto;padding:18px 20px;display:flex;flex-direction:column;gap:14px}
#chat-more{align-self:center;font-size:13px;padding:4px 14px}#chat-more[hidden]{display:none}
.turns{display:flex;flex-direction:column;gap:12px}.turns[hidden],.turns:empty{display:none}
.msg{max-width:min(720px,88%);padding:10px 14px;border-radius:14px;display:grid;gap:6px;overflow-wrap:anywhere;min-width:0}
.msg.me{align-self:flex-end;background:var(--accent);color:var(--accent-fg);border-bottom-right-radius:4px;white-space:pre-wrap;text-shadow:none}
.msg.me .by{font-size:12px;opacity:.85}
.msg.them{align-self:flex-start;background:var(--bg);border:1px solid var(--line);border-bottom-left-radius:4px}
.msg .meta{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums}
.msg details>summary{cursor:pointer;color:var(--muted)}
.clamp{max-height:240px;overflow:hidden;mask-image:linear-gradient(#000 75%,transparent)}
.rich{display:grid;gap:6px;font-size:14px}.rich p,.rich ul,.rich pre{margin:0}.rich ul{padding-left:20px}
.link-btn{all:unset;color:var(--accent);text-decoration:underline;cursor:pointer;font-size:13px;justify-self:start}
.link-btn:focus-visible{outline:2px solid var(--accent)}
.steps{list-style:none;margin:0;padding:0;display:grid;gap:4px;font-size:14px}.steps:empty,#live-now:empty{display:none}
.steps b{font-weight:650;color:var(--accent)}.steps .bad{color:var(--bad)}#live-now{margin:0;font-family:var(--mono);font-size:12.5px}
.picks{display:flex;flex-direction:column;gap:6px;align-items:flex-start}
.picks button{text-align:left;font-size:13px}
.composer{flex:none;max-height:60%;overflow:auto;border-top:1px solid var(--line);padding:12px 20px 14px;display:grid;gap:8px}
.send{display:flex;gap:8px;align-items:flex-end}.send textarea{flex:1;min-height:52px;max-height:200px}
.auto label{display:inline-flex;gap:5px;align-items:center}#auto-n{width:58px;padding:2px 6px}
#run-opts>summary{cursor:pointer}#run-opts[open]{display:grid;gap:8px}#run-error:empty{display:none}
@media (max-width:620px){body{padding:12px 8px}.msg{max-width:95%}.composer,.messages{padding-left:12px;padding-right:12px}}
.panel{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:18px 20px;display:grid;gap:12px;min-width:0}
.rigs{display:grid;gap:8px}
.rig{border:1px solid var(--line);border-radius:8px;padding:12px 14px;cursor:pointer;display:grid;gap:4px;background:var(--surface);text-align:left;font:inherit;color:inherit}
.rig[aria-pressed=true]{border-color:var(--accent);box-shadow:0 0 0 1px var(--accent)}
.rig b{font-size:15px}.stages{font-family:var(--mono);font-size:12px;color:var(--muted)}
.rig-warn{color:var(--warn);overflow-wrap:anywhere}
.tag{display:inline-block;font-size:11px;padding:0 7px;border-radius:999px;border:1px solid currentColor;margin-left:6px;vertical-align:1px}
.tag.read{color:var(--ok)}.tag.write{color:var(--warn)}
.ws-rows{display:grid;gap:6px}
.ws-row{display:grid;grid-template-columns:110px minmax(0,1fr) auto 22px 30px;gap:6px;align-items:center}
.pick-btn{font:inherit;font-size:13px;border:1px solid var(--accent);background:transparent;color:var(--accent);border-radius:6px;height:32px;padding:0 10px;cursor:pointer;white-space:nowrap}
dialog#picker{border:1px solid var(--line);border-radius:8px;background:var(--surface);color:var(--fg);padding:18px 20px;width:min(560px,calc(100vw - 32px))}
dialog#picker::backdrop{background:rgba(0,0,0,.35)}
#pick-path{font-family:var(--mono);font-size:13px;word-break:break-all;background:var(--code);border-radius:6px;padding:6px 8px;margin:0}
#pick-list{list-style:none;margin:0;padding:0;max-height:320px;overflow:auto;border:1px solid var(--line);border-radius:6px}
#pick-list button{all:unset;box-sizing:border-box;display:block;width:100%;padding:7px 10px;cursor:pointer;font-size:14px}
#pick-list button:hover,#pick-list button:focus-visible{background:var(--soft)}
#pick-list li+li{border-top:1px solid var(--line)}
.picker-body{display:grid;gap:10px}
#pick-error:empty{display:none}
.ws-row .mark{text-align:center}
.icon-btn{font:inherit;border:1px solid var(--line);background:transparent;color:var(--muted);border-radius:6px;height:32px;cursor:pointer}
#ws-box{display:grid;gap:8px}#ws-box[hidden]{display:none}
p.field{margin:0}
.status-ok{color:var(--ok)}.status-bad{color:var(--bad)}
label.field{display:grid;gap:4px;font-size:13px;color:var(--muted)}
input[type=text],input[type=number],textarea{font:inherit;font-size:14px;color:var(--fg);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:7px 10px;width:100%}
textarea{min-height:96px;resize:vertical}
.opts{display:flex;flex-wrap:wrap;gap:6px 18px;font-size:14px}
button.primary,button.secondary{font:inherit;font-size:14px;border-radius:6px;padding:7px 16px;cursor:pointer;border:1px solid var(--accent)}
button.primary{background:var(--accent);color:var(--accent-fg);font-weight:600}
button.secondary{background:transparent;color:var(--accent)}
button:disabled{opacity:.5;cursor:not-allowed}
#others[hidden]{display:none}#rules-git[hidden],#rules-preview[hidden]{display:none}
#rules-repo{flex:1;min-width:140px}#rules-ref{width:150px}#rules-text{max-height:260px;white-space:pre-wrap}
#rig-delete{justify-self:start;font-size:13px}
.rules-box{display:grid;gap:4px;border:1px solid var(--line);border-radius:8px;padding:10px 12px}
.rules-box .field{margin:0}.rules-files{margin:0;padding:0;list-style:none;display:grid;gap:2px}
.rules-files li::before{content:"✓ ";color:var(--ok)}.rules-files li.none::before{content:""}#todo-box[hidden],#hist-box[hidden],#todo-more[hidden],.view-tab[hidden]{display:none}
.view-tabs{display:flex;gap:4px;border-bottom:1px solid var(--line);margin:-4px 0 14px}
.view-tab{font:inherit;font-size:16px;font-weight:600;color:var(--muted);background:none;border:0;border-bottom:3px solid transparent;padding:6px 14px 8px;margin-bottom:-1px;cursor:pointer;display:inline-flex;align-items:center;gap:6px}
.view-tab:hover{color:var(--fg)}
.view-tab[aria-selected=true]{color:var(--fg);border-bottom-color:var(--accent)}
.view-tab .count{font-size:12px;font-weight:700;min-width:20px;padding:1px 7px;border-radius:999px;background:var(--soft);color:var(--accent)}
.view-tab .count:empty{display:none}
#todo-sum{margin:0}
.todo{list-style:none;margin:10px 0 0;padding:0;display:grid;gap:8px}
.todo-item{border:1px solid var(--line);border-radius:8px;padding:10px 12px;background:var(--surface)}
.todo-head{display:flex;gap:10px;align-items:flex-start}
.todo-n{flex:none;width:24px;height:24px;border-radius:999px;background:var(--accent);color:var(--accent-fg);font-size:13px;font-weight:700;display:grid;place-items:center}
.todo-item:not(:first-child) .todo-n{background:var(--soft);color:var(--accent)}
.todo-title{flex:1;font-size:15px;font-weight:650;line-height:1.45;word-break:keep-all;overflow-wrap:anywhere}
.todo-head button{flex:none;padding:3px 10px;font-size:13px}
.todo-detail{margin:6px 0 0 34px;font-size:13px;color:var(--muted);line-height:1.55;cursor:pointer;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical}
.todo-detail.open{display:block;cursor:auto}
.todo code,.todo-detail code{font-size:12px}
#todo-more{margin-top:10px}#new-box[hidden],#publish-box[hidden]{display:none}#new-open{margin-top:10px}
.kind{border:0;padding:0;margin:0;display:grid;gap:4px}.kind legend{font-size:14px;padding:0;margin-bottom:4px}
#publish-mode{max-width:100%;padding:6px 8px;border-radius:6px;border:1px solid var(--line);background:var(--bg);color:inherit;font:inherit}#others{margin:0 0 10px}
.notice{border:1px solid var(--accent);background:var(--soft);border-radius:8px;padding:12px 14px;display:grid;gap:8px;font-size:14px}
.notice[hidden]{display:none}.notice p{margin:0}
.cost-field input{max-width:160px}.cost-field[hidden]{display:none}
.worker{border:0;padding:0;margin:0 0 10px}
.worker legend{font-size:14px;padding:0;margin-bottom:4px}
.cost{font-variant-numeric:tabular-nums;font-size:13px;font-weight:600}
button.danger{font:inherit;font-size:14px;border-radius:6px;padding:7px 16px;cursor:pointer;border:1px solid var(--bad);background:transparent;color:var(--bad)}
.error{color:var(--bad);font-size:14px;white-space:pre-wrap}
.log{font:12.5px/1.55 var(--mono);background:var(--code);border-radius:6px;padding:12px;max-height:340px;overflow:auto;white-space:pre-wrap;word-break:break-word;margin:0}
.pill{font-size:12px;font-weight:600;padding:1px 9px;border-radius:999px;border:1px solid currentColor}
.pill.running{color:var(--warn)}
a.pr.merged{color:var(--ok)}a.pr.closed{color:var(--muted)}a.pr.open{color:var(--warn)}.pill.done,.pill.ok{color:var(--ok)}.pill.incomplete,.pill.failed,.pill.stopped,.pill.error{color:var(--bad)}.pill.unreadable{color:var(--muted)}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
table{border-collapse:collapse;width:100%;font-size:14px}
th{text-align:left;font-size:12px;color:var(--muted);font-weight:600;padding:6px 8px;border-bottom:1px solid var(--line)}
td{padding:8px;border-bottom:1px solid var(--line);vertical-align:top}tr:last-child td{border-bottom:0}
.pager{display:flex;flex-wrap:wrap;align-items:center;gap:4px}.pager:empty{display:none}
.pager .page{font:inherit;font-size:13px;min-width:32px;padding:3px 9px;border:1px solid var(--line);border-radius:6px;background:var(--surface);color:var(--fg);cursor:pointer}
.pager .page:hover:not([disabled]){border-color:var(--accent)}
.pager .page[aria-current=page]{background:var(--accent);border-color:var(--accent);color:var(--accent-fg);font-weight:700}
.pager .page[disabled]{opacity:.4;cursor:default}
.pager .gap{padding:0 2px;color:var(--muted)}.pager .range{margin-left:8px}
.ci-failed{color:var(--bad);max-width:200px;overflow:hidden;text-overflow:ellipsis}
.change{font-weight:650;font-size:15px;line-height:1.4;word-break:keep-all;overflow-wrap:anywhere}
.change .area{display:inline-block;font-size:12px;font-weight:600;padding:0 7px;margin-right:6px;border-radius:999px;background:var(--soft);color:var(--accent);vertical-align:1px}
td.task{min-width:260px;width:62%}
td.task .ask{font-size:13px;color:var(--muted);margin-top:2px;overflow:hidden;display:-webkit-box;-webkit-line-clamp:1;-webkit-box-orient:vertical;word-break:break-all}
#shifts tr:hover td{background:var(--soft)}
td.task .meta{font-size:12px;color:var(--muted);margin-top:3px;font-variant-numeric:tabular-nums}
td.state,td.prs,.links{white-space:nowrap}td.state .why{max-width:160px;overflow:hidden;text-overflow:ellipsis}
a.pr{white-space:nowrap}
td.id{font-family:var(--mono);font-size:12.5px;white-space:nowrap}.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.table-wrap{overflow-x:auto}
header.row h1{margin:0}
.tabs{display:flex;gap:6px;flex-wrap:wrap;border-bottom:1px solid var(--line);padding-bottom:8px}
.tab{font:inherit;font-size:13px;display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);background:transparent;color:var(--fg);border-radius:999px;padding:4px 12px 4px 6px;cursor:pointer;max-width:100%}
.tab:first-child{padding-left:12px}
.tab[aria-selected=true]{border-color:var(--accent);background:var(--soft);font-weight:600}
.tab .count{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums}
.tab .dot{width:7px;height:7px;border-radius:50%;background:var(--warn)}
.badge{display:inline-grid;place-items:center;width:20px;height:20px;border-radius:6px;color:#fff;font-size:11px;font-weight:700;flex:none}
button.resume{padding:2px 10px;font-size:13px;white-space:nowrap}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
</style>
</head>
<body>
<main>
  <header class="row"><img src="/favicon.svg" alt="" width="28" height="28"><h1>rig</h1>
    <button class="secondary chip" id="settings-open" type="button" aria-haspopup="dialog">⚙ 설정 <b id="rig-name"></b></button>
    <button class="secondary chip" id="board-open" type="button" aria-haspopup="dialog">할 일 · 지난 실행</button>
    <label class="skin">스킨 <select id="skin"><option value="">기본</option><option value="terminal">터미널 (검정 + 초록)</option></select></label></header>
  <section class="panel chat" aria-labelledby="run-h">
    <h2 id="run-h" class="sr-only">대화</h2>
    <p class="small muted" id="others" hidden></p>
    <div class="messages" id="messages" tabindex="0" aria-label="대화 내용">
      <button class="secondary" id="chat-more" type="button" hidden>이전 대화 더 보기</button>
      <div class="turns" id="chat-history"></div>
      <div class="turns" id="progress" hidden>
        <div class="msg me" id="live-ask"></div>
        <div class="msg them">
          <div class="row"><span class="pill" id="pill"></span><span class="small muted" id="run-title"></span><span class="cost" id="run-cost"></span></div>
          <ol class="steps" id="live-steps" aria-live="polite"></ol>
          <p class="small muted" id="live-now"></p>
          <details><summary class="small">자세한 로그</summary><pre class="log" id="log"></pre></details>
          <a id="report-link" target="_blank" hidden>결과 리포트 열기 →</a>
        </div>
      </div>
      <div class="turns" id="next-box" aria-live="polite"></div>
    </div>
    <div class="composer">
      <div class="notice" id="fix-box" tabindex="-1" hidden>
        <p id="fix-msg"></p>
        <div class="row" id="fix-actions"></div>
      </div>
      <div id="inputs"></div>
      <div class="send">
        <textarea id="task" rows="2" aria-label="요구사항" placeholder="무엇을 할까요? 예: 주문 목록에 기간 검색 조건을 추가해줘 (Enter로 보내기, Shift+Enter로 줄바꿈)"></textarea>
        <button class="primary" id="go">보내기</button><button class="danger" id="stop" type="button" hidden>중지</button>
      </div>
      <span class="error" id="run-error" role="alert"></span>
      <div class="row small auto">
        <label><input type="checkbox" id="auto-on"> 끝나면 에이전트가 다음 작업을 골라 이어서 진행</label>
        <label>최대 <input type="number" id="auto-n" min="1" max="10" value="3" aria-label="이어서 진행할 최대 횟수">번 더</label>
        <span class="muted" id="auto-left"></span>
      </div>
      <details id="run-opts"><summary class="small">실행 옵션 <span class="muted" id="opts-sum"></span></summary>
      <fieldset class="opts worker" id="worker-box">
        <legend>실행 방식</legend>
        <label><input type="radio" name="worker" value="api" checked> API 키 (쓴 만큼 API 크레딧 차감)</label>
        <label><input type="radio" name="worker" value="claude-code" id="worker-cc"> Claude Code 구독 (설치된 claude 사용, API 크레딧 안 씀)</label>
        <span class="small muted" id="worker-note"></span>
      </fieldset>
      <label class="field cost-field" for="max-cost">비용 상한 (USD, 실행 한 번마다. 넘으면 자동으로 멈춤)
        <input type="number" id="max-cost" min="0.01" step="0.5" placeholder="없음">
      </label>
      <div class="opts">
        <label><input type="checkbox" id="dry"> API 호출 없이 테스트 (dry)</label>
        <label><input type="checkbox" id="worktree"> 수정 결과를 별도 브랜치에 (worktree)</label>
      </div>
      </details>
    </div>
  </section>
</main>
<dialog class="sheet" id="settings" aria-labelledby="rigs-h">
    <div class="sheet-body">
      <div class="row sheet-head"><h2 id="rigs-h">설정</h2><button class="secondary" type="button" data-close="settings">닫기</button></div>
      <div class="rigs" id="rigs"><p class="muted small">불러오는 중…</p></div>
      <button class="secondary" id="new-open" type="button">+ 설정 추가</button>
      <div class="notice" id="new-box" hidden>
        <label class="field" for="new-title">설정 이름
          <input type="text" id="new-title" maxlength="60" placeholder="예: 주문 화면 리뷰, dworks 기능 개발">
        </label>
        <fieldset class="opts kind" id="new-kind">
          <legend>종류</legend>
          <label><input type="radio" name="new-kind" value="review" checked> 읽기 전용 · 코드를 읽고 리뷰만 함 (파일을 바꾸지 않음)</label>
          <label><input type="radio" name="new-kind" value="edit"> 코드 수정 · 계획 → 수정 → 리뷰, 결과는 폴더(또는 별도 브랜치)에 남김</label>
          <label><input type="radio" name="new-kind" value="merge"> 코드 수정 + PR 자동 병합 · 리뷰어가 승인하고 CI가 통과하면 병합</label>
        </fieldset>
        <div class="ws-row">
          <input type="text" id="new-path" aria-label="프로젝트 폴더" placeholder="프로젝트 폴더 (예: D:/05_project/...)" spellcheck="false">
          <button type="button" class="pick-btn" id="new-pick">폴더 선택</button>
        </div>
        <div class="row">
          <button class="primary" id="new-create" type="button">만들기</button>
          <button class="secondary" id="new-cancel" type="button">취소</button>
          <span class="error" id="new-error"></span>
        </div>
      </div>
      <div id="ws-box" hidden>
        <label class="field" for="publish-mode" id="publish-box" hidden>작업 결과 처리
          <select id="publish-mode">
            <option value="branch">폴더(또는 별도 브랜치)에만 남김</option>
            <option value="pr">PR만 열기 (병합은 직접)</option>
            <option value="merge">PR 열고 리뷰 승인 + CI 통과 시 자동 병합</option>
          </select>
          <span class="small muted" id="publish-status"></span>
        </label>
        <div class="rules-box" id="rules-box">
          <label class="field" for="rules-from">작업 규칙 (Claude 설정)
            <select id="rules-from">
              <option value="">쓰지 않음</option>
              <option value="home">내 ~/.claude (CLAUDE.md)</option>
              <option value="project">이 프로젝트 (CLAUDE.md · AGENTS.md)</option>
              <option value="git">Git 저장소에 올라온 설정</option>
            </select>
          </label>
          <div class="row" id="rules-git" hidden>
            <input type="text" id="rules-repo" placeholder="owner/repo" spellcheck="false" aria-label="GitHub 저장소">
            <input type="text" id="rules-ref" placeholder="브랜치 (비우면 기본)" spellcheck="false" aria-label="브랜치">
            <button class="secondary" id="rules-fetch" type="button">가져오기</button>
          </div>
          <ul class="rules-files small" id="rules-files"></ul>
          <details id="rules-preview" hidden><summary class="small">hand에게 들어갈 내용 보기</summary><pre class="log" id="rules-text"></pre></details>
          <span class="small muted" id="rules-status"></span>
        </div>
        <p class="field" id="ws-label">작업할 프로젝트 폴더 (workspace)</p>
        <div class="ws-rows" id="ws-rows" role="group" aria-labelledby="ws-label"></div>
        <div class="row">
          <button class="secondary" id="ws-add" type="button">+ 프로젝트 추가</button>
          <button class="primary" id="ws-save" type="button">저장</button>
        </div>
        <p class="small muted" id="ws-hint"><b>폴더 선택</b>으로 경로를 고른 뒤 저장하세요. 프로젝트가 2개 이상이면 각각 이름을 붙이세요. hand들은 <code>이름/경로</code>로 파일을 봅니다 (예: <code>backend/src/...</code>).</p>
        <p class="small" id="ws-status"></p>
        <button class="danger" id="rig-delete" type="button">이 설정 지우기</button>
      </div>
    </div>
</dialog>
<dialog class="sheet wide" id="board" aria-label="할 일과 지난 실행">
  <div class="sheet-body">
    <button class="secondary sheet-x" type="button" data-close="board">닫기</button>
    <div class="view-tabs" role="tablist" aria-label="보기">
      <button type="button" role="tab" class="view-tab" id="vt-todo" aria-controls="todo-box" aria-selected="false" hidden>할 일 <span class="count" id="todo-count"></span></button>
      <button type="button" role="tab" class="view-tab" id="vt-hist" aria-controls="hist-box" aria-selected="true">지난 실행 <span class="count" id="hist-count"></span></button>
    </div>
    <div id="todo-box" role="tabpanel" aria-labelledby="vt-todo" hidden>
    <p class="small muted" id="todo-sum"></p>
    <ol class="todo" id="todo-list"></ol>
    <button class="secondary" id="todo-more" type="button" hidden></button>
    </div>
    <div id="hist-box" role="tabpanel" aria-labelledby="vt-hist">
    <div class="tabs" role="tablist" aria-label="프로젝트별 실행" id="hist-tabs"></div>
    <div class="table-wrap"><table>
      <thead><tr><th>요구사항</th><th>상태</th><th>PR</th><th class="num">비용</th><th></th></tr></thead>
      <tbody id="shifts"></tbody>
    </table></div>
    <p class="small muted" id="sync-note" style="margin:0" hidden></p>
    <nav class="pager" id="hist-pager" aria-label="지난 실행 페이지"></nav>
    <div class="row"><p class="small muted" style="margin:0">터미널에서 <code>rig run</code>으로 시작한 실행도 새로고침 없이 여기 나타납니다. 끝나면 탭 제목에 표시됩니다.</p>
      <button class="secondary" id="notify" type="button" hidden>끝나면 알림 받기</button></div>
    </div>
  </div>
</dialog>
<dialog class="sheet wide" id="viewer" aria-labelledby="viewer-h">
  <div class="sheet-body">
    <div class="row"><h2 id="viewer-h">실행 로그</h2><span class="pill" id="v-pill" role="status"></span><span class="small muted" id="v-reason"></span>
      <span id="v-pr"></span>
      <a id="v-report" target="_blank">결과 리포트 열기 →</a>
      <button class="secondary" id="v-close" type="button">닫기</button></div>
    <pre class="log" id="v-log" aria-live="polite"></pre>
  </div>
</dialog>
<dialog id="picker" aria-labelledby="pick-h">
  <div class="picker-body">
    <h2 id="pick-h">프로젝트 폴더 선택</h2>
    <p id="pick-path"></p>
    <div class="row" id="pick-nav"></div>
    <ul id="pick-list" aria-label="하위 폴더"></ul>
    <p class="error" id="pick-error"></p>
    <div class="row">
      <button class="primary" id="pick-ok" type="button">이 폴더 선택</button>
      <button class="secondary" id="pick-cancel" type="button">취소</button>
    </div>
  </div>
</dialog>
<script>
const $ = id => document.getElementById(id);
let rigs = [], selected = null, since = 0, polling = null;
try { selected = localStorage.getItem('rig.selected'); } catch (e) {}
let histTab = 'all';  // 'all', or a project key (its sorted folder list)
try { histTab = localStorage.getItem('rig.histTab') || 'all'; } catch (e) {}

async function api(path, body) {
  const opts = body ? {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Rig': '1'}, body: JSON.stringify(body)} : {};
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}
function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) { if (k === 'class') e.className = v; else if (k.startsWith('on')) e.addEventListener(k.slice(2), v); else e.setAttribute(k, v); }
  for (const k of kids) e.append(k);
  return e;
}

// 설정, 할 일·지난 실행 and the log open over the conversation.
for (const [button, dialog] of [['settings-open', 'settings'], ['board-open', 'board']]) $(button).addEventListener('click', () => openSheet(dialog));
for (const b of document.querySelectorAll('[data-close]')) b.addEventListener('click', () => $(b.dataset.close).close());
for (const d of document.querySelectorAll('dialog.sheet')) d.addEventListener('click', e => { if (e.target === d) d.close(); });  // the backdrop
function openSheet(id) { if (!$(id).open) $(id).showModal(); }
function closeSheets() { for (const d of document.querySelectorAll('dialog.sheet[open]')) d.close(); }

async function loadRigs() {
  rigs = await api('/api/rigs');
  const current = rigs.find(r => r.file === selected) || rigs.find(r => !r.error) || rigs[0];
  $('rig-name').textContent = current ? (current.name || current.file) : '없음';
  const box = $('rigs'); box.textContent = '';
  if (!rigs.length) { box.append(el('p', {class: 'muted small'}, '이 폴더에 rig 설정 파일(*.yaml)이 없습니다. 아래 + 설정 추가로 만드세요.')); renderShifts(); return; }
  if (fix && fix.pick) {
    // Coming from a report's fix button: prefer fix.rig.yaml, else any rig that can edit code.
    const writer = rigs.find(r => r.file === 'fix.rig.yaml' && !r.error) || rigs.find(r => r.writes && !r.error);
    if (writer) selected = writer.file;
    fix.pick = false;
  }
  if (!rigs.some(r => r.file === selected)) selected = (rigs.find(r => !r.error) || rigs[0]).file;
  for (const r of rigs) {
    const b = el('button', {class: 'rig', type: 'button', 'aria-pressed': String(r.file === selected), onclick: () => select(r.file)});
    if (r.error) { b.append(el('b', {}, r.file), el('span', {class: 'error small'}, '설정 오류: ' + r.error.split('\n').slice(0, 3).join(' '))); }
    else {
      const title = el('b', {}, r.name);
      title.append(el('span', {class: 'tag ' + (r.writes ? 'write' : 'read')}, r.writes ? '코드 수정' : '읽기 전용'));
      if (r.publish && r.publish.pr) title.append(el('span', {class: 'tag write'}, r.publish.auto_merge ? 'PR + 자동 병합' : 'PR'));
      if (r.rules && r.rules.from) title.append(el('span', {class: 'tag read'}, '작업 규칙'));
      b.append(title, el('span', {class: 'small muted'}, r.file + (r.description ? ' · ' + r.description : '')),
        el('span', {class: 'stages'}, r.stages.map(s => s.join(' | ')).join('  →  ')),
        ...r.workspaces.map(w => el('span', {class: 'small ' + (w.ok ? 'status-ok' : 'status-bad')},
          (w.ok ? '✓ ' : '✗ 폴더 없음: ') + (w.name ? w.name + ' · ' : '') + w.path)),
        ...(r.warnings || []).map(w => el('span', {class: 'small rig-warn'}, w)));
    }
    box.append(b);
  }
  renderSelected();
  renderShifts();  // the history filter follows the selected rig
}
function select(file) {
  if (resume && file !== resume.file) endResume();
  const changed = file !== selected;
  selected = file; try { localStorage.setItem('rig.selected', file); } catch (e) {}
  if (changed) { showRunOf(file); todoAll = false; loadTodo(); }
  return loadRigs();
}
// 할 일: the open backlog of the selected rig's TODO.md, with a button that puts an item in the request.
let todoAll = false, todoFound = false, todoNow = null;
// The board's two tabs: 할 일 (when the rig's project has a TODO.md) and 지난 실행. Remembered per browser.
let view = 'todo';
try { view = localStorage.getItem('rig.view') || 'todo'; } catch (e) {}
function showView(v) {
  view = v;
  const shown = v === 'todo' && todoFound ? 'todo' : 'hist';
  $('vt-todo').setAttribute('aria-selected', String(shown === 'todo'));
  $('vt-hist').setAttribute('aria-selected', String(shown === 'hist'));
  $('todo-box').hidden = shown !== 'todo';
  $('hist-box').hidden = shown !== 'hist';
}
for (const [id, v] of [['vt-todo', 'todo'], ['vt-hist', 'hist']]) {
  $(id).addEventListener('click', () => { showView(v); try { localStorage.setItem('rig.view', v); } catch (e) {} });
}
async function loadTodo() {
  const file = selected;
  if (!file) return;
  const t = await api('/api/todo?file=' + encodeURIComponent(file)).catch(() => ({found: false}));
  if (file !== selected) return;
  todoFound = !!t.found;
  todoNow = todoFound ? t : null; renderNext();
  $('vt-todo').hidden = !todoFound;
  $('todo-count').textContent = todoFound ? String(t.backlog.length) : '';
  showView(view);
  if (!todoFound) return;
  $('todo-sum').textContent = [t.file + (t.from ? ` (${t.from} 기준)` : ''), `남은 ${t.backlog.length}개`, `완료 ${t.done}개`,
    ...(t.later.length ? [`설계 먼저 ${t.later.length}개`] : [])].join(' · ');
  const list = $('todo-list'); list.textContent = '';
  if (!t.backlog.length) list.append(el('li', {class: 'muted small'}, 'Backlog가 비었습니다. 실행하면 planner가 새 항목을 기획합니다.'));
  (todoAll ? t.backlog : t.backlog.slice(0, 5)).forEach((it, i) => {
    const detail = el('div', {class: 'todo-detail', title: '눌러서 펼치기'}, ...inlineCode(it.detail));
    detail.addEventListener('click', () => detail.classList.toggle('open'));
    list.append(el('li', {class: 'todo-item'},
      el('div', {class: 'todo-head'}, el('span', {class: 'todo-n'}, String(i + 1)),
        el('div', {class: 'todo-title'}, ...inlineCode(it.title)),
        el('button', {type: 'button', class: 'secondary', onclick: () => useTodo(it.title)}, '이걸로 실행')),
      ...(it.detail ? [detail] : [])));
  });
  $('todo-more').hidden = t.backlog.length <= 5;
  $('todo-more').textContent = todoAll ? '접기' : `모두 보기 (${t.backlog.length}개)`;
}
$('todo-more').addEventListener('click', () => { todoAll = !todoAll; loadTodo(); });
// Markdown's `code` as <code>, ** dropped; everything else as text.
const inlineCode = text => text.replace(/\*\*/g, '').split('`').map((part, i) => i % 2 ? el('code', {}, part) : part);
// The same request scripts/next-task.sh writes for an item.
function useTodo(title) {
  if (resume) endResume();
  $('task').value = `TODO 항목 처리: ${title}\n\nTODO.md의 Backlog에서 "${title}" 항목 하나만 처리해줘. 끝나면 체크하고 Done으로 옮겨줘.`;
  closeSheets();
  $('task').focus();
}
// The conversation is the selected rig's: start over with its runs.
function showRunOf(file) {
  since = 0; ownShift = null; ownRunning = false; live = null; todoNow = null; chatCount = CHAT_STEP;
  clearLive(); $('progress').hidden = true; $('go').disabled = false; $('stop').hidden = true;
  $('run-error').textContent = '';
  poll();
}
// Other rig files running now, as links that select them.
function renderOthers(others) {
  const box = $('others'); box.textContent = '';
  box.hidden = !others || !others.length;
  if (box.hidden) return;
  box.append('다른 설정 실행 중: ');
  others.forEach((f, i) => {
    if (i) box.append(', ');
    box.append(el('a', {href: '#', onclick: e => { e.preventDefault(); select(f); }}, f));
  });
}
function sameFolders(a, b) {
  const key = ws => JSON.stringify(ws.map(w => [w.name || '', w.dir || w.path]).sort());
  return key(a) === key(b);
}
function renderFix(r) {
  const box = $('fix-box'), actions = $('fix-actions');
  if (resume) { renderResume(); return; }
  if (!fix) { box.hidden = true; return; }
  box.hidden = false; actions.textContent = '';
  const writer = r && !r.error && r.writes;
  const button = (label, onclick) => actions.append(el('button', {type: 'button', class: 'secondary', onclick}, label));
  if (!rigs.some(x => x.writes && !x.error)) {
    $('fix-msg').textContent = '리뷰에서 수정 요청을 가져왔습니다. 코드를 고칠 수 있는 설정이 아직 없어서 먼저 만들어야 합니다.'
      + (fix.ambiguous ? ' 리뷰한 프로젝트 폴더를 알 수 없어서 자동으로 만들 수는 없습니다.' : '');
    if (fix.workspaces) button('수정용 설정 만들기 (리뷰와 같은 폴더)', async () => {
      try { await api('/api/init-fix', {workspaces: fix.workspaces}); fix.pick = true; await loadRigs(); }
      catch (e) { $('fix-msg').textContent = e.message; }
    });
    return;
  }
  if (!writer) {
    $('fix-msg').textContent = '선택한 설정은 읽기 전용이라 코드를 고칠 수 없습니다. 위의 ⚙ 설정에서 "코드 수정" 설정을 고르세요.';
    return;
  }
  if (fix.ambiguous) {
    $('fix-msg').textContent = '리뷰에서 수정 요청을 가져왔지만, 리뷰한 프로젝트 폴더를 알 수 없습니다 (같은 이름의 설정 파일이 여러 개이고 폴더가 서로 다릅니다). ⚙ 설정에서 선택한 설정의 프로젝트 폴더가 리뷰한 프로젝트와 같은지 확인한 뒤 실행하세요.';
    button('닫기', () => { fix = null; renderFix(r); });
    return;
  }
  if (fix.workspaces && !sameFolders(fix.workspaces, r.workspaces)) {
    $('fix-msg').textContent = '선택한 설정의 프로젝트 폴더가 리뷰한 폴더와 다릅니다.';
    button('리뷰와 같은 폴더로 맞추기', async () => {
      try { await api('/api/workspaces', {file: r.file, workspaces: fix.workspaces}); await loadRigs(); }
      catch (e) { $('fix-msg').textContent = e.message; }
    });
    return;
  }
  $('fix-msg').textContent = '리뷰에서 수정 요청을 가져왔습니다. 아래 내용을 확인하고 보내세요. 수정은 별도 브랜치(worktree)에 하는 것을 권합니다.';
  button('닫기', () => { fix = null; renderFix(r); });
}
// Resume mode: continue a stopped run from the history table (like rig run --resume). The old
// task and inputs are used as they were, and the worktree is always on.
function renderResume() {
  const box = $('fix-box'), actions = $('fix-actions');
  box.hidden = false; actions.textContent = '';
  $('fix-msg').textContent = resume.ci
    ? `실행 ${resume.id}의 PR${resume.ci.number ? ' #' + resume.ci.number : ''}: CI 검사(${resume.ci.checks})가 실패해 병합되지 않았습니다. `
      + '그 브랜치 끝에서 실패한 검사를 고치는 실행을 시작하고, 고친 커밋은 같은 PR에 올라갑니다. 요구사항은 그때 것을 그대로 씁니다.'
    : `중단된 실행 ${resume.id}(${LABEL[resume.status] || resume.status}${resume.why ? ' · ' + resume.why : ''})에 이어서 실행합니다. `
      + '그 실행의 브랜치 끝에서 새 실행으로 이어 가며, 요구사항과 입력값은 그때 것을 그대로 쓰고 별도 브랜치(worktree)는 항상 켜집니다.'
      + (resume.reason === 'budget' ? ' 비용 상한 때문에 멈췄으니 아래에서 상한을 올린 뒤 실행하세요.' : '');
  actions.append(el('button', {type: 'button', class: 'secondary', onclick: () => { endResume(); $('task').focus(); }}, '이어 하기 취소'));
  $('task').value = resume.task; $('task').readOnly = true;
  $('inputs').hidden = true;
  $('worktree').checked = true; $('worktree').disabled = true;
  $('go').textContent = resume.ci ? 'CI 고치기 실행' : '이어서 실행';
}
async function startResume(s) {
  // Clicking another run's button while in resume mode keeps what was typed before the first one.
  const saved = resume ? resume.saved : {task: $('task').value, worktree: $('worktree').checked};
  resume = {id: s.id, file: s.resume_file, task: s.resume_task, status: s.status, why: reasonText(s), reason: s.reason,
            ci: s.ci_failed, saved};
  fix = null;
  closeSheets();
  await select(resume.file).catch(e => { $('run-error').textContent = e.message; });
  $('fix-box').focus({preventScroll: true});
}
function endResume() {
  if (!resume) return;
  const saved = resume.saved;
  resume = null;
  $('task').value = saved.task; $('task').readOnly = false;
  $('worktree').checked = saved.worktree; $('worktree').disabled = false;
  $('inputs').hidden = false;
  $('go').textContent = '보내기';
  renderFix(rigs.find(x => x.file === selected));
}
function renderSelected() {
  const r = rigs.find(x => x.file === selected);
  renderFix(r);
  $('ws-box').hidden = !r || !!r.error;
  const box = $('inputs'); box.textContent = '';
  if (!r || r.error) return;
  $('max-cost').value = r.max_cost_usd ?? '';
  // Code-changing rigs: what happens to the result (publish.pr / auto_merge).
  renderRules(r);
  $('publish-box').hidden = !r.writes;
  if (r.writes) {
    const pub = r.publish || {};
    $('publish-mode').value = pub.auto_merge ? 'merge' : pub.pr ? 'pr' : 'branch';
    $('publish-mode').querySelector('option[value=merge]').disabled = !pub.can_merge && !pub.auto_merge;
    $('publish-status').textContent = pub.can_merge ? '' : '자동 병합은 리뷰하는 hand(예: reviewer)가 있어야 합니다.';
  }
  const rows = $('ws-rows'); rows.textContent = '';
  for (const w of r.workspaces) addRow(w);
  $('ws-status').textContent = r.workspace_ok ? '✓ 폴더를 모두 찾았습니다.' : '✗ 찾을 수 없는 폴더가 있습니다. 경로를 확인하고 저장하세요.';
  $('ws-status').className = 'small ' + (r.workspace_ok ? 'status-ok' : 'status-bad');
  for (const i of r.inputs) {
    const id = 'in-' + i.name;
    box.append(el('label', {class: 'field', for: id}, i.name + (i.required ? ' (필수)' : '') + (i.description ? ' · ' + i.description : ''),
      el('input', {type: 'text', id, 'data-name': i.name, placeholder: i.default ? '기본값: ' + i.default : ''})));
  }
}
let rowSeq = 0;
function addRow(w = {name: '', path: '', ok: null}) {
  const n = ++rowSeq;
  const mark = w.ok === null ? '' : w.ok ? '✓' : '✗';
  const row = el('div', {class: 'ws-row'},
    el('input', {type: 'text', class: 'ws-name', id: 'ws-name-' + n, 'aria-label': '프로젝트 이름', placeholder: '이름 (예: backend)', spellcheck: 'false'}),
    el('input', {type: 'text', class: 'ws-path', id: 'ws-path-' + n, 'aria-label': '폴더 경로', placeholder: 'D:/05_project/...', spellcheck: 'false'}),
    el('button', {type: 'button', class: 'pick-btn', onclick: () => pickFolder(row.querySelector('.ws-path'))}, '폴더 선택'),
    el('span', {class: 'mark ' + (w.ok ? 'status-ok' : 'status-bad')}, mark),
    el('button', {type: 'button', class: 'icon-btn', 'aria-label': '이 프로젝트 빼기', onclick: () => row.remove()}, '×'));
  row.querySelector('.ws-name').value = w.name; row.querySelector('.ws-path').value = w.path;
  $('ws-rows').append(row);
}
$('ws-add').addEventListener('click', () => addRow());

// Folder picker: browse this computer's folders through the server (it runs here) and fill the path.
let pickTarget = null, pickAt = '';
async function pickFolder(input) {
  pickTarget = input;
  $('picker').showModal();
  await pickShow(input.value.trim()).catch(() => pickShow(''));
}
async function pickShow(path) {
  $('pick-error').textContent = '';
  let d;
  try { d = await api('/api/dirs?path=' + encodeURIComponent(path)); }
  catch (e) { $('pick-error').textContent = e.message; throw e; }
  pickAt = d.path;
  $('pick-path').textContent = d.path;
  const nav = $('pick-nav'); nav.textContent = '';
  if (d.parent) nav.append(el('button', {type: 'button', class: 'secondary', onclick: () => pickShow(d.parent)}, '↑ 상위 폴더'));
  for (const r of d.roots) nav.append(el('button', {type: 'button', class: 'secondary', onclick: () => pickShow(r)}, r));
  const list = $('pick-list'); list.textContent = '';
  if (!d.dirs.length) list.append(el('li', {class: 'muted small', style: 'padding:7px 10px'}, '하위 폴더가 없습니다.'));
  for (const name of d.dirs) {
    const sep = d.path.endsWith('/') ? '' : '/';
    list.append(el('li', {}, el('button', {type: 'button', onclick: () => pickShow(d.path + sep + name)}, '📁 ' + name)));
  }
  if (d.more) list.append(el('li', {class: 'muted small', style: 'padding:7px 10px'}, '폴더가 많아 일부만 보입니다.'));
}
$('pick-ok').addEventListener('click', () => { if (pickTarget && pickAt) pickTarget.value = pickAt; $('picker').close(); });
$('pick-cancel').addEventListener('click', () => $('picker').close());
// 작업 규칙: where the rig's working rules come from (none, ~/.claude, the project, a GitHub repo),
// what that source holds, and what hands get from it.
const RULES_FROM = {home: '내 ~/.claude', project: '이 프로젝트', git: 'Git 저장소'};
function renderRules(r) {
  const ru = r.rules || {from: '', files: [], claude: {}};
  $('rules-from').value = ru.from || '';
  $('rules-git').hidden = ru.from !== 'git';
  if (ru.from === 'git') { $('rules-repo').value = ru.repo || ''; $('rules-ref').value = ru.ref || ''; }
  const list = $('rules-files'); list.textContent = '';
  for (const f of ru.files) list.append(el('li', {}, el('code', {}, f.file), ` · ${f.chars.toLocaleString()}자`));
  const c = ru.claude || {};
  const extra = [c.skills && `스킬 ${c.skills}`, c.commands && `명령 ${c.commands}`, c.agents && `에이전트 ${c.agents}`].filter(Boolean);
  if (extra.length) list.append(el('li', {class: 'none muted'}, `${extra.join(' · ')} (화면 표시만, hand는 쓰지 않음)`));
  if (ru.from && !ru.files.length) list.append(el('li', {class: 'none muted'}, ru.from === 'git' && !ru.commit
    ? '아직 가져오지 않았습니다. 저장소를 적고 가져오기를 누르세요.' : 'CLAUDE.md · AGENTS.md를 찾지 못했습니다.'));
  $('rules-preview').hidden = !ru.files.length; $('rules-preview').open = false;
  $('rules-status').textContent = !ru.from ? ''
    : (ru.from === 'git' && ru.commit ? `커밋 ${ru.commit.slice(0, 7)}에 고정 · ` : '')
      + '실행할 때 위 내용이 모든 hand의 지시문 뒤에 붙습니다.'
      + (ru.from === 'git' ? ' 다른 사람이 올린 규칙은 hand에게 그대로 지시로 들어가니, 내용을 보고 쓰세요.' : '');
}
async function saveRules(body) {
  $('rules-status').textContent = body.from === 'git' ? '가져오는 중…' : '';
  try { await api('/api/rules', {file: selected, ...body}); await loadRigs(); }
  catch (e) { await loadRigs(); $('rules-status').textContent = e.message; }
}
$('rules-from').addEventListener('change', () => {
  const v = $('rules-from').value;
  if (v === 'git') { $('rules-git').hidden = false; $('rules-repo').focus(); return; }  // saved by 가져오기
  saveRules({from: v});
});
$('rules-fetch').addEventListener('click', () => saveRules({from: 'git', repo: $('rules-repo').value, ref: $('rules-ref').value}));
$('rules-preview').addEventListener('toggle', async () => {
  if (!$('rules-preview').open) return;
  $('rules-text').textContent = (await api('/api/rules?file=' + encodeURIComponent(selected)).catch(e => ({text: e.message}))).text;
});
// 이 설정 지우기: the rig file goes to .rig/deleted/ (it can be moved back).
$('rig-delete').addEventListener('click', async () => {
  if (!selected || !confirm(`${selected} 설정을 목록에서 지울까요? 파일은 .rig/deleted/로 옮겨집니다.`)) return;
  try { const d = await api('/api/delete-rig', {file: selected}); selected = null; await loadRigs(); $('ws-status').textContent = `옮김: ${d.moved_to}`; }
  catch (e) { $('ws-status').textContent = e.message; $('ws-status').className = 'small status-bad'; }
});
$('publish-mode').addEventListener('change', async () => {
  try { await api('/api/publish', {file: selected, mode: $('publish-mode').value}); $('publish-status').textContent = '✓ 저장했습니다.'; await loadRigs(); }
  catch (e) { $('publish-status').textContent = e.message; await loadRigs(); }
});
// New setting: a bundled template with a name, a kind and a project folder.
$('new-open').addEventListener('click', () => { $('new-box').hidden = false; $('new-open').hidden = true; $('new-title').focus(); });
$('new-cancel').addEventListener('click', () => { $('new-box').hidden = true; $('new-open').hidden = false; $('new-error').textContent = ''; });
$('new-pick').addEventListener('click', () => pickFolder($('new-path')));
$('new-create').addEventListener('click', async () => {
  $('new-error').textContent = '';
  const kind = document.querySelector('input[name=new-kind]:checked').value;
  try {
    const r = await api('/api/rig', {title: $('new-title').value, kind, workspaces: [{name: '', path: $('new-path').value}]});
    $('new-box').hidden = true; $('new-open').hidden = false; $('new-title').value = ''; $('new-path').value = '';
    await select(r.file);
  } catch (e) { $('new-error').textContent = e.message; }
});
$('ws-save').addEventListener('click', async () => {
  const workspaces = [...document.querySelectorAll('.ws-row')].map(r => ({name: r.querySelector('.ws-name').value, path: r.querySelector('.ws-path').value}));
  try { await api('/api/workspaces', {file: selected, workspaces}); await loadRigs(); }
  catch (e) { $('ws-status').textContent = e.message; $('ws-status').className = 'small status-bad'; }
});

$('go').addEventListener('click', async () => {
  $('run-error').textContent = '';
  const inputs = {};
  for (const i of document.querySelectorAll('#inputs input')) inputs[i.dataset.name] = i.value;
  // Resuming sends only the old run's id: the server takes its task and inputs and turns the worktree on.
  const worker = workerChoice();
  const max_cost = worker === 'claude-code' ? '' : $('max-cost').value;  // no per-call billing to limit
  const body = resume ? {file: selected, resume: resume.id, dry: $('dry').checked, max_cost, worker}
    : {file: selected, task: $('task').value, inputs, dry: $('dry').checked, worktree: $('worktree').checked,
       max_cost, worker};
  body.auto = autoChoice();
  try {
    await api('/api/run', body);
    if (resume) endResume(); else $('task').value = '';
    fix = null; renderFix(rigs.find(x => x.file === selected));
    stick = true; poll();
  } catch (e) { $('run-error').textContent = e.message; }
});
// Enter sends, Shift+Enter breaks the line; an Enter that ends a Korean syllable being typed does neither.
$('task').addEventListener('keydown', e => {
  if (e.key !== 'Enter' || e.shiftKey || e.isComposing || e.keyCode === 229) return;
  e.preventDefault();
  if (!$('go').disabled) $('go').click();
});
// 이어서 진행: how many more runs an agent may choose and start after one. Remembered per browser.
const autoChoice = () => $('auto-on').checked ? Math.min(10, Math.max(1, Math.round(Number($('auto-n').value)) || 3)) : 0;
try { const n = Number(localStorage.getItem('rig.auto') || 0); $('auto-on').checked = n > 0; if (n > 0) $('auto-n').value = n; } catch (e) {}
for (const id of ['auto-on', 'auto-n']) $(id).addEventListener('change', async () => {
  try { localStorage.setItem('rig.auto', String(autoChoice())); } catch (e) {}
  if (ownRunning) { await api('/api/auto', {file: selected, auto: autoChoice()}).catch(e => { $('run-error').textContent = e.message; }); poll(); }
});
// "에이전트가 골라서 진행": choose the first one right now, with the runs that may follow it.
async function letAgentChoose() {
  $('run-error').textContent = '';
  const worker = workerChoice();
  try {
    await api('/api/next', {file: selected, dry: $('dry').checked, worktree: $('worktree').checked, worker,
      max_cost: worker === 'claude-code' ? '' : $('max-cost').value, auto: Math.max(0, autoChoice() - 1)});
    stick = true; poll();
  } catch (e) { $('run-error').textContent = e.message; }
}

$('stop').addEventListener('click', async () => {
  try { await api('/api/stop', {file: selected}); poll(); } catch (e) { $('run-error').textContent = e.message; }
});

const LABEL = {running: '실행 중', done: '완료', stopped: '중지됨', incomplete: '미완료', failed: '실패',
  ok: '완료', error: '오류', unreadable: '결과 불명'};
// A shift's short why (from the server's status reason): the error, the kind of stop, or why shift.json can't be read.
const STOP = {budget: '비용 상한 도달', user: '사용자가 중지'};
const reasonText = s => s.status === 'stopped' ? (STOP[s.reason] || '') : (s.reason || '');
async function poll() {
  clearTimeout(polling);
  const file = selected;
  const s = await api('/api/run?file=' + encodeURIComponent(file || '') + '&since=' + since).catch(() => null);
  if (!s || file !== selected) return;  // the selection changed meanwhile: showRunOf polls again
  renderOthers(s.others);
  nextNow = s.next || null;
  const choosing = !!(nextNow && nextNow.choosing);
  if (s.status === 'idle') {
    $('stop').hidden = !choosing; $('go').disabled = choosing;
    renderNext();
    // Nothing of this rig yet; look again while others run (they may finish and free the folder).
    if (choosing) polling = setTimeout(poll, 1000);
    else if (s.others && s.others.length) polling = setTimeout(poll, 3000);
    return;
  }
  if (live && live.seq !== s.seq && since) { since = 0; live = null; clearLive(); return poll(); }  // a new run took over
  live = s;
  $('pill').className = 'pill ' + s.status; $('pill').textContent = LABEL[s.status] || s.status;
  $('run-title').textContent = [s.dry && 'dry', s.worker === 'claude-code' && !s.dry && 'Claude Code 구독'].filter(Boolean).join(' · ');
  $('live-ask').replaceChildren(...askText(s.task, s.chosen));
  $('auto-left').textContent = s.status === 'running' && s.auto ? `이 작업 뒤로 최대 ${s.auto}번 더` : '';
  if (s.lines.length) { addSteps(s.lines); const log = $('log'); log.textContent += s.lines.join('\n') + '\n'; log.scrollTop = log.scrollHeight; since = s.total; }
  const link = $('report-link');
  link.hidden = !(s.shift_id && s.status !== 'running');
  if (s.shift_id) link.href = '/shifts/' + encodeURIComponent(s.shift_id) + '/report';
  $('go').disabled = s.status === 'running' || choosing;
  $('stop').hidden = s.status !== 'running' && !choosing;
  $('stop').disabled = s.status === 'running' && !!(s.cost && s.cost.stopping);
  if (s.worker === 'claude-code' && !s.dry) {
    $('run-cost').textContent = 'API 크레딧 안 씀' + (s.cost && s.cost.stopping ? (s.status === 'running' ? ' · 중지 중' : ' · 중지됨') : '');
  } else if (s.cost) {
    const c = s.cost;
    $('run-cost').textContent = '비용 ' + (c.unpriced ? '≥' : '') + c.spent + (c.limit ? ' / 상한 ' + c.limit : '')
      + (c.stopping === 'budget' ? ' · 상한 도달' : c.stopping ? (s.status === 'running' ? ' · 중지 중' : ' · 중지됨') : '');
  }
  if (s.shift_id) ownShift = s.shift_id;
  if (ownRunning && s.status !== 'running') finished(s.shift_id || '', s.status === 'done' ? 'done' : s.status);
  if (ownRunning !== (s.status === 'running')) { ownRunning = s.status === 'running'; renderShifts(); }  // the resume buttons
  renderLive(); renderNext();
  if (s.status === 'running' || choosing) polling = setTimeout(poll, 1000);
  if (s.status !== 'running' && settled !== s.seq) { settled = s.seq; loadShifts(); loadTodo(); }
}
let ownShift = null, ownRunning = false;
let settled = 0;  // the run whose end was already picked up in the history and the backlog

// --- the conversation -------------------------------------------------------------------------
// Each run is a request and an answer: finished ones from the history (their answer read once),
// the one going on from its log, and at the end what could come next.
const CHAT_STEP = 5;
let live = null, nextNow = null, chatCount = CHAT_STEP, chatSig = '', stick = true;
const answers = new Map();  // shift id -> {task, answer}, or null while it's being read
$('messages').addEventListener('scroll', () => { const m = $('messages'); stick = m.scrollHeight - m.scrollTop - m.clientHeight < 80; });
function toEnd() { if (stick) $('messages').scrollTop = $('messages').scrollHeight; }
function askText(task, chosen) {
  if (task.startsWith('TODO 항목 처리: ')) task = task.split('\n')[0];  // the rest is the same for every item
  return [...(chosen ? [el('span', {class: 'by'}, '🤖 에이전트가 고른 작업 · ' + chosen)] : []), task];
}
function clearLive() { $('log').textContent = ''; $('live-steps').textContent = ''; $('live-now').textContent = ''; }
// The log's lines as what the hands say to each other; the tool calls only as what's going on now.
function addSteps(lines) {
  const step = (who, text, bad) => $('live-steps').append(el('li', {class: bad ? 'bad' : ''}, ...(who ? [el('b', {}, who), ' '] : []), text));
  for (const line of lines) {
    let m;
    if ((m = /^\s+· (\S+)\s+(.*)/.exec(line))) { $('live-now').textContent = `${m[1]} · ${m[2]}`; continue; }
    if ((m = /^\s+▶ (\S+)/.exec(line))) step(m[1], '시작합니다');
    else if ((m = /^\s+↳ (\S+)\s*(.*)/.exec(line))) step(`foreman → ${m[1]}`, m[2]);
    else if ((m = /^\s+■ (\S+)\s+\[(\w+)/.exec(line))) step(m[1], m[2] === 'end_turn' ? '끝냈습니다' : `끝까지 못 했습니다 (${m[2]})`, m[2] !== 'end_turn');
    else if ((m = /^\s*((?:PR |✗ |⚠ |■ stop|changes are on|다음 작업으로 고름).*)/.exec(line))) step('', m[1], m[1][0] === '✗');
  }
}
// The run started here shows below the history until the history has it.
function renderLive() {
  const recorded = live && live.status !== 'running' && (shiftRows || []).some(r => r.id === live.shift_id && !r.machine && !r.running);
  $('progress').hidden = !live || recorded;
  if (live && live.status !== 'running') $('live-now').textContent = '';
  toEnd();
}
function renderChat() {
  const r = rigs.find(x => x.file === selected);
  if (!r || !shiftRows) return;
  const all = shiftRows.filter(s => s.rig === r.name && !(s.id === ownShift && !s.machine && ownRunning));
  const rows = all.slice(0, chatCount).reverse();
  for (const s of rows) if (!s.machine && !s.running && !answers.has(s.id)) {
    answers.set(s.id, null);
    api('/shifts/' + encodeURIComponent(s.id) + '/answer').catch(() => ({task: '', answer: ''})).then(a => { answers.set(s.id, a); renderChat(); });
  }
  const sig = JSON.stringify([rows, rows.map(s => !!answers.get(s.id)), ownRunning, all.length]);
  if (sig === chatSig) return;  // nothing new: what's opened or selected stays
  chatSig = sig;
  $('chat-more').hidden = all.length <= chatCount;
  $('chat-history').replaceChildren(...rows.flatMap(turn));
  toEnd();
}
$('chat-more').addEventListener('click', () => { chatCount += CHAT_STEP; stick = false; renderChat(); });
function turn(s) {
  const read = s.machine ? null : answers.get(s.id);
  const ask = el('div', {class: 'msg me'}, ...askText((read && read.task) || s.task || '(요구사항 없음)', s.chosen));
  const them = el('div', {class: 'msg them'});
  const head = el('div', {class: 'row'}, el('span', {class: 'pill ' + s.status}, LABEL[s.status] || s.status), prLinks(s.prs));
  them.append(head);
  if (s.title) them.append(changeTitle(s));
  const why = s.ci_failed ? 'CI 실패: ' + s.ci_failed.checks : reasonText(s);
  if (why) them.append(el('div', {class: 'small status-bad'}, why));
  if (read && read.answer) them.append(...folded(rich(read.answer)));
  them.append(el('div', {class: 'meta'}, [shiftTime(s.id), s.machine && '🖥 ' + s.machine, s.cost].filter(Boolean).join(' · ')), shiftLinks(s));
  return [ask, them];
}
// A long answer shows its start, with a button for the rest.
function folded(body) {
  if (body.textContent.length < 500 && body.children.length < 9) return [body];
  body.classList.add('clamp');
  const more = el('button', {type: 'button', class: 'link-btn', onclick: () => { more.textContent = body.classList.toggle('clamp') ? '전체 보기' : '접기'; }}, '전체 보기');
  return [body, more];
}
// The little Markdown hands write: headings, lists, code blocks and `code`; everything as text.
function rich(text) {
  const box = el('div', {class: 'rich'});
  let list = null, code = null;
  for (const line of text.split('\n')) {
    if (/^\s*```/.test(line)) { if (code) code = null; else { code = el('pre', {class: 'log'}); box.append(code); } list = null; continue; }
    if (code) { code.append(line + '\n'); continue; }
    const item = /^\s*(?:[-*]|\d+[.)])\s+(.*)/.exec(line), head = /^#{1,6}\s+(.*)/.exec(line);
    if (item) { if (!list) { list = el('ul'); box.append(list); } list.append(el('li', {}, ...inlineCode(item[1]))); continue; }
    list = null;
    if (head) box.append(el('p', {}, el('b', {}, ...inlineCode(head[1]))));
    else if (line.trim()) box.append(el('p', {}, ...inlineCode(line)));
  }
  return box;
}
// The end of the conversation: the agent is choosing, why it stopped, or what could be done next.
function renderNext() {
  const box = $('next-box');
  const busy = ownRunning || (live && live.status === 'running');
  const said = [];
  if (nextNow && nextNow.choosing) said.push(el('div', {class: 'msg them'}, '🤖 결과를 보고 다음 작업을 고르는 중입니다…'));
  else if (!busy && !resume) {
    if (nextNow && nextNow.note) said.push(el('div', {class: 'msg them'}, '🤖 ' + nextNow.note));
    const items = todoNow ? todoNow.backlog.slice(0, 3) : [];
    if (items.length) said.push(el('div', {class: 'msg them'}, '다음에 할 일을 골라 주세요. 에이전트에게 맡겨도 됩니다.',
      el('div', {class: 'picks'}, el('button', {type: 'button', class: 'primary', onclick: letAgentChoose}, '🤖 에이전트가 골라서 진행'),
        ...items.map(it => el('button', {type: 'button', class: 'secondary', onclick: () => useTodo(it.title)}, ...inlineCode(it.title))),
        ...(todoNow.backlog.length > 3 ? [el('button', {type: 'button', class: 'link-btn', onclick: () => { showView('todo'); openSheet('board'); }}, `할 일 ${todoNow.backlog.length}개 모두 보기`)] : []))));
  }
  const sig = said.map(x => x.textContent).join('|');
  if (box.dataset.sig === sig) return;
  box.dataset.sig = sig;
  box.replaceChildren(...said);
  toEnd();
}

let shiftRows = null;  // the last /api/shifts result; the filter re-renders from it
async function loadShifts() {
  shiftRows = await api('/api/shifts');
  const sync = await api('/api/sync').catch(() => ({enabled: false}));
  $('sync-note').hidden = !sync.enabled;
  if (sync.enabled) $('sync-note').textContent = `기록 공유 켜짐 (이 PC: ${sync.machine})` + (sync.error ? ' · ' + sync.error : '');
  $('sync-note').className = 'small ' + (sync.error ? 'status-bad' : 'muted');
  renderShifts();
  follow(shiftRows);
}
// A folder's last path segment, for a project without a name.
const baseName = dir => dir.split(/[\\/]/).filter(Boolean).pop() || dir;
const dirSet = ws => JSON.stringify([...new Set(ws.map(w => w.dir))].sort());
const RESUME_PROBLEM = {no_rig: '이어 하기 불가 · 같은 이름의 설정 파일이 없음', many_rigs: '이어 하기 불가 · 같은 이름의 설정 파일이 여러 개'};
function renderShifts() {
  if (!shiftRows) return;
  renderChat(); renderLive();
  const body = $('shifts'); body.textContent = '';
  const empty = text => body.append(el('tr', {}, el('td', {colspan: '5', class: 'muted small'}, text)));
  renderTabs();
  $('hist-count').textContent = shiftRows.length ? String(shiftRows.length) : '';
  $('hist-pager').textContent = '';
  if (!shiftRows.length) { empty('아직 실행 기록이 없습니다.'); return; }
  const all = histTab === 'all' ? shiftRows : shiftRows.filter(s => projectKey(s) === histTab);
  if (!all.length) { empty('이 프로젝트의 실행 기록이 없습니다.'); return; }
  const pages = Math.ceil(all.length / PAGE_SIZE);
  histPage = Math.min(Math.max(histPage, 1), pages);
  const rows = all.slice((histPage - 1) * PAGE_SIZE, histPage * PAGE_SIZE);
  renderPager(pages, all.length);
  for (const s of rows) {
    const state = el('td', {class: 'state'}, el('span', {class: 'pill ' + s.status}, LABEL[s.status] || s.status));
    const why = reasonText(s);
    if (why) state.append(el('div', {class: 'small muted why', title: why}, why));
    if (s.findings) state.append(el('div', {class: 'small muted'}, '발견 ' + s.findings));
    if (s.ci_failed) state.append(el('div', {class: 'small ci-failed', title: s.ci_failed.checks}, 'CI 실패: ' + s.ci_failed.checks));
    const links = shiftLinks(s);
    body.append(el('tr', {},
      taskCell(s), state, el('td', {class: 'prs'}, prLinks(s.prs)), el('td', {class: 'num'}, s.cost), el('td', {}, links)));
  }
}
// What can be opened or done for a shift: its log, its report, continuing it.
function shiftLinks(s) {
  const links = el('span', {class: 'row links'});
  if (s.log) links.append(el('a', {href: '#viewer', onclick: e => { e.preventDefault(); openLog(s.id); }}, '로그'));
  if (s.machine) links.append(el('span', {class: 'small muted', title: '로그와 리포트는 그 PC에만 있습니다'}, '다른 PC'));
  else if (!s.running) links.append(el('a', {href: '/shifts/' + encodeURIComponent(s.id) + '/report', target: '_blank'}, '리포트'));
  if (s.resumable && s.resume_file) {
    const label = s.ci_failed ? 'CI 고치기' : '이어 하기';
    const b = el('button', {type: 'button', class: 'secondary resume', 'aria-label': `실행 ${s.id} ${label}`, onclick: () => startResume(s)}, label);
    if (ownRunning) { b.disabled = true; b.title = '실행 중에는 이어 할 수 없습니다'; }
    links.append(b);
  } else if (s.resume_problem) {
    links.append(el('span', {class: 'small muted'}, RESUME_PROBLEM[s.resume_problem] || ''));
  }
  return links;
}
// Pages of the history: newest first, PAGE_SIZE runs each; the page stays put while the list refreshes.
const PAGE_SIZE = 15;
let histPage = 1;
function goPage(n) {
  histPage = n;
  renderShifts();
  $('hist-box').scrollIntoView({behavior: 'smooth', block: 'start'});
}
function renderPager(pages, total) {
  const nav = $('hist-pager');
  if (pages <= 1) return;
  const button = (label, n, attrs = {}) => el('button', {type: 'button', class: 'page', onclick: () => goPage(n), ...attrs}, label);
  nav.append(button('‹ 이전', histPage - 1, histPage === 1 ? {disabled: ''} : {'aria-label': '이전 페이지'}));
  // Every page when there are few; else the first, the last and two around the current one, with … between.
  const shown = pages <= 9 ? Array.from({length: pages}, (_, i) => i + 1)
    : [...new Set([1, pages, histPage - 2, histPage - 1, histPage, histPage + 1, histPage + 2])]
      .filter(n => n >= 1 && n <= pages).sort((a, b) => a - b);
  let last = 0;
  for (const n of shown) {
    if (n - last > 1) nav.append(el('span', {class: 'gap'}, '…'));
    nav.append(button(String(n), n, n === histPage ? {'aria-current': 'page'} : {'aria-label': n + '페이지'}));
    last = n;
  }
  nav.append(button('다음 ›', histPage + 1, histPage === pages ? {disabled: ''} : {'aria-label': '다음 페이지'}));
  const from = (histPage - 1) * PAGE_SIZE + 1;
  nav.append(el('span', {class: 'small muted range'}, `${from}–${Math.min(histPage * PAGE_SIZE, total)} / ${total}`));
}
// "serve: …" with its area as a chip; the request itself for a run that named no change.
function changeTitle(s) {
  const head = el('div', {class: 'change'});
  const m = s.title && /^([^:：\s][^:：]{0,24})[:：]\s*(.+)$/.exec(s.title);
  if (m) head.append(el('span', {class: 'area'}, m[1]), m[2]); else head.append(s.title || s.task || '(요구사항 없음)');
  return head;
}
// The request column, in three lines: what the run changed (its TITLE, the PR's title) with
// its area as a chip, or the request itself while it runs or when it named no change; then the
// request (when there was a title); then when, which setting and which project.
function taskCell(s) {
  const cell = el('td', {class: 'task'}, changeTitle(s));
  if (s.title && s.task) cell.append(el('div', {class: 'ask', title: s.task}, '요청 · ' + s.task));
  const where = s.workspaces.length ? s.workspaces.map(w => w.name || baseName(w.dir)).join(' · ') : '';
  cell.append(el('div', {class: 'meta', title: s.id + (s.workspaces.length ? '\n' + s.workspaces.map(w => w.dir).join('\n') : '')},
    [shiftTime(s.id), s.machine && '🖥 ' + s.machine, s.rig, where].filter(Boolean).join(' · ')));
  return cell;
}
// "20261021-101500" -> "10/21 10:15"; anything else as it is.
function shiftTime(id) {
  const m = /^\d{4}(\d\d)(\d\d)-(\d\d)(\d\d)/.exec(id);
  return m ? `${m[1]}/${m[2]} ${m[3]}:${m[4]}` : id;
}
// One tab per project (the set of folders a run worked on), newest first, plus 전체.
// Runs from before folders were recorded go under 기타.
const projectKey = s => s.machine ? 'pc:' + s.machine : s.workspaces.length ? dirSet(s.workspaces) : 'other';
const projectLabel = s => s.machine ? s.machine : s.workspaces.length ? s.workspaces.map(w => w.name || baseName(w.dir)).join(' · ') : '기타';
// A small colored badge with the project's first letter, the same color every time.
function badge(label) {
  let h = 0;
  for (const ch of label) h = (h * 31 + ch.codePointAt(0)) % 360;
  return el('span', {class: 'badge', style: `background:hsl(${h} 45% 42%)`, 'aria-hidden': 'true'}, [...label][0].toUpperCase());
}
function renderTabs() {
  const tabs = new Map([['all', {label: '전체', count: 0, running: false}]]);
  for (const s of shiftRows || []) {
    const key = projectKey(s);
    if (!tabs.has(key)) tabs.set(key, {label: projectLabel(s), count: 0, running: false, title: s.workspaces.map(w => w.dir).join('\n')});
    for (const k of ['all', key]) { tabs.get(k).count++; tabs.get(k).running ||= s.running; }
  }
  if (!tabs.has(histTab)) histTab = 'all';
  const box = $('hist-tabs'); box.textContent = '';
  for (const [key, t] of tabs) {
    const b = el('button', {type: 'button', role: 'tab', class: 'tab', 'aria-selected': String(key === histTab),
                            tabindex: key === histTab ? '0' : '-1', title: t.title || '',
                            onclick: () => { histTab = key; histPage = 1; try { localStorage.setItem('rig.histTab', key); } catch (e) {} renderShifts(); }});
    if (key !== 'all') b.append(badge(t.label));
    b.append(t.label, el('span', {class: 'count'}, String(t.count)));
    if (t.running) b.append(el('span', {class: 'dot', title: '실행 중'}));
    box.append(b);
  }
  return tabs;
}
// Arrow keys move between tabs.
$('hist-tabs').addEventListener('keydown', e => {
  if (!['ArrowLeft', 'ArrowRight'].includes(e.key)) return;
  const all = [...$('hist-tabs').querySelectorAll('.tab')];
  const i = all.indexOf(document.activeElement);
  const next = all[(i + (e.key === 'ArrowRight' ? 1 : -1) + all.length) % all.length];
  if (next) { next.click(); $('hist-tabs').querySelectorAll('.tab')[all.indexOf(next)].focus(); }
});
// "#56 병합됨" links to each of a shift's PRs.
const PR_STATE = {merged: '병합됨', closed: '닫힘', open: '열림'};
function prLinks(prs) {
  const box = el('span', {class: 'row'});
  for (const p of prs || []) {
    box.append(el('a', {href: p.url, target: '_blank', rel: 'noopener', class: 'pr ' + p.state},
      (p.number ? '#' + p.number : 'PR') + ' ' + (PR_STATE[p.state] || '')));
  }
  return box;
}
// While a shift runs, shift.json has no PR yet; take it from the "PR opened/updated: <url>" log line.
function prsFromLog(text) {
  const out = [];
  for (const m of text.matchAll(/PR (?:opened|updated): (\S+\/pull\/(\d+))/g)) out.push({url: m[1], number: Number(m[2]), state: 'open'});
  return out;
}
// Runs started elsewhere (rig run in a terminal) show in the conversation as running; say when they end.
let elsewhere = new Set();
function follow(rows) {
  const now = new Set(rows.filter(s => s.running && s.id !== ownShift).map(s => s.id));
  for (const id of elsewhere) {
    const s = rows.find(r => r.id === id);
    if (s && !s.running && id !== ownShift && id !== viewing) finished(id, s.status, reasonText(s));
  }
  elsewhere = now;
}
// Pick up runs started elsewhere (rig run in a terminal) and ones that finished.
setInterval(() => { if (!document.hidden) loadShifts().catch(() => {}); }, 5000);

let viewing = null, vSince = 0, vTimer = null, vRunning = false;
function openLog(id) {
  viewing = id; vSince = 0; vRunning = false; $('v-log').textContent = ''; $('v-pr').textContent = '';
  const row = (shiftRows || []).find(r => r.id === id);
  $('viewer-h').textContent = '실행 로그 · ' + id + (row && (row.title || row.task) ? ' · ' + (row.title || row.task) : '');
  $('v-report').href = '/shifts/' + encodeURIComponent(id) + '/report';
  openSheet('viewer');
  pollLog();
}
async function pollLog() {
  clearTimeout(vTimer);
  const id = viewing;
  if (!id) return;
  const s = await api('/shifts/' + encodeURIComponent(id) + '/log?since=' + vSince).catch(() => null);
  if (!s || id !== viewing) return;
  if (s.lines.length) { const log = $('v-log'); log.textContent += s.lines.join('\n') + '\n'; log.scrollTop = log.scrollHeight; vSince = s.total; }
  const state = s.status;
  $('v-pill').className = 'pill ' + state; $('v-pill').textContent = LABEL[state] || state;
  $('v-reason').textContent = reasonText(s);
  $('v-report').hidden = s.running;
  const prs = s.prs && s.prs.length ? s.prs : prsFromLog($('v-log').textContent);
  $('v-pr').replaceChildren(prLinks(prs));
  if (vRunning && !s.running) finished(id, state, reasonText(s));
  vRunning = s.running;
  if (s.running) vTimer = setTimeout(pollLog, 1000); else loadShifts();
}

// When a run ends: the tab title says so, and a desktop notification if allowed.
const TITLE = document.title;
function finished(id, state, reason = '') {
  const what = (state === 'ok' || state === 'done' ? '✓ ' : '✗ ') + LABEL[state];
  document.title = what + ' · ' + TITLE;
  if (window.Notification && Notification.permission === 'granted') {
    try { new Notification('rig 실행 ' + LABEL[state], {body: id + (reason ? ' · ' + reason : '')}); } catch (e) {}
  }
}
document.addEventListener('visibilitychange', () => { if (!document.hidden) document.title = TITLE; });
function notifyButton() {
  const b = $('notify');
  b.hidden = !(window.Notification && Notification.permission === 'default');
}
$('notify').addEventListener('click', async () => {
  try { await Notification.requestPermission(); } catch (e) {}
  notifyButton();
});
notifyButton();
$('v-close').addEventListener('click', () => $('viewer').close());
$('viewer').addEventListener('close', () => { viewing = null; clearTimeout(vTimer); });

// Skin: 기본 (follows the system's light/dark) or 터미널; remembered per browser, applied in <head> before paint.
$('skin').value = document.documentElement.dataset.skin || '';
$('skin').addEventListener('change', () => {
  const v = $('skin').value;
  if (v) document.documentElement.dataset.skin = v; else delete document.documentElement.dataset.skin;
  try { if (v) localStorage.setItem('rig.skin', v); else localStorage.removeItem('rig.skin'); } catch (e) {}
});
// Worker: the API, or the local Claude Code on the user's subscription. Remembered per browser.
const workerChoice = () => document.querySelector('input[name=worker]:checked').value;
function workerChanged() {
  const cc = workerChoice() === 'claude-code';
  // The subscription isn't billed per call, so the cost limit doesn't apply there.
  document.querySelector('.cost-field').hidden = cc;
  $('opts-sum').textContent = '· ' + (cc ? 'Claude Code 구독' : 'API 키');
  try { localStorage.setItem('rig.worker', workerChoice()); } catch (e) {}
}
for (const r of document.querySelectorAll('input[name=worker]')) r.addEventListener('change', workerChanged);
async function loadWorkers() {
  let saved = null;
  try { saved = localStorage.getItem('rig.worker'); } catch (e) {}
  const w = await api('/api/workers').catch(() => ({claude_code: false}));
  $('worker-cc').disabled = !w.claude_code;
  $('worker-note').textContent = w.claude_code ? ''
    : 'Claude Code(claude)가 설치돼 있지 않아 구독 방식을 쓸 수 없습니다. 설치 후 터미널에서 claude → /login 으로 로그인하세요.';
  const pick = document.querySelector(`input[name=worker][value="${saved === 'claude-code' && w.claude_code ? 'claude-code' : 'api'}"]`);
  pick.checked = true;
  workerChanged();
}

let fix = null, resume = null;  // resume: the stopped run being continued (startResume), or null
async function start() {
  const params = new URLSearchParams(location.search);
  if (params.has('fix')) {
    try {
      const f = await api('/api/finding?shift=' + encodeURIComponent(params.get('fix')) + '&n=' + encodeURIComponent(params.get('n')));
      fix = {workspaces: f.workspaces, ambiguous: !!f.ambiguous, pick: true};
      $('task').value = f.task;
      $('worktree').checked = true;
    } catch (e) { $('run-error').textContent = e.message; }
    history.replaceState(null, '', '/');  // a reload shouldn't overwrite edits to the task
  }
  await loadRigs().catch(e => { $('rigs').textContent = e.message; });
  if (!rigs.length) openSheet('settings');  // nothing to talk to yet
}
start().then(loadTodo);
loadWorkers();
loadShifts();
poll();
</script>
</body>
</html>
"""
