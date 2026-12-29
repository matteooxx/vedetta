"""The run lock: stale by its last refresh, refreshed as the run works, taken over by
exactly one contender, released only by its holder (`vedetta/runlock.py`).

Time is injected through `runlock._now`; nothing here sleeps."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import form_token

from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta import runlock
from vedetta.runlock import LockLost, RunInProgress, acquire

T0 = datetime(2026, 12, 9, 5, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now += timedelta(**delta)


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(runlock, "_now", clock)
    return clock


@pytest.fixture
def lock(tmp_path):
    return tmp_path / "run.lock"


def _on_disk(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _stamp(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


def _try(path, owner):
    """Enter `acquire` and stay in: the Held lock, or the RunInProgress raised."""
    manager = acquire(path, owner=owner)
    try:
        return manager, manager.__enter__()
    except RunInProgress as exc:
        return None, exc


# --- staleness: by the last refresh --------------------------------------------------


def test_a_run_that_keeps_refreshing_is_not_taken_over(lock, clock):
    """Eighty minutes of work with a sign of life every minute: well past the thirty
    minutes a lock is given, and still nobody may take it over."""
    with acquire(lock, owner="cli:schedule") as held:
        for _ in range(80):
            clock.advance(minutes=1)
            held.tick()
        with pytest.raises(RunInProgress) as busy:
            with acquire(lock, owner="web-ui"):
                pass
        assert str(busy.value) == (
            "a run started by cli:schedule at 2026-12-09T05:00:00+00:00, last "
            "refreshed at 2026-12-09T06:20:00+00:00, is still in progress")
        held.tick()   # still ours
        assert _on_disk(lock)["token"] == held.record["token"]


def test_a_holder_that_stops_refreshing_is_taken_over_after_the_window_and_stops(
        lock, clock):
    """Silent for thirty minutes, the lock still stands; a second later it is taken
    over, and the first holder learns it at its next sign of life - every time after
    that too - and stops."""
    first_manager, first = _try(lock, "cli:schedule")
    clock.advance(minutes=30)
    manager, busy = _try(lock, "web-ui")
    assert manager is None and isinstance(busy, RunInProgress)
    clock.advance(seconds=1)
    second_manager, second = _try(lock, "web-ui")
    assert isinstance(second, runlock.Held)
    assert _on_disk(lock)["token"] == second.record["token"]
    with pytest.raises(LockLost) as lost:
        first.tick()
    assert "now held by web-ui, started at 2026-12-09T05:30:01+00:00" in str(lost.value)
    with pytest.raises(LockLost):
        first.tick()    # at once, not after another minute
    second.tick()
    assert _on_disk(lock)["token"] == second.record["token"]
    second_manager.__exit__(None, None, None)
    # The new holder is done and the file gone: the first must not take it back up.
    clock.advance(minutes=1)
    with pytest.raises(LockLost):
        first.tick()
    assert not lock.exists()
    first_manager.__exit__(None, None, None)


def test_the_first_holders_release_does_not_delete_the_second_holders_lock(lock, clock):
    first_manager, first = _try(lock, "cli:schedule")
    clock.advance(minutes=31)
    second_manager, second = _try(lock, "web-ui")
    first_manager.__exit__(None, None, None)
    assert _on_disk(lock)["token"] == second.record["token"]
    # a third contender finds it held
    manager, busy = _try(lock, "cli:manual")
    assert isinstance(busy, RunInProgress)
    second_manager.__exit__(None, None, None)
    assert not lock.exists()
    assert sorted(p.name for p in lock.parent.iterdir()
                  if not p.name.startswith(".run.lock.takeover-")) == []


def test_a_lock_written_before_refreshes_is_judged_by_its_start(lock, clock):
    """A lock of the version before - no token, no `refreshed_at`, met during an
    upgrade - is stale thirty minutes after `started_at`, as it always was."""
    lock.write_text(json.dumps({"owner": "cli:schedule", "pid": 7,
                                "started_at": "2026-12-09T05:00:00"}), encoding="utf-8")
    clock.advance(minutes=10)
    manager, busy = _try(lock, "web-ui")
    assert str(busy) == ("a run started by cli:schedule at 2026-12-09T05:00:00 is "
                         "still in progress")
    clock.advance(minutes=21)
    with acquire(lock, owner="web-ui") as held:
        assert _on_disk(lock) == held.record
        assert held.record["owner"] == "web-ui" and len(held.record["token"]) == 32


@pytest.mark.parametrize("content", ["", '{"owner": "cli:sch', "[1, 2]", "null",
                                     '{"owner": "x", "started_at": "yesterday"}'],
                         ids=repr)
def test_an_unreadable_lock_is_stale_and_replaced(lock, clock, content):
    lock.write_text(content, encoding="utf-8")
    with acquire(lock, owner="web-ui") as held:
        assert _on_disk(lock)["token"] == held.record["token"]


# --- refreshing ----------------------------------------------------------------------


def test_refreshing_is_throttled_to_once_every_refresh_every(lock, clock, monkeypatch):
    writes = []
    replace = runlock._replace
    monkeypatch.setattr(runlock, "_replace",
                        lambda path, data: (writes.append(data), replace(path, data)))
    with acquire(lock, owner="cli:schedule") as held:
        before = lock.read_bytes()
        for _ in range(59):
            clock.advance(seconds=1)
            held.tick()
        assert writes == [] and lock.read_bytes() == before
        clock.advance(seconds=1)
        held.tick()
        assert len(writes) == 1
        assert _on_disk(lock)["refreshed_at"] == _stamp(T0 + timedelta(seconds=60))
        for _ in range(600):              # ten minutes, a call every second
            clock.advance(seconds=1)
            held.tick()
        assert len(writes) == 11
    assert runlock.STALE_AFTER >= 30 * runlock.REFRESH_EVERY


def test_tick_refreshes_the_lock_this_process_holds_and_nothing_without_one(lock, clock):
    runlock.tick()     # no lock held: nothing to do, nothing raised
    with acquire(lock, owner="cli:schedule"):
        clock.advance(minutes=2)
        runlock.tick()
        assert _on_disk(lock)["refreshed_at"] == _stamp(T0 + timedelta(minutes=2))
    clock.advance(minutes=2)
    runlock.tick()
    assert not lock.exists()


def test_a_lock_removed_under_a_live_holder_is_put_back(lock, clock):
    """Removed by the release of the version before tokens, or by hand: the holder
    that is still working puts it back at its next refresh, if nobody else took it."""
    with acquire(lock, owner="cli:schedule") as held:
        lock.unlink()
        clock.advance(minutes=1)
        held.tick()
        assert _on_disk(lock)["token"] == held.record["token"]


# --- two contenders at once ---------------------------------------------------------


def _stale(lock):
    lock.write_text(json.dumps({"owner": "cli:schedule", "token": "dead",
                                "started_at": _stamp(T0), "refreshed_at": _stamp(T0)}),
                    encoding="utf-8")


@pytest.mark.parametrize("gap", ["_between_judging_and_claiming",
                                 "_between_claiming_and_reading",
                                 "_between_reading_and_replacing"])
def test_two_contenders_taking_over_one_stale_lock_yield_exactly_one_winner(
        lock, clock, monkeypatch, gap):
    """B arrives at each point of A's take-over and runs its own to the end: exactly
    one of them holds the lock, and the file is the winner's."""
    _stale(lock)
    clock.advance(minutes=31)
    got = {}

    def b_arrives():
        monkeypatch.setattr(runlock, gap, lambda: None)
        got["b"] = _try(lock, "web-ui")
    monkeypatch.setattr(runlock, gap, b_arrives)
    got["a"] = _try(lock, "cli:manual")
    winners = [name for name, (_, held) in got.items()
               if isinstance(held, runlock.Held)]
    assert len(winners) == 1, got
    assert _on_disk(lock)["token"] == got[winners[0]][1].record["token"]
    for manager, _ in got.values():
        if manager is not None:
            manager.__exit__(None, None, None)


def test_a_lock_refreshed_after_it_was_judged_stale_is_left_alone(lock, clock,
                                                                   monkeypatch):
    """The holder wakes between a contender's judgement and its claim, and
    refreshes: the contender reads the file again, finds it changed, and leaves."""
    holder_manager, holder = _try(lock, "cli:schedule")
    clock.advance(minutes=31)

    def holder_wakes():
        monkeypatch.setattr(runlock, "_between_judging_and_claiming", lambda: None)
        holder.refresh()
    monkeypatch.setattr(runlock, "_between_judging_and_claiming", holder_wakes)
    manager, busy = _try(lock, "web-ui")
    assert isinstance(busy, RunInProgress), busy
    holder.tick()
    assert _on_disk(lock)["token"] == holder.record["token"]
    holder_manager.__exit__(None, None, None)


# --- end to end, through the runner --------------------------------------------------


def _board(tmp_path, offline_config, sources):
    from vedetta import config as config_mod
    connection = db_mod.connect(tmp_path / "v.db")
    connection.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                       "VALUES (1, 'bottega', 'Bottega', 'private', 1)")
    for n in range(1, sources + 1):
        connection.execute(
            "INSERT INTO source (id, employer_id, platform, identifier, enabled, "
            "verified_on) VALUES (?, 1, 'greenhouse', ?, 1, '2026-01-01')",
            (n, f"bottega{n}"))
    connection.commit()
    return connection, config_mod.load(tmp_path, offline_config)


def _slow_greenhouse(monkeypatch, handler):
    from vedetta.adapters import ADAPTERS
    real = ADAPTERS["greenhouse"]
    standin = type("_SlowGreenhouse", (real,),
                   {"transport": httpx.MockTransport(handler)})
    monkeypatch.setitem(run_mod.ADAPTERS, "greenhouse", standin)


def test_a_long_run_refreshes_the_lock_from_its_requests(tmp_path, offline_config,
                                                         monkeypatch, lock, clock):
    """Twelve sources, four minutes a request: forty-eight minutes of work. The lock
    is refreshed from the requests themselves, so a contender 36 minutes in is told
    a run is in progress, and the lock ends refreshed at the last request."""
    seen = []

    def handler(request):
        clock.advance(minutes=4)
        seen.append(_on_disk(lock)["refreshed_at"])
        if len(seen) == 9:
            manager, busy = _try(lock, "web-ui")
            seen.append(busy)
        return httpx.Response(200, json={"jobs": []})
    _slow_greenhouse(monkeypatch, handler)
    connection, cfg = _board(tmp_path, offline_config, 12)
    with acquire(lock, owner="cli:schedule"):
        report = run_mod.execute(connection, cfg, trigger="schedule")
        last = _on_disk(lock)["refreshed_at"]
    connection.close()
    assert len(report["polls"]) == 12
    busy = [x for x in seen if isinstance(x, Exception)]
    assert len(busy) == 1 and isinstance(busy[0], RunInProgress)
    # each request refreshed before it was sent: the lock read in the handler is
    # never more than one request behind
    stamps = [x for x in seen if isinstance(x, str)]
    assert stamps[0] == _stamp(T0)
    assert stamps[-1] == _stamp(T0 + timedelta(minutes=44))
    assert last == stamps[-1]


def test_a_run_that_lost_the_lock_stops_at_its_next_request_and_is_marked_failed(
        tmp_path, offline_config, monkeypatch, lock, clock):
    """Taken over during its fifth request: the sixth is never sent, the run raises
    LockLost through `execute`, its row says why, and the five polls it finished
    stay recorded."""
    sent = []

    def handler(request):
        clock.advance(minutes=4)
        sent.append(request.url.path)
        if len(sent) == 5:
            runlock._replace(lock, json.dumps({"owner": "web-ui", "token": "other",
                                               "started_at": _stamp(clock.now),
                                               "refreshed_at": _stamp(clock.now)}))
        return httpx.Response(200, json={"jobs": []})
    _slow_greenhouse(monkeypatch, handler)
    connection, cfg = _board(tmp_path, offline_config, 12)
    with pytest.raises(LockLost):
        with acquire(lock, owner="cli:schedule"):
            run_mod.execute(connection, cfg, trigger="schedule")
    assert len(sent) == 5
    state, error = connection.execute("SELECT state, error FROM run").fetchone()
    polls = connection.execute("SELECT count(*) FROM source_poll").fetchone()[0]
    connection.close()
    assert state == "failed" and error.startswith("stopped: the run lock taken by "
                                                  "cli:schedule"), error
    assert polls == 5
    assert _on_disk(lock)["token"] == "other"     # the new holder's lock is left alone


def test_the_scheduled_command_that_lost_the_lock_exits_4_and_says_so(
        tmp_path, offline_config, monkeypatch, capsys, clock):
    """Not 3, which is "skipped": this run started and stopped. The scheduled
    wrapper mails a failure for any status but 0."""
    from vedetta import cli as cli_mod

    def taken_over(*args, **kwargs):
        raise LockLost({"owner": "cli:schedule", "started_at": _stamp(T0)},
                       {"owner": "web-ui", "started_at": _stamp(T0)})
    monkeypatch.setattr(run_mod, "execute", taken_over)
    argv = ["--root", str(tmp_path), "--config-dir", offline_config, "run",
            "--trigger", "schedule"]
    assert cli_mod.main(argv) == 4
    err = capsys.readouterr().err
    assert err.startswith("stopped: the run lock taken by cli:schedule"), err
    assert not (tmp_path / "runtime" / "run.lock").exists()


def test_a_run_now_that_lost_the_lock_says_so_on_its_progress_page(
        tmp_path, offline_config, monkeypatch):
    """From the interface: the run is marked failed and the reason is the last
    event on the page the reader is already watching."""
    import importlib
    import time

    from vedetta import config as config_mod
    from vedetta.web import app as app_module
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    importlib.reload(app_module)

    def taken_over(conn, config, run_id, **kwargs):
        raise LockLost({"owner": "web-ui", "started_at": _stamp(T0)},
                       {"owner": "cli:schedule", "started_at": _stamp(T0)})
    monkeypatch.setattr(run_mod, "_execute_in", taken_over)
    cfg = config_mod.load(tmp_path, offline_config)
    application = app_module.create_app()
    application.config.update(TESTING=True)
    location = form_token.post(application.test_client(), "/run").headers["Location"]
    run_id = int(location.rstrip("/").split("/")[-1])
    conn = db_mod.connect(cfg.db_path)
    deadline = time.time() + 30
    while time.time() < deadline:
        events = conn.execute("SELECT kind, detail FROM run_event WHERE run_id=? "
                              "ORDER BY id", (run_id,)).fetchall()
        if events:
            break
        time.sleep(0.05)
    state, error = conn.execute("SELECT state, error FROM run WHERE id=?",
                                (run_id,)).fetchone()
    conn.close()
    assert state == "failed" and error.startswith("stopped: the run lock"), error
    assert [tuple(e) for e in events][-1][0] == "error"
    assert "now held by cli:schedule" in events[-1][1]



# --- the review: liveness, the release window, a missed loss -------------------------


def test_a_contender_that_died_after_claiming_its_take_over_blocks_nobody_for_good(
        lock, clock, monkeypatch):
    """It claimed the marker, then died before replacing the lock: the marker is
    swept once older than the stale window, before anyone judges, and the next start
    takes the lock over. Younger than that it still refuses, as it must - that is
    the cost of a dead claimant, up to thirty minutes of refused starts."""
    import os
    import time

    _stale(lock)
    clock.advance(minutes=31)

    def dies():
        raise OSError("the disk is full")
    monkeypatch.setattr(runlock, "_between_claiming_and_reading", dies)
    with pytest.raises(OSError):
        _try(lock, "cli:schedule")
    monkeypatch.setattr(runlock, "_between_claiming_and_reading", lambda: None)
    markers = list(lock.parent.glob(".run.lock.takeover-*"))
    assert len(markers) == 1
    aged = time.time() - 60
    os.utime(markers[0], (aged, aged))
    manager, busy = _try(lock, "web-ui")
    assert isinstance(busy, RunInProgress), "a marker a minute old still refuses"
    aged = time.time() - runlock.STALE_AFTER.total_seconds() - 60
    os.utime(markers[0], (aged, aged))
    manager, held = _try(lock, "web-ui")
    assert isinstance(held, runlock.Held), held
    assert _on_disk(lock)["token"] == held.record["token"]
    manager.__exit__(None, None, None)


def test_leftovers_of_a_dead_contender_are_swept_by_their_age_only(lock, clock):
    """Temporary and moved-aside files a crash left beside the lock go with the
    markers once older than the stale window; a young one may be a release or a
    write in progress and is left alone, and so is any other file."""
    import os
    import time

    old = time.time() - runlock.STALE_AFTER.total_seconds() - 60
    young = time.time() - 60
    names = {".run.lock.abc.tmp": old, ".run.lock.dead.release": old,
             ".run.lock.takeover-0123456789abcdef": old,
             ".run.lock.def.tmp": young, ".run.lock.live.release": young,
             "other.tmp": old, "run.db": old}
    for name, when in names.items():
        (lock.parent / name).write_text("x", encoding="utf-8")
        os.utime(lock.parent / name, (when, when))
    with acquire(lock, owner="cli:schedule"):
        left = sorted(p.name for p in lock.parent.iterdir() if p.name != "run.lock")
    assert left == [".run.lock.def.tmp", ".run.lock.live.release", "other.tmp",
                    "run.db"]


def test_a_taken_over_holder_releasing_never_moves_the_new_holders_lock_aside(
        lock, clock, monkeypatch):
    """The first holder, taken over, ends and releases. Were the second holder's lock
    moved aside even for a moment, a third contender arriving in that moment would
    find no lock and start beside the second: it is refused, the second keeps it."""
    first_manager, first = _try(lock, "cli:schedule")
    clock.advance(minutes=31)
    second_manager, second = _try(lock, "web-ui")
    replace = runlock.os.replace
    got = {}

    def third_arrives_after(src, dst):
        replace(src, dst)
        if str(dst).endswith(".release") and "third" not in got:
            got["third"] = _try(lock, "cli:manual")
    monkeypatch.setattr(runlock.os, "replace", third_arrives_after)
    first_manager.__exit__(None, None, None)
    got.setdefault("third", _try(lock, "cli:manual"))
    monkeypatch.setattr(runlock.os, "replace", replace)
    assert isinstance(got["third"][1], RunInProgress), got
    assert _on_disk(lock)["token"] == second.record["token"]
    clock.advance(minutes=1)
    second.tick()       # still the second holder's
    second_manager.__exit__(None, None, None)
    assert not lock.exists()


def test_a_release_moves_aside_only_the_lock_it_read_as_its_own(lock, clock,
                                                                  monkeypatch):
    """The window the reading closes: had the first holder moved the second's lock
    aside, a third contender would have found no lock and started beside the
    second."""
    first_manager, first = _try(lock, "cli:schedule")
    clock.advance(minutes=31)
    second_manager, second = _try(lock, "web-ui")
    moved = []
    replace = runlock.os.replace

    def watching(src, dst):
        moved.append(str(dst))
        return replace(src, dst)
    monkeypatch.setattr(runlock.os, "replace", watching)
    first_manager.__exit__(None, None, None)
    monkeypatch.setattr(runlock.os, "replace", replace)
    assert not [d for d in moved if d.endswith(".release")], moved
    assert _on_disk(lock)["token"] == second.record["token"]
    second_manager.__exit__(None, None, None)


def test_a_holder_silent_past_the_window_does_not_put_back_a_lock_gone_meanwhile(
        lock, clock):
    """Silent past the stale window, taken over by a run that has since finished:
    the file is gone when the first holder wakes. It stops instead of putting the
    lock back and polling a second time what the other run already polled."""
    first_manager, first = _try(lock, "cli:schedule")
    clock.advance(minutes=31)
    with acquire(lock, owner="web-ui"):
        clock.advance(minutes=5)
    assert not lock.exists()
    with pytest.raises(LockLost) as lost:
        first.tick()
    assert "the lock file is gone" in str(lost.value), str(lost.value)
    assert not lock.exists()
    with pytest.raises(LockLost):
        first.tick()
    first_manager.__exit__(None, None, None)
    assert not lock.exists()


def test_a_lock_removed_under_a_holder_within_the_window_is_still_put_back(lock,
                                                                           clock):
    """The edge of the rule above: twenty-nine minutes silent is not yet past it."""
    with acquire(lock, owner="cli:schedule") as held:
        lock.unlink()
        clock.advance(minutes=30)
        held.tick()
        assert _on_disk(lock)["token"] == held.record["token"]


def _postings(connection, count):
    """`count` stored postings of one run, enough for relabel and backfill to walk."""
    run_id = run_mod.start_run(connection, "manual", False)
    for n in range(1, count + 1):
        connection.execute(
            "INSERT INTO posting (id, employer_id, title, title_norm, location, "
            "first_seen_run, last_seen_run) VALUES (?, 1, ?, ?, 'Remote', ?, ?)",
            (n, f"Engineer {n}", f"engineer {n}", run_id, run_id))
    connection.commit()


def test_a_relabel_refreshes_the_lock_per_posting(tmp_path, offline_config, lock,
                                                  clock, monkeypatch):
    """Relabel sends no request, so it says it is alive itself, once per posting
    (throttled): a relabel slow enough to run past the window keeps its lock."""
    connection, cfg = _board(tmp_path, offline_config, 1)
    _postings(connection, 5)
    ticks = []
    real = runlock.tick

    def counted():
        ticks.append(clock.now)
        clock.advance(minutes=7)
        real()
    monkeypatch.setattr(runlock, "tick", counted)
    with acquire(lock, owner="cli:relabel"):
        run_mod.relabel(connection, cfg)
        refreshed = _on_disk(lock)["refreshed_at"]
    connection.close()
    assert len(ticks) == 5
    assert refreshed == _stamp(T0 + timedelta(minutes=35))


def test_a_backfill_refreshes_the_lock_per_posting(tmp_path, offline_config, lock,
                                                   clock, monkeypatch):
    from vedetta import backfill as backfill_mod
    connection, cfg = _board(tmp_path, offline_config, 1)
    _postings(connection, 3)
    real = runlock.tick
    count = []

    def counted():
        count.append(1)
        clock.advance(minutes=11)
        real()
    monkeypatch.setattr(runlock, "tick", counted)
    with acquire(lock, owner="cli:backfill-text"):
        backfill_mod.backfill(connection, apply=True)
        refreshed = _on_disk(lock)["refreshed_at"]
    connection.close()
    assert len(count) == 3
    assert refreshed == _stamp(T0 + timedelta(minutes=33))


def test_a_relabel_that_lost_the_lock_exits_4_and_keeps_nothing(
        tmp_path, offline_config, monkeypatch, capsys, clock):
    from vedetta import cli as cli_mod

    def taken_over(conn, cfg):
        conn.execute("INSERT INTO employer (key, display_name) VALUES ('half', 'Half')")
        raise LockLost({"owner": "cli:relabel", "started_at": _stamp(T0)}, None)
    monkeypatch.setattr(run_mod, "relabel", taken_over)
    argv = ["--root", str(tmp_path), "--config-dir", offline_config, "relabel"]
    assert cli_mod.main(argv) == 4
    assert capsys.readouterr().err.startswith(
        "stopped: the run lock taken by cli:relabel")
    from vedetta import config as config_mod
    connection = db_mod.connect(config_mod.load(tmp_path, offline_config).db_path)
    kept = connection.execute("SELECT count(*) FROM employer").fetchone()[0]
    connection.close()
    assert kept == 0, "what the stopped relabel wrote was not kept"


def test_the_interface_relabel_that_lost_the_lock_says_so(
        tmp_path, offline_config, monkeypatch, clock):
    import importlib

    from vedetta.web import app as app_module
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    importlib.reload(app_module)

    def taken_over(conn, cfg):
        raise LockLost({"owner": "web-ui:relabel", "started_at": _stamp(T0)}, None)
    monkeypatch.setattr(run_mod, "relabel", taken_over)
    # A database, as an installation has: with none, the interface refuses a relabel
    # before it takes the lock (D36), and this test is about losing the lock.
    from vedetta import config as config_mod
    db_mod.connect(config_mod.load(tmp_path, offline_config).db_path).close()
    application = app_module.create_app()
    application.config.update(TESTING=True)
    client = application.test_client()
    assert form_token.post(client, "/relabel").status_code == 302
    with client.session_transaction() as session:
        flashes = session.get("_flashes", [])
    assert [c for c, _ in flashes] == ["error"], flashes
    assert flashes[0][1].startswith("stopped: the run lock taken by web-ui:relabel")


def test_the_reread_command_that_lost_the_lock_exits_4_and_says_so(
        tmp_path, offline_config, monkeypatch, capsys, clock):
    """The second exit-4 site, apart from `run`'s."""
    from vedetta import cli as cli_mod
    from vedetta import reread as reread_mod

    def taken_over(*args, **kwargs):
        raise LockLost({"owner": "cli:reread-text", "started_at": _stamp(T0)}, None)
    monkeypatch.setattr(reread_mod, "reread", taken_over)
    argv = ["--root", str(tmp_path), "--config-dir", offline_config, "reread-text",
            "--apply"]
    assert cli_mod.main(argv) == 4
    assert capsys.readouterr().err.startswith(
        "stopped: the run lock taken by cli:reread-text")


def test_a_backfill_that_lost_the_lock_exits_4_and_keeps_nothing(
        tmp_path, offline_config, monkeypatch, capsys, clock):
    from vedetta import backfill as backfill_mod
    from vedetta import cli as cli_mod
    from vedetta import config as config_mod

    def taken_over(conn, apply=False):
        conn.execute("INSERT INTO employer (key, display_name) VALUES ('half', 'Half')")
        raise LockLost({"owner": "cli:backfill-text", "started_at": _stamp(T0)}, None)
    monkeypatch.setattr(backfill_mod, "backfill", taken_over)
    argv = ["--root", str(tmp_path), "--config-dir", offline_config, "backfill-text",
            "--apply"]
    assert cli_mod.main(argv) == 4
    assert capsys.readouterr().err.startswith(
        "stopped: the run lock taken by cli:backfill-text")
    connection = db_mod.connect(config_mod.load(tmp_path, offline_config).db_path)
    kept = connection.execute("SELECT count(*) FROM employer").fetchone()[0]
    connection.close()
    assert kept == 0, "what the stopped backfill wrote was not kept"


def test_the_new_postings_of_a_stopped_run_are_queued_by_digest_run(
        tmp_path, offline_config, monkeypatch, lock, clock, capsys):
    """What the runbook tells the operator: a run stopped by a lost lock sends no
    digest, its new postings are new to no later run, and `vedetta digest --run N`
    rebuilds them all the same - it reads a failed run as it reads a finished one."""
    from vedetta import cli as cli_mod
    sent = []
    seeded = []

    def job(number, title):
        return dict(id=number, title=title, location=dict(name="Nowhere North"),
                    absolute_url=f"https://bottega.invalid/jobs/{number}",
                    updated_at="2026-12-01")

    def handler(request):
        board = int(request.url.path.split("/")[3].removeprefix("bottega"))
        old = job(400 + board, f"Taster {board}")
        if not seeded:                  # the first run: one posting a board, seeded
            return httpx.Response(200, json={"jobs": [old]})
        clock.advance(minutes=4)
        sent.append(request.url.path)
        if len(sent) == 3:
            runlock._replace(lock, json.dumps({"owner": "web-ui", "token": "other",
                                               "started_at": _stamp(clock.now),
                                               "refreshed_at": _stamp(clock.now)}))
        return httpx.Response(200, json={"jobs": [
            old, job(500 + board, f"Cellar Hand {board}")]})
    _slow_greenhouse(monkeypatch, handler)
    connection, cfg = _board(tmp_path, offline_config, 5)
    run_mod.execute(connection, cfg, trigger="schedule")
    seeded.append(True)
    with pytest.raises(LockLost):
        with acquire(lock, owner="cli:schedule"):
            run_mod.execute(connection, cfg, trigger="schedule")
    run_id, state, seeding = connection.execute(
        "SELECT id, state, seeding FROM run ORDER BY id DESC").fetchone()
    asked = len(sent)
    following = run_mod.execute(connection, cfg, trigger="schedule")
    connection.close()
    # the next run re-sights the stopped run's postings: new to it are only the two
    # boards the stopped run never reached
    reported = following["new"] + following["excluded"]
    assert sorted(p["title"] for p in reported) == ["Cellar Hand 4", "Cellar Hand 5"]
    assert state == "failed" and asked == 3 and not seeding
    import shutil
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(tmp_path / "v.db", cfg.db_path)     # where the command looks
    argv = ["--root", str(tmp_path), "--config-dir", offline_config, "digest",
            "--run", str(run_id), "--stdout"]
    assert cli_mod.main(argv) == 0
    out = capsys.readouterr().out
    assert [f"Cellar Hand {n}" in out for n in (1, 2, 3)] == [True, True, True], out


def test_the_stopped_command_names_the_run_and_its_recovery(
        tmp_path, offline_config, monkeypatch, capsys, clock):
    """`vedetta digest --list` shows finished runs only, and the stopped run is
    failed: the command's own last lines - what the scheduled wrapper mails - are
    where the operator learns which run to rebuild."""
    from vedetta import cli as cli_mod

    def taken_over(conn, config, run_id, **kwargs):
        raise LockLost({"owner": "cli:schedule", "started_at": _stamp(T0)}, None)
    monkeypatch.setattr(run_mod, "_execute_in", taken_over)
    argv = ["--root", str(tmp_path), "--config-dir", offline_config, "run",
            "--trigger", "schedule"]
    assert cli_mod.main(argv) == 4
    err = capsys.readouterr().err.splitlines()
    assert err[-1] == ("run 1's new postings are in no email, and the next run will "
                       "not call them new: queue them with  vedetta digest --run 1"), err
