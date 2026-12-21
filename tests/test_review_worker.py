"""The worker: when a review may start, what one attempt costs, and what it reports.

This is the part of the review that **spends** - model calls, the daily cap, and the
operator's time - so most of what is here is a test of something not happening: a review
that does not start during a run, a second worker that does not send, a posting that is
not retired for an outage, an attempt that is not parsed when it was our own cap that
cut it.

Three things are deliberate about how these tests are written.

* **No model is ever called and no socket is ever opened.** `send` is the seam
  `review_one` and `drain` take, and every test passes a stub; a test that runs `loop`
  patches `providers.send`. The subprocess tests put a fake `waitress` in the script,
  so not even a listening socket is created.
* **Every timestamp is passed in, and `NOW` is in the past.** The worker reads the
  clock in `loop` alone. The date is deliberately older than the day the suite runs,
  because one test asserts that `progress.latest_running` - which reads the real clock -
  cannot see the run row that blocks the worker. With a `NOW` of today that test would
  depend on the time of day it ran.
* **Each guard test has a control.** A test that asserts "nothing was reviewed" passes
  just as well when nothing was reviewable, so each one removes the blocker and shows
  the same drain reviewing the same posting.
"""
from __future__ import annotations

import builtins
import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import progress as progress_mod
from vedetta import run as run_mod
from vedetta import runlock
from vedetta.digest import dispatch as dispatch_mod
from vedetta.review import prompt, providers, store, verdict as verdict_mod
from vedetta.review import worker

ROOT = Path(__file__).resolve().parent.parent

# In the past on purpose: see the module docstring.
NOW = "2026-06-15T10:00:00+00:00"
ORIGIN = "first-sight"

TEXT = ("This is a fully remote role on the platform team. We welcome people who are "
        "early in their career and want to learn.")

CRITERIA = [
    {"id": "remote", "weight": 3, "ask": "Is the work remote?"},
    {"id": "level", "weight": 2, "must": True,
     "ask": "Is it open to someone with my experience?"},
]

BRIEF = "Platform work, remote, no on-call."


def at(minutes=0, *, hours=0, seconds=0) -> str:
    """A timestamp `minutes` after `NOW`."""
    moment = (datetime.fromisoformat(NOW)
              + timedelta(minutes=minutes, hours=hours, seconds=seconds))
    return moment.isoformat(timespec="seconds")


def clock(value):
    """The worker's `now`: a zero-argument callable.

    A string is frozen into one, which is what most of these tests want; a callable is
    passed through, which is how the tests that need the clock to **move** get it.
    """
    return value if callable(value) else (lambda: value)


class Clock:
    """A clock the test owns: it starts at `start` and moves `step` seconds a reading.

    Every reading is kept, so a test can say how many times the worker looked as well
    as what it saw.
    """

    def __init__(self, start=NOW, step=1):
        self.moment = datetime.fromisoformat(start)
        self.step = step
        self.readings = []

    def __call__(self) -> str:
        stamp = self.moment.isoformat(timespec="seconds")
        self.readings.append(stamp)
        self.moment += timedelta(seconds=self.step)
        return stamp


def review_doc(**over) -> dict:
    doc = {
        "enabled": True,
        "provider": {"dialect": "ollama", "url": "http://127.0.0.1:11434",
                     "model": "a-model", "hosted": False, "context_tokens": 8192,
                     "max_output_tokens": 900, "timeout_seconds": 600, "extra": {}},
        "limits": {"daily": 40, "max_advert_chars": 4000},
        "brief": BRIEF,
        "criteria": [dict(criterion) for criterion in CRITERIA],
        "recommend_at": 60,
    }
    doc.update(over)
    return doc


# ---- the stubs that stand in for a model --------------------------------------------

def answer(text, **over) -> providers.Answer:
    fields = {"text": text, "stopped": "stop", "cut_off": False, "capped": False,
              "status": 200, "seconds": 1.25, "model_reported": "a-model:tag",
              "prompt_tokens": 101, "output_tokens": 42}
    fields.update(over)
    return providers.Answer(**fields)


def reply_text(reference, marks=None) -> str:
    return json.dumps({"reference": reference, "marks": marks or {
        "remote": {"mark": "met", "quote": "fully remote role", "why": "it says so"},
        "level": {"mark": "met", "quote": "early in their career", "why": "it says so"},
    }})


class Sender:
    """A `send` seam that records what it was given and answers however told to."""

    def __init__(self, make=None):
        self.calls = []
        self.make = make or (lambda request: answer(reply_text(request.reference)))

    def __call__(self, provider, request, *, ids=()):
        self.calls.append({"provider": provider, "request": request, "ids": tuple(ids)})
        return self.make(request)


def refusing(outcome="unreachable", retry_after=None, seconds=0.5) -> Sender:
    return Sender(lambda request: providers.Refusal(
        outcome=outcome, error=f"the server said nothing ({outcome}).", status=None,
        retry_after=retry_after, seconds=seconds))


def never_called() -> Sender:
    def boom(request):
        raise AssertionError("no model may be called in this test")
    return Sender(boom)


# ---- the world ----------------------------------------------------------------------

class World:
    """A repository root with a configuration, a database, and the review's own
    connection - all of it in `tmp_path`."""

    def __init__(self, root, config_dir, cfg, raw, conn):
        self.root = root
        self.config_dir = config_dir
        self.cfg = cfg
        self.raw = raw
        self.conn = conn
        self.lock_path = Path(cfg.db_path).parent / "run.lock"
        self.loaded = None

    # --- the configuration ---
    def review_yaml(self, doc=None, **over):
        """Write `review.yaml` and re-read it, as a cycle of the worker would."""
        path = Path(self.config_dir) / "review.yaml"
        path.write_text(yaml.safe_dump(review_doc(**over) if doc is None else doc),
                        encoding="utf-8")
        from vedetta.review import settings as settings_mod
        self.loaded = settings_mod.load(self.config_dir)
        assert not self.loaded.problems, self.loaded.problems
        return self.loaded

    def reload(self):
        from vedetta.review import settings as settings_mod
        self.loaded = settings_mod.load(self.config_dir)
        return self.loaded

    # --- the run's side, through a plain connection ---
    def run_row(self, run_id, state="finished", started=None, heartbeat=None):
        self.raw.execute(
            "INSERT INTO run (id, started_at, finished_at, trigger, state, "
            "heartbeat_at) VALUES (?,?,?,'cron',?,?)",
            (run_id, started or at(hours=-2),
             at(hours=-2) if state == "finished" else None, state, heartbeat))
        self.raw.commit()

    def posting(self, pid, *, first_seen_run=6, text=TEXT, title=None,
                location="Dublin, Ireland", workable=1):
        title = title or f"Engineer {pid}"
        self.raw.execute(
            """INSERT INTO posting (id, employer_id, title, title_norm, location,
                    location_norm, first_seen_run, last_seen_run, workable)
               VALUES (?,1,?,?,?,?,?,?,?)""",
            (pid, title, title.lower(), location, location.lower(), first_seen_run,
             first_seen_run, workable))
        self.raw.execute(
            "INSERT INTO posting_text (posting_id, text, origin, stored_at) "
            "VALUES (?,?,?,?)", (pid, text, ORIGIN, NOW))
        self.raw.commit()
        return pid

    def lock(self, started=None, owner="cli:cron", refreshed=None):
        """A `run.lock` as `runlock` writes it; `refreshed=None` is a lock with no
        `refreshed_at`, as one written before refreshes existed."""
        held = {"owner": owner, "pid": 4242,
                "started_at": at() if started is None else started}
        if refreshed is not None:
            held["refreshed_at"] = refreshed
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path.write_text(json.dumps(held), encoding="utf-8")
        return held

    # --- the review's side ---
    def rows(self, posting_id=None):
        sql = "SELECT * FROM ai_review"
        params = ()
        if posting_id is not None:
            sql += " WHERE posting_id = ?"
            params = (posting_id,)
        return [dict(row) for row in
                self.conn.execute(sql + " ORDER BY id", params)]

    def candidates(self, limit=10, baseline=5, latest_run=6):
        return store.candidates(self.conn, baseline=baseline, latest_run=latest_run,
                                limit=limit)

    def queued(self):
        return worker._queued(self.conn)

    def state(self, key):
        return store.state_get(self.conn, key)

    # --- the calls under test, with this world's arguments filled in ---
    def drain(self, *, limit=10, trigger="new", now=NOW, send=None):
        return worker.drain(self.conn, cfg=self.cfg, loaded=self.loaded,
                            lock_path=self.lock_path, limit=limit, trigger=trigger,
                            now=clock(now), send=send)

    def review_one(self, posting_id, *, trigger="new", now=NOW, send=None, cfg=...):
        return worker.review_one(self.conn, posting_id,
                                 cfg=self.cfg if cfg is ... else cfg,
                                 loaded=self.loaded, trigger=trigger, now=clock(now),
                                 send=send)

    def blocked(self, now=NOW):
        return worker.blocked(self.conn, loaded=self.loaded,
                              lock_path=self.lock_path, now=clock(now))

    def status(self, now=NOW):
        return worker.status(self.conn, loaded=self.loaded,
                             lock_path=self.lock_path, now=clock(now))


@pytest.fixture(autouse=True)
def forget_open_rows():
    """`worker._OPENED` is process-wide, so one test must not inherit another's.

    It is module state on purpose - it is "the rows **this process** opened", which is
    exactly what a later cycle may close and what it may not - and that makes it a
    thing a test suite has to reset.
    """
    worker._OPENED.clear()
    yield
    worker._OPENED.clear()


@pytest.fixture()
def world(tmp_path, offline_config):
    """Six finished runs, one employer, and the review enabled.

    The baseline is stored at 5, so a posting of run 6 is new work and one of run 1 is
    the standing population - the two sides of every candidate test below.
    """
    cfg = config_mod.load(tmp_path, offline_config)
    raw = db_mod.connect(cfg.db_path)
    raw.execute("INSERT INTO employer (id, key, display_name) "
                "VALUES (1,'alpha','Alpha')")
    raw.commit()
    conn = store.connect(cfg.db_path)
    place = World(tmp_path, offline_config, cfg, raw, conn)
    for run_id in range(1, 7):
        place.run_row(run_id)
    place.review_yaml()
    store.state_set(conn, worker.BASELINE_KEY, 5, now=NOW)
    try:
        yield place
    finally:
        conn.close()
        raw.close()


# ---- the bounds ---------------------------------------------------------------------

def test_new_postings_of_a_finished_run_are_reviewed_and_a_running_run_s_are_not(world):
    """The upper bound is the latest run that has **stopped**: a posting of a
    run still in progress is not reviewed, because the run may yet change it.

    The running run is two hours old, so the live-run guard is not what is excluding
    it: the bound in the query is. (A fresh running run blocks every start, which is
    `test_a_cli_style_run_row_blocks_every_start`.)
    """
    world.run_row(7, state="running", started=at(hours=-2))
    world.posting(1, first_seen_run=6)
    world.posting(2, first_seen_run=7)
    sender = Sender()

    report = world.drain(send=sender)

    assert report["reviewed"] == 1
    assert report["ids"] == [1]
    assert report["outcomes"] == {"ok": 1}
    assert world.blocked() is None, "the two-hour-old running row must not block"
    assert [row["posting_id"] for row in world.rows()] == [1]
    assert len(sender.calls) == 1


def test_the_baseline_is_armed_on_the_first_enabled_cycle_and_excludes_the_standing(
        world):
    """Enabling the review must not start hours of work: 388 candidates
    against a cap of 40 a day was measured on the production copy."""
    store.state_set(world.conn, worker.BASELINE_KEY, "", now=NOW)
    world.conn.execute("DELETE FROM ai_state WHERE key = ?", (worker.BASELINE_KEY,))
    world.conn.commit()
    for pid in (1, 2, 3):
        world.posting(pid, first_seen_run=pid)      # all of them standing
    sender = never_called()

    report = world.drain(send=sender)

    assert report["reviewed"] == 0
    assert report["stopped"] == "done"
    assert store.state_get(world.conn, worker.BASELINE_KEY) == "6"
    assert world.status()["baseline"] == 6
    assert sender.calls == []

    # And a posting of the next finished run is new work.
    world.run_row(7)
    world.posting(4, first_seen_run=7)
    assert world.drain(send=Sender())["ids"] == [4]


# ---- what an attempt costs ----------------------------------------------------------

def test_three_attempts_of_the_posting_then_it_is_listed_as_failed(world):
    """Three failures of the posting since its latest `ok` row and it is out
    of the automatic path, with a button as the only way back."""
    world.posting(1)
    garbage = Sender(lambda request: answer("I would rather not answer that."))

    for index in range(3):
        report = world.drain(send=garbage, now=at(index))
        assert report["outcomes"] == {"unreadable": 1}, report

    assert len(world.rows(1)) == 3
    assert store.coverage(world.conn)["failed"] == 1
    assert world.candidates() == []
    fourth = world.drain(send=never_called(), now=at(4))
    assert fourth["reviewed"] == 0 and fourth["stopped"] == "done"


def test_an_endpoint_failure_consumes_no_attempt_and_stops_the_drain(world):
    """A model that could not be reached has said nothing about the advert, so
    it costs the posting nothing - and the worker stops rather than making the same
    call for every candidate in the queue."""
    world.posting(1)
    world.posting(2)
    sender = refusing("unreachable")

    report = world.drain(limit=10, send=sender)

    assert report["reviewed"] == 1, "the drain must stop after a failure of the endpoint"
    assert report["stopped"] == "endpoint"
    assert len(sender.calls) == 1
    row = world.rows(1)[0]
    assert row["outcome"] == "unreachable"
    assert store.attempts(world.conn, 1, row["request_hash"]) == 0
    assert store.coverage(world.conn) == {"reviewed": 0, "stale": 0, "failed": 0,
                                          "waiting": 2, "in_flight": 0}
    assert world.candidates() == [1, 2]


# ---- the cap, and the three counts --------------------------------------------------

def test_the_daily_cap_is_enforced_and_reported(world):
    """A gate that is not also a bound lets one drain spend the backlog, so the
    cap bounds the drain as well as refusing the next one - and `status` says it is the
    cap that is holding the rest back, with the number waiting."""
    world.review_yaml(limits={"daily": 2, "max_advert_chars": 4000})
    for pid in (1, 2, 3, 4):
        world.posting(pid)
    sender = Sender()

    report = world.drain(limit=10, send=sender)

    assert report["reviewed"] == 2 and report["ids"] == [1, 2]
    assert report["left"] == 2
    assert report["stopped"] == "cap"
    assert len(sender.calls) == 2

    state = world.status()
    assert state["cap"] == {"limit": 2, "used": 2, "remaining": 0}
    assert state["queue"] == 2, "the automatic queue, which the baseline bounds"
    assert state["coverage"]["waiting"] == 2, "and coverage's bucket, a different number"
    assert state["blocked"].reason == "cap"
    assert "2 posting(s) are in the automatic queue" in state["blocked"].detail
    assert world.drain(send=never_called())["reviewed"] == 0

    # And tomorrow it carries on.
    assert world.drain(send=Sender(), now=at(hours=24))["ids"] == [3, 4]


def test_status_reports_the_three_trigger_counts_and_a_reader_is_not_capped(world):
    """Only `new` is capped; `backlog` and `reader` are a person asking. All
    three are reported, because nothing may be spent invisibly."""
    world.review_yaml(limits={"daily": 1, "max_advert_chars": 4000})
    for pid in (1, 2, 3):
        world.posting(pid)
    sender = Sender()

    assert world.review_one(2, trigger="reader", send=sender) == "ok"
    assert world.review_one(3, trigger="reader", send=sender) == "ok"
    assert world.drain(limit=10, trigger="new", send=sender)["ids"] == [1]

    state = world.status()
    assert state["triggers"] == {"new": 1, "backlog": 0, "reader": 2}
    assert state["cap"] == {"limit": 1, "used": 1, "remaining": 0}
    assert state["blocked"].reason == "cap"
    assert len(sender.calls) == 3

    # The cap blocks the automatic path and not the reader's own request.
    assert world.drain(trigger="new", send=never_called())["stopped"] == "cap"
    world.posting(4)
    assert world.review_one(4, trigger="reader", send=sender) == "ok"
    assert world.status()["triggers"]["reader"] == 3


@pytest.mark.parametrize("trigger", ["backlog", "reader"])
def test_a_person_s_drain_still_reviews_when_the_automatic_cap_is_spent(world, trigger):
    """The other half of the test above - and the half nothing covered until a mutation
    said so.

    `limits.daily` is the bound of the **automatic** path. For a person's request the
    bound is the `limit` they asked for, and the cap is not a bound at all: that is what
    `vedetta ai-review --queue 25 --apply` and the review page's backlog button are.
    Bound a `backlog` drain by the cap as well and, on any day the automatic cap
    is already spent, the command reviews **zero** postings and the operator is shown
    nothing happening with no reason given.

    The test above spends `reader` attempts through `review_one`, which is why it did
    not notice: it never drains with a trigger that is not `new`. This one does, in
    both directions - the cap does not stop it, and its own `limit` does.

    The two numbers must also stay distinguishable on the page: the automatic cap is
    still reported as spent while these reviews happen, because they were not automatic.
    """
    world.review_yaml(limits={"daily": 1, "max_advert_chars": 4000})
    for pid in (1, 2, 3, 4, 5):
        world.posting(pid)
    sender = Sender()

    assert world.drain(limit=10, trigger="new", send=sender)["ids"] == [1]
    assert world.blocked().reason == "cap", "the automatic day is spent"

    report = world.drain(limit=2, trigger=trigger, send=sender)

    assert report["reviewed"] == 2, "the cap is not the bound for a person's request"
    assert report["ids"] == [5, 4], "the newest unasked first, as --queue N promises"
    assert report["stopped"] != "cap"
    assert report["stopped"] == "limit", "and its own limit is"
    assert report["left"] == 2, "no further than asked, with two still waiting"

    state = world.status()
    assert state["cap"] == {"limit": 1, "used": 1, "remaining": 0}
    expected = {"new": 1, "backlog": 0, "reader": 0}
    expected[trigger] = 2
    assert state["triggers"] == expected
    assert state["blocked"].reason == "cap", \
        "the automatic path is still held, and says so, while this one works"
    assert state["queue"] == 2

    # Asking again works; the cap has nothing to do with it.
    assert world.drain(limit=1, trigger=trigger, send=sender)["ids"] == [3]
    assert world.drain(trigger="new", send=never_called())["stopped"] == "cap"
    assert len(sender.calls) == 4


@pytest.mark.parametrize("trigger", ["backlog", "reader"])
def test_a_backoff_blocks_everyone_and_a_person_s_click_cannot_grow_it(world, trigger):
    """**The backoff blocks everyone; the cap blocks only `new`.** The two are asked in
    that order, and this test is what keeps them that way.

    The cap is a budget - how much the automatic path may spend today - and a person's
    own request is allowed past it. The backoff is a fact about the world: the endpoint
    cannot be talked to. Asked in the other order, with the day spent and the model
    down, a backlog button would slip past a verdict of "cap" and make a call that
    cannot succeed, and **that call would grow the automatic backoff step on the
    reader's behalf** - the consequence worth pinning, more than the reason string,
    because nothing in the interface would ever explain it. The page would also name
    the wrong reason, and the reader would wait for midnight when what they need is
    the model back.
    """
    world.review_yaml(limits={"daily": 1, "max_advert_chars": 4000})
    for pid in (1, 2, 3, 4, 5):
        world.posting(pid)
    sender = Sender()

    # The day is spent, and then the endpoint goes down under a reader's own request.
    assert world.drain(limit=10, trigger="new", send=sender)["ids"] == [1]
    assert world.review_one(2, trigger="reader", now=NOW,
                            send=refusing("unreachable")) == "unreachable"
    before = json.loads(store.state_get(world.conn, worker.BACKOFF_KEY))
    assert before["step"] == 1 and before["waited"] == 30

    # Both reasons are true; the one reported is the endpoint, not the budget.
    guard = world.blocked()
    assert guard.reason == "backoff", "the truer reason, and the one that holds"
    assert world.status()["cap"] == {"limit": 1, "used": 1, "remaining": 0}

    report = world.drain(limit=2, trigger=trigger, send=never_called())

    assert report["reviewed"] == 0, "no call at all while the endpoint is down"
    assert report["stopped"] == "backoff" and report["stopped"] != "cap"
    assert report["blocked"].reason == "backoff"
    assert json.loads(store.state_get(world.conn, worker.BACKOFF_KEY)) == before, \
        "a person's click must not grow the automatic backoff step"

    # The control: the backoff is up, the day is still spent, and the same drain works.
    later = at(seconds=90)
    assert world.blocked(now=later).reason == "cap"
    done = world.drain(limit=2, trigger=trigger, now=later, send=sender)
    assert done["reviewed"] == 2 and done["stopped"] != "cap"
    assert world.status(now=later)["cap"]["remaining"] == 0
    assert len(sender.calls) == 3


# ---- recovery and the queue, through real cycles of the loop ------------------------

def _cycles(world, count=1, between=None, now=None):
    """Run `count` cycles of `loop` in this thread, with the real `settings.load` and a
    connection of its own.

    `between` is called after each cycle, which is how a test puts something in the
    database **between** two cycles - the `sleep` seam is the only moment a cycle is
    not running.
    """
    stop = threading.Event()
    seen = []

    def sleep(seconds):
        seen.append(seconds)
        if between is not None:
            between(len(seen))
        if len(seen) >= count:
            stop.set()

    worker.loop(str(world.root), config_dir=str(world.config_dir), stop=stop,
                sleep=sleep, now=clock(now or NOW))
    return seen


def test_a_running_row_from_a_dead_process_is_interrupted(world, monkeypatch):
    """A call was in flight in a process that is gone: nobody will ever store
    what it answered, and the row excludes its posting from every candidate query until
    it is closed.

    Run with the review enabled - a worker that finds it off writes nothing, recovery
    included (ADR-0018, A7) - and with `run.lock` held, so that no review may start and
    the recovery is the only thing the cycle can have done.

    The row started an hour before the cycle: older than the lease of the process that
    made it, which is what lets the recovery tell it from an attempt still in flight
    (see the two tests after this one).
    """
    world.posting(1)
    review_id = store.request(world.conn, 1, "new", now=at(-60))
    store.start(world.conn, review_id, {"request_hash": "rq", "model": "m"},
                now=at(-60))
    assert world.candidates() == [], "an open attempt excludes its posting"

    world.lock(owner="cli:relabel")
    monkeypatch.setattr(providers, "send", never_called())
    assert _cycles(world) == [worker.CYCLE_SECONDS]

    row = world.rows(1)[0]
    assert row["outcome"] == "interrupted"
    assert "stopped while this attempt was running" in row["error"]
    assert row["finished_at"]
    assert world.candidates() == [1], "and the posting is a candidate again"


# The lease of `review_doc`'s provider, `2 x timeout_seconds + 60`, written out rather
# than read from the worker: the figure the recovery waits for is what is under test.
LEASE_SECONDS = 2 * 600 + 60


def _in_flight_elsewhere(world, other):
    """An attempt another process is making right now: its lease taken on its own
    connection, then its row requested and started, all at `NOW` - the order `drain`
    takes them in."""
    world.posting(1)
    assert store.lease_take(other, "4242:1", LEASE_SECONDS, now=NOW) is True
    review_id = store.request(other, 1, "backlog", now=NOW)
    store.start(other, review_id, {"request_hash": "rq", "model": "m"}, now=NOW)
    return review_id


def test_a_running_row_another_process_is_making_survives_the_first_cycle(
        world, monkeypatch):
    """The first enabled cycle of a worker used to close **every** `running` row, and a
    row started a moment ago by a `vedetta ai-review --drain` is one of them. Closed
    under it, that process's `store.finish` is refused by `ai_review_never_rewritten`,
    the model's answer is lost, and `interrupted` counts against the posting toward its
    retirement. A row younger than the lease may still have its holder alive, so it is
    left exactly as it was, and the answer that arrives later is stored.
    """
    other = store.connect(world.cfg.db_path)
    try:
        review_id = _in_flight_elsewhere(world, other)
        before = world.rows(1)

        world.lock(owner="cli:relabel")                   # no review starts here
        monkeypatch.setattr(providers, "send", never_called())
        assert _cycles(world) == [worker.CYCLE_SECONDS]

        assert world.rows(1) == before, "untouched: still running, nothing written"

        store.finish(other, review_id, "ok", {"reply": "an answer"},
                     now=at(seconds=30))
        row = world.rows(1)[0]
        assert row["outcome"] == "ok", "and the answer, when it comes, is stored"
        assert row["reply"] == "an answer"
    finally:
        other.close()


def test_a_running_row_is_closed_once_it_is_older_than_the_lease(world, monkeypatch):
    """The other half: a row its holder never finished is not left for ever, or its
    posting would be out of every candidate query with nothing to close it. A later
    cycle closes it - but not while the lease it was started under can still be live:
    at exactly the lease's length it is left, and one second past it is closed.
    """
    other = store.connect(world.cfg.db_path)
    try:
        review_id = _in_flight_elsewhere(world, other)
    finally:
        other.close()                                   # the holder is gone
    moments = {1: at(seconds=LEASE_SECONDS), 2: at(seconds=LEASE_SECONDS + 1)}
    reading = [NOW]

    def between(cycle):
        reading[0] = moments.get(cycle, reading[0])
        if cycle == 2:
            assert world.rows(1)[0]["outcome"] == "running", \
                "at exactly the lease's length its holder may still be alive"

    world.lock(owner="cli:relabel")                       # no review starts
    monkeypatch.setattr(providers, "send", never_called())
    assert _cycles(world, count=3, between=between,
                   now=lambda: reading[0]) == [worker.CYCLE_SECONDS] * 3

    row = world.rows(1)[0]
    assert row["id"] == review_id
    assert row["outcome"] == "interrupted"
    assert "stopped while this attempt was running" in row["error"]
    assert row["finished_at"] == at(seconds=LEASE_SECONDS + 1)
    assert world.candidates() == [1], "and the posting is a candidate again"


def test_a_running_row_whose_time_cannot_be_read_is_closed(world, monkeypatch):
    """A row with no readable time cannot be shown to be young, and left alone it would
    keep its posting out of the feature with nothing ever closing it. A visible
    `interrupted` is the lesser fault."""
    world.posting(1)
    review_id = store.request(world.conn, 1, "new", now="not a time")
    store.start(world.conn, review_id, {"request_hash": "rq", "model": "m"},
                now="not a time either")

    world.lock(owner="cli:relabel")
    monkeypatch.setattr(providers, "send", never_called())
    assert _cycles(world) == [worker.CYCLE_SECONDS]

    assert world.rows(1)[0]["outcome"] == "interrupted"
    assert world.candidates() == [1]


def test_a_queued_requested_row_is_worked_and_never_interrupted(world, monkeypatch):
    """A `requested` row is the queue, not wreckage: the CLI's `--queue` and the page's
    two buttons leave rows behind - neither can hold a terminal or an HTTP request open
    across twenty-five model calls - and this thread is what works them. Interrupting
    one would throw away what a reader asked for and charge the posting an attempt for
    the asking.
    """
    world.posting(1, first_seen_run=2)        # standing: below the armed baseline
    review_id = store.request(world.conn, 1, "reader", now=at(-60))
    sender = Sender()
    monkeypatch.setattr(providers, "send", sender)

    assert _cycles(world) == [worker.CYCLE_SECONDS]

    rows = world.rows(1)
    assert [row["id"] for row in rows] == [review_id], "worked, not replaced"
    assert rows[0]["outcome"] == "ok"
    assert rows[0]["trigger"] == "reader", "the row keeps whose request it was"
    assert rows[0]["requested_at"] == at(-60), "and when it was asked for"
    assert len(sender.calls) == 1


def test_the_queue_is_worked_before_new_candidates_and_even_when_the_day_is_spent(
        world):
    """The part of the queue that makes the page's buttons work at all.

    The automatic day is spent, so nothing automatic may start - and a reader's queued
    row is still worked, because the cap is a budget for the automatic path and the
    queue is not the automatic path. A thread that stopped altogether for the cap would
    leave a reader's twenty-five sitting there until midnight with nothing to say why.
    """
    world.review_yaml(limits={"daily": 1, "max_advert_chars": 4000})
    for pid in (1, 2, 3):
        world.posting(pid)
    sender = Sender()
    assert world.drain(limit=10, trigger="new", send=sender)["ids"] == [1]
    assert world.blocked().reason == "cap"

    queued = store.request(world.conn, 3, "reader", now=at(1))
    assert [row[0] for row in world.queued()] == [queued]

    report = world.drain(limit=5, trigger="new", now=at(2), send=sender)

    assert report["ids"] == [3], "the queue first, and the cap did not hold it"
    assert report["stopped"] == "cap", "while the automatic rest of it waits"
    assert world.rows(3)[0]["id"] == queued
    assert world.status(now=at(2))["cap"] == {"limit": 1, "used": 1, "remaining": 0}
    assert world.status(now=at(2))["queued"] == 0
    assert len(sender.calls) == 2


# ---- the lease ----------------------------------------------------------------------

def test_a_second_worker_does_nothing_while_another_holds_the_lease(world):
    """One model call at a time. The second worker says why it is idle rather
    than sending a second request."""
    world.posting(1)
    other = store.connect(world.cfg.db_path)
    try:
        assert store.lease_take(other, "the-other-worker", 600, now=NOW) is True

        report = world.drain(send=never_called())

        assert report["reviewed"] == 0
        assert report["stopped"] == "lease"
        assert report["blocked"].reason == "lease"
        assert "the-other-worker" in report["blocked"].detail
        assert world.rows() == []

        # The control: the lease goes, and the same drain reviews the same posting.
        store.lease_release(other, "the-other-worker")
    finally:
        other.close()
    assert world.drain(send=Sender())["ids"] == [1]


# ---- the thread, and the two subprocesses -------------------------------------------

# The head of every driver script below: it puts **this** repository on the path
# itself, so that nothing about how the interpreter is invoked can decide which copy
# of `vedetta` is measured.
DRIVER_HEAD = """
import sys
sys.path.insert(0, {root!r})
import importlib.abc
import threading
import types
import vedetta
print("VEDETTA", vedetta.__file__, flush=True)
"""

# `vedetta.review` made unimportable the way a missing dependency or a half-deployed
# image would make it, installed by the script itself rather than by a `sitecustomize`
# the interpreter may ignore - see `_run_driver`.
DRIVER_BLOCK = """
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "vedetta.review" or name.startswith("vedetta.review."):
            raise ImportError("vedetta.review is deliberately unimportable")
        return None


sys.meta_path.insert(0, Block())
try:
    import vedetta.review
except ImportError:
    print("BLOCKER_IN_FORCE True", flush=True)
else:
    print("BLOCKER_IN_FORCE False", flush=True)
"""

# A `waitress` that serves nothing: the entry point can then be run to the end without
# a socket of any kind. It reports from inside `serve`, which is where the question
# "did the review thread start" is asked, because `main` starts it just before.
DRIVER_SERVE = """
fake = types.ModuleType("waitress")


def serve(app, **kwargs):
    print("SERVED", flush=True)
    print("REVIEW %s" % ("vedetta.review" in sys.modules), flush=True)
    print("THREADS %d" % threading.active_count(), flush=True)


fake.serve = serve
sys.modules["waitress"] = fake
from vedetta.web.__main__ import main
main()
print("DONE", flush=True)
"""


def _run_driver(body, tmp_path, offline_config, *, name="driver.py", timeout=30):
    """Run a generated script with `python -I`, and nothing it can ignore.

    **Why the script carries its own shims.** This file first put the fake `waitress`
    and the import blocker in a directory on `PYTHONPATH` and ran `python -I`. Isolated
    mode ignores `PYTHONPATH` for `sys.path` and loads no `sitecustomize`, so **neither
    shim was ever loaded**, while `import vedetta` and `import waitress` both still
    worked from the editable install: `python -I -m vedetta.web` ran the **real** server,
    bound 0.0.0.0:5003, and returned only at this call's timeout. Both parametrisations
    of the entry-point test were vacuous - nothing was blocked and nothing could print -
    and the suite hung for three minutes.

    So the script installs the blocker and the fake module in `sys.modules` itself, and
    puts the repository on `sys.path` itself; `-I` is kept, because now there is nothing
    for it to break and it keeps the user's site packages and `PYTHONSTARTUP` out. The
    timeout is short on purpose: a test that waits minutes is a test nobody runs.
    """
    script = tmp_path / name
    script.write_text(DRIVER_HEAD.format(root=str(ROOT)) + body, encoding="utf-8")
    env = dict(os.environ)
    env["VEDETTA_ROOT"] = str(tmp_path)
    env["VEDETTA_CONFIG_DIR"] = str(offline_config)
    # Loopback and an ephemeral port, so that even a future version of this test that
    # loses the fake `waitress` cannot listen where anybody else can reach it.
    env["VEDETTA_WEB_HOST"] = "127.0.0.1"
    env["VEDETTA_WEB_PORT"] = "0"
    env.pop("PYTHONSTARTUP", None)
    # `-B` as well: isolated mode ignores PYTHONDONTWRITEBYTECODE, and the script would
    # otherwise leave `__pycache__` directories in the working tree it measures.
    done = subprocess.run([sys.executable, "-I", "-B", str(script)], capture_output=True,
                          text=True, cwd=str(tmp_path), env=env, timeout=timeout)
    assert done.returncode == 0, (done.stdout, done.stderr)
    # The copy under test is this working tree, not whatever is installed.
    assert f"VEDETTA {ROOT / 'vedetta' / '__init__.py'}" in done.stdout, done.stdout
    return done


def test_importing_the_web_app_starts_no_thread(tmp_path, offline_config):
    """`app = create_app()` runs at import of `vedetta.web.app`, so a thread
    started in `create_app` would start in every test and in every process that merely
    imports the interface. Asserted in a subprocess, because this process has already
    imported plenty."""
    done = _run_driver(
        "import vedetta.web.app as app\n"
        "print('THREADS', threading.active_count(), flush=True)\n"
        "print('REVIEW', 'vedetta.review' in sys.modules, flush=True)\n"
        "print('APP', app.app is not None, flush=True)\n",
        tmp_path, offline_config)
    assert "THREADS 1" in done.stdout, done.stdout
    assert "REVIEW False" in done.stdout, done.stdout
    assert "APP True" in done.stdout


@pytest.mark.parametrize("review_breaks", [True, False])
def test_the_entry_point_serves_with_the_review_unimportable(
        tmp_path, offline_config, review_breaks):
    """And its control. `python -m vedetta.web` must come up with `vedetta.review`
    unimportable: a review that cannot start must not stop the watch (guarantee G10,
    applied to the entry point).

    The blocked case **proves the blocker is in force** before it asserts anything
    else, because that is exactly how this test was vacuous once already. The control
    is the other half of the claim: when the package imports, the thread **is** started
    - from `main()`, so `serve` sees two threads where the import test above sees one.
    Both with an enabled `review.yaml`: with none, or a disabled one, no thread starts
    at all (ADR-0018, A7), and the control would have nothing to show.
    """
    (Path(offline_config) / "review.yaml").write_text(
        yaml.safe_dump(review_doc()), encoding="utf-8")
    done = _run_driver((DRIVER_BLOCK if review_breaks else "") + DRIVER_SERVE,
                       tmp_path, offline_config)

    if review_breaks:
        assert "BLOCKER_IN_FORCE True" in done.stdout, done.stdout
    assert "SERVED" in done.stdout, (done.stdout, done.stderr)
    assert "DONE" in done.stdout, "main() must return, not raise"
    assert f"REVIEW {not review_breaks}" in done.stdout, done.stdout
    assert f"THREADS {1 if review_breaks else 2}" in done.stdout, done.stdout
    assert "Traceback" not in done.stderr, done.stderr
    if review_breaks:
        # It serves anyway **and says so**: this is the one failure the review page
        # cannot report, because there is no review package to ask.
        assert "vedetta review: not started" in done.stderr, done.stderr
        assert "ImportError" in done.stderr
    else:
        assert "not started" not in done.stderr, done.stderr


# What the entry point leaves behind, read from inside the fake `serve`: whether any
# module of the review was imported, how many threads run, and whether the review
# page was handed a live worker.
DRIVER_SERVE_STATE = """
fake = types.ModuleType("waitress")


def serve(app, **kwargs):
    from vedetta.web import review_page
    loaded = sorted(m for m in sys.modules if m.split(".")[:2] == ["vedetta", "review"])
    print("SERVED", flush=True)
    print("REVIEW_MODULES %s" % ",".join(loaded), flush=True)
    print("THREADS %d" % threading.active_count(), flush=True)
    print("RUNNING %s" % review_page.worker_running(), flush=True)


fake.serve = serve
sys.modules["waitress"] = fake
from vedetta.web.__main__ import main
main()
print("DONE", flush=True)
"""


@pytest.mark.parametrize("state", ["absent", "disabled", "broken"])
def test_the_entry_point_starts_nothing_while_the_review_is_off(
        tmp_path, offline_config, state):
    """No thread for no `review.yaml`, for one that does not enable the review and
    for one that cannot be used (ADR-0018, A7) - and with no `review.yaml` at all,
    not one module of `vedetta.review` imported: the entry point asks with a `stat`
    before anything else. A file that exists has to be loaded to say that it is off,
    so for the other two the import is expected and only the thread is asserted."""
    path = Path(offline_config) / "review.yaml"
    if state == "disabled":
        path.write_text(yaml.safe_dump(review_doc(enabled=False)), encoding="utf-8")
    elif state == "broken":
        path.write_text("criteria: [[[\n", encoding="utf-8")
    done = _run_driver(DRIVER_SERVE_STATE, tmp_path, offline_config)

    assert "SERVED" in done.stdout and "DONE" in done.stdout, (done.stdout,
                                                                done.stderr)
    assert "THREADS 1" in done.stdout, done.stdout
    assert "RUNNING False" in done.stdout, done.stdout
    if state == "absent":
        assert "REVIEW_MODULES \n" in done.stdout, done.stdout
    assert "Traceback" not in done.stderr, done.stderr
    assert "not started" not in done.stderr, done.stderr


def test_the_entry_point_hands_the_thread_it_started_to_the_review_page(
        tmp_path, offline_config):
    """With the review enabled the thread runs **and the page knows it does**: the
    page and the dashboard line say "no worker is running in this interface" for as
    long as `review_page.worker_running()` is false, so an entry point that started
    the thread without handing it over would print that sentence on a working
    installation for ever."""
    (Path(offline_config) / "review.yaml").write_text(
        yaml.safe_dump(review_doc()), encoding="utf-8")
    done = _run_driver(DRIVER_SERVE_STATE, tmp_path, offline_config)
    assert "THREADS 2" in done.stdout, done.stdout
    assert "RUNNING True" in done.stdout, done.stdout
    assert "Traceback" not in done.stderr, done.stderr


# ---- the live-run guard and its three versions --------------------------------------

def test_a_cli_style_run_row_blocks_every_start(world):
    """`running`, no heartbeat, started eleven minutes ago - which is what the
    CLI path leaves behind, because it writes `heartbeat_at` only in `start_run` and
    `finish_run`.

    `progress.latest_running` is asserted to be blind to it in the same test, because
    that is the version of the guard this one replaces: it drops any run whose
    heartbeat is older than ten minutes.
    """
    world.run_row(7, state="running", started=at(-11))
    world.posting(1)

    assert progress_mod.latest_running(world.raw) is None, \
        "this is the row progress.latest_running cannot see"
    guard = world.blocked()
    assert guard is not None and guard.reason == "live-run"
    assert "run 7" in guard.detail
    report = world.drain(send=never_called())
    assert report["reviewed"] == 0 and report["stopped"] == "live-run"

    # The control: the run finishes, and the same drain reviews the same posting.
    world.raw.execute("UPDATE run SET state = 'finished' WHERE id = 7")
    world.raw.commit()
    assert world.drain(send=Sender())["ids"] == [1]


def test_a_run_lock_with_no_running_row_blocks_every_start(world):
    """`relabel`, `backfill-text` and `reread-text` write no `run` row at all,
    so nothing in that table can see them. The lock is the one signal they share."""
    world.posting(1)
    world.lock(owner="cli:relabel")
    assert world.candidates() == [1], "the posting is reviewable but for the lock"

    guard = world.blocked()
    assert guard is not None and guard.reason == "run-lock"
    assert "cli:relabel" in guard.detail
    report = world.drain(send=never_called())
    assert report["reviewed"] == 0 and report["stopped"] == "run-lock"

    world.lock_path.unlink()
    assert world.drain(send=Sender())["ids"] == [1]


def test_a_running_row_past_the_window_that_still_holds_the_lock_blocks(world):
    """Thirty-one minutes old, so the row condition alone has given up on it -
    which is the second insufficient version of this guard: a seeding run longer than
    the window would otherwise release it and the worker would then start call after
    call for the rest of the run."""
    world.run_row(7, state="running", started=at(-31))
    world.posting(1)
    world.lock(started=at(-31))

    guard = world.blocked()
    assert guard is not None and guard.reason == "run-lock"
    assert world.drain(send=never_called())["reviewed"] == 0

    # The control, and the point of the test: with the lock gone the row alone no
    # longer blocks anything, so the lock is what did the work here.
    world.lock_path.unlink()
    assert world.blocked() is None
    assert world.drain(send=Sender())["ids"] == [1]


def test_a_lock_older_than_the_window_is_reported_in_words_a_reader_can_act_on(world):
    """`runlock.acquire` takes over a lock older than its own staleness, so
    the next scheduled run clears it - at most a day. Until then the review is stopped,
    and a feature that stops working must say so, and since when."""
    world.posting(1)
    world.lock(started=at(-45), owner="cli:cron")

    state = world.status()
    guard = state["blocked"]
    assert guard.reason == "run-lock"
    assert at(-45) in guard.detail, guard.detail
    assert "45 minutes" in guard.detail
    assert "stale" in guard.detail and "at most a day" in guard.detail
    assert state["enabled"] is True and state["problems"] == []


def test_the_lock_is_read_and_never_taken(world):
    """The claim "`run.lock` is never touched" is kept by reading the file, so it is
    worth asserting that reading is all that happens: the bytes and the modification
    time are the same afterwards, and a lock that is not there is not created."""
    world.posting(1)
    world.lock(owner="web-ui")
    before = (world.lock_path.read_bytes(), world.lock_path.stat().st_mtime_ns)

    assert world.blocked().reason == "run-lock"
    assert world.drain(send=never_called())["reviewed"] == 0
    assert (world.lock_path.read_bytes(), world.lock_path.stat().st_mtime_ns) == before

    world.lock_path.unlink()
    assert world.drain(send=Sender())["ids"] == [1]
    assert not world.lock_path.exists(), "the worker must never create the lock"


def test_a_lock_is_judged_by_its_last_sign_of_life_as_runlock_judges_it(world):
    """A run refreshes its lock every minute, so a run longer than thirty minutes has an
    old `started_at` beside a fresh `refreshed_at`. Judged by `started_at` alone it was
    reported as a process that "has probably died" while it was working. The age is
    the holder's last sign of life - `refreshed_at`, else `started_at` - as
    `runlock._last_sign` reads it, against the same thirty minutes as
    `runlock.STALE_AFTER`.

    Only the words depend on it: a live lock and a stale one both stop every review.
    """
    assert worker.LIVE_RUN_WINDOW == runlock.STALE_AFTER

    world.posting(1)
    fixtures = {
        # Started 80 minutes ago, refreshed 20 seconds ago: a long run, working.
        "running": world.lock(started=at(-80), refreshed=at(seconds=-20)),
        # Neither started nor refreshed for 40 minutes: stale.
        "stale": world.lock(started=at(-40), refreshed=at(-40)),
        # No `refreshed_at` at all: judged by its start, which is 45 minutes old.
        "stale by its start": world.lock(started=at(-45)),
    }
    words = {}
    for name, held in fixtures.items():
        world.lock_path.write_text(json.dumps(held), encoding="utf-8")
        guard = world.blocked()
        assert guard is not None and guard.reason == "run-lock", name
        words[name] = guard.detail
        assert world.drain(send=never_called())["stopped"] == "run-lock", name

    assert "a long operation is running" in words["running"], words["running"]
    assert "probably died" not in words["running"], words["running"]
    assert "stale" not in words["running"], words["running"]

    assert "probably died" in words["stale"], words["stale"]
    assert "40 minutes" in words["stale"], words["stale"]

    assert "probably died" in words["stale by its start"], words["stale by its start"]
    assert "45 minutes" in words["stale by its start"]
    assert at(-45) in words["stale by its start"]

    # The same last sign as `runlock` reads, field for field, on the same files.
    for name, held in fixtures.items():
        assert worker._last_sign(held) == runlock._last_sign(held), name


# ---- a configuration edit does not re-arm a spent posting ---------------------------

def test_a_configuration_edit_does_not_re_arm_a_posting_whose_attempts_are_spent(
        world):
    """A configuration edit changes the request hash, and a count kept per
    hash would reset to zero and re-arm every posting that had given up. A fix that
    genuinely cures a failure is a button, never a surprise.

    What enforces it is `store._spent`, which counts posting failures **since the
    latest `ok` row** whatever the hash - a rule stricter than a count per hash
    (ADR-0018, A2).
    """
    world.posting(1)
    garbage = Sender(lambda request: answer("no."))
    for index in range(3):
        assert world.review_one(1, now=at(index), send=garbage) == "unreadable"
    before = {row["request_hash"] for row in world.rows(1)}
    assert len(before) == 1
    assert world.candidates() == []

    world.review_yaml(provider={"dialect": "ollama", "url": "http://127.0.0.1:11434",
                                "model": "a-different-model", "hosted": False,
                                "context_tokens": 8192, "max_output_tokens": 900,
                                "timeout_seconds": 600, "extra": {}},
                      criteria=[{"id": "remote", "weight": 3,
                                 "ask": "Is this role remote, really?"}])

    assert world.drain(send=never_called(), now=at(10))["reviewed"] == 0
    assert world.candidates() == []
    assert len(world.rows(1)) == 3
    assert store.coverage(world.conn)["failed"] == 1

    # And the hash really did move, so the test is not passing because nothing changed.
    row = world.rows(1)[0]
    new_hash = worker._request_hash(
        "a-different-model",
        prompt.build(prompt.advert_block(*world.conn.execute(
            "SELECT p.title, p.location, t.text, t.origin FROM posting p "
            "LEFT JOIN posting_text t ON t.posting_id = p.id WHERE p.id = 1"
        ).fetchone(), 4000), "Platform work, remote, no on-call.",
            [{"id": "remote", "weight": 3, "ask": "Is this role remote, really?"}]),
        row["input_hash"])
    assert new_hash != row["request_hash"]
    assert store.attempts(world.conn, 1, new_hash) == 0, \
        "counted per request hash, this posting would have a fresh three"

    # The way back is a person asking, and its success clears the count.
    assert world.review_one(1, trigger="reader", now=at(11), send=Sender(
        lambda request: answer(reply_text(request.reference, {
            "remote": {"mark": "met", "quote": "fully remote role", "why": "y"}})))
    ) == "ok"
    assert store.coverage(world.conn)["failed"] == 0


# ---- the transaction rule, in person ------------------------------------------------

def test_a_review_in_flight_stops_neither_a_write_nor_a_whole_run(world, tmp_path):
    """The one guarantee that cannot be checked by inspection: **the
    review connection holds no open transaction while a model call is in flight.**

    `db.connect` sets no busy timeout at all, so a review holding the write lock for
    the 600 s a call may take would make the daily run fail with "database is locked".
    Here the stub is held mid-call while another connection writes `posting` and a
    whole run plus its dispatch completes.
    """
    world.posting(1)
    in_call = threading.Event()
    release = threading.Event()
    done = {}

    def held(request):
        in_call.set()
        assert release.wait(60), "the test never released the call"
        return answer(reply_text(request.reference))

    def work():
        # Its own connection, opened in its own thread: sqlite3 refuses one that
        # crosses threads.
        conn = store.connect(world.cfg.db_path)
        try:
            done["outcome"] = worker.review_one(
                conn, 1, cfg=world.cfg, loaded=world.loaded, trigger="new",
                now=clock(NOW), send=Sender(held))
        except BaseException as exc:          # reported, never swallowed
            done["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            conn.close()

    thread = threading.Thread(target=work, name="review-in-flight")
    thread.start()
    try:
        assert in_call.wait(30), "the stub was never reached"
        # The `running` row is committed before the call: visible from here.
        assert [row["outcome"] for row in world.rows(1)] == ["running"]
        # And the review does not hold the run's lock while it waits for a model. This
        # is asserted here, mid-call, because that is the only moment it could: a
        # worker that took the lock around its call would release it in a `finally`
        # and leave nothing to see afterwards.
        assert not world.lock_path.exists(), \
            "run.lock is read and never taken, least of all across a model call"

        started = time.monotonic()
        world.raw.execute(
            "INSERT INTO posting (id, employer_id, title, title_norm, first_seen_run,"
            " last_seen_run, workable) VALUES (2,1,'Other','other',6,6,1)")
        world.raw.commit()
        wrote_in = time.monotonic() - started
        assert wrote_in < 5, f"writing posting took {wrote_in:.1f}s with a call in flight"

        report = run_mod.execute(world.raw, world.cfg, trigger="test")
        outcome = dispatch_mod.dispatch(world.raw, world.cfg, report)
        assert outcome.action in ("queued", "skipped"), outcome
        assert world.raw.execute(
            "SELECT state FROM run WHERE id = ?",
            (report["run_id"],)).fetchone()[0] == "finished"
    finally:
        release.set()
        thread.join(60)
    assert done.get("error") is None, done
    assert done["outcome"] == "ok"


# ---- what is recorded instead of parsed ---------------------------------------------

@pytest.mark.parametrize("flag", ["capped", "cut_off"])
def test_a_capped_or_cut_off_answer_is_stored_as_cut_off_without_parsing(
        world, monkeypatch, flag):
    """A capped `Answer` has empty text because **our own** cap cut the body;
    parsing it would produce `unreadable`, which blames the model for our cap."""
    world.posting(1)
    calls = []
    monkeypatch.setattr(prompt, "parse",
                        lambda *a, **k: calls.append(a) or {})

    text = "" if flag == "capped" else reply_text("abc123")
    sender = Sender(lambda request: answer(text, cut_off=True,
                                          capped=(flag == "capped"),
                                          stopped="length"))
    assert world.review_one(1, send=sender) == "cut_off"

    assert calls == [], "a capped or cut-off answer is recorded, never parsed"
    row = world.rows(1)[0]
    assert row["outcome"] == "cut_off"
    assert row["marks"] is None
    assert row["uncut_hash"], "every row carries uncut_hash, ok or not"
    assert "not a whole answer" in row["error"]


def test_a_reply_with_too_many_braces_is_unreadable_without_parsing(
        world, monkeypatch):
    """`prompt._objects` is quadratic in the number of `{`, and it is private:
    the braces are counted here. Both sides of the bound are tested, because a guard
    that refuses everything is as wrong as one that refuses nothing."""
    world.posting(1)
    world.posting(2)
    calls = []
    real_parse = prompt.parse
    monkeypatch.setattr(prompt, "parse",
                        lambda *a, **k: (calls.append(a), real_parse(*a, **k))[1])

    too_many = Sender(lambda request: answer(
        "{" * 600 + reply_text(request.reference)))
    assert too_many.make(prompt.build(
        prompt.advert_block("t", "l", TEXT, ORIGIN, 4000), BRIEF,
        CRITERIA)).text.count("{") > worker.MAX_BRACES
    assert world.review_one(1, send=too_many) == "unreadable"
    assert calls == []
    error = world.rows(1)[0]["error"]
    assert "604" in error and str(worker.MAX_BRACES) in error

    enough = Sender(lambda request: answer(
        "{" * 400 + reply_text(request.reference)))
    assert world.review_one(2, send=enough) == "ok"
    assert len(calls) == 1, "and a reply under the bound is parsed normally"
    assert json.loads(world.rows(2)[0]["marks"])["remote"]["verified"] is True


# ---- the quote is checked against what was sent -------------------------------------

def test_a_quote_only_in_the_cut_away_tail_is_unsupported(world):
    """`verify` is given `advert.block` and never `advert.uncut`: a quotation
    from the part that was cut away is evidence of nothing, because the model never saw
    it."""
    tail = "we also offer a unicorn pension scheme"
    world.posting(1, text="This is a fully remote role. " + "filler words. " * 30
                          + tail)
    world.review_yaml(limits={"daily": 40, "max_advert_chars": 200})

    advert = prompt.advert_block(*world.conn.execute(
        "SELECT p.title, p.location, t.text, t.origin FROM posting p "
        "LEFT JOIN posting_text t ON t.posting_id = p.id WHERE p.id = 1"
    ).fetchone(), 200)
    assert tail in advert.uncut and tail not in advert.block, "the fixture is the point"

    sender = Sender(lambda request: answer(reply_text(request.reference, {
        "remote": {"mark": "met", "quote": tail, "why": "it says so"},
        "level": {"mark": "met", "quote": "fully remote role", "why": "it says so"},
    })))
    assert world.review_one(1, send=sender) == "ok"

    marks = json.loads(world.rows(1)[0]["marks"])
    assert marks["remote"]["verified"] is False, "quoted from the cut-away tail"
    assert marks["level"]["verified"] is True, "quoted from what was sent"
    # And the arithmetic treats the unsupported mark as a silence, not as a yes.
    stored = json.loads(world.rows(1)[0]["asked"])
    found = verdict_mod.verdict(stored["criteria"], marks, stored["recommend_at"])
    assert found.marks[0].state == verdict_mod.UNSUPPORTED


# ---- the backoff --------------------------------------------------------------------

def test_the_backoff_grows_then_holds_honours_a_capped_retry_after_and_an_edit_clears_it(
        world):
    """A failure of the endpoint costs the posting nothing, so something else
    has to stop the worker calling a dead server every five seconds."""
    world.posting(1)
    sender = refusing("unreachable")
    minute = 0
    for expected in (30, 120, 600, 3600, 3600):
        now = at(minute)
        assert world.review_one(1, now=now, send=sender) == "unreachable"
        until = world.status(now=now)["backoff_until"]
        assert until == (datetime.fromisoformat(now)
                         + timedelta(seconds=expected)).isoformat(
                             timespec="seconds"), expected
        guard = world.blocked(now=now)
        assert guard is not None and guard.reason == "backoff"
        assert f"{expected}s after the last attempt" in guard.detail
        # Still blocked a second before it is up, free a second after.
        assert world.blocked(now=at(seconds=minute * 60 + expected - 1)) is not None
        assert world.blocked(now=at(seconds=minute * 60 + expected + 1)) is None
        last, minute = minute, minute + 61   # past the longest wait, so the next tries

    # An edit of review.yaml clears it, because the document's hash is stored with it.
    # Asked from inside the last wait, which ran for an hour from minute `last`.
    inside = at(last + 30)
    assert world.blocked(now=inside).reason == "backoff"
    minute = last + 30
    world.review_yaml(brief="Platform work, remote, no on-call. And no travel.")
    assert world.status(now=at(minute))["backoff_until"] is None
    assert world.blocked(now=at(minute)) is None

    # A `Retry-After` may lengthen the wait, and is capped.
    assert world.review_one(1, now=at(minute),
                            send=refusing("busy", retry_after=99999)) == "busy"
    assert world.status(now=at(minute))["backoff_until"] == (
        datetime.fromisoformat(at(minute))
        + timedelta(seconds=worker.RETRY_AFTER_CAP)).isoformat(timespec="seconds")

    world.review_yaml(brief="Platform work. Remote. No on-call, no travel.")
    assert world.blocked(now=at(minute)) is None
    assert world.review_one(1, now=at(minute),
                            send=refusing("busy", retry_after=300)) == "busy"
    assert world.status(now=at(minute))["backoff_until"] == (
        datetime.fromisoformat(at(minute)) + timedelta(seconds=300)).isoformat(
            timespec="seconds")

    # And an answer clears it: the endpoint is well again.
    world.review_yaml()
    assert world.review_one(1, now=at(minute + 1), send=Sender()) == "ok"
    assert world.status(now=at(minute + 1))["backoff_until"] is None


# ---- the score is recomputed from the snapshot --------------------------------------

def test_the_stored_snapshot_yields_the_original_verdict_after_a_configuration_edit(
        world):
    """The score is **never stored** - `ai_review` has no column for it -
    so the row must carry everything needed to recompute it: the brief, every
    criterion's id, weight and `must`, and the bar. Edit the configuration afterwards
    and the stored review still says what it said."""
    world.posting(1)
    sender = Sender(lambda request: answer(reply_text(request.reference, {
        "remote": {"mark": "not_met", "quote": "fully remote role", "why": "no"},
        "level": {"mark": "unstated", "quote": "", "why": "nothing said"},
    })))
    assert world.review_one(1, send=sender) == "ok"

    row = world.rows(1)[0]
    stored = json.loads(row["asked"])
    marks = json.loads(row["marks"])
    assert stored["brief"] == BRIEF
    assert stored["recommend_at"] == 60
    assert stored["criteria"] == [
        {"id": "remote", "weight": 3, "must": False, "ask": "Is the work remote?"},
        {"id": "level", "weight": 2, "must": True,
         "ask": "Is it open to someone with my experience?"}]

    found = verdict_mod.verdict(stored["criteria"], marks, stored["recommend_at"])
    assert (found.score, found.ceiling, found.recommended) == (20, 40, False)

    # The bar moves under it; the row does not.
    world.review_yaml(recommend_at=30)
    live = world.loaded.doc
    moved = verdict_mod.verdict(live["criteria"], marks, live["recommend_at"])
    assert moved.recommended is True, "the live configuration really does differ"
    again = json.loads(world.rows(1)[0]["asked"])
    assert verdict_mod.verdict(again["criteria"], marks,
                               again["recommend_at"]).recommended is False


# ---- the loop never dies ------------------------------------------------------------

def test_the_loop_survives_an_exception_from_review_one_and_carries_on(
        world, monkeypatch):
    """A thread that dies on one bad posting stops reviewing for ever, with no
    symptom but silence. Every cycle is wrapped, and the failure is recorded where a
    page can print it."""
    world.posting(1)

    def boom(*args, **kwargs):
        raise RuntimeError("the posting exploded")

    monkeypatch.setattr(worker, "review_one", boom)
    stop = threading.Event()
    cycles = []

    def sleep(seconds):
        cycles.append(seconds)
        if len(cycles) >= 3:
            stop.set()

    worker.loop(str(world.root), config_dir=str(world.config_dir), stop=stop,
                sleep=sleep)

    assert cycles == [worker.CYCLE_SECONDS] * 3, "three cycles, none of them fatal"
    recorded = store.state_get(world.conn, worker.ERROR_KEY)
    assert "RuntimeError" in recorded and "the posting exploded" in recorded
    assert store.state_get(world.conn, worker.CYCLE_KEY) is None, \
        "a cycle that failed is not recorded as completed"
    # The lease is not left behind by the exception.
    assert store.state_get(world.conn, store.LEASE_KEY) is None

    monkeypatch.undo()
    cycles.clear()
    stop.clear()
    sender = Sender()
    monkeypatch.setattr(providers, "send", sender)
    worker.loop(str(world.root), config_dir=str(world.config_dir), stop=stop,
                sleep=sleep)
    assert [row["outcome"] for row in world.rows(1)] == ["ok"], \
        "and the next process reviews it through the real seam"
    assert store.state_get(world.conn, worker.CYCLE_KEY) is not None
    assert len(sender.calls) == 1

    # **The error is kept.** Cleared on the next good cycle, which is five
    # seconds away by construction, a stranding would be invisible almost at once -
    # and "it worked a moment ago" is not an answer to "why is nothing reviewed".
    kept = store.state_get(world.conn, worker.ERROR_KEY)
    assert "the posting exploded" in kept, "the last error survives a good cycle"
    assert store.state_get(world.conn, worker.ERROR_AT_KEY), "with the time it happened"
    state = world.status()
    assert state["error"] == kept and state["error_at"]


def test_the_time_of_an_error_is_read_from_the_loop_s_own_clock(world, monkeypatch):
    """`loop` takes its clock as `now`, and the time it records for a failed cycle comes
    from it - not from the module's real clock, which a test cannot hold still. A clock
    that cannot be read is itself the failure, and it may not kill the loop: the time is
    then the real one, the error is recorded, and the next cycle runs."""
    def boom(*args, **kwargs):
        raise RuntimeError("the cycle failed")

    monkeypatch.setattr(worker, "drain", boom)
    assert _cycles(world) == [worker.CYCLE_SECONDS]
    assert store.state_get(world.conn, worker.ERROR_AT_KEY) == NOW
    assert "the cycle failed" in store.state_get(world.conn, worker.ERROR_KEY)

    assert _cycles(world, count=2, now=lambda: "") == [worker.CYCLE_SECONDS] * 2
    assert "ValueError" in store.state_get(world.conn, worker.ERROR_KEY)
    recorded = store.state_get(world.conn, worker.ERROR_AT_KEY)
    assert recorded != NOW and worker._instant(recorded) is not None


# ---- the surface itself -------------------------------------------------------------

def test_nothing_of_the_program_s_own_configuration_reaches_a_request(world):
    """`cfg` is accepted by `review_one` and deliberately unused: nothing in a request
    may come from the profile, the rules, the watchlist, the labels or the posting's
    URL (guarantee G7). A review runs with `cfg=None`, which is that in one line."""
    world.posting(1)
    sender = Sender()
    assert world.review_one(1, cfg=None, send=sender) == "ok"
    sent = sender.calls[0]["request"]
    assert sent.user == prompt.advert_block("Engineer 1", "Dublin, Ireland", TEXT,
                                            ORIGIN, 4000).block
    assert sender.calls[0]["ids"] == ("remote", "level")
    assert sender.calls[0]["provider"]["model"] == "a-model"


def test_a_broken_file_is_reported_as_broken_and_not_merely_as_switched_off(world):
    """`settings.load` reports a broken file as not enabled, so a check on `enabled`
    first would say "switched off" about a file with a mistake in it - and the reader
    would look for a switch instead of the mistake."""
    (Path(world.config_dir) / "review.yaml").write_text(
        "enabled: true\nprovider: 'not a mapping'\n", encoding="utf-8")
    world.reload()
    assert world.loaded.problems and world.loaded.enabled is False

    guard = world.blocked()
    assert guard.reason == "broken"
    assert "review.yaml cannot be used" in guard.detail
    state = world.status()
    assert state["enabled"] is False and state["problems"]
    assert world.drain(send=never_called())["stopped"] == "broken"


def test_a_row_is_closed_even_when_the_call_raises(world):
    """An exception between `start` and `finish` would leave a `running` row, and a
    `running` row excludes its posting from every candidate query until some future
    process recovers it. Closed here instead, as `interrupted`, and the exception is
    still raised."""
    world.posting(1)

    def explode(request):
        raise ZeroDivisionError("a bug in the sender")

    with pytest.raises(ZeroDivisionError):
        world.review_one(1, send=Sender(explode))

    row = world.rows(1)[0]
    assert row["outcome"] == "interrupted"
    assert "ZeroDivisionError" in row["error"]
    # Closed, so nothing is left for a later cycle to tidy. (This test used to assert
    # the lease was free afterwards, which `review_one` never takes: it proved nothing.
    # The lease is `drain`'s, and it has tests of its own.)
    assert worker._OPENED == set()
    assert world.candidates() == [1], "and the posting is back in the queue"


# ---- the backlog, the clock, the guard, the lease -----------------------------------

def test_the_backlog_reaches_the_standing_set_and_the_automatic_path_does_not(world):
    """The standing set, and this was proved rather than inferred.

    The baseline is armed to the latest stopped run, so **every posting that existed
    when the feature was switched on** is below it for ever. Applied to every trigger,
    that makes the standing set unreachable from any drain - measured on the production
    copy as 388 candidates with the bound at zero and 0 with the bound armed - and
    `--queue N` and the page's "Queue 25 older" are both exactly that set. So `new`
    keeps the baseline and a person's request has no lower run bound.
    """
    for pid in (1, 2, 3):
        world.posting(pid, first_seen_run=pid)       # runs 1..3: all standing
    assert world.state(worker.BASELINE_KEY) == "5"
    sender = Sender()

    # Where the two numbers differ most plainly: nothing is in the automatic queue,
    # and three postings are waiting to be reviewed. One word, two meanings, is the
    # defect this feature has met more often than any other.
    before = world.status()
    assert before["queue"] == 0
    assert before["coverage"]["waiting"] == 3

    assert world.drain(trigger="new", send=never_called())["reviewed"] == 0

    report = world.drain(trigger="backlog", limit=10, send=sender)

    assert report["reviewed"] == 3
    assert report["ids"] == [3, 2, 1], "the newest unasked first"
    assert report["stopped"] == "done"
    assert len(sender.calls) == 3
    assert [row["trigger"] for row in world.rows()] == ["backlog"] * 3

    # And the two numbers the page shows are different numbers.
    fresh = world.status()
    assert fresh["queue"] == 0 and fresh["coverage"]["reviewed"] == 3


def test_the_baseline_and_the_upper_bound_count_the_same_run_states(world):
    """The baseline counted `finished` and the upper bound counted `finished` or
    `failed`, so the postings of a **failed** run newer than the last finished one fell
    between the two bounds and were reviewed the moment the feature was enabled - the
    hours of work the baseline exists to prevent, and silently, because nothing on the
    page says which run a candidate came from."""
    world.conn.execute("DELETE FROM ai_state WHERE key = ?", (worker.BASELINE_KEY,))
    world.conn.commit()
    world.run_row(7, state="failed")
    world.posting(1, first_seen_run=7)

    report = world.drain(send=never_called())

    assert report["reviewed"] == 0
    assert world.state(worker.BASELINE_KEY) == "7", "the latest run that stopped"
    assert world.status()["baseline"] == 7

    # The next run's postings are new work, failed or finished.
    world.run_row(8)
    world.posting(2, first_seen_run=8)
    assert world.drain(send=Sender())["ids"] == [2]


def test_each_attempt_and_each_row_is_stamped_when_it_happened(world):
    """`now` is a callable, and this is why.

    Measured on the delivered version, where `now` was one string: the three rows of a
    `drain(limit=3)` carried **identical** `requested_at`, `started_at` and
    `finished_at`, so a call that really took ten minutes looked instantaneous, three
    attempts looked simultaneous, and every `lease_take` of that drain computed its
    expiry from the same instant - the one number the lease depends on.
    """
    world.posting(1)
    world.posting(2)
    ticking = Clock(step=60)

    report = world.drain(limit=2, now=ticking, send=Sender())

    assert report["reviewed"] == 2
    first, second = world.rows()
    assert first["started_at"] > first["requested_at"], "a call takes time"
    assert first["finished_at"] > first["started_at"]
    assert second["requested_at"] > first["finished_at"], "and they are in order"
    assert len({row["requested_at"] for row in (first, second)}) == 2
    assert len(ticking.readings) > 6, "read when needed, not once for the drain"


def test_a_run_lock_appearing_mid_drain_stops_the_rest(world):
    """The guard was asked once, before the loop, and it was measured: with a run
    taking `run.lock` during the first call of a `drain(limit=3)`, **three** reviews
    were made and the lock was present at the start of calls 2 and 3. A long operation
    starting is exactly the event that must stop a drain in the middle."""
    for pid in (1, 2, 3):
        world.posting(pid)
    calls = []

    def takes_the_lock(request):
        calls.append(request.reference)
        assert len(calls) == 1, "no call may be made after the lock appears"
        world.lock(owner="cli:cron")
        return answer(reply_text(request.reference))

    report = world.drain(limit=3, send=Sender(takes_the_lock))

    assert report["reviewed"] == 1
    assert report["stopped"] == "run-lock"
    assert report["blocked"].reason == "run-lock"
    assert len(calls) == 1
    assert report["left"] == 2

    # The control: the run finishes and the rest is drained.
    world.lock_path.unlink()
    assert world.drain(limit=3, send=Sender())["reviewed"] == 2


def test_the_lease_is_held_for_the_whole_call_and_is_bounded(world):
    """One call at a time, proved against a second taker **while a call is in flight**
    - which is also the only way the lease's *duration* is tested at all: shorten it to
    `0 x timeout + 60` and a taker five minutes in wins.

    It is a second proof of the transaction rule too: `lease_take` opens
    `BEGIN IMMEDIATE`, so it could not have got the write lock at all if the review
    held one across its call.
    """
    world.posting(1)
    in_call = threading.Event()
    release = threading.Event()
    done = {}

    def held(request):
        in_call.set()
        assert release.wait(60), "the test never released the call"
        return answer(reply_text(request.reference))

    def work():
        conn = store.connect(world.cfg.db_path)
        try:
            done["report"] = worker.drain(
                conn, cfg=world.cfg, loaded=world.loaded, lock_path=world.lock_path,
                limit=1, trigger="new", now=clock(NOW), send=Sender(held))
        except BaseException as exc:
            done["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            conn.close()

    thread = threading.Thread(target=work, name="review-lease")
    thread.start()
    other = store.connect(world.cfg.db_path)
    try:
        assert in_call.wait(30), "the stub was never reached"
        assert not world.lock_path.exists(), \
            "and a drain does not take the run's lock around its call either"
        assert store.lease_take(other, "someone-else", 60, now=NOW) is False
        assert store.lease_take(other, "someone-else", 60, now=at(minutes=5)) is False, \
            "five minutes in, a 2 x timeout + 60 lease is still held"
        # And it is bounded: past its window it is takeable, because a process that was
        # killed must not hold it for ever.
        assert store.lease_take(other, "someone-else", 60,
                                now=at(seconds=2 * 600 + 61)) is True
    finally:
        release.set()
        thread.join(60)
        other.close()
    assert done.get("error") is None, done
    assert done["report"]["outcomes"] == {"ok": 1}


def test_the_worker_does_not_block_on_its_own_lease(world):
    """A `lease_release` that failed - a locked database is the ordinary way - used to
    leave the worker reporting `Blocked("lease")` against **itself** and idling for the
    whole `2T + 60` without renewing anything, while `store.lease_take` would have
    renewed it happily: a lease under the same holder is a renewal, not a conflict."""
    world.posting(1)
    assert store.lease_take(world.conn, worker._holder(), 600, now=NOW) is True

    assert world.blocked() is None, "our own lease is not a blocker"
    assert world.drain(send=Sender())["ids"] == [1]

    # Somebody else's still is.
    other = store.connect(world.cfg.db_path)
    try:
        store.lease_release(world.conn, worker._holder())
        assert store.lease_take(other, "another-process", 600, now=NOW) is True
    finally:
        other.close()
    assert world.blocked().reason == "lease"


def test_a_run_with_an_old_start_and_a_fresh_heartbeat_blocks(world):
    """The ordinary shape of a long run in progress: `started_at` two hours old,
    `heartbeat_at` two minutes old, because the interface's reporter touches the
    heartbeat as it works. The **younger** of the two is the condition - `max` - and
    `min` would read exactly this run as finished two hours ago and let the review call
    all through it."""
    world.run_row(7, state="running", started=at(hours=-2), heartbeat=at(-2))
    world.posting(1)

    guard = world.blocked()
    assert guard is not None and guard.reason == "live-run"
    assert at(-2) in guard.detail, "and it reports when the run was last seen"
    assert world.drain(send=never_called())["reviewed"] == 0

    world.raw.execute("UPDATE run SET state = 'finished' WHERE id = 7")
    world.raw.commit()
    assert world.drain(send=Sender())["ids"] == [1]


def test_the_day_is_the_utc_day_whatever_offset_a_stamp_carries(world):
    """The cap is per **UTC** day, counted from `ai_review.requested_at` with SQLite's
    `date()`, which converts an offset. This side must convert too: a stamp of
    `01:30+03:00` is the previous day in UTC, and without the conversion one day's rows
    are counted against another day's budget - for three hours at each end of the day,
    in whatever offset the container runs in."""
    world.review_yaml(limits={"daily": 1, "max_advert_chars": 4000})
    world.posting(1)
    world.posting(2)
    late = "2026-06-14T23:00:00+00:00"           # the 14th, in UTC
    assert world.review_one(1, now=late, send=Sender()) == "ok"

    other_offset = "2026-06-15T01:30:00+03:00"   # also the 14th, in UTC
    state = world.status(now=other_offset)
    assert state["day"] == "2026-06-14"
    assert state["cap"] == {"limit": 1, "used": 1, "remaining": 0}
    assert world.blocked(now=other_offset).reason == "cap"

    # And the next UTC day is a new budget.
    assert world.status(now="2026-06-15T03:30:00+03:00")["day"] == "2026-06-15"
    assert world.drain(now="2026-06-15T01:00:00+00:00", send=Sender())["ids"] == [2]


def test_an_outage_does_not_eat_the_day(world):
    """A call that reached no model reviewed nothing, so it must not spend the budget
    for reviewing. Charged, a day of a dead endpoint spends about 27 of 40 - an
    estimate - and the postings that are waiting then wait another day for a
    fault that was never theirs.

    The attempts are still **reported**: `triggers` counts every attempt made, and
    `cap.used` counts what the day charges. The two differ here on purpose.
    """
    limits = {"daily": 2, "max_advert_chars": 4000}
    world.review_yaml(limits=limits)
    for pid in (1, 2, 3):
        world.posting(pid)

    for index in range(3):
        # One attempt per drain: the endpoint failure stops it, and an edit of
        # review.yaml clears the backoff so the next one may try. The limits are
        # written again each time because `review_yaml` writes a whole document.
        assert world.drain(now=at(index), send=refusing("unreachable"))["outcomes"] \
            == {"unreachable": 1}
        world.review_yaml(limits=limits, brief=f"{BRIEF} Round {index}.")

    state = world.status(now=at(3))
    assert state["triggers"]["new"] == 3, "every attempt is reported"
    assert state["cap"] == {"limit": 2, "used": 0, "remaining": 2}, \
        "and none of them charged the day"
    assert state["blocked"] is None

    # The budget is still two, and it is spent by reviews rather than by the outage.
    assert world.drain(limit=5, now=at(4), send=Sender())["reviewed"] == 2
    assert world.status(now=at(4))["cap"]["used"] == 2
    assert world.blocked(now=at(4)).reason == "cap"


@pytest.mark.parametrize("breaks", ["start", "finish"])
def test_a_row_is_closed_whatever_fails_not_only_the_call(world, monkeypatch, breaks):
    """Both halves were proved by measurement.

    `store.start` raising leaves a **`requested`** row - which is now the queue, so it
    would be retried for ever rather than lost, but with nothing on it to say anything
    went wrong. `store.finish` raising leaves a **`running`** row **and loses the
    model's answer**: the call was made and the money or the minutes were spent, and
    nothing records what came back. Both are closed, so the loss is at least visible.
    """
    world.posting(1)
    real = getattr(store, breaks)
    calls = []

    def boom(*args, **kwargs):
        calls.append(args)
        if breaks == "finish" and len(calls) > 1:
            return real(*args, **kwargs)     # let the closing write through
        raise sqlite3.OperationalError(f"{breaks} could not be written")

    monkeypatch.setattr(store, breaks, boom)
    with pytest.raises(sqlite3.OperationalError):
        world.review_one(1, send=Sender())

    row = world.rows(1)[0]
    assert row["outcome"] == "interrupted", "closed, not left open"
    assert "OperationalError" in row["error"]
    assert worker._OPENED == set()


def test_a_row_left_open_by_this_process_is_closed_by_a_later_cycle(world,
                                                                    monkeypatch):
    """When `_close_open` fails too - a locked database, most likely - the row stays
    open and stays **ours**, and a later cycle of this process closes it. Without that,
    the posting is out of the feature until a restart.

    And the row is recorded as unclosable where `status` can show it, because a
    failure that leaves work behind is the one that must not be silent.
    """
    world.posting(1)
    real_finish = store.finish

    def never(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "finish", never)
    with pytest.raises(sqlite3.OperationalError):
        world.review_one(1, send=Sender())

    row = world.rows(1)[0]
    assert row["outcome"] == "running", "neither finished nor closed"
    assert worker._OPENED == {row["id"]}, "and still ours to close"
    recorded = store.state_get(world.conn, worker.ERROR_KEY)
    assert "could not be closed" in recorded and str(row["id"]) in recorded

    monkeypatch.setattr(store, "finish", real_finish)
    assert worker._close_tracked(world.conn, stamp=at(1)) == [row["id"]]
    assert world.rows(1)[0]["outcome"] == "interrupted"
    assert worker._OPENED == set()
    assert world.candidates() == [1]


def test_a_later_cycle_closes_our_own_stranded_row_and_never_anybody_else_s(
        world, monkeypatch):
    """A later cycle closes what `_OPENED` says this process opened and left open, at
    any age. Anybody else's `running` row it closes only once the row is older than the
    lease: younger, the attempt could be the one another process is making right now.
    Here the other row started a minute ago, so it is left alone.

    Both rows are put there between the first cycle and the second, through the `sleep`
    seam, which is the only moment a cycle is not running. The review is enabled - a
    worker that finds it off closes nothing at all - and `run.lock` is held, so no
    review starts and no model is called.
    """
    world.posting(1)
    world.posting(2)
    rows = {}

    def between(cycle):
        if cycle != 1:
            return
        ours = store.request(world.conn, 1, "new", now=at(1))
        store.start(world.conn, ours, {"request_hash": "a", "model": "m"}, now=at(1))
        theirs = store.request(world.conn, 2, "new", now=at(1))
        store.start(world.conn, theirs, {"request_hash": "b", "model": "m"}, now=at(1))
        worker._OPENED.add(ours)             # as `_work` would have
        rows["ours"], rows["theirs"] = ours, theirs

    world.lock(owner="cli:relabel")                       # no review starts
    monkeypatch.setattr(providers, "send", never_called())
    assert _cycles(world, count=2, between=between,
                   now=at(2)) == [worker.CYCLE_SECONDS] * 2

    outcomes = {row["id"]: row["outcome"] for row in world.rows()}
    assert outcomes[rows["ours"]] == "interrupted", "ours, left open by a raise"
    assert outcomes[rows["theirs"]] == "running", \
        "and somebody else's attempt, still in flight, left alone"


def test_a_database_that_cannot_be_opened_is_reported_on_standard_error(
        world, monkeypatch, capsys):
    """The one failure `status` cannot report: with no connection there is nothing to
    record it in, and the page would simply say the review has never run a cycle. The
    container's log is the only honest place left."""
    def boom(path):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(store, "connect", boom)
    assert _cycles(world) == [worker.CYCLE_SECONDS]

    printed = capsys.readouterr()
    assert "vedetta review:" in printed.err
    assert "unable to open database file" in printed.err
    assert printed.out == "", "and never on standard output"


# ---- off means off (ADR-0018, A7) -------------------------------------------------

def _files(db_path) -> dict:
    """The database file and its `-wal` and `-shm`: bytes and modification time each,
    or None for a file that is not there.

    Read only while the test holds no connection on it: a plain open and close of a
    file SQLite has open drops the locks this process holds on it.
    """
    found = {}
    for suffix in ("", "-wal", "-shm"):
        one = Path(f"{db_path}{suffix}")
        found[suffix or "db"] = ((one.read_bytes(), one.stat().st_mtime_ns)
                                 if one.exists() else None)
    return found


def _opens_on(monkeypatch, db_path) -> list:
    """Every SQLite connection, and every plain open of the database file or its
    `-wal`/`-shm`, made from here on - intercepted, as `tests/test_health.py` does."""
    seen = []
    target = os.path.normcase(os.path.abspath(db_path))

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


def _connections(monkeypatch) -> list:
    """Every connection the worker opens through `store.connect`, kept so that a test
    can ask afterwards whether it was closed."""
    opened = []
    real = store.connect

    def spy(path):
        conn = real(path)
        opened.append(conn)
        return conn

    monkeypatch.setattr(store, "connect", spy)
    return opened


def _closed(conn) -> bool:
    try:
        conn.execute("SELECT 1")
    except sqlite3.ProgrammingError:
        return True
    return False


def _writes(monkeypatch) -> list:
    """Every write of the review's own state through `store`, in order: the terminal
    row (`finish`, with its review id), each `ai_state` key set (`state_set`), and the
    lease given back (`lease_release`)."""
    events = []
    for name in ("finish", "state_set", "lease_release"):
        real = getattr(store, name)

        def spy(*args, _real=real, _name=name, **kwargs):
            events.append((_name, args[1]))
            return _real(*args, **kwargs)

        monkeypatch.setattr(store, name, spy)
    return events


def _state(conn) -> dict:
    return {row["key"]: (row["value"], row["at"])
            for row in conn.execute("SELECT key, value, at FROM ai_state")}


def _loop(world, *, now=None, cycles=3, between=None):
    """`loop` in this thread, stopped by the `sleep` seam after `cycles` sleeps at the
    most. Returns the sleeps and the stop event: a worker that **returned** of its own
    accord did so with fewer sleeps and with the event never set."""
    stop = threading.Event()
    seen = []

    def sleep(seconds):
        seen.append(seconds)
        if between is not None:
            between(len(seen))
        if len(seen) >= cycles:
            stop.set()

    worker.loop(str(world.root), config_dir=str(world.config_dir), stop=stop,
                sleep=sleep, now=now or Clock())
    return seen, stop


@pytest.mark.parametrize("off", ["no file", "not enabled", "broken"])
def test_with_the_review_off_the_loop_opens_nothing_and_returns(
        world, monkeypatch, capsys, off):
    """The settings are read **before** any connection, so a worker that finds the
    review off opens nothing on the database file - no `sqlite3.connect`, no plain
    open - writes nothing, and returns.

    The database holds a `running` row of a process that is gone: the worker that
    used to recover it "whether the review is enabled or not" would have written its
    close here. Now it stays until a worker starts enabled, and the file's bytes say
    nothing was written.
    """
    world.posting(1)
    review_id = store.request(world.conn, 1, "new", now=NOW)
    store.start(world.conn, review_id, {"request_hash": "rq", "model": "m"}, now=NOW)
    path = Path(world.config_dir) / "review.yaml"
    if off == "no file":
        path.unlink()
    elif off == "not enabled":
        path.write_text(yaml.safe_dump(review_doc(enabled=False)), encoding="utf-8")
    else:
        path.write_text("enabled: true\nprovider: 'not a mapping'\n", encoding="utf-8")
    world.conn.close()
    world.raw.close()
    before = _files(world.cfg.db_path)
    assert before["db"] is not None, "the database is there, and must not be touched"

    seen = _opens_on(monkeypatch, world.cfg.db_path)
    monkeypatch.setattr(providers, "send", never_called())
    sleeps, stop = _loop(world)
    opened = list(seen)
    monkeypatch.undo()

    assert opened == [], opened
    assert sleeps == [] and not stop.is_set(), "it returned, on its own, at once"
    assert _files(world.cfg.db_path) == before
    assert "the worker has stopped" in capsys.readouterr().err


def test_switched_off_between_two_cycles_the_worker_closes_and_returns(
        world, monkeypatch):
    """Enabled for one cycle, which reviews a posting; switched off before the next.
    The next cycle finds it off before it does anything: it writes nothing to
    `ai_state` - no cycle stamp, no error - closes its connection and returns."""
    world.posting(1)
    monkeypatch.setattr(providers, "send", Sender())
    opened = _connections(monkeypatch)
    writes = _writes(monkeypatch)
    flipped = {}

    def between(cycle):
        if cycle == 1:
            (Path(world.config_dir) / "review.yaml").write_text(
                yaml.safe_dump(review_doc(enabled=False)), encoding="utf-8")
            flipped["state"] = _state(world.conn)
            flipped["writes"] = len(writes)

    sleeps, stop = _loop(world, between=between)

    assert [row["outcome"] for row in world.rows(1)] == ["ok"], "the cycle before ran"
    assert world.state(worker.CYCLE_KEY) is not None, "and stamped itself"
    assert sleeps == [worker.CYCLE_SECONDS] and not stop.is_set(), \
        "one sleep, then it returned on its own"
    assert writes[flipped["writes"]:] == [], "nothing written after the switch-off"
    assert _state(world.conn) == flipped["state"]
    assert len(opened) == 1 and _closed(opened[0]), "and its connection is closed"


def test_enabled_with_no_database_the_worker_creates_none(
        tmp_path, offline_config, monkeypatch):
    """`store.connect` runs `db.connect`, which would create the database. So the
    worker asks whether the file exists before it connects, and until it does, waits:
    no file, no `-wal`, no `-shm`. The control is the other half: once the run has
    created the database, the next cycle connects and works."""
    (Path(offline_config) / "review.yaml").write_text(
        yaml.safe_dump(review_doc()), encoding="utf-8")
    cfg = config_mod.load(tmp_path, offline_config)
    db_path = Path(cfg.db_path)
    parent_was_there = db_path.parent.exists()
    place = World(tmp_path, offline_config, cfg, None, None)
    monkeypatch.setattr(providers, "send", never_called())
    seen = _opens_on(monkeypatch, db_path)

    sleeps, stop = _loop(place, cycles=3)

    assert sleeps == [worker.CYCLE_SECONDS] * 3, "enabled, so it waits, and lives"
    assert seen == [], seen
    assert _files(db_path) == {"db": None, "-wal": None, "-shm": None}
    assert db_path.parent.exists() == parent_was_there

    # The control: the run creates the database between two cycles.
    def create(cycle):
        if cycle == 1:
            db_mod.connect(db_path).close()

    monkeypatch.undo()
    monkeypatch.setattr(providers, "send", never_called())
    opened = _connections(monkeypatch)
    _loop(place, cycles=2, between=create)
    assert len(opened) == 1, "it connected once the database was there"
    conn = store.connect(db_path)
    try:
        assert store.state_get(conn, worker.CYCLE_KEY) is not None
    finally:
        conn.close()


@pytest.mark.parametrize("call", ["answers", "refuses", "raises"])
def test_switched_off_during_a_call_the_attempt_finishes_then_nothing_more(
        world, monkeypatch, capsys, call):
    """The review is switched off while a model call is in flight. A call already sent
    cannot be recalled, so the attempt runs to its end: its row is closed with whatever
    came back, the backoff is grown or cleared, and the lease is given back - writes
    that belong to the attempt, and are allowed. After them, nothing: no cycle stamp,
    no error of the cycle, the lease not left held, the connection closed, and the
    worker returns instead of sleeping.

    `loop` takes no `send`, so `providers.send` is what is replaced, as
    `test_the_loop_survives_an_exception_from_review_one_and_carries_on` does.
    """
    world.posting(1)
    opened = _connections(monkeypatch)
    writes = _writes(monkeypatch)
    flipped = {}

    def send(provider, request, *, ids=()):
        (Path(world.config_dir) / "review.yaml").write_text(
            yaml.safe_dump(review_doc(enabled=False)), encoding="utf-8")
        flipped["writes"] = len(writes)
        flipped["state"] = _state(world.conn)
        if call == "raises":
            raise RuntimeError("the connection dropped mid-answer")
        if call == "refuses":
            return refusing("unreachable").make(request)
        return answer(reply_text(request.reference))

    monkeypatch.setattr(providers, "send", send)
    sleeps, stop = _loop(world)

    assert "writes" in flipped, "the call was made"
    rows = world.rows(1)
    assert len(rows) == 1
    expected = {"answers": "ok", "refuses": "unreachable", "raises": "interrupted"}
    assert rows[0]["outcome"] == expected[call], "the attempt reached its end"
    assert rows[0]["finished_at"]

    after = writes[flipped["writes"]:]
    allowed = {("finish", rows[0]["id"]), ("state_set", worker.BACKOFF_KEY),
               ("lease_release", worker._holder())}
    assert set(after) <= allowed, after
    assert ("finish", rows[0]["id"]) in after, "closed by the attempt itself"
    assert after[-1][0] == "lease_release", "and nothing written after the lease"
    for key in (worker.CYCLE_KEY, worker.ERROR_KEY, worker.ERROR_AT_KEY):
        assert world.state(key) is None, key
    changed = {key for key in set(_state(world.conn)) | set(flipped["state"])
               if _state(world.conn).get(key) != flipped["state"].get(key)}
    assert changed <= {store.LEASE_KEY, worker.BACKOFF_KEY}, changed
    assert world.state(store.LEASE_KEY) is None, "the lease is not left held"

    assert sleeps == [] and not stop.is_set(), "it returned, on its own"
    assert len(opened) == 1 and _closed(opened[0]), "and its connection is closed"
    err = capsys.readouterr().err
    if call == "raises":
        assert "the connection dropped mid-answer" in err, err
    else:
        assert "the worker has stopped" in err, err


@pytest.mark.parametrize("state", ["no file", "not enabled", "broken", "enabled"])
def test_start_starts_a_thread_only_for_an_enabled_usable_file(
        world, monkeypatch, state):
    """The interface starts the worker at start-up, and only when `review.yaml` exists,
    can be used and is enabled: otherwise nothing - no thread, so no connection and no
    write. `loop` is replaced, so that no real cycle runs in a thread the test would
    then have to stop."""
    path = Path(world.config_dir) / "review.yaml"
    if state == "no file":
        path.unlink()
    elif state == "not enabled":
        path.write_text(yaml.safe_dump(review_doc(enabled=False)), encoding="utf-8")
    elif state == "broken":
        path.write_text("enabled: true\nprovider: 'not a mapping'\n", encoding="utf-8")
    ran = []
    monkeypatch.setattr(worker, "loop", lambda *a, **k: ran.append((a, k)))

    thread = worker.start(str(world.root), config_dir=str(world.config_dir))

    if state != "enabled":
        assert thread is None
        assert ran == []
        assert not [one for one in threading.enumerate() if one.name == "vedetta-review"]
        return
    thread.join(10)
    assert thread.name == "vedetta-review" and thread.daemon
    assert ran == [((str(world.root),), {"config_dir": str(world.config_dir)})]


def test_a_missing_file_is_reported_as_missing_and_not_as_not_enabled(world):
    """With no `review.yaml` the settings are empty and nothing is read in their
    place, so "'enabled' is not true in review.yaml" would name a file that is not
    there."""
    (Path(world.config_dir) / "review.yaml").unlink()
    world.reload()

    guard = world.blocked()
    assert guard.reason == "disabled"
    assert "there is no review.yaml" in guard.detail, guard.detail
    state = world.status()
    assert state["cap"]["limit"] == worker.settings.DEFAULT_DAILY, "the defaults apply"


def test_a_queued_row_of_a_retired_posting_is_worked_and_not_charged(world):
    """A retired posting is out of every path that picks candidates (ADR-0018, A2), and
    the way back is a person's: one `reader` row for that posting (A8). The worker
    takes it from the queue like any other, retired or not, and the day's automatic
    cap does not charge it - nor hold it back when the day is spent."""
    world.review_yaml(limits={"daily": 1, "max_advert_chars": 4000})
    world.posting(1)
    world.posting(2)
    garbage = Sender(lambda request: answer("I would rather not answer that."))
    for index in range(3):
        assert world.review_one(1, trigger="backlog", now=at(index),
                                send=garbage) == "unreadable"
    assert store.coverage(world.conn)["failed"] == 1, "retired"
    assert world.drain(trigger="new", now=at(5), send=Sender())["ids"] == [2]
    assert world.blocked(now=at(6)).reason == "cap", "and the automatic day is spent"

    queued = store.request(world.conn, 1, "reader", now=at(6))
    report = world.drain(trigger="new", now=at(7), send=Sender())

    assert report["ids"] == [1], "worked, retired and with the day spent"
    assert world.rows(1)[-1]["id"] == queued and world.rows(1)[-1]["outcome"] == "ok"
    assert world.status(now=at(7))["cap"] == {"limit": 1, "used": 1, "remaining": 0}
    assert store.coverage(world.conn)["failed"] == 0, "and its success clears the count"
