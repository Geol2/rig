"""Running a shift: every hand along the lines, or whatever the foreman delegates."""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from rig import cost, publish, worktree
from rig.graph import layers, upstreams
from rig.hand import HandResult, Worker
from rig.report import TITLE_CHARS, TITLE_LINE, findings_of, read_summary, stated_title
from rig.spec import Publish, Rig
from rig.tools import Toolbox, ToolError

Event = Callable[[str], None]
ToolFactory = Callable[..., Toolbox]


@dataclass(frozen=True)
class ShiftEvent:
    """A machine-readable change in a shift's state, alongside the progress lines meant for people.

    "finished" comes once at the end, including after a crash, but not on Ctrl-C/cancel.
    """

    kind: str  # started | finished
    shift_id: str
    dir: Path
    # finished: ok, error, stopped (as in shift.json)
    data: dict[str, Any] = field(default_factory=dict)


StatusHandler = Callable[[ShiftEvent], None]


@dataclass
class Shift:
    id: str
    dir: Path
    # Keyed by hand name in lines mode; "foreman" and "<hand>#<n>" in foreman mode.
    results: dict[str, HandResult] = field(default_factory=dict)
    # The hands of the last stage in lines mode, in YAML order; [foreman result] in foreman mode.
    finals: list[HandResult] = field(default_factory=list)
    ok: bool = False
    # One per git repository the shift works in (several with `workspaces`), branch rig/<id> in each
    # (or rig/<id>-2, ... in a repo where that's already taken).
    worktrees: list[worktree.Worktree] = field(default_factory=list)
    outcomes: list[worktree.Outcome] = field(default_factory=list)
    # Checked `rig run -i` values with defaults filled in.
    inputs: dict[str, str] = field(default_factory=dict)
    # Running cost and stop state shared with the worker.
    meter: cost.Meter = field(default_factory=cost.Meter)
    # Pull requests opened for the branch (publish.pr), one per changed repo.
    prs: list[publish.PullRequest] = field(default_factory=list)
    # "<Type>: <message>" if the shift crashed, "interrupted" on Ctrl-C/cancel; None otherwise.
    error: str | None = None
    # Id of the stopped shift this one continues (`rig run --resume`).
    resumed_from: str | None = None
    # The projects' own rules added to every hand's role (rig.rules), when the rig has project_rules.
    rules: str = ""
    # The rig's project folders, [{"name": "" for a single workspace, "dir": resolved path}]: the
    # original folders, not the worktree copies, so `rig serve` knows which project a shift worked on.
    workspaces: list[dict[str, str]] = field(default_factory=list)

    @property
    def final(self) -> HandResult | None:
        """The last final result; see `finals` for all of them when the last stage is parallel."""
        return self.finals[-1] if self.finals else None

    @property
    def worktree(self) -> worktree.Worktree | None:
        """The (first) worktree; the only one with a single workspace."""
        return self.worktrees[0] if self.worktrees else None

    @property
    def outcome(self) -> worktree.Outcome | None:
        return self.outcomes[0] if self.outcomes else None

    @property
    def branch(self) -> str | None:
        """The branch holding the shift's changes in the first repo that changed, if any.

        Usually rig/<id> everywhere, but a repo where that was taken gets rig/<id>-2, ...
        """
        return next((wt.branch for wt, o in zip(self.worktrees, self.outcomes) if o.changed), None)

    def committed(self) -> list[tuple[worktree.Worktree, worktree.Outcome]]:
        """Worktrees whose changes were committed to the branch."""
        return [(wt, o) for wt, o in zip(self.worktrees, self.outcomes) if o.changed and not o.kept_at]


# Closing tags of build_prompt's own blocks (and the resume block's), e.g. "</handoff>" or "</ Task >";
# not "</taskbar>", "</task-list>" or "</handoff.v2>".
_CLOSING_TAG = re.compile(r"</(?=\s*(?:task|inputs|input|handoff|instructions|resumed|previous)(?![\w:.-]))",
                          re.IGNORECASE)


def _neutralize(text: str) -> str:
    """Write closing tags of the prompt's blocks as `<\\/tag>` so content can't end a block early."""
    return _CLOSING_TAG.sub(r"<\\/", text)


def build_prompt(
    task: str, handoffs: dict[str, str], instructions: str | None = None, inputs: dict[str, str] | None = None,
    resumed: str | None = None,
) -> str:
    # `resumed` is load_resume's ready-made block (its contents already neutralized), so it goes in as is.
    parts = [resumed] if resumed else []
    parts.append(f"<task>\n{_neutralize(task)}\n</task>")
    if inputs:
        lines = "\n".join(f'<input name="{name}">{_neutralize(value)}</input>' for name, value in inputs.items())
        parts.append(f"<inputs>\n{lines}\n</inputs>")
    for name, output in handoffs.items():
        parts.append(f'<handoff from="{name}">\n{_neutralize(output)}\n</handoff>')
    if instructions:
        parts.append(f'<instructions from="foreman">\n{_neutralize(instructions)}\n</instructions>')
    return "\n\n".join(parts)


def new_shift(root: Path) -> Shift:
    base = datetime.now().strftime("%Y%m%d-%H%M%S")
    shifts = root / ".rig" / "shifts"
    shifts.mkdir(parents=True, exist_ok=True)
    # Two shifts in the same second get base, base-2, base-3, ...; mkdir claims each one atomically.
    # "-" sorts before digits, so these still sort after base and before the next second.
    n = 1
    while True:
        shift_id = base if n == 1 else f"{base}-{n}"
        d = shifts / shift_id
        try:
            d.mkdir(exist_ok=False)
        except FileExistsError:
            n += 1
            continue
        return Shift(id=shift_id, dir=d)


PROGRESS_LOG = "progress.log"
RUNNING = "running.json"


class _Progress:
    """Copies progress lines to the shift folder, so `rig serve` can show a shift started from the CLI.

    `running.json` (pid, rig, task, workspaces) is there while the shift runs and removed when it ends.
    """

    def __init__(self, shift: Shift, rig: str, task: str, show: Event):
        self.show = show
        self.running = shift.dir / RUNNING
        # errors="replace" here and for the .md / shift.json writes: a lone surrogate in the task
        # (from argv) or a hand's output becomes "?" instead of crashing the shift.
        self.running.write_text(json.dumps({"pid": os.getpid(), "rig": rig, "task": task,
                                            "started": datetime.now().isoformat(timespec="seconds"),
                                            "workspaces": shift.workspaces},
                                           ensure_ascii=False), encoding="utf-8", errors="replace")
        self.log = (shift.dir / PROGRESS_LOG).open("a", encoding="utf-8", errors="replace")

    def event(self, line: str) -> None:
        self.show(line)
        if not self.log.closed:
            self.log.write(line + "\n")
            self.log.flush()

    def close(self) -> None:
        self.log.close()
        self.running.unlink(missing_ok=True)


def recorded_start(shift_dir: Path) -> dict[str, Any] | None:
    """The shift's running.json whether or not its process still runs (None without one)."""
    try:
        info = json.loads((shift_dir / RUNNING).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) else None


def live(shift_dir: Path) -> dict[str, Any] | None:
    """The shift's running.json while the process that runs it is alive, else None."""
    try:
        info = json.loads((shift_dir / RUNNING).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pid = info.get("pid") if isinstance(info, dict) else None
    # A process killed outright leaves running.json behind; don't show that shift as running forever.
    return info if isinstance(pid, int) and _alive(pid) else None


def _alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)  # signal 0: only checks that the process exists
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


class ShiftNotFound(ValueError):
    """No shift by that id (or no shifts at all); the message says which."""


def find_shift(shifts_dir: Path, which: str) -> Path:
    """Shift `which` (`last` or an id) in shifts_dir; an id that points outside it counts as no shift."""
    if which == "last":
        shifts = sorted(d for d in shifts_dir.iterdir() if d.is_dir()) if shifts_dir.is_dir() else []
        if not shifts:
            raise ShiftNotFound("no shifts yet")
        return shifts[-1]
    d = (shifts_dir / which).resolve()
    if d.parent != shifts_dir.resolve() or not d.is_dir():
        raise ShiftNotFound(f"no shift {which!r} (run `rig logs` to list shifts)")
    return d


class ResumeError(ValueError):
    """`rig run --resume` can't continue that shift; the message says why."""


@dataclass
class Resume:
    """What a new shift needs to continue a stopped one (`rig run --resume`)."""

    shift_id: str
    task: str
    inputs: dict[str, str]
    # Resolved repo path → (the old shift's branch, full sha of its tip): where the new branch starts.
    starts: dict[Path, tuple[str, str]]
    why: str  # how the old shift ended, e.g. "interrupted"
    context: str  # the whole <resumed> block for the prompt of the hand(s) that pick the work up
    # Resolved repo path → the old shift's still-open PR there; the new branch is pushed onto its
    # branch so that PR is updated instead of a second one opened.
    prs: dict[Path, publish.PullRequest] = field(default_factory=dict)


EXCERPT_CHARS = 1500
CI_FAILED = "not merged: CI failed: "  # the note publish leaves on a PR whose checks failed


def _open_prs(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """The shift's PR entries that were opened and are neither merged nor closed."""
    prs = summary.get("prs")
    return [pr for pr in prs if isinstance(pr, dict) and pr.get("url") and not pr.get("merged")
            and not pr.get("closed")] if isinstance(prs, list) else []


def ci_failed_pr(summary: dict[str, Any]) -> dict[str, Any] | None:
    """The shift's first PR left open because its CI checks failed (not after updating the branch), if any."""
    return next((pr for pr in _open_prs(summary)
                 if isinstance(pr.get("note"), str) and pr["note"].startswith(CI_FAILED)), None)


def _why(summary: dict[str, Any]) -> str:
    """How a shift ended, in a few words; an error wins over a stop, as in `rig logs`."""
    error, stopped = summary.get("error"), summary.get("stopped")
    if error == "interrupted":
        return "interrupted"
    if error:
        why = f"failed: {error}"
        return why if len(why) <= 80 else why[:79] + "…"
    if stopped == "budget":
        return "cost limit reached"
    if stopped:
        return "stopped by user"
    ci = ci_failed_pr(summary)
    if ci:
        number = ci.get("number")
        on = f"PR #{number}" if isinstance(number, int) else "the PR"
        return f"CI failed on {on}: {ci['note'][len(CI_FAILED):]}"
    return "incomplete: a hand didn't finish cleanly"


def load_resume(root: Path, rig: Rig, which: str) -> Resume:
    """Read shift `which` (`last` or an id) and check it can be continued; creates nothing."""
    try:
        shift_dir = find_shift(root / ".rig" / "shifts", which)
    except ShiftNotFound as e:
        raise ResumeError(str(e)) from None
    old = shift_dir.name
    info = live(shift_dir)
    if info:
        raise ResumeError(f"shift {old} is still running (pid {info.get('pid')}); wait for it or stop it first")
    summary, reason = read_summary(shift_dir)
    if reason is None and not (shift_dir / "shift.json").exists():
        reason = "missing"  # read_summary treats that as merely incomplete, but there's nothing to go on
    if reason is not None:
        raise ResumeError(f"cannot read {old}/shift.json ({reason}); nothing to resume from")
    # A shift that finished ok is only continued to fix the CI checks that kept its PR from merging.
    fix_ci = bool(summary.get("ok") and not summary.get("error") and not summary.get("stopped"))
    failed = ci_failed_pr(summary)
    if fix_ci and not failed:
        raise ResumeError(f"shift {old} finished ok; nothing to resume")
    if summary.get("rig") != rig.name:
        raise ResumeError(f"shift {old} was run by rig '{summary.get('rig')}', not '{rig.name}' "
                          "(use -f to pick that rig file)")
    task = summary.get("task")
    if not isinstance(task, str) or not task.strip():
        raise ResumeError(f"shift {old} recorded no task; nothing to resume")
    entries = [w for w in summary.get("worktrees") or [] if isinstance(w, dict)]
    for w in entries:
        if w.get("kept_at"):
            raise ResumeError(f"shift {old} kept its worktree at {w['kept_at']} because the commit failed; "
                              "commit or remove it first")
    committed = [w for w in entries if w.get("changed") and w.get("commit")]
    if not committed:
        hint = f"; try `rig run --resume {summary['resumed_from']}`" if summary.get("resumed_from") else ""
        raise ResumeError(f"shift {old} left no committed branch (no changes, or run without --worktree){hint}")
    for w in committed:
        for field in ("repo", "branch", "base"):
            if not isinstance(w.get(field), str):
                raise ResumeError(f"cannot read {old}/shift.json (worktree entry has no valid {field}); "
                                  "nothing to resume from")

    repos = {worktree.repo_of(folder) for folder in rig.workspace_dirs(root).values()}
    starts: dict[Path, tuple[str, str]] = {}
    stats: list[tuple[Path, str]] = []
    for w in committed:
        repo = Path(w["repo"]).resolve()
        if repo not in repos:
            continue
        branch = w["branch"]
        try:
            sha = worktree.git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", cwd=repo).strip()
        except worktree.GitError:
            sha = ""
        if not sha:
            raise ResumeError(f"branch {branch} of shift {old} no longer exists (merged or deleted)")
        starts[repo] = (branch, sha)
        stats.append((repo, worktree.git("diff", "--stat", f"{w['base']}..{branch}", cwd=repo).rstrip()))
    if not starts:
        raise ResumeError(f"none of shift {old}'s branches are in this rig's repositories")

    prs: dict[Path, publish.PullRequest] = {}
    for pr in _open_prs(summary):
        repo = Path(str(pr.get("repo"))).resolve()
        if repo in starts and repo not in prs and isinstance(pr.get("branch"), str):
            number = pr.get("number")
            prs[repo] = publish.PullRequest(repo=repo, branch=pr["branch"], url=str(pr["url"]),
                                            number=number if isinstance(number, int) else None,
                                            note=str(pr.get("note") or ""))

    why = _why(summary)
    branches = ", ".join(dict.fromkeys(b for b, _ in starts.values()))
    changes = stats[0][1] if len(stats) == 1 else "\n".join(f"{repo.name}:\n{stat}" for repo, stat in stats)
    if fix_ci and failed:
        checks = failed["note"][len(CI_FAILED):]
        lines = [
            f'<resumed from="{old}">',
            f"This task was done in shift {old} and pull request {_neutralize(str(failed['url']))} was opened, "
            f"but CI failed on it ({_neutralize(checks)}).",
            f"Its changes are already in your workspace, committed on {branches}:",
            _neutralize(changes),
        ]
    else:
        lines = [
            f'<resumed from="{old}">',
            f"This task was started before, in shift {old}, which stopped before finishing ({_neutralize(why)}).",
            f"Its changes are already in your workspace, committed on {branches}:",
            _neutralize(changes),
        ]
        for still_open in prs.values():
            lines.append(f"Its pull request {_neutralize(str(still_open.url))} is still open; "
                         "what you commit updates it.")
    excerpts = []
    for key in summary.get("hands") or {}:
        path = shift_dir / f"{key.replace('#', '-')}.md"
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        cut = text[:EXCERPT_CHARS] + ("…" if len(text) > EXCERPT_CHARS else "")
        excerpts.append(f'<previous from="{key}">\n{_neutralize(cut)}\n</previous>')
    if excerpts:
        lines += ["What its hands reported (start of each reply):", *excerpts]
    if fix_ci and failed:
        lines.append("Don't redo the task. Fix what makes those checks fail: reproduce the failures locally by "
                     "running the tests and linters, then fix them. Your commits go to the same pull request.")
    else:
        lines.append("Don't redo what is already done. Check the current state, then finish only what is left.")
    lines.append("</resumed>")
    inputs = {str(k): str(v) for k, v in (summary.get("inputs") or {}).items()}
    return Resume(shift_id=old, task=task, inputs=inputs, starts=starts, why=why,
                  context="\n".join(lines), prs=prs)


async def run_shift(
    rig: Rig,
    task: str,
    worker: Worker,
    root: Path,
    on_event: Event = print,
    use_worktree: bool = False,
    verbose: bool = True,
    inputs: dict[str, str] | None = None,
    meter: cost.Meter | None = None,
    on_status: StatusHandler | None = None,
    resume: Resume | None = None,
) -> Shift:
    # A PR needs the branch a worktree shift makes; resuming continues from the old shift's branch.
    use_worktree = use_worktree or rig.publish.pr or resume is not None
    dirs = rig.workspace_dirs(root)
    # One folder, or {name: folder} for several projects.
    workspace: Path | dict[str, Path] = dirs if rig.workspaces else dirs["."]
    values = rig.resolve_inputs(inputs or {})  # raises InputError before anything is created
    shift = new_shift(root)
    shift.workspaces = _workspace_record(dirs)  # before worktrees replace `workspace`
    if on_status:
        on_status(ShiftEvent("started", shift.id, shift.dir))  # before any progress line
    progress = _Progress(shift, rig.name, task, on_event)
    on_event = progress.event
    finished = False  # "finished" goes out once, whichever way the shift ends
    try:
        shift.inputs = values
        shift.resumed_from = resume.shift_id if resume else None
        meter = meter or cost.Meter()
        if meter.limit is None:
            meter.limit = rig.max_cost_usd
        shift.meter = meter
        if hasattr(worker, "meter"):
            worker.meter = meter
        mode = "foreman" if rig.foreman else "lines"
        on_event(f"shift {shift.id} · rig '{rig.name}' · {mode}")
        if resume:
            on_event(f"  resuming {resume.shift_id} ({resume.why})")
        if rig.rules:
            from rig import rules

            source = rig.rules
            if source.from_ == "git":  # the pinned commit (fetched if this machine doesn't have it yet)
                rules.fetch(root, source.repo, source.ref, source.commit)
            folders = rules.folders(source, dirs, root)
            shift.rules = rules.preamble(folders, rules.describe(source))
            files = [f["file"] for f in rules.found(folders)]
            on_event(f"  working rules ({rules.describe(source)}): {', '.join(files)}" if files
                     else f"  working rules ({rules.describe(source)}): no CLAUDE.md / AGENTS.md found")
        for line in [*rig.hand_warnings(), *cost.price_warnings(rig.models(), meter.limit)]:
            on_event(line)

        env = None
        if use_worktree:
            # Raises GitError before any hand runs if a workspace isn't in a git repo.
            sync = rig.publish if rig.publish.pr and rig.publish.sync else None
            workspace, run_wt = _make_worktrees(shift, workspace, root, rig.run.workspace, on_event, sync,
                                                starts=resume.starts if resume else None)
            env = run_wt.env  # so hands' `run git ...` works in the worktree too

        def tools(names: list[str], label: str, extra: dict | None = None) -> Toolbox:
            on_call = (lambda line: on_event(f"    · {label:<12} {line}")) if verbose else None
            return Toolbox(workspace, names, extra=extra, run_policy=rig.run, env=env, on_call=on_call, search_policy=rig.search)

        def record(key: str, res: HandResult) -> None:
            shift.results[key] = res
            stem = key.replace('#', '-')
            (shift.dir / f"{stem}.md").write_text(res.output, encoding="utf-8", errors="replace")
            _write_transcript(shift.dir / f"{stem}.transcript.json", res)
            if res.stop_reason == "refusal":
                # Say which hand was declined and why, right in the progress output.
                on_event(f"  ✗ {key}: {res.output}")

        try:
            resumed = resume.context if resume else None
            if rig.foreman:
                await _run_foreman(rig, task, worker, shift, record, on_event, tools, resumed=resumed)
            else:
                await _run_lines(rig, task, worker, shift, record, on_event, tools, resumed=resumed)
        except Exception as e:
            # Keep what the shift got done; shift.json records the crash instead of a traceback.
            shift.ok = False
            shift.error = f"{type(e).__name__}: {e}"
            on_event(f"✗ shift failed: {shift.error}")
        except BaseException:
            shift.ok = False
            shift.error = "interrupted"
            raise
        finally:
            if shift.worktrees:
                # Even if the shift crashed, keep whatever the hands wrote on the branch.
                title, summary = change_title(shift, task)
                excerpt = "\n".join(summary.splitlines()[:COMMIT_BODY_LINES]).strip()
                message = "\n\n".join(filter(None, [
                    f"rig: {title}", excerpt,
                    f"Shift {shift.id} of rig '{rig.name}' ({'ok' if shift.ok else 'incomplete'}).",
                ]))
                several = len(shift.worktrees) > 1
                for wt in shift.worktrees:
                    try:
                        out = worktree.finish(wt, message)
                    except Exception as e:
                        # finish can still fail outside its git guard (diff/remove, missing dir);
                        # report the worktree as kept so the other worktrees and shift.json still happen.
                        out = worktree.Outcome(changed=True, commit=None, stat="", kept_at=wt.path,
                                               error=f"{type(e).__name__}: {e}")
                    shift.outcomes.append(out)
                    _report_worktree(wt, out, on_event, label=f" {wt.repo.name}" if several else "")
            summary = _write_summary(shift, rig, mode, task, meter)

        # A crashed shift keeps its branch for a look, but doesn't go to GitHub.
        if rig.publish.pr and shift.committed() and not shift.error:
            await _publish(rig, task, shift, on_event, reuse=resume.prs if resume else {})
            summary = _write_summary(shift, rig, mode, task, meter)  # again, now with the PRs

        on_event(cost.summary(summary["totals"]))
        if meter.stop_reason:
            on_event(f"✗ stopped: {meter.message()}")
        on_event(f"logs → {shift.dir}")
        if on_status:
            finished = True
            on_status(ShiftEvent("finished", shift.id, shift.dir,
                                 {"ok": shift.ok, "error": shift.error, "stopped": meter.stop_reason}))
        return shift
    except Exception as e:
        # A crash outside the hands (a worktree, publishing, shift.json) still ends the shift for listeners.
        if on_status and not finished:
            finished = True
            on_status(ShiftEvent("finished", shift.id, shift.dir,
                                 {"ok": False, "error": f"{type(e).__name__}: {e}",
                                  "stopped": meter.stop_reason if meter is not None else None}))
        raise
    finally:
        progress.close()


def _workspace_record(dirs: dict[str, Path]) -> list[dict[str, str]]:
    """`rig.workspace_dirs(...)` as recorded in shift.json / running.json: "" names a single workspace."""
    return [{"name": "" if n == "." else n, "dir": d.as_posix()} for n, d in dirs.items()]


def _write_summary(shift: Shift, rig: Rig, mode: str, task: str, meter: cost.Meter) -> dict[str, Any]:
    summary = {
        "rig": rig.name,
        "workspaces": shift.workspaces,
        "mode": mode,
        "task": task,
        # The final reply's TITLE line (what the shift changed), or None; see report.title_of.
        "title": next((t for t in (stated_title(r.output) for r in shift.finals) if t), None),
        "inputs": shift.inputs,
        "ok": shift.ok,
        "error": shift.error,
        "resumed_from": shift.resumed_from,
        "branch": shift.branch,
        "worktrees": [
            {"repo": str(wt.repo), "branch": wt.branch, "base": wt.base, "commit": out.commit, "changed": out.changed,
             "kept_at": str(out.kept_at) if out.kept_at else None}
            for wt, out in zip(shift.worktrees, shift.outcomes)
        ],
        "hands": {
            k: {"stop_reason": r.stop_reason, "turns": r.turns, "model": r.model, "input_tokens": r.input_tokens,
                "output_tokens": r.output_tokens, "cache_read_tokens": r.cache_read_tokens,
                "cache_write_tokens": r.cache_write_tokens, "cost_usd": r.cost_usd,
                # Whether the hand has output.schema, so the report can tell a reviewer that gave no findings.
                "structured": _structured(rig, r.name)}
            for k, r in shift.results.items()
        },
        "totals": _totals(list(shift.results.values())),
        # Findings across all hands' JSON outputs, so the serve history needn't re-read every output.
        "findings": sum(len(findings_of(r.output) or []) for r in shift.results.values()),
        # Keys of the hands whose replies are the shift's result (the last stage, or "foreman").
        "final": [r.name for r in shift.finals],
        "prs": [pr.as_dict() for pr in shift.prs],
        "max_cost_usd": meter.limit,
        "stopped": meter.stop_reason,
    }
    # Write a temp file and swap it in: a crash or full disk mid-write must not leave half a JSON.
    tmp = shift.dir / "shift.json.tmp"
    try:
        tmp.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8", errors="replace")
        os.replace(tmp, shift.dir / "shift.json")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return summary


def _structured(rig: Rig, name: str) -> bool:
    """Whether hand `name` has an output schema; False for a name the rig doesn't define."""
    spec = rig.foreman if name == "foreman" and rig.foreman else rig.hands.get(name)
    return bool(spec and spec.output)


def _totals(results: list[HandResult]) -> dict[str, Any]:
    """Token sums over all hands; cost_usd is None if any hand that used tokens has no known price."""
    totals: dict[str, Any] = {
        key: sum(getattr(r, key) for r in results)
        for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
    }
    costs = [r.cost_usd for r in results if r.tokens]
    totals["cost_usd"] = None if None in costs else sum(costs, 0.0)
    return totals


def _latest(results: dict[str, HandResult], hand: str | None) -> HandResult | None:
    """The hand's last result: key `hand` in lines mode, the last `hand#n` in foreman mode."""
    found = [r for k, r in results.items() if hand and k.split("#")[0] == hand]
    return found[-1] if found else None


COMMIT_BODY_LINES = 30


def change_title(shift: Shift, task: str) -> tuple[str, str]:
    """(title, summary) for the shift's commit and PR: the final hand's TITLE line, else the task's first line.

    The summary is the final output(s) without that TITLE line.
    """
    finals = [r for r in shift.finals if r.output.strip()]
    title = None
    parts = []
    for r in finals:
        lines = r.output.strip().splitlines()
        m = TITLE_LINE.match(lines[0]) if lines else None
        if m and title is None:
            title = stated_title(lines[0])
        text = "\n".join(lines[1:] if m else lines).strip()
        parts.append(f"## {r.name}\n\n{text}" if len(finals) > 1 else text)
    if not title:
        title = task.strip().splitlines()[0] if task.strip() else f"shift {shift.id}"
    if len(title) > TITLE_CHARS:
        title = title[: TITLE_CHARS - 1].rstrip() + "…"
    return title, "\n\n".join(p for p in parts if p)


async def _publish(
    rig: Rig, task: str, shift: Shift, on_event: Event, reuse: dict[Path, publish.PullRequest] | None = None,
) -> None:
    """Open (or, for a repo in `reuse`, update the resumed shift's open) PR for each committed branch."""
    policy = rig.publish
    reuse = reuse or {}
    review = _latest(shift.results, policy.approver)
    if not shift.ok:
        why_not = "the shift didn't finish cleanly"
    elif policy.approver and not (review and review.ok and publish.approved(review.output, policy.approve_word)):
        why_not = f"{policy.approver} didn't approve (no {policy.approve_word!r} in its last reply)"
    else:
        why_not = ""
    first, result = change_title(shift, task)
    body = "\n\n".join(filter(None, [
        result,
        f"---\nShift `{shift.id}` of rig `{rig.name}` · est. cost {cost.usd(shift.meter.spent)}",
    ]))
    for wt, _ in shift.committed():
        base = policy.base or wt.base_branch
        if base in ("", "HEAD"):
            note = f"{wt.repo.name} was on a detached HEAD; set publish.base to the branch PRs should target"
            on_event(f"  ✗ no PR: {note}")
            shift.prs.append(publish.PullRequest(repo=wt.repo, branch=wt.branch, note=note))
            continue
        existing = reuse.get(wt.repo.resolve())
        if existing:
            label = f"#{existing.number}" if existing.number else str(existing.url)
            target = f"{existing.branch} (PR {label})"
        else:
            target = base
        where = f" in {wt.repo.name}" if len(shift.worktrees) > 1 else ""
        on_event(f"  publishing {wt.branch} → {target}{where}")
        shift.prs.append(await asyncio.to_thread(
            publish.publish, wt.repo, wt.branch, base, f"rig: {first}", body,
            review.output if review else None, not why_not, why_not, policy, on_event,
            cancelled=lambda: shift.meter.stop_reason is not None, existing=existing, where=where,
        ))


def _start(folder: Path, sync: Publish | None, on_event: Event) -> str | None:
    """The commit to start from when syncing with the remote first; None means the repo's HEAD."""
    if not sync:
        return None
    repo = worktree.repo_of(folder)
    branch = sync.base or worktree.current_branch(repo)
    if branch == "HEAD":
        return None  # detached: nothing to sync with
    start, note = worktree.newest_start(repo, sync.remote, branch)
    if note:
        on_event(f"  {note}")
    return start


def _make_worktrees(
    shift: Shift, workspace: Path | dict[str, Path], root: Path, run_in: str | None, on_event: Event,
    sync: Publish | None = None, starts: dict[Path, tuple[str, str]] | None = None,
) -> tuple[Path | dict[str, Path], worktree.Worktree]:
    """A worktree per git repo the workspace(s) live in; returns the mapped workspace and `run`'s worktree.

    A repo in `starts` (resolved repo → (old branch, sha), from `--resume`) starts at that sha, without syncing.
    """
    branch = f"rig/{shift.id}"
    dest = root / ".rig" / "worktrees" / shift.id
    starts = starts or {}

    def create(folder: Path, repo: Path | None, where: Path) -> worktree.Worktree:
        if repo not in starts:
            return worktree.create(folder, where, branch, _start(folder, sync, on_event))
        old_branch, sha = starts[repo]
        wt = worktree.create(folder, where, branch, start=sha)
        wt.from_branch = old_branch
        return wt

    if isinstance(workspace, Path):
        repo = worktree.repo_of(workspace) if starts else None
        wt = create(workspace, repo, dest)
        shift.worktrees.append(wt)
        _announce(wt, on_event)
        return wt.map(workspace), wt

    # Check every project before creating anything, so a bad one leaves nothing behind.
    repos = {name: worktree.repo_of(folder) for name, folder in workspace.items()}
    by_repo: dict[Path, worktree.Worktree] = {}
    try:
        for name, folder in workspace.items():
            repo = repos[name]
            if repo not in by_repo:  # projects in the same repo share its worktree
                by_repo[repo] = create(folder, repo, dest / name)
                shift.worktrees.append(by_repo[repo])
                _announce(by_repo[repo], on_event, label=f" {repo.name}")
    except worktree.GitError:
        for wt in shift.worktrees:
            worktree.discard(wt)
        shift.worktrees.clear()
        raise
    mapped = {name: by_repo[repos[name]].map(folder) for name, folder in workspace.items()}
    return mapped, by_repo[repos[run_in or next(iter(workspace))]]


def _announce(wt: worktree.Worktree, on_event: Event, label: str = "") -> None:
    if wt.from_branch:
        on_event(f"  worktree{label} {wt.path} · branch {wt.branch} from {wt.from_branch} ({wt.base[:7]})")
    else:
        on_event(f"  worktree{label} {wt.path} · branch {wt.branch} from {wt.base[:7]}")
    if wt.dirty:
        on_event(f"  ! {wt.repo.name} has uncommitted changes; they are not in the worktree")


def _report_worktree(wt: worktree.Worktree, out: worktree.Outcome, on_event: Event, label: str = "") -> None:
    if not out.changed:
        on_event(f"  worktree{label}: no changes; branch removed")
        return
    if out.kept_at:
        on_event(f"  ✗ couldn't commit on {wt.branch}{label and ' in' + label}; worktree kept at {out.kept_at}")
        on_event(f"    {out.error}")
        return
    on_event(f"  worktree{label}: committed {out.commit} on {wt.branch}")
    for line in out.stat.rstrip().splitlines():
        on_event(f"    {line}")
    where = f"  (in {wt.repo})" if label else ""
    on_event(f"  review:  git diff {wt.base[:7]}..{wt.branch}{where}")
    on_event(f"  merge:   git merge {wt.branch}    discard: git branch -D {wt.branch}")


def _done(res: HandResult, meter: cost.Meter | None = None) -> str:
    cached = f", {res.cache_read_tokens} cached" if res.cache_read_tokens else ""
    # The shift's running total, so a long run shows what it has cost so far.
    total = ""
    if meter and res.tokens:
        total = f" · shift {'≥' if meter.unpriced else ''}{cost.usd(meter.spent)}"
        if meter.limit is not None:
            total += f" of {cost.usd(meter.limit)}"
    return f"[{res.stop_reason}, {res.turns} turns, {res.input_tokens}/{res.output_tokens} tok{cached}]{total}"


def _write_transcript(path: Path, res: HandResult) -> None:
    """Save the hand's full conversation; a transcript that won't serialize must not crash the shift."""
    try:
        text = json.dumps(res.transcript_json(), ensure_ascii=False, indent=2)
    except Exception:
        try:
            text = json.dumps(res.transcript, ensure_ascii=False, indent=2, default=str)
        except Exception:
            return
    try:
        # errors="replace": a lone surrogate (e.g. an undecodable filename) becomes "?" instead of raising.
        path.write_text(text, encoding="utf-8", errors="replace")
    except Exception:
        pass


async def _guarded_run(worker: Worker, hand, label: str, prompt: str, toolbox: Toolbox, on_event: Event) -> HandResult:
    """worker.run, with a crash turned into an error result so parallel hands still finish and get recorded."""
    try:
        return await worker.run(hand, prompt, toolbox)
    except Exception as e:
        on_event(f"  ✗ {label} crashed: {type(e).__name__}: {e}")
        return HandResult(name=hand.name, output=f"[error: {type(e).__name__}: {e}]", stop_reason="error",
                          turns=0, model=hand.model)


async def _run_lines(rig, task, worker, shift, record, on_event, tools: ToolFactory,
                     resumed: str | None = None) -> None:
    edges = rig.edges

    async def run_hand(name: str) -> HandResult:
        hand = rig.resolve(name, shift.inputs, shift.rules)
        ups = upstreams(name, edges)
        handoffs = {u: shift.results[u].output for u in ups}
        on_event(f"  ▶ {name}" + (f"  ← {', '.join(handoffs)}" if handoffs else ""))
        # Only the first stage picks up a resumed shift; later ones get its work through handoffs.
        prompt = build_prompt(task, handoffs, inputs=shift.inputs, resumed=None if ups else resumed)
        res = await _guarded_run(worker, hand, name, prompt, tools(hand.tools, name), on_event)
        on_event(f"  ■ {name}  {_done(res, shift.meter)}")
        return res

    last_layer: list[str] = []
    for layer in layers(list(rig.hands), edges):
        if shift.meter.stop_reason:
            on_event(f"  ✗ not starting {', '.join(layer)}: {shift.meter.message()}")
            return
        failed = [u for n in layer for u in upstreams(n, edges) if not shift.results[u].ok]
        if failed:
            on_event(f"  ✗ stopping: upstream hands did not finish cleanly: {sorted(set(failed))}")
            return
        for res in await asyncio.gather(*(run_hand(n) for n in layer)):
            record(res.name, res)
        last_layer = layer

    shift.finals = [shift.results[n] for n in last_layer]
    shift.ok = all(r.ok for r in shift.results.values())


async def _run_foreman(rig, task, worker, shift, record, on_event, tools: ToolFactory,
                       resumed: str | None = None) -> None:
    foreman = rig.foreman
    crew = rig.crew
    counts: dict[str, int] = {}
    total = 0
    # Completion order of successful delegations, for `require`.
    seq = 0
    last_other = 0
    last_required: dict[str, int] = {}
    unmet_at_finish: list[str] = []

    def check() -> str | None:
        pending = [r for r in foreman.require if last_required.get(r, 0) <= last_other]
        if not pending:
            return None
        if total >= foreman.max_delegations:
            # Can't delegate any more; let it finish but mark the shift incomplete.
            unmet_at_finish[:] = pending
            on_event(f"  ✗ delegation limit reached before {', '.join(pending)} reviewed the latest work")
            return None
        on_event(f"  ↺ foreman tried to finish; still required: {', '.join(pending)}")
        return (
            f"You can't finish yet: {', '.join(pending)} must run on the latest work first. "
            "Delegate to them with everything they need to check, address what they report, "
            "then give the final result."
        )

    async def delegate(args: dict[str, Any]) -> str:
        nonlocal seq, last_other
        nonlocal total
        name, instructions = args["hand"], args["instructions"]
        if name not in crew:
            raise ToolError(f"no hand named {name!r}; crew: {crew}")
        if total >= foreman.max_delegations:
            raise ToolError(f"delegation limit reached ({foreman.max_delegations}); finish with what you have")
        total += 1
        counts[name] = counts.get(name, 0) + 1
        key = f"{name}#{counts[name]}"

        hand = rig.resolve(name, shift.inputs, shift.rules)
        on_event(f"  ↳ {key}  {instructions.strip().splitlines()[0][:70] if instructions.strip() else ''}")
        toolbox = tools(hand.tools, key)
        res = await _guarded_run(worker, hand, key, build_prompt(task, {}, instructions, inputs=shift.inputs),
                                 toolbox, on_event)
        on_event(f"  ■ {key}  {_done(res, shift.meter)}")
        record(key, res)
        if not res.ok:
            raise ToolError(
                f"{name} did not finish cleanly ({res.stop_reason}): {res.output}"
                + (f"\nchanged files: {', '.join(toolbox.changed)}" if toolbox.changed else "")
            )
        seq += 1
        if name in foreman.require:
            last_required[name] = seq
        else:
            last_other = seq
        return res.output

    roster = "\n".join(f"- {n}: {rig.resolve(n, shift.inputs).role.strip()}" for n in crew)
    rules = ""
    if foreman.require:
        rules = (
            f"\n\nBefore you finish, {', '.join(foreman.require)} must run after the last change by any "
            "other hand. If they report problems, send the fix back and have them check again."
        )
    hand = rig.resolve("foreman", shift.inputs, shift.rules)
    hand = hand.model_copy(update={"role": f"{hand.role.strip()}\n\n<crew>\n{roster}\n</crew>{rules}"})
    delegate_def = {
        "name": "delegate",
        "description": (
            "Hand a piece of work to one hand on the crew and wait for its result. "
            "The hand starts fresh and sees only the task and your instructions. "
            "Call several times in one turn to run hands in parallel."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "hand": {"type": "string", "enum": crew, "description": "Which hand does the work."},
                "instructions": {"type": "string", "description": "Everything the hand needs to do its piece."},
            },
            "required": ["hand", "instructions"],
            "additionalProperties": False,
        },
        "strict": True,
    }
    toolbox = tools(hand.tools, "foreman", extra={"delegate": (delegate_def, delegate)})

    on_event(f"  ▶ foreman  crew: {', '.join(crew)}")
    # Only the foreman hears about a resumed shift; it tells its hands what they need.
    prompt = build_prompt(task, {}, inputs=shift.inputs, resumed=resumed)
    res = await worker.run(hand, prompt, toolbox, check=check if foreman.require else None)
    on_event(f"  ■ foreman  {_done(res, shift.meter)} · {total} delegations")
    record("foreman", res)
    shift.finals = [res]
    shift.ok = res.ok and not unmet_at_finish
