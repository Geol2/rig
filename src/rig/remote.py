"""Sharing the run history between PCs through a server (api.geol2.com, /api/rig/shifts).

Off unless RIG_SYNC_TOKEN (a device token) is set. Shifts always run on this PC; only a summary
of each finished one is sent: what changed, the request's first line, status, cost, PR links,
the PC's name. Code, logs, reports and folder paths are not. Each shift folder keeps the hash of
what was last sent (`synced`), so whatever couldn't be sent goes with the next push.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rig import report

TOKEN_ENV = "RIG_SYNC_TOKEN"
DEFAULT_URL = "https://api.geol2.com"
SYNCED = "synced"  # in a shift folder: the hash of the summary the server has
NEWEST = 100  # shifts looked at per push, and rows asked for
TIMEOUT = 10  # seconds per request
TTL = 60  # how long the other PCs' rows are shown before asking again
PR_URL = re.compile(r"https://github\.com/[A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100}/pull/(\d{1,10})")
SHIFT_ID = re.compile(r"(\d{8}-\d{6})(?:-\d{1,3})?")


class RemoteError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token to wherever it points."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def enabled() -> bool:
    return bool(os.environ.get(TOKEN_ENV, "").strip())


def machine() -> str:
    """This PC's name in the shared history: RIG_MACHINE, else the host name."""
    return (os.environ.get("RIG_MACHINE", "").strip() or platform.node().split(".")[0] or "PC")[:60]


def _base() -> str:
    url = (os.environ.get("RIG_SYNC_URL", "").strip() or DEFAULT_URL).rstrip("/")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1")):
        raise RemoteError("RIG_SYNC_URL은 https:// 주소여야 합니다")  # the token must not travel in the clear
    return url


def _call(method: str, path: str, body: dict[str, Any] | None = None, token: str | None = None) -> Any:
    if token is None:
        token = os.environ.get(TOKEN_ENV, "").strip()
    req = urllib.request.Request(
        _base() + path, method=method,
        data=None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8", errors="replace"),
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "rig"})
    try:
        with _opener.open(req, timeout=TIMEOUT) as res:
            return json.loads(res.read(5_000_000) or b"null")
    except urllib.error.HTTPError as e:
        e.close()
        why = {401: f"{TOKEN_ENV}이 맞지 않거나 끊긴 토큰입니다", 404: "서버에 기록 API가 아직 없습니다(백엔드 배포 필요)"}
        raise RemoteError(why.get(e.code, f"서버 응답 {e.code}")) from None
    except (OSError, ValueError) as e:
        raise RemoteError(f"서버에 연결하지 못했습니다 ({type(e).__name__})") from None


def payload(shift_dir: Path) -> dict[str, Any] | None:
    """What the server gets for a finished shift; None for one that's running, unreadable or a --dry run."""
    m = SHIFT_ID.fullmatch(shift_dir.name)
    summary, unreadable = report.read_summary(shift_dir)
    if not m or unreadable or not summary:
        return None
    hands = [h for h in (summary.get("hands") or {}).values() if isinstance(h, dict)]
    if hands and not any(h.get("turns") for h in hands):
        return None  # --dry: no hand did anything
    try:
        started = datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").astimezone(timezone.utc)
    except ValueError:
        return None
    task = next((line.strip() for line in str(summary.get("task") or "").splitlines() if line.strip()), "")
    urls = [pr.get("url") for pr in summary.get("prs") or [] if isinstance(pr, dict)]
    return {
        "machine": machine(), "shiftId": shift_dir.name, "rig": str(summary.get("rig") or "?")[:100],
        "title": report.title_of(shift_dir, summary), "task": task[:500] or "(요청 없음)",
        "status": report.status(summary, False), "costUsd": (summary.get("totals") or {}).get("cost_usd"),
        "prUrls": [u for u in urls if isinstance(u, str) and PR_URL.fullmatch(u)][:10],
        "startedAt": started.isoformat().replace("+00:00", "Z"),
    }


def push(shifts_dir: Path, seconds: float = 15) -> int:
    """Send finished shifts the server doesn't have as they are now, newest first, for at most
    about `seconds`; returns how many were sent. RemoteError on the first one that fails."""
    if not enabled() or not shifts_dir.is_dir():
        return 0
    deadline = time.monotonic() + seconds
    sent = 0
    for d in sorted((d for d in shifts_dir.iterdir() if d.is_dir()), reverse=True)[:NEWEST]:
        body = payload(d)
        if body is None:
            continue
        digest = hashlib.sha256(json.dumps([_base(), body], sort_keys=True).encode()).hexdigest()
        mark = d / SYNCED
        if mark.is_file() and mark.read_text(encoding="utf-8", errors="replace").strip() == digest:
            continue
        if time.monotonic() > deadline:
            break  # the rest goes next time
        _call("PUT", "/api/rig/shifts", body)
        mark.write_text(digest, encoding="utf-8")
        sent += 1
    return sent


def fetch() -> list[dict[str, Any]]:
    """The other PCs' shifts, newest first; rows that don't look like one are dropped."""
    rows = _call("GET", f"/api/rig/shifts?limit={NEWEST}")
    if not isinstance(rows, list):
        raise RemoteError("서버 응답을 읽지 못했습니다")
    mine = machine()
    return [r for r in rows if isinstance(r, dict) and r.get("machine") and r["machine"] != mine
            and SHIFT_ID.fullmatch(str(r.get("shiftId")))]


class Remote:
    """For `rig serve`: pushes and fetches in one background thread, so the page never waits on
    the server; `rows` is what was last read (kept when the server can't be reached)."""

    def __init__(self, shifts_dir: Path):
        self.shifts_dir = shifts_dir
        self.rows: list[dict[str, Any]] = []
        self.error: str | None = None
        self._lock = threading.Lock()
        self._busy = False
        self._read: float | None = None

    def refresh(self, now: bool = False) -> None:
        """Sync in the background when the rows are older than TTL (or `now`: a shift just ended)."""
        if not enabled():
            return
        with self._lock:
            if self._busy or (not now and self._read is not None and time.monotonic() - self._read < TTL):
                return
            self._busy = True
        threading.Thread(target=self._sync, daemon=True).start()

    def _sync(self) -> None:
        error = None
        try:
            push(self.shifts_dir)
            self.rows = fetch()
        except RemoteError as e:
            error = str(e)
        except Exception as e:  # e.g. a shift folder that can't be written: the page keeps working
            error = f"{type(e).__name__}: {e}"
        with self._lock:
            self.error, self._read, self._busy = error, time.monotonic(), False


def create_token(email: str, password: str) -> str:
    """A new device token that works only for the shared history (scope rig), for this PC."""
    try:
        login = _call("POST", "/api/auth/login", {"email": email, "password": password}, token="")["token"]
    except RemoteError as e:
        raise RemoteError(f"로그인하지 못했습니다: {str(e).replace(TOKEN_ENV, '이메일이나 비밀번호')}") from None
    device = _call("POST", "/api/devices", {"name": f"rig {machine()}"[:60], "scope": "rig"}, token=login)
    if device.get("scope") != "rig":
        # A server from before scopes made a token for the whole account: take it back.
        _call("DELETE", f"/api/devices/{int(device['id'])}", token=login)
        raise RemoteError("서버가 rig 전용 토큰을 아직 모릅니다. 백엔드를 먼저 배포하세요")
    return device["token"]


def main() -> None:
    """`python -m rig.remote`: ask for the account and print a token to put in RIG_SYNC_TOKEN."""
    import getpass
    import sys

    try:
        token = create_token(input("이메일: ").strip(), getpass.getpass("비밀번호 (화면에 안 보임): "))
    except RemoteError as e:
        sys.exit(f"✗ {e}")
    print("\nrig 전용 토큰입니다. 지금 한 번만 보이니, 아래 명령으로 이 PC의 환경 변수에 넣으세요.\n")
    if os.name == "nt":
        print(f'setx {TOKEN_ENV} "{token}"')
    else:
        print(f"echo 'export {TOKEN_ENV}=\"{token}\"' >> ~/.zshrc")
    print("\n그다음 새 터미널에서 rig 웹 페이지를 다시 켜세요.")


if __name__ == "__main__":
    main()
