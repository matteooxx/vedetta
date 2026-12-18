"""`/health`: the integrity check reused for a bounded time, never a lie
(`vedetta/web/health.py`).

Time is injected through `health._clock`, the background refresh through
`health._start`, and `PRAGMA quick_check` through `health._quick_check` (called with the
check's own read-only connection, which also counts the objects); nothing sleeps."""
from __future__ import annotations

import builtins
import io
import json
import os
import sqlite3
import threading
import time

import pytest

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta.digest import outbox
from vedetta.web import health

T0 = 1_000_000.0


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


@pytest.fixture(autouse=True)
def fresh_cache():
    health._entries.clear()
    yield
    health._entries.clear()


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(health, "_clock", clock)
    return clock


@pytest.fixture
def checks(monkeypatch):
    """Every full check run, counted; the answer is `checks.answer` (or raised)."""
    class Checks:
        calls = 0
        answer: object = "ok"

        def __call__(self, conn):
            self.calls += 1
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer
    counted = Checks()
    monkeypatch.setattr(health, "_quick_check", counted)
    return counted


@pytest.fixture
def refreshes(monkeypatch):
    """Background refreshes captured, not run: `refreshes.run()` runs them."""
    class Refreshes(list):
        def run(self):
            while self:
                self.pop(0)()
    captured = Refreshes()
    monkeypatch.setattr(health, "_start", captured.append)
    return captured


@pytest.fixture()
def web(tmp_path, monkeypatch, offline_config):
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    import importlib

    from vedetta.web import app as app_module
    importlib.reload(app_module)
    cfg = config_mod.load(tmp_path, offline_config)
    conn = db_mod.connect(cfg.db_path)
    config_mod.sync_watchlist(conn, cfg.watchlist)
    conn.close()
    application = app_module.create_app()
    application.config.update(TESTING=True)

    class Web:
        db_path = cfg.db_path
        client = application.test_client()

        def get(self):
            response = self.client.get("/health")
            return response.status_code, json.loads(response.data)
    return Web()


# --- reuse --------------------------------------------------------------------------


def test_the_first_probe_checks_and_a_second_within_the_window_reuses_it(
        web, clock, checks, refreshes):
    status, first = web.get()
    assert (status, first["ok"], first["quick_check"], first["quick_check_age_s"]) == \
        (200, True, "ok", 0)
    assert checks.calls == 1, "the first probe runs the check: never an unchecked ok"
    clock.now += health.REUSE_FOR - 1
    status, second = web.get()
    assert checks.calls == 1 and refreshes == []
    assert (status, second["ok"], second["quick_check_age_s"]) == \
        (200, True, health.REUSE_FOR - 1)


def test_past_the_window_the_probe_answers_at_once_and_refreshes_behind_it(
        web, clock, checks, refreshes):
    web.get()
    clock.now += health.REUSE_FOR
    status, answer = web.get()
    # The previous result, with its age, and no check run in the request itself.
    assert (status, answer["ok"], answer["quick_check_age_s"]) == \
        (200, True, health.REUSE_FOR)
    assert checks.calls == 1 and len(refreshes) == 1
    web.get()
    assert len(refreshes) == 1, "one refresh at a time, not one per probe"
    refreshes.run()
    assert checks.calls == 2
    clock.now += 5
    assert web.get()[1]["quick_check_age_s"] == 5


def test_a_failed_check_is_reported_at_once_and_run_again_by_the_next_probe(
        web, clock, checks, refreshes):
    checks.answer = "*** in database main ***\nPage 7: btreeInitPage() returns error"
    status, answer = web.get()
    assert (status, answer["ok"]) == (503, False)
    assert answer["quick_check"].startswith("*** in database main ***")
    clock.now += 1                      # well inside the reuse window
    status, again = web.get()
    assert checks.calls == 2, "a failure is never reused as if fresh"
    assert (status, again["ok"]) == (503, False)
    checks.answer = "ok"                # recovered: said as it is, at once
    clock.now += 1
    status, recovered = web.get()
    assert checks.calls == 3 and (status, recovered["ok"]) == (200, True)


def test_a_check_that_raises_is_not_ok_with_its_reason_and_is_run_again(
        web, clock, checks, refreshes):
    checks.answer = OSError("disk I/O error")
    status, answer = web.get()
    assert (status, answer["ok"], answer["quick_check"]) == (503, False, None)
    assert answer["reason"] == "the integrity check raised OSError: disk I/O error"
    web.get()
    assert checks.calls == 2


def test_a_refresh_that_raises_turns_the_next_probe_into_a_fresh_check(
        web, clock, checks, refreshes):
    web.get()
    clock.now += health.REUSE_FOR
    web.get()
    checks.answer = OSError("disk I/O error")
    refreshes.run()
    status, answer = web.get()
    assert (status, answer["ok"]) == (503, False)
    assert checks.calls == 3, "the failed refresh is not reused: the probe checks again"


def test_a_result_past_the_hard_limit_is_not_ok_and_says_the_check_is_stale(
        web, clock, checks, refreshes):
    web.get()
    clock.now += health.REUSE_FOR
    web.get()                           # its refresh started, and never finishes
    clock.now = T0 + health.STALE_LIMIT
    assert web.get()[0] == 200, "at the limit, still within it"
    clock.now = T0 + health.STALE_LIMIT + 1
    done = {}
    probe = threading.Thread(target=lambda: done.setdefault("v", web.get()),
                             daemon=True)
    probe.start()
    probe.join(5)
    assert not probe.is_alive(), "a probe past the limit never waits for a hung refresh"
    status, answer = done["v"]
    assert (status, answer["ok"]) == (503, False)
    assert answer["reason"].startswith(
        f"the integrity check is stale: last completed {health.STALE_LIMIT + 1}s ago, "
        f"past the limit of {health.STALE_LIMIT}s")
    assert answer["quick_check"] == "ok" and checks.calls == 1
    assert health.REUSE_FOR < health.STALE_LIMIT


# --- one check at a time -------------------------------------------------------------


class _Blocking:
    """A check that runs until released, counting its runs."""

    def __init__(self, answer="ok"):
        self.calls = 0
        self.started = threading.Event()
        self.release = threading.Event()
        self.answer = answer

    def __call__(self, path):
        self.calls += 1
        self.started.set()
        assert self.release.wait(10), "never released"
        return self.answer


def _in_thread(fn):
    out = {}
    thread = threading.Thread(target=lambda: out.setdefault("v", fn()), daemon=True)
    thread.start()
    return thread, out


def test_two_first_probes_at_once_run_one_check(tmp_path, monkeypatch, clock):
    db = tmp_path / "v.db"
    db_mod.connect(db).close()
    blocking = _Blocking()
    monkeypatch.setattr(health, "_quick_check", blocking)
    first, got_first = _in_thread(lambda: health.status(db))
    assert blocking.started.wait(10)
    second, got_second = _in_thread(lambda: health.status(db))
    second.join(0.3)
    assert second.is_alive(), "with no result yet, the second waits for the first"
    blocking.release.set()
    first.join(10)
    second.join(10)
    assert blocking.calls == 1
    assert got_first["v"]["ok"] and got_second["v"]["ok"]


def test_a_probe_during_a_running_check_gets_the_previous_result_without_waiting(
        tmp_path, monkeypatch, clock):
    db = tmp_path / "v.db"
    db_mod.connect(db).close()
    monkeypatch.setattr(health, "_quick_check", lambda path: "ok")
    assert health.status(db)["ok"]
    clock.now += health.REUSE_FOR
    blocking = _Blocking()
    monkeypatch.setattr(health, "_quick_check", blocking)
    started = time.monotonic()
    answer = health.status(db)            # starts the real background refresh
    assert blocking.started.wait(10)
    during = health.status(db)            # while that refresh runs
    elapsed = time.monotonic() - started
    blocking.release.set()
    assert answer["ok"] and during["ok"]
    assert during["quick_check_age_s"] == health.REUSE_FOR
    assert blocking.calls == 1
    assert elapsed < 5, "neither probe waited for the running check"


def test_after_a_failure_a_probe_during_the_recheck_gets_the_failure_without_waiting(
        tmp_path, monkeypatch, clock):
    db = tmp_path / "v.db"
    db_mod.connect(db).close()
    monkeypatch.setattr(health, "_quick_check", lambda path: "broken")
    assert not health.status(db)["ok"]
    blocking = _Blocking()
    monkeypatch.setattr(health, "_quick_check", blocking)
    rechecking, _ = _in_thread(lambda: health.status(db))
    assert blocking.started.wait(10)
    probe, got = _in_thread(lambda: health.status(db))
    probe.join(5)
    assert not probe.is_alive(), "it did not wait for the running check"
    assert got["v"]["ok"] is False and got["v"]["quick_check"] == "broken"
    blocking.release.set()
    rechecking.join(10)
    assert blocking.calls == 1


# --- what stays on every request -----------------------------------------------------


def test_the_keys_and_the_status_codes(web, clock, checks, refreshes):
    status, answer = web.get()
    assert status == 200
    assert {"ok", "objects", "quick_check", "quick_check_age_s", "outbox"} <= set(answer)
    assert answer["objects"] > 0 and answer["outbox"]["stale"] is False
    os.remove(web.db_path)
    status, answer = web.get()
    assert (status, answer["ok"], answer["reason"]) == (503, False, "missing or empty")
    assert "outbox" in answer


def test_an_empty_file_is_not_ok_on_every_probe_whatever_was_cached(
        web, clock, checks, refreshes):
    assert web.get()[0] == 200
    open(web.db_path, "w").close()
    status, answer = web.get()
    assert (status, answer["ok"], answer["reason"]) == (503, False, "missing or empty")


def test_a_stale_outbox_still_turns_ok_false_beside_a_fresh_integrity_check(
        web, clock, checks, refreshes):
    written = outbox.write(web.db_path, 7, "Vedetta - run 7", "body")
    old = time.time() - 27 * 3600
    os.utime(written, (old, old))
    status, answer = web.get()
    assert answer["quick_check"] == "ok" and answer["quick_check_age_s"] == 0
    assert (status, answer["ok"]) == (503, False)
    assert answer["reason"] == (
        "1 digest(s) queued and undelivered, oldest for 27.0h - a digest waits for the "
        "next scheduled run, so past 26h a delivery has failed")


def test_the_command_line_check_is_whole_every_time(tmp_path, monkeypatch, capsys,
                                                    offline_config, checks):
    from vedetta import cli as cli_mod
    cfg = config_mod.load(tmp_path, offline_config)
    db_mod.connect(cfg.db_path).close()
    real = db_mod.check
    calls = []
    monkeypatch.setattr(db_mod, "check",
                        lambda path: (calls.append(path), real(path))[1])
    argv = ["--root", str(tmp_path), "--config-dir", offline_config, "check"]
    assert cli_mod.main(argv) == 0
    assert cli_mod.main(argv) == 0
    assert len(calls) == 2, "db.check, uncached, at every call"
    assert checks.calls == 0, "and not the interface's reused result"
    assert "'quick_check': 'ok'" in capsys.readouterr().out


# --- review r11: an idle hour, a schema with nothing in it, a file that is not one ---


def _db(tmp_path):
    db = tmp_path.joinpath("v.db")
    db_mod.connect(db).close()
    return db


def test_an_idle_hour_with_no_refresh_running_checks_now_rather_than_cry_stale(
        tmp_path, clock, checks, refreshes):
    """No probe at all for an hour: nothing hung, so the next probe checks again and
    waits, like a first request, rather than answer that a refresh hangs."""
    db = _db(tmp_path)
    assert health.status(db)["ok"]
    clock.now += health.STALE_LIMIT + 1
    answer = health.status(db)
    assert (answer["ok"], answer["quick_check_age_s"]) == (True, 0)
    assert checks.calls == 2 and refreshes == []


def test_a_database_with_no_objects_is_not_ok_whatever_the_integrity_check(
        tmp_path, clock, checks, refreshes):
    db = tmp_path.joinpath("zero.db")
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()
    answer = health.status(db)
    assert (answer["ok"], answer["objects"], answer["quick_check"]) == (False, 0, "ok")


def test_a_file_that_is_not_a_database_is_not_ok_with_its_reason(tmp_path, clock):
    """`db.check` raised on it and the route answered 500; now a 503 that says why."""
    db = tmp_path.joinpath("junk.db")
    db.write_bytes(b"not a database at all " * 200)
    answer = health.status(db)
    assert answer["ok"] is False
    assert answer["reason"].startswith("unreadable: DatabaseError")


def test_a_refresh_that_cannot_start_leaves_no_lock_held(tmp_path, clock, checks,
                                                         monkeypatch):
    db = _db(tmp_path)
    assert health.status(db)["ok"]
    clock.now += health.REUSE_FOR

    def no_thread(work):
        raise RuntimeError("can't start new thread")
    monkeypatch.setattr(health, "_start", no_thread)
    with pytest.raises(RuntimeError):
        health.status(db)
    assert not health._entry(db).running.locked()


# --- w11: nothing opened on the database file by a probe, and the file's identity ---


def _opens_on(monkeypatch, db):
    """Every SQLite connection, and every plain open of the database file or its
    `-wal`/`-shm`, made from here on: intercepted, so it fails on any platform, not
    only where the dropped locks would show."""
    seen = []
    target = os.path.normcase(os.path.abspath(db))

    def watch(kind, real):
        def wrapper(file, *args, **kwargs):
            if isinstance(file, (str, os.PathLike)):
                name = os.path.normcase(os.path.abspath(os.fspath(file)))
                if name.startswith(target):
                    seen.append((kind, name))
            return real(file, *args, **kwargs)
        return wrapper

    real_connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **k: (seen.append(("sqlite3.connect", a[:1])),
                                         real_connect(*a, **k))[1])
    monkeypatch.setattr(builtins, "open", watch("open", builtins.open))
    monkeypatch.setattr(io, "open", watch("io.open", io.open))
    monkeypatch.setattr(os, "open", watch("os.open", os.open))
    return seen


def test_a_probe_inside_the_window_opens_nothing_on_the_database_file(
        web, clock, monkeypatch):
    """No SQLite connection and no descriptor: a read-only open stalled for seconds,
    and closing a plain descriptor drops the process's locks on the file."""
    status, first = web.get()                 # the first probe checks, and may open
    assert (status, first["ok"]) == (200, True) and first["objects"] > 0
    seen = _opens_on(monkeypatch, web.db_path)
    for _ in range(3):
        clock.now += 60
        status, answer = web.get()
        assert (status, answer["ok"], answer["objects"]) == (200, True, first["objects"])
    assert seen == [], f"the request path opened {seen}"


def _replace(db, content_from):
    """Put another file at `db`'s path, as a restore would: a new inode."""
    os.replace(content_from, db)


def test_a_file_replaced_by_one_that_is_not_a_database_is_not_ok_on_the_next_probe(
        tmp_path, clock, refreshes):
    db = _db(tmp_path)
    assert health.status(db)["ok"]
    junk = tmp_path.joinpath("junk")
    junk.write_bytes(b"not a database at all " * 200)
    _replace(db, junk)
    clock.now += 1                            # well inside the reuse window
    answer = health.status(db)
    assert answer == {"ok": False,
                      "reason": "unreadable: DatabaseError: file is not a database"}


def test_a_file_replaced_by_another_database_is_checked_at_once_with_its_own_count(
        tmp_path, clock, checks, refreshes):
    db = _db(tmp_path)
    first = health.status(db)
    assert first["ok"] and first["objects"] > 1
    other = tmp_path.joinpath("other.db")
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE only_one (x)")
    conn.commit()
    conn.close()
    _replace(db, other)
    clock.now += 1
    answer = health.status(db)
    assert (answer["ok"], answer["objects"], answer["quick_check_age_s"]) == (True, 1, 0)
    assert checks.calls == 2 and refreshes == [], "checked in the request, and waited"


def test_a_database_with_no_objects_is_not_ok_and_is_checked_again_by_the_next_probe(
        tmp_path, clock, checks, refreshes):
    db = tmp_path.joinpath("zero.db")
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()
    assert health.status(db)["ok"] is False
    clock.now += 1
    answer = health.status(db)
    assert (answer["ok"], answer["objects"]) == (False, 0)
    assert checks.calls == 2, "a result with no objects is never reused"


def test_a_probe_waiting_on_a_check_of_the_old_file_checks_its_own(
        tmp_path, monkeypatch, clock):
    """A probe that waited for a running check takes its result only if it is of the
    same file; one taken from the file that was there before is not its answer."""
    db = _db(tmp_path)
    st = os.stat(db)
    here = (st.st_dev, st.st_ino)
    release = threading.Event()
    started = threading.Event()
    calls = []

    def examine(path):
        calls.append(path)
        if len(calls) == 1:                   # the check of the file there before
            started.set()
            assert release.wait(10), "never released"
            return health.Result("ok", 99, None, False, clock(), (-1, -1))
        return health.Result("ok", 7, None, False, clock(), here)
    monkeypatch.setattr(health, "_examine", examine)
    first, _ = _in_thread(lambda: health.status(db))
    assert started.wait(10)
    second, got = _in_thread(lambda: health.status(db))
    second.join(0.3)
    assert second.is_alive(), "with no result for this file, it waits"
    release.set()
    first.join(10)
    second.join(10)
    assert len(calls) == 2 and got["v"]["objects"] == 7


def test_a_file_replaced_between_its_identity_and_its_connection_is_checked_again(
        tmp_path, monkeypatch, clock, checks, refreshes):
    """The check reads the file's identity before it connects: a file replaced in
    between leaves a result labelled with the old identity, so the next probe checks
    again rather than reuse a result taken under the wrong name."""
    db = _db(tmp_path)
    other = tmp_path.joinpath("other.db")
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE only_one (x)")
    conn.commit()
    conn.close()
    real_connect = sqlite3.connect

    def swap_then_connect(*args, **kwargs):
        if other.exists():
            _replace(db, other)               # a restore lands right now
        return real_connect(*args, **kwargs)
    monkeypatch.setattr(sqlite3, "connect", swap_then_connect)
    assert health.status(db)["objects"] == 1  # the check read the file now there
    clock.now += 1
    health.status(db)
    assert checks.calls == 2, "a result taken across a replacement is not reused"


# --- a path SQLite would read as a URI: a space, `?`, `#`, `%` ----------------------
# Both checks once built `f"file:{path}?mode=ro"`: a `?` ended the path and opened
# another file read-write, creating it; a `#` did the same; `%41` was decoded to `A`.
# Windows forbids `?` in a file name, so those cases are skipped there and only there.

_AWKWARD = [
    pytest.param(name, marks=pytest.mark.skipif(
        os.name == "nt" and "?" in name, reason="Windows forbids `?` in a file name"))
    for name in ("a b?c#d%41", "q?x", "h#x", "p%41")]


def _marked(tmp_path, name):
    """A WAL database with exactly three objects, `v.db` in a directory named `name`:
    a count of 3 can only come from this file."""
    where = tmp_path.joinpath(name)
    where.mkdir()
    db = where.joinpath("v.db")
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    for table in ("marker_a", "marker_b", "marker_c"):
        conn.execute(f"CREATE TABLE {table} (x)")
    conn.commit()
    conn.close()
    return db


def _tree(root, beside=None):
    """Every path under `root`, from `stat` alone (nothing is opened): files with their
    size and modification time, directories by name only. The `-wal` and `-shm` of
    `beside`, which a reader of a WAL database may create, are left out."""
    skip = set()
    if beside is not None:
        skip = {os.path.abspath(f"{beside}-wal"), os.path.abspath(f"{beside}-shm")}
    out = {}
    for here, dirs, files in os.walk(root):
        for name in dirs:
            out[os.path.relpath(os.path.join(here, name), root)] = "dir"
        for name in files:
            full = os.path.join(here, name)
            if os.path.abspath(full) in skip:
                continue
            st = os.stat(full)
            out[os.path.relpath(full, root)] = (st.st_size, st.st_mtime_ns)
    return out


@pytest.mark.parametrize("name", _AWKWARD)
def test_the_command_line_check_reads_exactly_its_file_whatever_the_path_holds(
        tmp_path, name):
    db = _marked(tmp_path, name)
    before = _tree(tmp_path, beside=db)
    assert db_mod.check(db) == {"ok": True, "objects": 3, "quick_check": "ok"}
    assert _tree(tmp_path, beside=db) == before, "nothing created or written beside it"


@pytest.mark.parametrize("name", _AWKWARD)
def test_the_health_check_reads_exactly_its_file_whatever_the_path_holds(
        tmp_path, clock, name):
    db = _marked(tmp_path, name)
    before = _tree(tmp_path, beside=db)
    assert health.status(db) == {"ok": True, "objects": 3, "quick_check": "ok",
                                 "quick_check_age_s": 0}
    result = health._examine(db)
    assert (result.ok, result.objects, result.quick, result.error) == \
        (True, 3, "ok", None)
    assert _tree(tmp_path, beside=db) == before, "nothing created or written beside it"


@pytest.mark.parametrize("name", _AWKWARD)
def test_a_missing_file_under_such_a_path_is_missing_for_both_and_nothing_is_created(
        tmp_path, clock, name):
    where = tmp_path.joinpath(name)
    where.mkdir()
    db = where.joinpath("v.db")
    before = _tree(tmp_path)
    assert db_mod.check(db) == {"ok": False, "reason": "missing or empty"}
    assert health.status(db) == {"ok": False, "reason": "missing or empty"}
    assert _tree(tmp_path) == before


@pytest.mark.parametrize("name", _AWKWARD)
def test_the_uri_opens_read_only_and_never_creates_a_missing_file(tmp_path, name):
    db = _marked(tmp_path, name)
    conn = sqlite3.connect(db_mod.ro_uri(db), uri=True)
    try:
        assert conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 3
        with pytest.raises(sqlite3.OperationalError,
                           match="attempt to write a readonly database"):
            conn.execute("CREATE TABLE written (x)")
    finally:
        conn.close()
    missing = db.with_name("absent.db")
    with pytest.raises(sqlite3.OperationalError, match="unable to open database file"):
        sqlite3.connect(db_mod.ro_uri(missing), uri=True)
    assert not missing.exists()


def test_the_health_check_connects_read_only(tmp_path, clock, monkeypatch):
    """The integrity check is handed the check's own connection: a write on it fails."""
    db = _db(tmp_path)

    def write(conn):
        conn.execute("CREATE TABLE written (x)")
        return "ok"
    monkeypatch.setattr(health, "_quick_check", write)
    answer = health.status(db)
    assert answer.get("reason") == ("the integrity check raised OperationalError: "
                                    "attempt to write a readonly database")
    assert answer["ok"] is False


def test_the_command_line_check_connects_read_only(tmp_path, monkeypatch):
    """What `db.check` connected with, opened again: a write on it fails."""
    db = _db(tmp_path)
    opened = []
    real_connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **k: (opened.append((a, k)), real_connect(*a, **k))[1])
    assert db_mod.check(db)["ok"]
    assert len(opened) == 1
    args, kwargs = opened[0]
    conn = real_connect(*args, **kwargs)
    try:
        with pytest.raises(sqlite3.OperationalError,
                           match="attempt to write a readonly database"):
            conn.execute("CREATE TABLE written (x)")
    finally:
        conn.close()


def _with_objects(db, count):
    """A database at `db` with exactly `count` tables: its count names the file."""
    conn = sqlite3.connect(db)
    for n in range(count):
        conn.execute(f"CREATE TABLE t{n} (x)")
    conn.commit()
    conn.close()
    return db


def test_a_path_through_a_link_and_up_is_read_where_the_system_reaches(tmp_path, clock):
    """`a/link/../v.db` with `link` pointing to `b/c`: POSIX follows the link before the
    `..`, so the path reaches `b/v.db`. Normalised by its text it would read `a/v.db`,
    where a decoy with another count waits. The count expected is the one of the file
    `os.stat` reaches; outside Windows that must be `b/v.db`. Skipped only where a
    symbolic link cannot be created (Windows without the privilege)."""
    a, b = tmp_path.joinpath("a"), tmp_path.joinpath("b")
    a.mkdir()
    b.joinpath("c").mkdir(parents=True)
    try:
        os.symlink(b.joinpath("c"), a.joinpath("link"), target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"a symbolic link cannot be created here: {exc}")
    true = _with_objects(b.joinpath("v.db"), 2)
    _with_objects(a.joinpath("v.db"), 5)          # the decoy
    path = os.path.join(str(a), "link", "..", "v.db")
    expected = 2 if os.path.samestat(os.stat(path), os.stat(true)) else 5
    if os.name != "nt":
        assert expected == 2, "POSIX resolves the link before the `..`"
    assert db_mod.check(path) == {"ok": True, "objects": expected, "quick_check": "ok"}
    assert health.status(path) == {"ok": True, "objects": expected, "quick_check": "ok",
                                   "quick_check_age_s": 0}


@pytest.mark.parametrize("name", _AWKWARD)
def test_a_relative_path_is_read_from_the_working_directory(
        tmp_path, clock, monkeypatch, name):
    db = _marked(tmp_path, name)
    monkeypatch.chdir(db.parent)
    before = _tree(tmp_path, beside=db)
    assert db_mod.check("v.db") == {"ok": True, "objects": 3, "quick_check": "ok"}
    assert health.status("v.db") == {"ok": True, "objects": 3, "quick_check": "ok",
                                     "quick_check_age_s": 0}
    assert _tree(tmp_path, beside=db) == before, "nothing created or written beside it"
