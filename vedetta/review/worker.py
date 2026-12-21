"""The thing that actually reviews a posting: when it may run, what it sends, and
the one row it writes for the attempt.

Five pieces already exist - `settings` reads the file, `prompt` builds the request and
reads the reply, `providers` makes the one call, `store` decides who is eligible and
owns every write, `verdict` does the arithmetic. This module joins them and adds
nothing of its own except **when**: whether a review may start at all, which posting is
next, and what the attempt cost.

Nothing here reads the clock of its own accord. `now` is a **zero-argument callable**
through the whole surface, so a test owns the clock completely - frozen with
`lambda: "…"` or advancing - while a real call still gets a fresh reading for each
stamp it writes. (It was a single string once, and the three rows of one
`drain(limit=3)` then carried identical `requested_at`, `started_at` and `finished_at`,
with one lease expiry for the whole queue; `_tick` records that measurement.) `loaded`
is passed in for the same reason, so that no function here reads a file.

**The queue is `requested` rows**, written by the command line and the review page's
buttons and worked by this thread: neither of those can hold a terminal or an HTTP
request open across twenty-five model calls. So `drain` works the waiting rows before
it creates any of its own, `_recover` leaves them alone, and the row's **own** trigger
decides whether the day's budget charges it.

**Off means off** (ADR-0018, A7). `start` starts a thread only when `review.yaml`
exists, can be used and is enabled. Each cycle of `loop` reads the settings **before**
it opens any connection, and opens none while the database file does not exist, so
the worker cannot create the database. A cycle that finds the review switched off
writes nothing: the attempt already in flight, if any, finishes and closes its own row,
then the worker closes its connection and returns. Switching the review on again takes
a restart of the interface.

**The three ways this module can fail with no symptom**, each of which has shaped the
code below:

1. *A guard that cannot see the thing it guards.* The live-run condition is **the lock
   file at any age, OR a `running` run row younger than `LIVE_RUN_WINDOW`** - see
   `blocked`, whose docstring keeps the two insufficient versions that came before it.
2. *A transaction held open across a model call.* `store._write` commits each
   statement, and nothing here wraps a sequence of them in a transaction of its own.
   The `requested` row is committed, the `running` row is committed, and only then is
   the call made. `db.connect` sets no busy timeout, so a review holding the write lock
   for the 600 s of a call would make the daily run fail with "database is locked" -
   the one thing the review must never be able to do.
3. *A thread started at import.* `app = create_app()` runs when `vedetta.web.app` is
   imported, so a thread started there would start in every process that merely
   imports the interface. `start()` is here for the interface's entry point to call;
   nothing in this package calls it, and nothing calls it at import.

**What the lease does not promise.** One model call at a time is held by a row in
`ai_state`, taken for `2 x provider.timeout_seconds + 60`. The total deadline in
`providers.send` bounds connect, headers and body, but **not** the name lookup for
`hosted: false`, which uses the resolver's own timeout (measured, and said so beside
`providers._CONNECT_CEILING`). So a call can in principle outlast the lease and
let a second worker start. The lease is taken under the holder's **own** name, so a
second take by the same worker renews it instead of conflicting; and `loop` reviews one
posting per cycle, so one lease covers exactly one call rather than a whole drain -
which is as close as this gets to the promise. The remaining gap is real and is not
hidden here.

**`run.lock` is read and never taken.** `blocked` reads the file and, if it parses as
JSON, the `refreshed_at` and `started_at` inside it. It never calls `runlock.acquire`,
and `runlock` is not imported: checking that a file exists is not taking it.

**What this module may not import.** `vedetta.run`, `facets`, `insights`, `triage`,
`digest`, `labels`, `adapters` and the web package: guarantee G1 is that those do not
import the review, and the reverse coupling would make it circular. `vedetta.db` is
reached only through `store`.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from vedetta import config as config_mod
from vedetta.review import prompt, providers, settings, store

# How often the thread wakes. One posting a cycle: five seconds of waiting is nothing
# beside a call of up to 600 s, and it keeps one lease to one call (see the docstring).
CYCLE_SECONDS = 5

# How young a `running` run row must be to count as a run in progress, and how long a
# `run.lock` may go without a sign of life - its `refreshed_at`, else its `started_at` -
# before it is reported as stale rather than merely present. The same figure as
# `runlock.STALE_AFTER`, by value, and a test holds the two equal: `runlock` is
# deliberately not imported here, and the two numbers mean different things - that one
# decides when a lock is taken over, this one decides what the review says about it.
LIVE_RUN_WINDOW = timedelta(minutes=30)

# After an endpoint failure, in order, then the last one for ever.
BACKOFF_SECONDS = (30, 120, 600, 3600)

# A server's own `Retry-After` may lengthen a wait, never shorten it, and never past
# this: a header is not allowed to retire the feature for a day.
RETRY_AFTER_CAP = 3600

# More `{` than this in a reply and it is recorded as `unreadable` without being
# parsed. `prompt._objects` is quadratic in the number of braces, and an honest answer
# to six criteria holds of the order of fifty. The reply is already capped at
# `providers.MAX_REPLY_BYTES` (8,192), so this bounds the worst case the cap allows.
#
# **And the worst case the cap allows is about 8.3 s of the caller's own thread, not
# the 2.46 s an earlier version of this comment gave.** The one-shot cost was measured
# first - 2,000 braces at 0.155 s and 8,000 at 2.46 s - and then both ends of it:
# about **1.3 s for the first such reply in a fresh process** and about **8.3 s
# from the third onwards in a process that has been up a while**. What shows that it
# settles rather than drifting on is the five-reply sequence, 8,192 braces five times
# in one process: 1.311, 1.276, 6.486, 8.449, 8.285 s. Cause most likely garbage
# collection or heap fragmentation from the transient objects; measured, not modelled.
# `providers.MAX_REPLY_BYTES`'s own comment carries all three sets.
#
# **So this guard is not redundant beside the cap, and it must not be raised on the
# grounds that two and a half seconds is tolerable.** The interface is a process that
# lives for days, so the figure it would really pay is the high one; the figure anybody
# re-measures casually, in a fresh process, is the low one. A guard sized from the low
# end is a guard sized wrong.
MAX_BRACES = 500

# `ai_state` keys. The first two are the review's own policy; the rest are what makes a
# cycle that failed visible on a page instead of nowhere.
BASELINE_KEY = "baseline"
BACKOFF_KEY = "backoff"
ERROR_KEY = "worker-error"
# When that error happened, kept beside the last good cycle rather than instead of it.
# The error is **never cleared by a later good cycle**: cleared, a stranding that
# happened once would be invisible five seconds later, and the next good cycle is five
# seconds away by construction.
ERROR_AT_KEY = "worker-error-at"
CYCLE_KEY = "worker-cycle"

# The file every long operation holds: `run` from the CLI and from the interface,
# `relabel` in both forms, `backfill-text` and `reread-text` (`cmd_run`,
# `cmd_relabel`, `cmd_backfill_text` and `cmd_reread_text` in `vedetta/cli.py`;
# `run_now` and `relabel_now` in `vedetta/web/app.py`). All six derive it this way
# from `cfg.db_path`.
LOCK_NAME = "run.lock"

# The outcomes of a row that never reached a model, and so is **no attempt at
# anything**: the queue's own two. `running` is deliberately absent - a call in flight
# is a call, and the day's cap must not be exceedable by a process that starts attempts
# and dies. `_today` and `_charged` both exclude these, so the two cannot drift.
_NEVER_SENT = ("requested", store.CANCELLED)

# "No bound" for a candidate query. `store.candidates` takes a real limit, and the
# population it walks is the open workable postings - 388 on the measured production
# copy - so this is a ceiling, not an allocation.
_ALL = 1_000_000

# How long a recorded error may be. Enough to name the exception and its first line,
# short enough that a page can print it. The model's reply is never in here: it goes to
# `ai_review.reply`.
_ERROR_CHARS = 300

# The `ai_review` rows **this process** has opened and not yet finished, so that a
# later cycle can close one that was stranded by a raise, without waiting for a
# restart.
#
# **This process's own rows and no others, which is the whole point.** A sweep over
# every open row on every cycle would interrupt the attempt another process is making
# right now - the worker thread and a page's button are two connections in one process,
# and a container being redeployed is two processes on one database - so "recover
# everything, every cycle" is wrong and has its own test. `_recover` is the only thing
# that touches a row this process did not open, and only a `running` row older than the
# lease, whose holder's lease has run out (see there for what that does not cover).
_OPENED: set[int] = set()
_OPENED_LOCK = threading.Lock()


@dataclass(frozen=True)
class Blocked:
    """Why no review may start, in one line fit for a page with no login in front of
    it.

    `reason` is one of `disabled`, `broken`, `run-lock`, `live-run`, `lease`, `cap`,
    `backoff`. `detail` is written for a reader who must decide whether to act: a
    feature that has stopped working must say so, and since when.
    """
    reason: str
    detail: str


# ---- small readers ---------------------------------------------------------------

def _moment(stamp) -> datetime:
    """A stored timestamp as an instant. Naive is read as UTC, as `store` reads it."""
    when = datetime.fromisoformat(str(stamp))
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _instant(stamp) -> datetime | None:
    """`_moment`, but None for anything that cannot be read as a time."""
    try:
        return _moment(stamp)
    except (TypeError, ValueError):
        return None


def _day(stamp) -> str:
    """The UTC day of a timestamp, as `date(requested_at)` computes it in SQLite.

    The cap is per UTC day and counted from `ai_review.requested_at`, so the two sides
    of the comparison must agree about which day a stamp with an offset belongs to.
    SQLite's `date()` converts an offset to UTC; `.astimezone(timezone.utc)` is what
    makes this side do the same, and it is not decoration: a stamp of
    `2026-06-15T01:30:00+03:00` is the 14th in UTC, and without the conversion the cap
    would count one day's rows against another's budget - twice a day, for three hours
    at each end, in whatever offset the container happens to run in.
    """
    return _moment(stamp).astimezone(timezone.utc).date().isoformat()


def _tick(now) -> str:
    """One reading of the caller's clock.

    `now` is a **zero-argument callable** everywhere in this module's surface, and the
    reason is measured rather than stylistic. With a single string passed in, the three
    rows of one `drain(limit=3)` carried **identical** `requested_at`, `started_at` and
    `finished_at` - so a call that really took 600 s looked instantaneous, three
    attempts looked simultaneous, and every `lease_take` of the drain computed its
    expiry from the same instant, which is the one number the lease depends on. A test
    still controls the clock: it passes `lambda: "2026-06-15T10:00:00+00:00"` to freeze
    it, or an advancing fake to watch it move.
    """
    stamp = now()
    if not isinstance(stamp, str) or not stamp.strip():
        raise ValueError(
            f"now must be a callable returning an ISO timestamp, such as "
            f"lambda: '2026-06-15T10:00:00+00:00'; it returned {stamp!r}.")
    return stamp


def _whole(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _positive(node, key, default: int) -> int:
    """A positive whole number from the document, else this program's own default.

    `settings.problems` has already refused anything else **when the file is usable**;
    this is what keeps `status` printing numbers for a file that is not.
    """
    value = node.get(key) if isinstance(node, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return default
    return value


def _group(doc, key) -> dict:
    value = doc.get(key) if isinstance(doc, dict) else None
    return value if isinstance(value, dict) else {}


def _criteria(doc) -> list:
    value = doc.get("criteria") if isinstance(doc, dict) else None
    return value if isinstance(value, list) else []


def _config_hash(loaded) -> str:
    """A hash of the whole review document, through `prompt.block_hash`.

    It is stored with the backoff so that **an edited `review.yaml` resets it** - a
    rule made true by comparing rather than remembered. Any edit moves it,
    including one that has nothing to do with the endpoint; that is the deliberate
    direction, because the alternative leaves a reader who has just fixed the address
    waiting out an hour of a backoff their fix made obsolete.

    A document YAML can produce but JSON cannot write - a date, or a mapping with keys
    of two different types, which `sort_keys` cannot order - falls back to `repr`, which
    is stable within a process and still moves when the file does.
    """
    try:
        text = json.dumps(loaded.doc, sort_keys=True, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        text = repr(loaded.doc)
    return prompt.block_hash(text)


def _lock_holder(lock_path):
    """What `run.lock` says, `{}` when it says nothing readable, None when there is no
    lock.

    **Reading is not taking.** `runlock.acquire` is never called from here and
    `vedetta.runlock` is not imported: this opens a file and parses JSON, which is why
    "`run.lock` is never touched" holds exactly as written.

    A lock that disappears between the test and the read is no lock: `FileNotFoundError`
    is the ordinary outcome of a run finishing while this looks, and a run that has
    finished does not block anything.
    """
    try:
        raw = Path(lock_path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        # It exists and could not be read: it still blocks. A lock we cannot read is
        # not a lock we may ignore.
        return {}
    try:
        held = json.loads(raw)
    except ValueError:
        return {}
    return held if isinstance(held, dict) else {}


def _last_sign(held) -> datetime | None:
    """When the lock's holder last showed it was alive, or None when it does not say.

    Read the way `runlock._last_sign` reads it, field for field: `refreshed_at` when
    the lock has one, `started_at` for a lock with no refresh. A run refreshes its lock
    every minute, so an old `started_at` beside a fresh `refreshed_at` is a long run in
    progress, not a dead one. `runlock` is not imported here (see the module docstring),
    so the rule is repeated, and its test holds the two to the same lock files.
    """
    for field in ("refreshed_at", "started_at"):
        raw = held.get(field)
        if not raw:
            continue
        return _instant(raw)
    return None


def _live_run(conn, stamp):
    """The youngest `running` run row inside `LIVE_RUN_WINDOW`, or None.

    `started_at` **or** `heartbeat_at`, whichever is **younger** - `max`, and the choice
    is the condition rather than a detail of it. The two run paths write the two columns
    differently: the interface's `progress.Reporter` touches the heartbeat as it works,
    while the CLI path writes it only in `start_run` and `finish_run`. So the ordinary
    shape of a long run in progress is an **old `started_at` with a fresh
    `heartbeat_at`**, and `min` would read exactly that run as finished half an hour ago
    and let the review start calling during it. There is a test with that shape.
    """
    horizon = _moment(stamp) - LIVE_RUN_WINDOW
    best = None
    for row in conn.execute(
            "SELECT id, started_at, heartbeat_at FROM run WHERE state = 'running' "
            "ORDER BY id DESC"):
        stamps = [stamp for stamp in (_instant(row["heartbeat_at"]),
                                      _instant(row["started_at"])) if stamp]
        if not stamps:
            # A `running` row with no readable time at all. It cannot be aged, so it is
            # not what this condition is about; the lock covers a live run anyway.
            continue
        youngest = max(stamps)
        if youngest > horizon and (best is None or youngest > best[1]):
            best = (row["id"], youngest)
    return best


def _lease_holder(conn, stamp):
    """Who **else** holds the one-call lease, if anybody, read only to **report** it.

    The authority on taking the lease is `store.lease_take`, which does the read and the
    write in one `BEGIN IMMEDIATE` transaction. This function cannot let two calls run:
    the worst it can do is make `status` say "free" a moment before a take wins, or
    "held" a moment after a release.

    **Our own lease is not a blocker, and the comparison matters.** `lease_release` can
    fail - a locked database is the ordinary way - and without this test the worker then
    reports `Blocked("lease")` against **itself** and idles for the whole `2T + 60`
    without renewing anything, while `store.lease_take` would have renewed it happily:
    a lease under the same holder is a renewal, not a conflict. The holder is the
    process and the thread, so a page's request thread still sees the worker's lease as
    somebody else's, which is what it is.
    """
    raw = store.state_get(conn, store.LEASE_KEY)
    if not raw:
        return None
    try:
        held = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(held, dict):
        return None
    if held.get("holder") == _holder():
        return None
    until = _instant(held.get("until"))
    if until is None or until <= _moment(stamp):
        return None
    return str(held.get("holder") or "another worker"), until


def _latest_run(conn) -> int | None:
    """The latest run that has stopped, finished or failed - clause (a)'s upper bound.

    A failed run's postings are reviewable: the run stored them, and the review has no
    opinion about why the run stopped. A **running** run's are not, which is the whole
    point of this bound.
    """
    row = conn.execute(
        "SELECT max(id) FROM run WHERE state IN ('finished','failed')").fetchone()
    return None if row is None or row[0] is None else int(row[0])


def _baseline(conn) -> int | None:
    """The stored baseline as a number.

    `store.state_get` returns **text**, and `store.candidates` compares it against
    `first_seen_run`: passed through without `int()`, `'5' < 6` raises TypeError on
    every cycle. A value that is not a number at all reads as None, which makes clause
    (a) select nothing - the safe direction, and `status` prints it.
    """
    raw = store.state_get(conn, BASELINE_KEY)
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except ValueError:
        return None


def _arm_baseline(conn, *, stamp) -> int | None:
    """Store the baseline on the first cycle that sees the review enabled.

    The latest run that has **stopped**, so that enabling the review does not start
    hours of work: measured on the production copy, a baseline of zero offers 388
    candidates against a cap of 40 a day. A run that is still running is not the
    baseline - its postings are the first the review is meant to take.

    **The same run states as `_latest_run`, which is a correction and not a tidy-up.**
    This counted `finished` alone while the upper bound counted `finished` or `failed`,
    so the postings of a failed run newer than the last finished one fell **between the
    two bounds** and were reviewed at once on enabling - the exact hours of work the
    baseline exists to prevent, and silently, because nothing says which run a candidate
    came from. One function for both bounds, so they cannot drift again.
    """
    found = _baseline(conn)
    if found is not None or store.state_get(conn, BASELINE_KEY) is not None:
        return found
    latest = _latest_run(conn) or 0
    store.state_set(conn, BASELINE_KEY, latest, now=stamp)
    return latest


def _queue(conn, *, limit, trigger) -> list[int]:
    """The postings this trigger may take next, through `store.candidates`.

    **`new` keeps the baseline; `backlog` and `reader` have no lower run bound**, and
    that is a measured necessity rather than a preference. The baseline is armed to
    the latest stopped run, so every posting that existed when the feature was switched
    on is below it for ever: with the baseline applied to every trigger, the standing
    set is unreachable from any drain - measured on the production copy as **388**
    candidates with the bound at zero and **0** with the bound armed. `--queue N` is
    "queue the N newest unasked postings", the page's button is "Queue 25 older", and
    working that standing set off in batches is what both are for: with the baseline
    on every trigger, none of them could exist.

    **Eligibility is `store.candidates`'s and the order is this function's.** Everything
    about who is eligible - open, workable, no `ok` review of the current input, not
    spent, nothing in flight - stays in `store`, which is where the whole clause lives;
    `store._POPULATION` orders by `posting.id` ascending, and `--queue N` promises the
    **newest** unasked first, so the backlog is sorted here, descending, rather than
    by reversing a list whose two halves `store` deliberately ordered (clause (a)'s
    before clause (b)'s).
    """
    if trigger == "new":
        return store.candidates(conn, baseline=_baseline(conn),
                                latest_run=_latest_run(conn), limit=limit)
    found = store.candidates(conn, baseline=0, latest_run=_latest_run(conn),
                             limit=_ALL)
    return sorted(found, reverse=True)[:limit]


def _today(conn, stamp) -> dict:
    """How many attempts of each trigger **reached a model** on this UTC day.

    All three triggers, and every attempt, failures of the endpoint included: this is
    the honest count of what was spent, and `status` prints it beside the cap precisely
    so that nothing is spent invisibly. What the **cap** charges is a different number,
    which is `_charged` below - the two are deliberately not the same and `status` shows
    both.

    **`_NEVER_SENT` is excluded, and `running` deliberately is not.** This counted every
    row of the day, which made the word "attempt" false as soon as the queue had a
    button: measured, `--queue 3 --apply` followed by `--unqueue --apply` - with no
    call made at all - reported `backlog 3`. A `requested` row is a row waiting for a
    worker and a `cancelled` one is a row a reader withdrew; neither is an attempt at
    anything, and both are already reported, by name, as `queued` and `clearable`. A
    `running` row stays counted because a call **in flight** is a call: dropping it
    would let a crash loop that starts attempts and dies exceed the day's cap without
    ever being seen.
    """
    marks = ",".join("?" * len(_NEVER_SENT))
    counts = {trigger: 0 for trigger in store.TRIGGERS}
    for row in conn.execute(
            f"SELECT trigger, count(*) FROM ai_review "
            f"WHERE date(requested_at) = ? AND outcome NOT IN ({marks}) "
            f"GROUP BY trigger", (_day(stamp), *_NEVER_SENT)):
        if row[0] in counts:
            counts[row[0]] = int(row[1])
    return counts


def _charged(conn, stamp) -> int:
    """How much of the day's automatic budget has been spent.

    `trigger='new'` attempts of the UTC day **except those that failed on the endpoint**.
    A call that never reached a model reviewed nothing, so charging it against a budget
    for reviewing means an outage eats the day: a full day of a dead endpoint was
    estimated at about **27 of 40**, after which the postings that are waiting
    wait another day for a fault that was never theirs. `unreachable`, `refused`, `busy`
    and `misconfigured` consume no attempt of the posting either (`store.attempts`), so
    this is the same rule applied to the other budget.

    An attempt still **running** is charged: it is a call in flight or one being
    retried, and the day should not be spendable twice by starting forty at once. A
    `requested` row is **not** charged, and neither is a `cancelled` one - `_NEVER_SENT`,
    the same narrowing as `_today` above and for the same reason. Nothing reached a
    model, so a budget for reviewing has nothing to charge; a queued row is charged when
    a worker starts it, moments later, and the queue's own size is reported as `queued`
    and `clearable` rather than hidden inside the cap. Before this, clearing a queue of
    automatic rows spent the day on calls that were never made.
    """
    never = store.ENDPOINT_FAILURES + _NEVER_SENT
    marks = ",".join("?" * len(never))
    row = conn.execute(
        f"SELECT count(*) FROM ai_review WHERE trigger = 'new' "
        f"AND date(requested_at) = ? AND outcome NOT IN ({marks})",
        (_day(stamp), *never)).fetchone()
    return int(row[0])


# ---- the backoff -----------------------------------------------------------------

def _backoff(conn, loaded):
    """The stored backoff, or None - and None when `review.yaml` has been edited.

    The configuration's hash is stored **with** the backoff, so an edit does not clear
    the row, it makes it stop applying. That is the difference between a rule that is
    true and one that is remembered: nothing has to notice the edit and act on it.
    """
    raw = store.state_get(conn, BACKOFF_KEY)
    if not raw:
        return None
    try:
        held = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(held, dict) or held.get("config") != _config_hash(loaded):
        return None
    return held


def _back_off(conn, loaded, *, stamp, retry_after) -> None:
    """Grow the backoff by one step after a failure of the endpoint.

    `BACKOFF_SECONDS` in order, then the last of them for ever. A `Retry-After` the
    server sent may **lengthen** the wait and is capped at `RETRY_AFTER_CAP`: the
    worker's own step is the floor, so a header cannot shorten a backoff and cannot
    retire the feature for a day either.
    """
    held = _backoff(conn, loaded)
    step = _whole(held.get("step") if held else 0) + 1
    wait = float(BACKOFF_SECONDS[min(step, len(BACKOFF_SECONDS)) - 1])
    if retry_after is not None:
        try:
            wait = max(wait, min(float(retry_after), float(RETRY_AFTER_CAP)))
        except (TypeError, ValueError):
            pass
    until = _moment(stamp) + timedelta(seconds=wait)
    store.state_set(conn, BACKOFF_KEY, json.dumps({
        "until": until.isoformat(timespec="seconds"),
        "step": step,
        "waited": wait,
        "config": _config_hash(loaded),
    }), now=stamp)


def _clear_backoff(conn, loaded, *, stamp) -> None:
    """Forget the backoff, because the endpoint answered.

    Only an `Answer` clears it. A `timeout` leaves it where it is: the server was
    reached and said nothing, which is neither evidence that it is well nor another
    failure of the endpoint.
    """
    if _backoff(conn, loaded) is not None:
        store.state_set(conn, BACKOFF_KEY, "", now=stamp)


# ---- may anything start at all ---------------------------------------------------

def blocked(conn, *, loaded, lock_path, now) -> Blocked | None:
    """Why no automatic review may start now, or None.

    **The live-run condition is the third of three**, and the first two are recorded
    here because each looked sufficient:

    1. *`progress.latest_running` reports a run* - **insufficient**. `progress.Reporter`
       is created only by the interface, the CLI path writes `heartbeat_at` only in
       `start_run` and `finish_run`, and `latest_running` drops any run whose heartbeat
       is older than ten minutes. The daily scheduled run becomes **invisible** to it
       after ten minutes, and the review would then start call after call during it.
    2. *A `running` row younger than 30 minutes* - **also insufficient**. A seeding run
       longer than that releases the guard for the rest of itself; and `relabel`,
       `backfill-text` and `reread-text` write **no `run` row at all**, so no condition
       on that table can see them.
    3. **Taken: `run.lock` exists at any age, OR a `running` row whose `started_at` or
       `heartbeat_at` is younger than `LIVE_RUN_WINDOW`.** The lock is the one signal
       all six long operations share.

    **A stale lock still blocks, and says so; a live one blocks and says that.** Both
    are `Blocked("run-lock")`: only the words differ. A lock is stale when its holder's
    last sign of life is older than `LIVE_RUN_WINDOW`, and the last sign is read as
    `runlock._last_sign` reads it - `refreshed_at` when the lock has one, `started_at`
    otherwise. Judged by `started_at` alone, every run longer than thirty minutes - which
    refreshes its lock every minute - was reported as a process that "has probably
    died". `runlock.acquire` takes over a lock older than its own staleness, so the next
    scheduled run clears a stale one - at most a day. Until then the review is stopped,
    and `detail` names the reason and since when, because a feature that stops working
    must say so.

    The order of the tests is the order a reader needs, and two places in it are
    load-bearing rather than tidy: a **broken** file before a disabled one, because
    `settings.load` reports a broken file as not enabled and saying only "switched off"
    about a file with a mistake in it would hide the mistake; and the **backoff before
    the cap**, for the three reasons written where those two branches are.

    `now` is a zero-argument callable (see `_tick`) and is read **once** here, so that
    every branch of one verdict is answered about the same instant.
    """
    stamp = _tick(now)
    if loaded.problems:
        first = loaded.problems[0]
        more = (f" (and {len(loaded.problems) - 1} more)"
                if len(loaded.problems) > 1 else "")
        return Blocked("broken", f"review.yaml cannot be used, so nothing is "
                                 f"reviewed: {first}{more}")
    if not loaded.exists:
        return Blocked("disabled",
                       "the review is switched off: there is no review.yaml. Nothing "
                       "is sent and nothing is stored.")
    if not loaded.enabled:
        return Blocked("disabled",
                       "the review is switched off: 'enabled' is not true in "
                       "review.yaml. Nothing is sent and nothing is stored.")

    held = _lock_holder(lock_path)
    if held is not None:
        started = _instant(held.get("started_at"))
        sign = _last_sign(held)
        owner = str(held.get("owner") or "an unnamed caller")
        when = (started.isoformat(timespec="seconds") if started
                else "a time it does not record")
        if sign is not None and _moment(stamp) - sign > LIVE_RUN_WINDOW:
            minutes = int((_moment(stamp) - sign).total_seconds() // 60)
            return Blocked(
                "run-lock",
                f"blocked by run.lock, held by {owner} since {when}. Its last sign "
                f"of life was {minutes} minutes ago, at "
                f"{sign.isoformat(timespec='seconds')}: longer than the "
                f"{int(LIVE_RUN_WINDOW.total_seconds() // 60)} minutes after which a "
                f"lock is stale, so the process that took it has probably died. No "
                f"review will start until the lock goes; the next scheduled run takes "
                f"it over and clears it, which is at most a day.")
        return Blocked("run-lock",
                       f"a long operation is running: run.lock has been held by "
                       f"{owner} since {when}. Reviews wait for it, so that the review "
                       f"cannot slow a run or make it fail.")

    live = _live_run(conn, stamp)
    if live is not None:
        run_id, youngest = live
        return Blocked("live-run",
                       f"run {run_id} is still marked running, last seen "
                       f"{youngest.isoformat(timespec='seconds')}. Reviews wait for a "
                       f"run to finish.")

    lease = _lease_holder(conn, stamp)
    if lease is not None:
        holder, until = lease
        return Blocked("lease",
                       f"a review is already being sent by {holder}, which holds the "
                       f"one-call-at-a-time lease until "
                       f"{until.isoformat(timespec='seconds')}.")

    # **The backoff is asked before the cap, and the order is load-bearing.**
    #
    # The cap is a **budget**: how much the automatic path may spend in a day. `drain`
    # lets a person's own request past it, because the day is not theirs to spend. The
    # backoff is a **fact about the world**: whether the endpoint can be talked to at
    # all. Only the second is true for everybody, so it is the one that must be
    # reported, and the one that must hold.
    #
    # Asked the other way round, with the endpoint down and the day already spent,
    # three things go wrong at once - the first being the one worth the reorder:
    #
    # * a `backlog` or `reader` drain slips past a verdict of "cap", makes a call that
    #   cannot succeed, and **grows the automatic backoff step on the reader's behalf**
    #   - two minutes to ten - with nothing in the interface to say that a click did
    #   that;
    # * the page says "cap", so the reader waits for midnight when what they need is
    #   the model back. The truer reason is the endpoint;
    # * the call itself is wasted: money on a hosted key, a stall on a local model.
    #
    # The escape hatch needs no new mechanism and is tested: an edit to `review.yaml`
    # clears the backoff, for everybody at once. Do not swap these two back.
    wait = _backoff(conn, loaded)
    if wait is not None:
        until = _instant(wait.get("until"))
        if until is not None and until > _moment(stamp):
            return Blocked("backoff",
                           f"the model's server could not be reached, so reviews are "
                           f"paused until {until.isoformat(timespec='seconds')} "
                           f"({int(_whole(wait.get('waited')))}s after the last "
                           f"attempt). Editing review.yaml starts again at once.")

    limit = _positive(_group(loaded.doc, "limits"), "daily", settings.DEFAULT_DAILY)
    used = _charged(conn, stamp)
    if used >= limit:
        queue = len(_queue(conn, limit=_ALL, trigger="new"))
        return Blocked("cap",
                       f"the day's limit of {limit} automatic reviews has been used "
                       f"({used} today), and {queue} posting(s) are in the automatic "
                       f"queue. They are reviewed over the coming days; raise "
                       f"limits.daily in review.yaml to spend more a day, or queue "
                       f"them on the review page now: what a person queues is not "
                       f"charged to this limit.")
    return None


def status(conn, *, loaded, lock_path, now) -> dict:
    """What the review page prints: where the review is, and what it has spent.

    Never `/health`: the review adds nothing to it, and nothing on a probe's path opens
    the database (ADR-0018, A7).

    Every number a reader needs to see that nothing is happening invisibly: the three
    trigger counts of the day beside the cap, because only `new` is capped and the other
    two are still model calls; the coverage buckets; the automatic queue; and the last
    cycle beside the last error, so that a thread which is failing is visible rather
    than quiet.

    **`queue` and `coverage["waiting"]` are two different numbers and no longer share a
    name.** `queue` is the automatic queue: what the `new` trigger may take next, which
    the baseline bounds. `coverage["waiting"]` is a bucket of `store.coverage`'s
    partition - every open workable posting with no review and no spent attempts, the
    standing set included - and on a freshly enabled database the first is 0 while the
    second is in the hundreds. This key was called `waiting` too, and two definitions
    of one word is the defect this feature has met more often than any other.

    **`queued` and `clearable` are the same defect caught a second time, between two
    commands instead of inside one.** `queued` is `_queued`: the `requested` rows a
    worker could actually take, which is what the thread works and what the automatic
    numbers are about. `clearable` is `_requested`: **every** `requested` row, which is
    what `--unqueue` and the page's "Clear queue" cancel. They differ by the rows whose
    posting has been closed or made unworkable since it was queued - measured as one
    row on the production copy, where the report said "0 waiting" and `--unqueue` then
    cleared one. Both are returned, named apart, because the difference is not noise:
    those rows are the only ones no worker will ever reach, and the button is the only
    thing that can clear them. `clearable` is never smaller than `queued`.

    `cap["used"]` is what the day **charges** (`_charged`: automatic attempts that were
    not failures of the endpoint) and `triggers["new"]` is how many automatic attempts
    were **made**. During an outage they differ on purpose, and both are shown.

    The clock is read once, here, and `blocked` is given that one reading frozen, so
    that no two lines of one page can disagree about the time.
    """
    stamp = _tick(now)
    frozen = (lambda: stamp)
    guard = blocked(conn, loaded=loaded, lock_path=lock_path, now=frozen)
    counts = _today(conn, stamp)
    used = _charged(conn, stamp)
    limit = _positive(_group(loaded.doc, "limits"), "daily", settings.DEFAULT_DAILY)
    wait = _backoff(conn, loaded)
    return {
        "enabled": bool(loaded.enabled),
        "problems": list(loaded.problems),
        "blocked": guard,
        "baseline": _baseline(conn),
        "cap": {"limit": limit, "used": used, "remaining": max(0, limit - used)},
        "triggers": counts,
        "queue": len(_queue(conn, limit=_ALL, trigger="new")),
        "queued": len(_queued(conn)),
        "clearable": len(_requested(conn)),
        "coverage": store.coverage(conn),
        "backoff_until": (wait or {}).get("until") or None,
        "day": _day(stamp),
        "cycle": store.state_get(conn, CYCLE_KEY),
        "error": store.state_get(conn, ERROR_KEY) or None,
        "error_at": store.state_get(conn, ERROR_AT_KEY) or None,
    }


# ---- one attempt, one row --------------------------------------------------------

def _asked(brief_text, criteria, recommend_at) -> str:
    """The snapshot of what this review was asked, as JSON.

    **The score is never stored** - `ai_review` has no column for it - so every
    reader recomputes it from this with
    `verdict.verdict(asked["criteria"], marks, asked["recommend_at"])`. That is what
    keeps an edit to the weights or the bar from silently changing what a stored review
    says, and it is why the weights and `must` are here even though they are never sent
    to the model: they are the reader's arithmetic, and the arithmetic has to be
    reproducible from the row.
    """
    kept = []
    for criterion in criteria:
        if not isinstance(criterion, dict):
            continue
        entry = {"id": criterion.get("id"), "weight": criterion.get("weight"),
                 "must": bool(criterion.get("must", False)),
                 "ask": criterion.get("ask")}
        kept.append(entry)
    return json.dumps({"brief": brief_text, "criteria": kept,
                       "recommend_at": recommend_at},
                      ensure_ascii=False, sort_keys=True)


def _request_hash(model, request, input_hash) -> str:
    """The hash of this request, through `prompt.block_hash` and nothing else.

    The prompt version, the configured model, what was asked and what was sent, joined
    with newlines. One hashing implementation for the whole feature: two can silently
    disagree, and nothing would say so.
    """
    return prompt.block_hash("\n".join([
        str(prompt.PROMPT_VERSION), model, request.asked_hash, input_hash]))


def _words(conn, posting_id):
    row = conn.execute(
        "SELECT p.title AS title, p.location AS location, t.text AS text, "
        "       t.origin AS origin "
        "FROM posting p LEFT JOIN posting_text t ON t.posting_id = p.id "
        "WHERE p.id = ?", (posting_id,)).fetchone()
    if row is None:
        raise ValueError(
            f"posting {posting_id} is not in the database, so there is nothing to "
            f"review: it was deleted between being chosen and being sent.")
    return row


def _read_answer(answer, request, criteria) -> tuple[str, dict]:
    """An `Answer` into an outcome and the columns that go with it. Writes nothing.

    **Two things are recorded instead of parsed**, and both are somebody else's fault
    rather than the model's:

    * `capped` or `cut_off` -> `cut_off`. A capped `Answer` carries empty text because
      our own byte cap cut the body before anything was read; parsing it would produce
      `unreadable`, which blames the model for our cap.
    * more than `MAX_BRACES` `{` -> `unreadable`, naming the count. `prompt._objects` is
      quadratic in them, and it is private: the braces are counted here, with `count`.
    """
    fields = {"reply": answer.text, "model_reported": answer.model_reported or None,
              "prompt_tokens": answer.prompt_tokens,
              "output_tokens": answer.output_tokens}
    if answer.capped or answer.cut_off:
        which = ("our own reply cap cut the body before any of it was read"
                 if answer.capped else
                 f"the server said it stopped the answer by length "
                 f"({answer.stopped or 'no reason given'})")
        return "cut_off", {
            **fields,
            "error": f"the answer is not a whole answer: {which}. Nothing was parsed, "
                     f"because a part of an answer read as a whole one would be "
                     f"reported as the model's mistake. Lower "
                     f"limits.max_advert_chars or raise provider.max_output_tokens."}
    braces = answer.text.count("{")
    if braces > MAX_BRACES:
        return "unreadable", {
            **fields,
            "error": f"the reply holds {braces} '{{' characters, more than the "
                     f"{MAX_BRACES} a review can hold, so it was not parsed: finding "
                     f"the objects in it costs time in proportion to their number "
                     f"squared. An answer to these questions needs a few dozen."}
    try:
        marks = prompt.parse(answer.text, criteria, request.reference)
    except prompt.Unreadable as exc:
        return exc.outcome, {**fields, "error": exc.reason}
    # `advert.block` and never `advert.uncut`: a quotation is evidence only against the
    # bytes the model actually saw, which are the cut block kept in `ai_input`.
    verified = prompt.verify(marks, request.advert.block)
    return "ok", {**fields, "marks": json.dumps(verified, ensure_ascii=False,
                                                sort_keys=True)}


def _start_or_skip(conn, review_id, fields, *, now) -> None:
    """`store.start`, except that a row cancelled under us is `Cancelled` and not a
    failure.

    **Attempt the write, then ask why it refused** - in that order, because the other
    order is a race. `drain` reads what it will work once and then works it for up to
    N calls of ten minutes each, so a reader who presses "Clear queue" in the middle is
    the ordinary case, not an exotic one. Checking the outcome first and starting
    afterwards would simply move the window; `store.start`'s own
    `WHERE … AND outcome = 'requested'` is what makes this safe, and this function only
    decides what the refusal **means**.

    A refusal with the row now `cancelled` is a button press: raise `Cancelled`, which
    `drain` counts and skips. Anything else - a row that vanished, or one some other
    process started - is a real surprise and is re-raised as the `ValueError` it is.
    """
    try:
        store.start(conn, review_id, fields, now=now)
    except ValueError:
        row = conn.execute("SELECT outcome FROM ai_review WHERE id = ?",
                           (review_id,)).fetchone()
        if row is not None and row["outcome"] == store.CANCELLED:
            raise Cancelled(review_id) from None
        raise


def _close_open(conn, review_id, exc, *, stamp) -> bool:
    """Close an attempt whose process raised, best effort, so it cannot strand the
    posting. True when it was closed.

    **The whole attempt is guarded, not only the call**, and both halves were measured:

    * `store.start` raising leaves a **`requested`** row. That row is now the queue
      (see `drain`), so it is not wreckage - but it is also not an attempt anybody is
      making, and leaving it there with no error on it tells a reader nothing. Closed.
    * `store.finish` raising leaves a **`running`** row **and loses the model's
      answer**: the call was made, the money or the minutes were spent, and nothing
      records what came back. Closed too, with the reason, so the loss is at least
      visible.

    A `running` row excludes its posting from every candidate query, so the alternative
    is one posting silently out of the feature until some future process recovers it.
    `interrupted` is a failure of the posting and consumes an attempt, so three bugs in
    a row retire it visibly rather than quietly.

    When this itself fails - a locked database is the ordinary way - the row stays open,
    the id stays in `_OPENED`, and a later cycle of this process tries again. Nothing is
    raised from here: the exception that got us here is the one worth reading.
    """
    try:
        store.finish(conn, review_id, "interrupted",
                     {"error": _short(f"the attempt stopped before it finished: "
                                      f"{type(exc).__name__}: {exc}")}, now=stamp)
    except Exception:
        return False
    return True


def _short(text) -> str:
    one = " ".join(str(text).split())
    return one if len(one) <= _ERROR_CHARS else one[:_ERROR_CHARS - 3] + "..."


def _compose(conn, posting_id, loaded):
    """The advert and the request for one posting. Writes nothing, may raise.

    Deliberately before any row exists: a configuration that cannot build a request
    must not cost the posting an attempt.
    """
    doc = loaded.doc
    limits = _group(doc, "limits")
    criteria = _criteria(doc)
    brief_text = doc.get("brief") if isinstance(doc.get("brief"), str) else ""
    row = _words(conn, posting_id)
    advert = prompt.advert_block(
        row["title"], row["location"], row["text"], row["origin"],
        _positive(limits, "max_advert_chars", settings.DEFAULT_MAX_ADVERT_CHARS))
    return row, advert, prompt.build(advert, brief_text, criteria)


def _work(conn, review_id, posting_id, *, loaded, now, send) -> str:
    """Carry out an attempt whose `requested` row already exists, and store its outcome.

    Split out from `review_one` because **the queue is `requested` rows** (see `drain`):
    the page and the CLI put a row there and this works it, which is the only way a
    reader's batch of twenty-five survives without somebody holding a terminal open.

    The sequence, and why each step is where it is:

    1. `store.store_input` - the block as sent, **before** anything writes `input_hash`,
       which is a foreign key into `ai_input(hash)`.
    2. `store.start` - everything known before the call, committed. Including
       `uncut_hash`, so that **every** row carries it: an `ok` row with NULL there can
       never satisfy clause (b) again and counts as `stale` for ever.
    3. The call. **No transaction is open across it**, and `started_at` is read from the
       clock before it while `finished_at` is read after, so a 600-second call looks like
       one.
    4. `store.finish` - the terminal row, committed.

    Everything from here to the end is guarded: see `_close_open` for what each failure
    would otherwise leave behind.
    """
    send = providers.send if send is None else send
    doc = loaded.doc
    provider = _group(doc, "provider")
    criteria = _criteria(doc)
    brief_text = doc.get("brief") if isinstance(doc.get("brief"), str) else ""
    recommend_at = doc.get("recommend_at", settings.DEFAULT_RECOMMEND_AT)
    model = str(provider.get("model") or "").strip()

    with _OPENED_LOCK:
        _OPENED.add(int(review_id))
    try:
        row, advert, request = _compose(conn, posting_id, loaded)
        input_hash = store.store_input(conn, advert.block, now=_tick(now))
        _start_or_skip(conn, review_id, {
            "dialect": str(provider.get("dialect") or settings.DEFAULT_DIALECT),
            "endpoint_host": _host(provider.get("url")),
            "hosted": int(bool(provider.get("hosted"))),
            "model": model,
            "prompt_version": prompt.PROMPT_VERSION,
            "request_hash": _request_hash(model, request, input_hash),
            "input_hash": input_hash,
            "uncut_hash": request.uncut_hash,
            "input_basis": advert.basis,
            "text_origin": row["origin"],
            "text_chars": advert.chars,
            "sent_chars": advert.sent_chars,
            "asked": _asked(brief_text, criteria, recommend_at),
            "asked_hash": request.asked_hash,
        }, now=_tick(now))

        ids = tuple(criterion["id"].strip() for criterion in criteria
                    if isinstance(criterion, dict)
                    and isinstance(criterion.get("id"), str))
        result = send(provider, request, ids=ids)
        if isinstance(result, providers.Refusal):
            outcome, fields = result.outcome, {"error": result.error}
            retry_after = result.retry_after
        else:
            outcome, fields = _read_answer(result, request, criteria)
            retry_after = None
        fields["duration_ms"] = int(round(float(getattr(result, "seconds", 0.0)) * 1000))
        store.finish(conn, review_id, outcome, fields, now=_tick(now))
    except Cancelled:
        # A button, not a fault: nothing to close, nothing to record, and the id must
        # not be left in `_OPENED` for a later cycle to try to close - the row is
        # already terminal and the trigger would refuse. `drain` counts it as skipped.
        with _OPENED_LOCK:
            _OPENED.discard(int(review_id))
        raise
    except BaseException as exc:
        stamp = _tick(now)
        if not _close_open(conn, review_id, exc, stamp=stamp):
            # The row is still open and still ours; a later cycle closes it. Recorded
            # here because this is the one failure that leaves work behind.
            _record(conn, ERROR_KEY, _short(
                f"an attempt (ai_review {review_id}) could not be closed after "
                f"{type(exc).__name__}: {exc}"), stamp=stamp)
        else:
            with _OPENED_LOCK:
                _OPENED.discard(int(review_id))
        raise
    with _OPENED_LOCK:
        _OPENED.discard(int(review_id))

    # After the row, never before it: the attempt is the record, and the backoff is
    # policy about the next one.
    if outcome in store.ENDPOINT_FAILURES:
        _back_off(conn, loaded, stamp=_tick(now), retry_after=retry_after)
    elif isinstance(result, providers.Answer):
        _clear_backoff(conn, loaded, stamp=_tick(now))
    return outcome


def review_one(conn, posting_id, *, cfg, loaded, trigger, now, send=None) -> str:
    """One whole attempt on one posting - the row and the call - and its outcome.

    `store.request` opens the row and `_work` does the rest. The request is built first,
    before the row exists, so a file that cannot produce a request costs the posting
    nothing.

    `cfg` is accepted and deliberately **unused**: the command line and the review page
    are written against this signature, and nothing in a request may come from the
    program's own configuration - not the profile, the rules, the watchlist, the labels
    or the posting's URL (guarantee G7). It is passed so that a caller holding a
    `Config` need not know that, and a test proves a review runs with `cfg=None`.

    Raises if `loaded` is not usable: the caller is the one who knows whether to try at
    all, and `drain` asks `blocked` first.
    """
    _compose(conn, posting_id, loaded)      # may raise; no row yet, nothing to undo
    review_id = store.request(conn, posting_id, trigger, now=_tick(now))
    return _work(conn, review_id, posting_id, loaded=loaded, now=now, send=send)


def _host(url) -> str:
    """The host of the endpoint, and nothing else of the address.

    No port, no path and never the whole URL: `settings` refuses a credential in it, and
    this column is printed on a page with no login in front of it.
    """
    try:
        return urlsplit(str(url or "").strip()).hostname or ""
    except ValueError:
        return ""


# ---- a cycle's worth of work -----------------------------------------------------

def _holder() -> str:
    """Who this worker is, for the lease. The process and the thread, so that a second
    take by the same worker **renews** rather than conflicts, and two processes on the
    same database are told apart."""
    return f"{os.getpid()}:{threading.get_ident()}"


def _queued(conn) -> list[tuple[int, int, str]]:
    """The waiting `requested` rows: (review id, posting id, the row's own trigger).

    **These rows are the queue, and the worker works them.** `vedetta ai-review --queue
    N` queues N postings and the review page's buttons queue a batch or one posting;
    none of them can hold a terminal or an HTTP request open for the model calls that
    follow, so what they leave behind is rows, and this thread is what works them.
    Oldest first, by row id, because a queue that is not first-in-first-out is one in
    which the first thing a reader asked for can wait for ever.

    Only for a posting still **open and workable**: one closed or made unworkable since
    it was queued is not reviewed, and its row is left to be seen rather than quietly
    carried out. Spent attempts are **not** a bar here - a queued row is somebody having
    asked, and the way back for a retired posting is exactly that (ADR-0018, A8): "Try
    again" on the review page, or `vedetta ai-review --retry`, opens one `reader` row,
    and this is what works it.

    Clearing these rows needs no DELETE on `ai_review`, which the store's authorizer
    refuses on every row: `unqueue` below writes the terminal outcome
    `store.CANCELLED` instead and keeps the row, and nothing in the review deletes an
    attempt.
    """
    rows = conn.execute(
        "SELECT r.id AS id, r.posting_id AS posting_id, r.trigger AS trigger "
        "FROM ai_review r JOIN posting p ON p.id = r.posting_id "
        "WHERE r.outcome = 'requested' AND p.workable = 1 AND p.closed_run IS NULL "
        "ORDER BY r.id").fetchall()
    return [(int(row["id"]), int(row["posting_id"]), str(row["trigger"]))
            for row in rows]


# ---- the queue's two buttons -----------------------------------------------------
#
# `queue` and `unqueue` are what `vedetta ai-review --queue N` and `--unqueue` call,
# and what the review page's "Queue 25 older" and "Clear queue" call. They are here
# rather than in the CLI for one reason: **the rows they write are the queue this
# module works**, and a second writer with its own idea of which postings are eligible
# or of what clearing one means is exactly the drift `_queued` and `_queue` exist to
# prevent. Neither of them calls a model, and neither reads `review.yaml`: queueing is
# not an attempt, so it costs no model call, no day's budget and no attempt of the
# posting.


# What goes in `ai_review.error` of a cancelled row. One sentence, true of every row
# it is written to: nothing was sent, nothing was spent, and the row is kept.
CANCEL_REASON = (
    "cancelled before it started: the reader cleared the queue. Nothing was sent, so "
    "this costs the posting none of its attempts and says nothing about the model's "
    "server. The row is kept rather than deleted, so that the record shows what was "
    "asked for and withdrawn.")


class PartlyQueued(Exception):
    """A `queue(apply=True)` that failed part way through. What it wrote is written.

    `rows` are the `ai_review` ids already committed, `postings` the ids it was asked
    for, and `cause` what stopped it. Each row is committed on its own (see
    `store._write`), so a queue of twenty-five that fails at the twelfth really has
    queued eleven: raising the bare cause would leave the reader believing nothing
    happened, and the obvious thing to do then is queue them all again.
    """

    def __init__(self, rows, postings, cause):
        super().__init__(f"{type(cause).__name__}: {cause}")
        self.rows = list(rows)
        self.postings = list(postings)
        self.cause = cause


class Cancelled(Exception):
    """The queued row an attempt was about was cancelled before the attempt started.

    Raised by `_work` and caught by `drain`, and it is **not a failure**: it is a
    button a reader pressed while a drain was running, which is the ordinary end of
    "queue twenty-five, drain, think again, clear". It carries no row to close, nothing
    goes in `ERROR_KEY`, and nothing stays in `_OPENED`.

    It exists because the alternative was measured and is bad in three ways at once: a
    `ValueError` out of `store.start`, which `_close_open` cannot close either (the
    trigger refuses an UPDATE of an already terminal row), so `ERROR_KEY` records "an
    attempt could not be closed", the id is left in `_OPENED` for ever - and because
    `loop` deliberately keeps the last error across good cycles, a deliberate button
    press would then show on the page as a permanent fault.
    """

    def __init__(self, review_id):
        super().__init__(f"ai_review {review_id} was cancelled before it started")
        self.review_id = int(review_id)


def _requested(conn) -> list[tuple[int, int, str]]:
    """**Every** waiting `requested` row: (review id, posting id, the row's trigger).

    `_queued` with its two conditions dropped, and the difference is the whole reason
    both exist. `_queued` answers "what could a worker take next" - open and workable -
    and is what the thread works and what `status["queued"]` counts. This answers "what
    is there to clear", which is a different question with a different answer: a row
    whose posting has been closed or made unworkable since it was queued is one **no
    worker will ever reach**, while its open outcome goes on excluding that posting
    from every candidate query. Only `unqueue` can clear it.

    It is a function rather than a query inside `unqueue` so that the report and the
    button read the **same** rows. They did not: `status` counted through `_queued`
    while `unqueue` ran its own query, so on the production copy the report said there
    were none waiting and `--unqueue` then cancelled one - two definitions of one
    number again, this time between two commands a reader runs minutes apart.
    """
    return [(int(row["id"]), int(row["posting_id"]), str(row["trigger"]))
            for row in conn.execute(
                "SELECT id, posting_id, trigger FROM ai_review "
                "WHERE outcome = 'requested' ORDER BY id")]


def queue(conn, *, limit, trigger="backlog", now, apply=False) -> dict:
    """Put the `limit` newest unasked postings in the queue, or say which they are.

    Returns `{"postings": [...], "rows": [...], "wrote": bool}`: the posting ids in
    the order they would be worked, the `ai_review` ids written (empty without
    `apply`), and whether anything was written.

    **Without `apply` this writes nothing at all** - no row, no state, no baseline -
    which is the whole value of the preview: a reader about to spend twenty-five model
    calls gets to see which postings they are first. `apply` is a keyword with a
    default of False so that a caller cannot write by forgetting an argument.

    **The candidates come from `_queue`, which is what reaches the standing set.**
    With the default `trigger="backlog"` there is no lower run bound, so the postings
    that existed when the review was switched on - the ones `trigger="new"` can never
    see, because the baseline is armed above them - are exactly the ones this offers,
    newest first. That is the reason this command exists (see `_queue`);
    pass `trigger="new"` and it would offer the automatic queue instead, which the
    worker is already working on its own.

    Eligibility is `store.candidates`'s and nothing is reinvented here: a posting with
    a `requested` or `running` row of its own is not offered, so queueing the same N
    twice does not queue anything twice, and an `--apply` that crashes half way can
    simply be run again.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError(
            f"limit must be a whole number of postings to queue, and there is "
            f"deliberately no 'all'; it is {limit!r}.")
    if trigger not in store.TRIGGERS:
        raise ValueError(f"trigger must be one of {', '.join(store.TRIGGERS)}; it is "
                         f"{trigger!r}.")
    postings = _queue(conn, limit=limit, trigger=trigger)
    rows: list[int] = []
    if apply:
        # One row at a time, each committed by `store._write`: a queue of twenty-five
        # that stops at the twelfth has queued twelve, and nothing is held open. What
        # it wrote therefore has to survive the failure, so the cause is wrapped in
        # `PartlyQueued` with the ids: raising it bare would leave the reader believing
        # nothing happened, and the obvious next move is to queue them all again.
        for posting_id in postings:
            try:
                rows.append(store.request(conn, posting_id, trigger, now=_tick(now)))
            except Exception as exc:
                raise PartlyQueued(rows, postings, exc) from exc
    return {"postings": list(postings), "rows": rows, "wrote": bool(apply)}


def unqueue(conn, *, now, apply=False) -> dict:
    """Cancel every queued attempt that has not started, or say which they are.

    Returns `{"rows": [(review id, posting id, trigger), ...], "cancelled": [...],
    "wrote": bool}`. Without `apply` it writes nothing. **`cancelled` holds only the
    rows that really moved**, which is not always all of `rows`: see the race below.

    **`requested` only, never `running`.** A `running` row is a call in flight - the
    money or the minutes are already spent and an answer may still arrive - so
    cancelling it would throw away the answer and lie about what happened. `_recover`
    is what closes a `running` row whose process is gone, and it is a different thing
    for a different reason.

    **And "never `running`" is enforced in the statement, not here.** The rows are read
    once and written one at a time, each committed on its own, so a worker can call
    `store.start` on row three while row two is being written - a window that grows
    with the number of rows. Through `store.finish` that row would be stamped
    `cancelled`, with the words "nothing was sent", over an attempt that was being
    made; through `store.cancel` the UPDATE carries `AND outcome = 'requested'` and
    simply changes nothing, which is reported back as a row missing from `cancelled`.
    The caller can then say "it had started, so it was left alone" instead of
    believing a lie.

    **It writes `store.CANCELLED` and deletes nothing**, which is how the question of a
    DELETE on `ai_review` was answered (ADR-0018, A3). The four reasons are in
    `store`'s module docstring; the two that matter here are that a `BEFORE DELETE`
    trigger could not tell this apart from a posting's `ON DELETE CASCADE`, and that
    keeping the row is a better record than losing it - "the reader queued
    twenty-five and cleared them" against "the queue silently never existed".

    **Cancelling costs the posting nothing.** `cancelled` is in neither failure tuple,
    so `store.attempts` does not count it, `coverage` leaves the posting in `waiting`,
    and it is a candidate again at once. Nothing was sent, so nothing was spent.

    Every `requested` row, including one whose posting has since been closed or made
    unworkable - and that is deliberately **wider** than `_queued`, which the worker
    uses to decide what to work. Such a row is one the worker will never touch, while
    its open outcome goes on excluding the posting from every candidate query: if the
    only button that can clear the queue could not reach it, it would sit there for
    ever, and the one thing a reader can do about a stuck queue is clear it. The rows
    come from `_requested`, which `status["clearable"]` counts through as well, so what
    the report says this would clear and what it clears are one query.
    """
    found = _requested(conn)
    cancelled: list[int] = []
    if apply:
        for review_id, _posting_id, _trigger in found:
            if store.cancel(conn, review_id, now=_tick(now), error=CANCEL_REASON):
                cancelled.append(review_id)
    return {"rows": found, "cancelled": cancelled, "wrote": bool(apply)}


def _pending(conn, *, trigger, limit) -> list[tuple]:
    """What this drain would work, in order: the queue first, then new candidates.

    Each entry is `(review id or None, posting id, the trigger that applies)`. **A
    queued row carries its own trigger**, whatever the drain's: a row the reader queued
    is the reader's, so the day's budget does not charge it, and a `new` row left queued
    by an earlier cycle is still automatic and still charged. The drain's own trigger
    applies only to the rows it creates itself.
    """
    work: list[tuple] = []
    seen = set()
    for review_id, posting_id, row_trigger in _queued(conn):
        if len(work) >= limit:
            return work
        work.append((review_id, posting_id, row_trigger))
        seen.add(posting_id)
    if len(work) < limit:
        for posting_id in _queue(conn, limit=limit + len(seen), trigger=trigger):
            if len(work) >= limit:
                break
            if posting_id in seen:
                continue
            work.append((None, posting_id, trigger))
    return work


def drain(conn, *, cfg, loaded, lock_path, limit, trigger, now, send=None) -> dict:
    """Work up to `limit` postings, and report what happened and why it stopped.

    The report: `reviewed`, `outcomes` (how many of each), `ids`, `left` (how many are
    still pending, or None when this did not look), `stopped`, `blocked`, and `skipped`
    - queued rows that were **cancelled while this drain was working**, which is a
    button a reader pressed and not a failure (see `Cancelled`).

    **The queue comes first.** `_pending` puts the waiting `requested` rows before any
    new candidate, so a reader's batch is worked before the automatic trickle, and a row
    left behind by a crash between `request` and `start` is finished rather than lost.

    **The cap holds the automatic path only.** `limits.daily` charges `trigger='new'`
    attempts that reached a model (`_charged`), and it is a **bound** and not only a
    gate: a gate alone lets one drain spend the whole day's budget in one go. A person's
    request - `backlog`, `reader`, or a queued row of theirs - is bounded by the `limit`
    they asked for and by nothing else. And when the automatic day is spent, **a queued
    row of a person's is still worked**: the page queues and the thread works, so a
    thread that stopped altogether for the cap would leave a reader's twenty-five
    sitting there until midnight with nothing to say why.

    **Everything else blocks everybody, and is asked again before every posting.** The
    guard used to be asked once, before the loop, and that was measured: with a run
    taking `run.lock` during the first call of a `drain(limit=3)`, all three reviews
    were made and two of them ran while the lock was held. A long operation starting is
    exactly the event that must stop a drain in the middle.

    **The lease is taken per posting**, under this worker's own name so a renewal is not
    a conflict, with its own window read from the clock at that moment, and released in
    a `finally` whatever happens.
    """
    report: dict = {"reviewed": 0, "outcomes": {}, "ids": [], "left": None,
                    "stopped": "", "blocked": None, "skipped": 0}
    guard = blocked(conn, loaded=loaded, lock_path=lock_path, now=now)
    report["blocked"] = guard

    if loaded.enabled and not loaded.problems:
        _arm_baseline(conn, stamp=_tick(now))

    # The cap is the one blocker that does not stop everybody - the **only** one, and
    # `blocked` asks the backoff before the cap so that this exception cannot let a
    # request past an endpoint that is known to be unreachable. A budget is not a fact
    # about the world; see the comment on those two branches.
    if guard is not None and guard.reason != "cap":
        report["stopped"] = guard.reason
        return report
    capped = guard is not None      # then the reason is "cap", and nothing else is

    daily = _positive(_group(loaded.doc, "limits"), "daily", settings.DEFAULT_DAILY)
    budget = 0 if capped else max(0, daily - _charged(conn, _tick(now)))
    if trigger == "new":
        # An automatic drain may work the day's remaining budget, and any queued row
        # that is not itself automatic - the reader's work is not the day's.
        theirs = len([1 for _id, _pid, trig in _queued(conn) if trig != "new"])
        limit = min(limit, budget + theirs)

    holder = _holder()
    seconds = _lease_seconds(loaded)
    skipped_for_cap = False
    for review_id, posting_id, applies in _pending(conn, trigger=trigger, limit=limit):
        if applies == "new" and budget <= 0:
            # Skipped, not stopped: an automatic row whose day is spent must not stand
            # in front of a reader's queued row and make them wait for midnight too.
            skipped_for_cap = True
            continue
        if report["reviewed"]:
            # Asked again before every posting after the first, whose verdict is the
            # one above. A run that started a minute ago must stop this drain now.
            again = blocked(conn, loaded=loaded, lock_path=lock_path, now=now)
            if again is not None and not (again.reason == "cap" and applies != "new"):
                report["stopped"] = again.reason
                report["blocked"] = again
                break
        if not store.lease_take(conn, holder, seconds, now=_tick(now)):
            report["stopped"] = "lease"
            report["blocked"] = Blocked(
                "lease", "another worker took the one-call-at-a-time lease, so this "
                         "one stopped. Nothing was lost; the other one is working.")
            break
        try:
            if review_id is None:
                outcome = review_one(conn, posting_id, cfg=cfg, loaded=loaded,
                                     trigger=applies, now=now, send=send)
            else:
                outcome = _work(conn, review_id, posting_id, loaded=loaded, now=now,
                                send=send)
        except Cancelled:
            # The reader cleared the queue while this drain was working it - the
            # ordinary end of "queue twenty-five, drain, think again, clear". Counted
            # so it is not invisible, and that is all: no outcome, no traceback, no
            # error recorded, and nothing left in `_OPENED`. The page would otherwise
            # show a button press as a permanent fault, because `loop` keeps the last
            # error across good cycles on purpose.
            report["skipped"] += 1
            continue
        finally:
            store.lease_release(conn, holder)
        report["reviewed"] += 1
        report["ids"].append(posting_id)
        report["outcomes"][outcome] = report["outcomes"].get(outcome, 0) + 1
        if applies == "new" and outcome not in store.ENDPOINT_FAILURES:
            budget -= 1
        if outcome in store.ENDPOINT_FAILURES:
            # A failure of the endpoint says nothing about this advert and everything
            # about the next call: stop, and let the backoff decide when to try again.
            report["stopped"] = "endpoint"
            break

    report["left"] = len(_pending(conn, trigger=trigger, limit=_ALL))
    if not report["stopped"]:
        # `cap` whenever the day's budget is spent and this drain was the automatic
        # path, whether or not anything is waiting: what stopped it was that it may not
        # spend, and `left` is the separate question of how much is waiting. A drain
        # that reached its own `limit` with budget to spare stopped on the limit, and
        # says so.
        if skipped_for_cap or (trigger == "new" and budget <= 0):
            report["stopped"] = "cap"
        else:
            report["stopped"] = "limit" if report["left"] else "done"
    return report


def _lease_seconds(loaded) -> int:
    """How long the one-call lease is taken for: `2 x provider.timeout_seconds + 60`.

    One figure for the two things that depend on it: `drain` takes the lease for this
    long, and `_recover` may not close a `running` row younger than this.
    """
    return 2 * _positive(_group(loaded.doc, "provider"), "timeout_seconds",
                         settings.DEFAULT_TIMEOUT_SECONDS) + 60


def _recover(conn, *, stamp, seconds) -> list[int]:
    """Close every **`running`** attempt whose holder's lease has run out: one that
    started more than `seconds` - the lease, `_lease_seconds` - before `stamp`. On
    every cycle of a worker that finds the review enabled.

    **Why the age, and why that bound.** Every attempt that reaches a model is made in
    `drain`, under the one-call lease, and `drain` takes the lease **before** the row
    is started; so the lease of a row's holder runs out no later than `started_at` plus
    the lease's length. A `running` row younger than that may be the attempt another
    process is making right now - a `vedetta ai-review --drain`, or the old container
    while a redeploy overlaps the new one - and closing it under that process does
    three things at once: its `store.finish` is refused by the trigger
    `ai_review_never_rewritten`, the model's answer, already paid for in money or
    minutes, is lost, and `interrupted` counts as a failure of the posting toward its
    retirement. It is what this function did when it closed every `running` row on the
    first cycle whatever its age. A younger row is left alone, and a later cycle closes
    it once it is older than the bound, if nobody has finished it by then. At exactly
    the bound it is still left: one cycle later costs five seconds.

    The age is read from `started_at`, which `store.start` writes in the statement
    that makes the row `running`, and from `requested_at` only for a row with none,
    which this program never writes. **A row whose time cannot be read is closed**:
    left alone, nothing would ever close it, and its posting would be out of every
    candidate query in silence - worse than a visible `interrupted`.

    **What the bound does not cover.** A call that outlasts its own lease - the gap the
    module docstring names, the name lookup of `hosted: false` - can still be closed
    under its holder. And the bound is this worker's reading of `review.yaml`: a holder
    that read a larger `timeout_seconds` holds a longer lease than this assumes.

    **`running` only, and never `requested`.** A `requested` row is the **queue** (see
    `_queued`), not wreckage: it is the page's button and the CLI's `--queue` waiting
    to be worked, and interrupting it would throw away what a reader asked for and
    charge the posting an attempt for the asking. A `running` row is different in
    kind: a call was in flight in a process that is gone, nobody will ever store what
    it answered, and the row excludes its posting from every candidate query until it
    is closed.

    It is also the better answer for a crash between `request` and `start`: that row is
    simply queued work, and the next cycle works it instead of spending one of the
    posting's three attempts on a crash it did not cause.

    **Only while the review is enabled.** A worker that finds the review off writes
    nothing, this included (ADR-0018, A7), so a `running` row left by a crash stays
    until a worker starts with the review enabled. That is the price of "off means
    off", and it is visible: the row is counted `in_flight` and its posting is out of
    the candidates until then.

    **Every cycle, because the age is what makes it safe.** It used to run once, at the
    start, on the grounds that a later cycle could meet an attempt in flight - but the
    first cycle can meet one just as well, and did. The bound is the same on every
    cycle, and running it on every cycle is also what closes a row left by a `--drain`
    that died while this worker was up, which would otherwise keep its posting out of
    the feature until the interface restarted. This process's own stranded rows, at
    any age, are `_close_tracked`.
    """
    moment = _moment(stamp)
    bound = timedelta(seconds=seconds)
    rows = conn.execute(
        "SELECT id, COALESCE(started_at, requested_at) AS since FROM ai_review "
        "WHERE outcome = 'running' ORDER BY id").fetchall()
    closed = []
    for row in rows:
        since = _instant(row["since"])
        if since is not None and moment - since <= bound:
            continue        # its holder's lease may still be live: a later cycle
        store.finish(conn, row["id"], "interrupted", {
            "error": "the program stopped while this attempt was running, or the "
                     "attempt outlasted its lease, so the review closed it. Whatever "
                     "the model may have answered was lost; the posting is reviewed "
                     "again."}, now=stamp)
        closed.append(int(row["id"]))
    return closed


def _close_tracked(conn, *, stamp) -> list[int]:
    """Close this process's own attempts that a raise left open. Every cycle.

    `_close_open` is tried first, inside the attempt itself; this is for when **that**
    failed too - a locked database is the likeliest way - which would otherwise leave
    the row open until the process restarted, with its posting excluded from every
    query in the meantime.

    **Only ids this process opened** (`_OPENED`). A sweep over every open row would
    interrupt an attempt somebody else is making right now, which is why "recover
    everything, every cycle" is the wrong shape and has a test of its own.
    """
    with _OPENED_LOCK:
        ids = sorted(_OPENED)
    closed = []
    for review_id in ids:
        row = conn.execute("SELECT outcome FROM ai_review WHERE id = ?",
                           (review_id,)).fetchone()
        if row is None or row["outcome"] not in store.OPEN_OUTCOMES:
            with _OPENED_LOCK:
                _OPENED.discard(review_id)
            continue
        if _close_open(conn, review_id, RuntimeError(
                "it was left open by an earlier cycle of this process"), stamp=stamp):
            with _OPENED_LOCK:
                _OPENED.discard(review_id)
            closed.append(review_id)
    return closed


# ---- the thread ------------------------------------------------------------------

def _now() -> str:
    """This module's own clock, and the default `now` of `loop`."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _record(conn, key, value, *, stamp=None) -> None:
    """Write a note about the cycle, and never raise doing it."""
    try:
        store.state_set(conn, key, value, now=stamp or _now())
    except Exception:
        pass


def _shout(message) -> None:
    """One line to standard error, for the failures `status` cannot report.

    **The only place this package writes anywhere**, and it exists because of the
    failures that are otherwise completely silent: `store.connect` raising inside the
    thread (there is then no connection to record anything with, so `status` can never
    show it - the page would simply say the review has never run a cycle), and anything
    the worker meets once the review has been switched off, when it may write nothing
    more to the database - its own stopping included. The container's log is the only
    honest place left.

    Never the key, never a prompt, never an advert: the message is an exception's type
    and text, or a sentence of this module's own.
    """
    try:
        print(f"vedetta review: {_short(message)}", file=sys.stderr, flush=True)
    except Exception:
        pass


def _settings(root, config_dir):
    """The program's configuration and the review's settings, as one cycle reads them.

    `settings.load` never falls back to `review.example.yaml`: with no `review.yaml`
    the review is off, and `loaded.enabled` is False - as it is for a file that is not
    enabled and for one that cannot be used.
    """
    cfg = config_mod.load(root, config_dir)
    cdir = (Path(config_dir) if config_dir
            else Path(cfg.root) / config_mod.DEFAULT_CONFIG_DIR)
    return cfg, settings.load(cdir)


def _found_off(root, config_dir):
    """The settings, when `review.yaml` now says the review is off or cannot be used;
    None while it is still on.

    Asked after an attempt, before anything else is written. Never raises: a
    configuration that cannot be read at all says nothing about the review being
    switched off, so it answers None and the failure is recorded as any other.
    """
    try:
        loaded = _settings(root, config_dir)[1]
    except Exception:
        return None
    return None if loaded.enabled else loaded


def _stopping(loaded) -> str:
    """What the worker says on standard error as it stops for a review that is off."""
    if not loaded.exists:
        why = "there is no review.yaml"
    elif loaded.problems:
        why = f"review.yaml cannot be used ({loaded.problems[0]})"
    else:
        why = "review.yaml does not enable it"
    return (f"the worker has stopped: {why}. Nothing more is sent or written; "
            f"switching the review on takes a restart of the interface.")


def loop(root, *, config_dir=None, stop=None, sleep=time.sleep, now=_now) -> None:
    """Wake every `CYCLE_SECONDS`, work at most one posting, and **never die** of an
    exception; return only when the review is found switched off.

    Every cycle is wrapped: any exception is recorded in `ai_state` and the loop
    carries on. A locked database is a failed cycle and never fatal - the next cycle
    retries it, which is the whole reason the review may not make a run fail. **The
    last error is kept**, with the time it happened, beside the last good cycle rather
    than instead of it: cleared on the next success, a stranding would be invisible five
    seconds later, and five seconds is how far away the next success is.

    **Off means off** (ADR-0018, A7), in this order on every cycle:

    1. `review.yaml` is read, through `settings.load`, **before any connection is
       opened**. A review that is off - no file, `enabled` not true, or a file that
       cannot be used - stops the worker: it closes its connection, if it has one, and
       returns, writing nothing. No `_recover`, no cycle stamp. Switching the review on
       again takes a restart of the interface, which is when `start` asks.
    2. **No connection while the database file does not exist.** `store.connect` runs
       `db.connect`, which would create it; the worker waits for the run to create it
       instead, and connects on the first cycle that finds it.
    3. After the one attempt of the cycle, `review.yaml` is read again, and a review
       switched off **during** the attempt stops the worker there. The attempt itself
       is not abandoned: a call already sent cannot be recalled, so its row is closed
       with whatever came back, the backoff is grown or cleared, and the lease is
       released, all inside `drain`. What does not happen is anything after it - the
       cycle stamp, an error of the cycle - which goes to standard error instead (see
       `_shout`).

    The connection is opened **inside this thread**: `sqlite3` refuses a connection
    used from another thread, and one opened by the caller and handed over raises
    `ProgrammingError` on its first statement. If it cannot be opened at all, there is
    nowhere to record that, so it goes to standard error - see `_shout`.

    One posting a cycle, on purpose: the lease then covers exactly one call, and five
    seconds of waiting is nothing beside a call that may take ten minutes.
    """
    stop = threading.Event() if stop is None else stop
    conn = None
    try:
        while not stop.is_set():
            try:
                cfg, loaded = _settings(root, config_dir)
                if not loaded.enabled:
                    _shout(_stopping(loaded))
                    return
                if conn is None and Path(cfg.db_path).exists():
                    conn = store.connect(cfg.db_path)
                # No database yet: nothing to connect to, and nothing to do until the
                # run creates it. The cycle sleeps and asks again.
                if conn is not None:
                    stamp = _tick(now)
                    # Before anything else an enabled cycle does, because an open row
                    # excludes its posting from every query until it is closed: our
                    # own rows that a raise left open, then anybody's `running` row
                    # old enough that its holder's lease has run out.
                    _close_tracked(conn, stamp=stamp)
                    _recover(conn, stamp=stamp, seconds=_lease_seconds(loaded))
                    drain(conn, cfg=cfg, loaded=loaded,
                          lock_path=Path(cfg.db_path).parent / LOCK_NAME,
                          limit=1, trigger="new", now=now, send=None)
                    off = _found_off(root, config_dir)
                    if off is not None:
                        _shout(_stopping(off))
                        return
                    _record(conn, CYCLE_KEY, stamp, stamp=stamp)
            except BaseException as exc:  # noqa: BLE001 - a cycle may not kill the loop
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                message = _short(f"{type(exc).__name__}: {exc}")
                if conn is None:
                    # No connection, so no `status` can ever carry this.
                    _shout(f"cycle failed with no database to record it in: {message}")
                elif _found_off(root, config_dir) is not None:
                    # The attempt in flight failed after the review was switched off:
                    # its row is closed (`_work`), and nothing more may be written.
                    _shout(f"cycle failed after the review was switched off: {message}")
                    return
                else:
                    try:
                        when = _tick(now)
                    except Exception:
                        # The clock itself may be what failed; the cycle's error is
                        # still recorded, with the time from the module's own clock.
                        when = _now()
                    _record(conn, ERROR_KEY, message)
                    _record(conn, ERROR_AT_KEY, when)
            if stop.is_set():
                break
            sleep(CYCLE_SECONDS)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def start(root, *, config_dir=None) -> threading.Thread | None:
    """Start the review in a daemon thread if it is switched on, and return the thread;
    otherwise start nothing and return None.

    **Only when `review.yaml` exists, can be used and is enabled** (ADR-0018, A7) -
    which is `settings.Loaded.enabled`, False for a missing file, for one that does not
    enable the review and for one with problems. Otherwise there is no thread, and so
    no connection and no write. Asked once, here: switching the review on later takes
    a restart of the interface, and switching it off stops the thread at its next
    cycle (see `loop`).

    For the interface's entry point, and for nothing at import: `app = create_app()`
    runs at import of `vedetta.web.app`, and a thread started there would start in
    every process that imports the interface. A daemon, so that it cannot keep the
    interface from exiting. May raise if the configuration cannot be read; the caller
    decides what an interface without the review says.
    """
    _cfg, loaded = _settings(root, config_dir)
    if not loaded.enabled:
        return None
    thread = threading.Thread(
        target=loop, args=(root,), kwargs={"config_dir": config_dir},
        name="vedetta-review", daemon=True)
    thread.start()
    return thread
