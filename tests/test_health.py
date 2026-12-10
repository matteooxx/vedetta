"""`/health`: the integrity check reused for a bounded time, never a lie
(`vedetta/web/health.py`).

Time is injected through `health._clock`, the background refresh through
`health._start`, and the check itself through `health._quick_check`; nothing sleeps."""
from __future__ import annotations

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

        def __call__(self, path):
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
