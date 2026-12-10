"""The integrity half of `/health`, kept cheap.

`PRAGMA quick_check` reads the whole database file. Measured on 2026-12-10 it took
about 4 s on a database of some 400 MB, and `/health` ran it on every request - every
30 s for the container's own probe, whose 4 s limit it then missed every time. So the
full check is run at most once per `REUSE_FOR` and its result reused, with its age in
the answer (`quick_check_age_s`): "ok" never silently means "ok some unknown time ago".
The cheap checks - the file exists and is not empty, the schema can be counted - stay
on every request.

The rules, each one a way of not lying:
- the first request after the process starts runs the check and waits for it, so an
  `ok` is never one nobody checked; the interface is recreated at every deploy, and a
  "not yet checked" answer would be a failed probe at each one;
- an ok result older than `REUSE_FOR` is refreshed in the background by the probe that
  notices, which answers with the previous result and its age at once;
- a failed check, or one that raised, is never reused: the next probe checks again and
  waits for it, so a recovered or a still-broken file is reported as it is;
- at most one check runs per database at a time: a probe arriving meanwhile gets the
  previous result without waiting, or waits for the running check if there is none;
- a result older than `STALE_LIMIT` while its refresh is still running - one that
  hangs - is not ok, and says the integrity check is stale; with no refresh running,
  the probe checks again and waits.

`vedetta check` on the command line does not come here: it runs `db.check`, whole,
every time.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

REUSE_FOR = 15 * 60       # seconds an ok integrity result is reused before a refresh
STALE_LIMIT = 60 * 60     # seconds past which an unrefreshed result is not ok


def _clock() -> float:
    """The clock every age here is read on. Replaced in tests, never slept on."""
    return time.monotonic()


def _start(work) -> None:
    """Run a refresh off the request. Replaced in tests to run it in place."""
    threading.Thread(target=work, name="vedetta-quick-check", daemon=True).start()


def _quick_check(path: Path) -> str:
    """The full integrity check: the first row of `PRAGMA quick_check`, read-only."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return conn.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        conn.close()


@dataclass
class Result:
    quick: str | None      # what quick_check answered; None if it raised
    error: str | None      # why it raised
    at: float              # `_clock()` when it finished

    @property
    def ok(self) -> bool:
        return self.error is None and self.quick == "ok"


class _Entry:
    """One database's last integrity result, and the lock held while it is checked."""

    def __init__(self):
        self.result: Result | None = None
        self.running = threading.Lock()


_entries: dict[str, _Entry] = {}
_entries_guard = threading.Lock()


def _entry(path: Path) -> _Entry:
    key = str(path.resolve())
    with _entries_guard:
        return _entries.setdefault(key, _Entry())


def _run(entry: _Entry, path: Path) -> Result:
    """Run the check, with `entry.running` already held by the caller, and keep it."""
    try:
        result = Result(_quick_check(path), None, _clock())
    except Exception as exc:     # reported as not ok, never cached as ok
        result = Result(None, f"{type(exc).__name__}: {exc}", _clock())
    entry.result = result
    return result


def _refresh(entry: _Entry, path: Path) -> None:
    try:
        _run(entry, path)
    finally:
        entry.running.release()


def _integrity(path: Path) -> Result:
    entry = _entry(path)
    last = entry.result
    if last is not None and last.ok:
        age = _clock() - last.at
        if age <= STALE_LIMIT:
            if age >= REUSE_FOR and entry.running.acquire(blocking=False):
                try:
                    _start(lambda: _refresh(entry, path))
                except Exception:
                    entry.running.release()
                    raise
            return last
        # Past the hard limit: stale only if a refresh is running or hung. With none
        # running (no probe for an hour), check now, like a first request.
    # No result yet, the last one failed, or it is past STALE_LIMIT: check now, and wait.
    if entry.running.acquire(blocking=False):
        try:
            return _run(entry, path)
        finally:
            entry.running.release()
    if last is not None:
        return last              # a check is running: the previous result, no wait
    with entry.running:          # the first check is running: wait for it
        if entry.result is not None:
            return entry.result
        return _run(entry, path)


def status(path: str | Path) -> dict:
    """`db.check`'s answer, with the integrity part reused as described above."""
    p = Path(path)
    if not p.exists() or p.stat().st_size == 0:
        return {"ok": False, "reason": "missing or empty"}
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            objects = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return {"ok": False, "reason": f"unreadable: {type(exc).__name__}: {exc}"}
    result = _integrity(p)
    age = max(0.0, _clock() - result.at)
    answer = {"ok": objects > 0 and result.ok, "objects": objects,
              "quick_check": result.quick, "quick_check_age_s": round(age)}
    if result.error is not None:
        answer["reason"] = f"the integrity check raised {result.error}"
    elif result.ok and age > STALE_LIMIT:
        answer["ok"] = False
        answer["reason"] = (f"the integrity check is stale: last completed {round(age)}s "
                            f"ago, past the limit of {STALE_LIMIT}s - a check is "
                            f"running and has not finished, or hangs")
    return answer
