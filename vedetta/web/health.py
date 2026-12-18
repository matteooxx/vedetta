"""The integrity half of `/health`, kept cheap.

`PRAGMA quick_check` reads the whole database file. Measured on 2026-12-10 it took
about 4 s on a database of some 400 MB, and `/health` ran it on every request - every
30 s for the container's own probe, whose 4 s limit it then missed every time. So the
full check is run at most once per `REUSE_FOR` and its result reused, with its age in
the answer (`quick_check_age_s`): "ok" never silently means "ok some unknown time ago".

The request path opens nothing on the database file. Each request reads only the
file's `stat`: it exists, it is not empty, and it is the same file - the same device and
inode - as the one the reused result was taken from. Everything that needs the file's
contents happens inside the check, on its own read-only connection: SQLite reading the
header (a file that is not a database raises there), the object count, and
`quick_check`. So `objects` in the answer is as old as `quick_check_age_s`. Measured on
2026-12-10, a read-only open on every request still stalled for up to 5 s about once
every 10 s of probes; the request path no longer opens one.

Nothing here may ever open the database file with a plain `open` (or `os.open`, or
`Path.read_bytes`), not even to read its header. POSIX locks belong to the process, not
to the descriptor: closing any descriptor on the file releases every lock the process
holds on it, including those of the SQLite connections other threads of the interface
have open. SQLite's own documentation lists this among the ways to corrupt a database
("How To Corrupt An SQLite Database File", POSIX advisory locks cancelled by a separate
thread doing close()). Measured on Linux on 2026-12-10: after one plain open and close
in a process holding a connection, a writer in another process removed the `-wal` while
that connection still held the database. On Windows it does not happen, so a suite run
there cannot see it. Only SQLite opens the file here.

The rules, each one a way of not lying:
- the first request after the process starts runs the check and waits for it, so an
  `ok` is never one nobody checked; the interface is recreated at every deploy, and a
  "not yet checked" answer would be a failed probe at each one;
- a different file at the same path - another device or inode - is a first request:
  the probe checks it and waits, first for a check of the old file if one is running,
  and never answers with the old file's result;
- an ok result older than `REUSE_FOR` is refreshed in the background by the probe that
  notices, which answers with the previous result and its age at once;
- a failed check, one that raised, or one that counted no objects is never reused: the
  next probe checks again and waits for it, so a recovered or a still-broken file is
  reported as it is;
- at most one check runs per database at a time: a probe arriving meanwhile gets the
  previous result without waiting, or waits for the running check if there is none;
- a result older than `STALE_LIMIT` while its refresh is still running - one that
  hangs - is not ok, and says the integrity check is stale; with no refresh running,
  the probe checks again and waits.

What this gives up: a file overwritten in place - the same inode - with something that
is not a sound database is caught by the next check, up to `REUSE_FOR` later; a file
deleted and created again that receives the inode number just freed is taken for the
same file, with the same delay (file systems can reuse a freed number; whether this
one does was not measured); an emptied or deleted file is caught on every request.

`vedetta check` on the command line does not come here: it runs `db.check`, whole,
every time.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from vedetta.db import ro_uri

REUSE_FOR = 15 * 60       # seconds an ok integrity result is reused before a refresh
STALE_LIMIT = 60 * 60     # seconds past which an unrefreshed result is not ok


def _clock() -> float:
    """The clock every age here is read on. Replaced in tests, never slept on."""
    return time.monotonic()


def _start(work) -> None:
    """Run a refresh off the request. Replaced in tests to run it in place."""
    threading.Thread(target=work, name="vedetta-quick-check", daemon=True).start()


def _quick_check(conn: sqlite3.Connection) -> str:
    """The full integrity check: the first row of `PRAGMA quick_check`."""
    return conn.execute("PRAGMA quick_check").fetchone()[0]


def _identity(st: os.stat_result) -> tuple[int, int]:
    return (st.st_dev, st.st_ino)


@dataclass
class Result:
    quick: str | None      # what quick_check answered; None if it did not run or raised
    objects: int | None    # the schema's objects; None if they could not be counted
    error: str | None      # why it raised
    unreadable: bool       # it raised opening the file or counting: not a database
    at: float              # `_clock()` when it finished
    identity: tuple[int, int] | None    # the file it was taken from (device, inode)

    @property
    def ok(self) -> bool:
        return (self.error is None and self.quick == "ok"
                and self.objects is not None and self.objects > 0)


def _examine(path: Path) -> Result:
    """One whole check, on a read-only connection of its own (never a plain `open`).

    The identity is read before the connection opens: if the file is replaced in
    between, the result carries the old identity and the next probe checks again."""
    identity = None
    objects = None
    try:
        identity = _identity(os.stat(path))
        conn = sqlite3.connect(ro_uri(path), uri=True)
        try:
            try:
                objects = conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
            except sqlite3.Error as exc:      # not a database: SQLite read its header
                return Result(None, None, f"{type(exc).__name__}: {exc}", True,
                              _clock(), identity)
            quick = _quick_check(conn)
        finally:
            conn.close()
    except Exception as exc:     # reported as not ok, never cached as ok
        return Result(None, objects, f"{type(exc).__name__}: {exc}", False, _clock(),
                      identity)
    return Result(quick, objects, None, False, _clock(), identity)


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
    result = _examine(path)
    entry.result = result
    return result


def _refresh(entry: _Entry, path: Path) -> None:
    try:
        _run(entry, path)
    finally:
        entry.running.release()


def _integrity(path: Path, identity: tuple[int, int]) -> Result:
    entry = _entry(path)
    last = entry.result
    if last is not None and last.identity != identity:
        last = None              # another file at this path: as if never checked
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
    # No result yet, the last one failed, it is past STALE_LIMIT, or the file is another
    # one: check now, and wait.
    if entry.running.acquire(blocking=False):
        try:
            return _run(entry, path)
        finally:
            entry.running.release()
    if last is not None:
        return last              # a check is running: the previous result, no wait
    with entry.running:          # no result for this file yet: wait for the running one
        current = entry.result
        if current is not None and current.identity == identity:
            return current
        return _run(entry, path)


def status(path: str | Path) -> dict:
    """`db.check`'s answer, with the integrity part reused as described above.

    Reads the file's `stat` and nothing else on the request path."""
    p = Path(path)
    try:
        st = os.stat(p)
    except (FileNotFoundError, NotADirectoryError):
        return {"ok": False, "reason": "missing or empty"}
    except OSError as exc:
        return {"ok": False, "reason": f"unreadable: {type(exc).__name__}: {exc}"}
    if st.st_size == 0:
        return {"ok": False, "reason": "missing or empty"}
    result = _integrity(p, _identity(st))
    if result.unreadable:
        return {"ok": False, "reason": f"unreadable: {result.error}"}
    age = max(0.0, _clock() - result.at)
    answer = {"ok": result.ok, "objects": result.objects,
              "quick_check": result.quick, "quick_check_age_s": round(age)}
    if result.error is not None:
        answer["reason"] = f"the integrity check raised {result.error}"
    elif result.ok and age > STALE_LIMIT:
        answer["ok"] = False
        answer["reason"] = (f"the integrity check is stale: last completed {round(age)}s "
                            f"ago, past the limit of {STALE_LIMIT}s - a check is "
                            f"running and has not finished, or hangs")
    return answer
