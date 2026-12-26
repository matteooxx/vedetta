"""The no-route rule (ADR-0022, D15): postings of an employer with no route to poll.

An employer that is enabled but has no enabled, verified source is never polled, so
nothing would ever close its postings: they would stay open for ever. A scheduled run
ends them, but only after the employer has been listed in the digest on `WAIT_DAYS`
distinct UTC dates of finished scheduled runs since its last poll, and never more than
`LIMIT` postings in one run. Ending one is recorded in `no_route_event`; each listing
in the digest is one `no_route_notice` row. Both tables are created by `db.SCHEMA`.

This module holds the read side: who qualifies (`off_route`), how long each has been
waiting and whether it is due (`status`), the test for "ended by this rule"
(`ended_clause`), and the settings switch (`switched_on`). It also holds the two steps
of a run: the restore step (`restore`), which reopens what the rule still holds once a
route is back, and the end step (`close_out`), which ends the due employers and writes
the notices; the answer of a run whose rule raised (`failed`); and the answer a
rebuilt digest gives for a past run, read back from its events and notices (`for_run`).

The tables exist only once a writing open (`db.connect`) has run on the database: a
read-only reader can meet a database without them, so every reader here checks
`sqlite_master` first and answers empty.
"""
from __future__ import annotations

import re

# The noticed scheduled dates needed before an employer is due (ADR-0022).
WAIT_DAYS = 28

# The most postings one run may end, all or nothing.
# A constant, not a setting; see ADR-0022, "The limit".
LIMIT = 750

# The most ending batches `status` lists, the newest ones (the dashboard, the agent
# interface). A run's own report and its digest are not capped.
BATCHES_SHOWN = 50

# The keys of each answer, in order. The answers are built from these, and the tests
# assert against them.
#
# A row of `status()["pending"]`.
PENDING_KEYS = ("employer_id", "key", "display_name", "open_count", "anchor_run",
                "last_seen", "last_polled", "days", "due")
# A row of `status()["batches"]`: one per (run, employer) with `ended` events.
BATCH_KEYS = ("run_id", "employer_id", "display_name", "ended", "still_ended")
# `report["no_route"]`, the answer of the end step and of a rebuilt digest.
REPORT_KEYS = ("state", "ended", "restored", "pending", "held_total", "without_route",
               "limit", "wait_days", "failed_step", "error")
# A row of `report["no_route"]["ended"]`: one per employer ended in the run.
ENDED_KEYS = ("employer_id", "display_name", "count", "last_seen", "last_polled",
              "why", "triaged")
# A row of the restore step's answer. In `report["no_route"]["restored"]` each row
# carries one more key, `closed_again`.
RESTORED_KEYS = ("employer_id", "display_name", "restored", "why", "posting_ids")
# A row of `report["no_route"]["pending"]`: listed in the run and not ended.
REPORT_PENDING_KEYS = ("employer_id", "display_name", "open_count", "last_polled",
                       "d", "due")

# Who qualifies: exactly the employers `run.unwatched` returns. An enabled, verified
# source that fails, is silent, partial or refused keeps its employer out; so does
# a source removed from the watchlist file, which sync leaves enabled.
_QUALIFIES = """WHERE e.enabled = 1
  AND NOT EXISTS (SELECT 1 FROM source s
                  WHERE s.employer_id = e.id AND s.enabled = 1 AND s.verified_on IS NOT NULL)"""

# Where the wait starts: the employer's last poll by any of its sources, or, if none
# was ever polled, the last run that saw one of its postings. A disabled source gets
# no poll row, so a switch-off leaves the anchor at the last run before it, and any
# later poll moves the anchor and resets the count.
_ANCHOR = """SELECT coalesce(
  (SELECT max(sp.run_id) FROM source_poll sp JOIN source s ON s.id = sp.source_id
    WHERE s.employer_id = :e),
  (SELECT max(p.last_seen_run) FROM posting p WHERE p.employer_id = :e))"""

# The wait: distinct UTC dates (`started_at` is ISO UTC) of the employer's notices
# written by finished scheduled runs after the anchor and, when a run is given,
# before it. A run never sees its own notice, so a date adds at most 1, however many
# runs fall on it. The comparisons name `r.id`, which equals `n.run_id` through the
# join.
_COUNT_HEAD = """SELECT count(DISTINCT substr(r.started_at, 1, 10))
FROM no_route_notice n JOIN run r ON r.id = n.run_id
WHERE n.employer_id = :e
  AND r.id > :anchor
"""
_COUNT_BEFORE = "  AND r.id < :this_run\n"   # omitted when read between runs
_COUNT_TAIL = """  AND r.state = 'finished'
  AND r.trigger = 'schedule'"""

# `last_seen` and `last_polled` are the expressions of `run.unwatched`, so NOT
# WATCHED, TO BE ENDED, the dashboard and the agent interface never show two
# different dates for one employer.
_PENDING = f"""SELECT * FROM (
  SELECT e.id AS employer_id, e.key AS key, e.display_name AS display_name,
         (SELECT count(*) FROM posting p
           WHERE p.employer_id = e.id AND p.closed_run IS NULL) AS open_count,
         (SELECT substr(r.started_at, 1, 10) FROM run r
           WHERE r.id = (SELECT max(p.last_seen_run) FROM posting p
                          WHERE p.employer_id = e.id
                            AND p.closed_run IS NULL)) AS last_seen,
         (SELECT substr(max(r.started_at), 1, 10)
            FROM source_poll sp
            JOIN source s ON s.id = sp.source_id
            JOIN run r ON r.id = sp.run_id
           WHERE s.employer_id = e.id) AS last_polled
  FROM employer e
  {_QUALIFIES}
)
WHERE open_count > 0
ORDER BY display_name, employer_id"""


def _has_table(conn, name: str) -> bool:
    """Whether `name` exists: a read-only reader may meet a database without it."""
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (name,)).fetchone() is not None


def _dicts(cursor) -> list[dict]:
    """The rows of `cursor` as dictionaries, whatever the connection's row factory."""
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def off_route(conn) -> list[dict]:
    """The employers the rule applies to: enabled, with no enabled and verified source.

    The same set as `run.unwatched`, and never one `run.verified_sources` polls. Each
    row has `employer_id`, `key` and `display_name`, ordered by `display_name`.
    """
    return _dicts(conn.execute(
        f"""SELECT e.id AS employer_id, e.key AS key, e.display_name AS display_name
            FROM employer e
            {_QUALIFIES}
            ORDER BY e.display_name, e.id"""))


def ended_clause(conn, alias: str) -> str:
    """SQL true for a posting (table alias `alias`) that this rule still holds ended:
    the run that closed it is a run that ended it under this rule. A later closure by
    the ordinary rule, or a reopening, makes it false with no write of its own.

    The literal `0` when `no_route_event` does not exist.
    """
    if not _has_table(conn, "no_route_event"):
        return "0"
    return (f"EXISTS (SELECT 1 FROM no_route_event x WHERE x.posting_id = {alias}.id "
            f"AND x.kind = 'ended' AND x.run_id = {alias}.closed_run)")


def _anchor(conn, employer_id: int) -> int | None:
    return conn.execute(_ANCHOR, {"e": employer_id}).fetchone()[0]


def _days(conn, employer_id: int, anchor: int | None, run_id: int | None) -> int:
    """The noticed dates already behind `run_id` (all of them when `run_id` is None)."""
    sql = _COUNT_HEAD + (_COUNT_BEFORE if run_id is not None else "") + _COUNT_TAIL
    return conn.execute(sql, {"e": employer_id, "anchor": anchor,
                              "this_run": run_id}).fetchone()[0]


def _batches(conn) -> list[dict]:
    """One row per (run, employer) with `ended` events, newest run first, and only
    the `BATCHES_SHOWN` newest such rows. `still_ended` counts the postings this batch
    still holds: those whose `closed_run` is the batch's run. A posting restored and
    ended again by a later run counts in that later batch only."""
    return _dicts(conn.execute(
        """SELECT ev.run_id AS run_id, ev.employer_id AS employer_id,
                   e.display_name AS display_name, count(*) AS ended,
                   sum(CASE WHEN p.closed_run = ev.run_id THEN 1 ELSE 0 END)
                     AS still_ended
            FROM no_route_event ev
            JOIN employer e ON e.id = ev.employer_id
            JOIN posting p ON p.id = ev.posting_id
            WHERE ev.kind = 'ended'
            GROUP BY ev.run_id, ev.employer_id
            ORDER BY ev.run_id DESC, e.display_name, ev.employer_id
            LIMIT :shown""", {"shown": BATCHES_SHOWN}))


def status(conn, run_id: int | None = None) -> dict:
    """Every qualifying employer holding open postings, with its wait.

    `days` counts the noticed dates before `run_id` when it is given, and over every
    finished scheduled run when it is None (between runs: the dashboard, the agent
    interface). `due` is true once `days` reaches `WAIT_DAYS`. Also the totals:
    `due_total` (open postings of the due employers), `without_route` (open postings
    of every listed employer), `wait_days` and `limit`, and with `run_id=None` the
    ending `batches`, at most `BATCHES_SHOWN` of them, the newest.

    With the tables absent, nothing is pending and nothing was ever ended.
    """
    pending = []
    batches = []
    if _has_table(conn, "no_route_notice") and _has_table(conn, "no_route_event"):
        for row in _dicts(conn.execute(_PENDING)):
            anchor = _anchor(conn, row["employer_id"])
            days = _days(conn, row["employer_id"], anchor, run_id)
            values = {**row, "anchor_run": anchor, "days": days,
                      "due": days >= WAIT_DAYS}
            pending.append({key: values[key] for key in PENDING_KEYS})
        if run_id is None:
            batches = [{key: row[key] for key in BATCH_KEYS} for row in _batches(conn)]
    return {
        "pending": pending,
        "batches": batches,
        "due_total": sum(r["open_count"] for r in pending if r["due"]),
        "without_route": sum(r["open_count"] for r in pending),
        "wait_days": WAIT_DAYS,
        "limit": LIMIT,
    }


# The employers the run polls: those with a source that `run.verified_sources` reads,
# by the same condition. Stated here rather than imported, because `run` imports this
# module.
_POLLING_SELECTION = """p.employer_id IN (
  SELECT s.employer_id FROM source s JOIN employer e ON e.id = s.employer_id
  WHERE s.enabled = 1 AND e.enabled = 1 AND s.verified_on IS NOT NULL
)"""


def restore(conn, run_id: int, everything: bool) -> list[dict]:
    """The restore step, run before the polls of every run: reopen the postings this
    rule still holds ended, for the employers back in the polling selection, or, with
    `everything` (the switch off), for every employer.

    Each reopened posting gets one `restored` event of run `run_id`, with `why`
    'route back' or 'rule switched off'; then `_reopen` clears its `closed_run`, and
    one commit at the end makes both stand. Nothing is committed before that commit,
    so a caller that rolls back after an error undoes everything the step began. An
    error is not caught here. `first_seen_run` and `last_seen_run` are kept.

    Returns one row per employer with at least one reopened posting (keys
    `RESTORED_KEYS`), ordered by `display_name`, with `posting_ids` in id order. With
    nothing to reopen it answers [] and writes nothing; so it does without
    `no_route_event`, where `ended_clause` holds no posting.
    """
    selection = "1 = 1" if everything else _POLLING_SELECTION
    held = _dicts(conn.execute(
        f"""SELECT p.id AS posting_id, p.employer_id AS employer_id,
                   e.display_name AS display_name
            FROM posting p JOIN employer e ON e.id = p.employer_id
            WHERE {ended_clause(conn, "p")}
              AND {selection}
            ORDER BY e.display_name, p.employer_id, p.id"""))
    if not held:
        return []
    why = "rule switched off" if everything else "route back"
    conn.executemany(
        """INSERT INTO no_route_event (run_id, posting_id, employer_id, kind, why)
           VALUES (?, ?, ?, 'restored', ?)""",
        [(run_id, row["posting_id"], row["employer_id"], why) for row in held])
    _reopen(conn, [row["posting_id"] for row in held])
    conn.commit()
    answer: dict[int, dict] = {}
    for row in held:
        values = answer.setdefault(row["employer_id"], {
            "employer_id": row["employer_id"], "display_name": row["display_name"],
            "restored": 0, "why": why, "posting_ids": []})
        values["restored"] += 1
        values["posting_ids"].append(row["posting_id"])
    return [{key: values[key] for key in RESTORED_KEYS} for values in answer.values()]


def _reopen(conn, posting_ids: list[int]) -> None:
    """Clear `closed_run` on `posting_ids`; no commit. A seam of its own, so that a
    test can make the restore step fail half way."""
    conn.executemany("UPDATE posting SET closed_run = NULL WHERE id = ?",
                     [(posting_id,) for posting_id in posting_ids])


def switched_on(config) -> bool:
    """The switch in the settings (ADR-0022), read strictly: `no_route` absent or null
    is on; a bare boolean (`no_route: false`) is the switch itself; a mapping is on
    unless its `enabled` says otherwise, and `enabled` must then be a boolean. 0 and 1
    are not booleans here.

    Any other value raises ValueError, which the run reports as the rule failed at
    the restore step (nothing ended, nothing restored) and the dashboard shows.
    """
    value = (config.settings or {}).get("no_route")
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    if not isinstance(value, dict):
        raise ValueError("'no_route' must be a mapping, or true or false")
    enabled = value.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("'no_route.enabled' must be true or false")
    return enabled


# The one cause an `ended` event records: disabled employers are not this rule's case,
# so "employer switched off", which the table's comment also names, is never written.
_WHY_ENDED = "no enabled and verified source"

# The open postings of one employer: those the end step ends.
_OPEN_POSTINGS = ("SELECT id FROM posting WHERE employer_id = :e AND closed_run IS NULL"
                  " ORDER BY id")

# The states in which the end step writes: notices in both, endings in `acted` only.
_WRITING = ("held", "acted")


def close_out(conn, run_id: int, restored: list[dict], act: bool, defer: bool) -> dict:
    """The end step, run after the polls and `close_missing`: decide the run's state,
    end the open postings of the due employers, write the notices. Answers
    `report["no_route"]` (keys `REPORT_KEYS`).

    `act` is the switch and `defer` is true when the run's digest will not be sent
    (fully seeded, nothing new). The trigger is read from the run row. The first state
    that applies is the run's: `off` (the switch is off), `not_scheduled` (a manual or
    web run), `deferred`, `held` (the open postings of all due employers together are
    more than `LIMIT`: all or nothing), else `acted`. Only `acted` ends postings; only
    `held` and `acted` write notices, one per listed employer still holding open
    postings after the endings, so none for an employer ended here.

    Each ended posting gets one `ended` event (`anchor_run` the anchor, `run_days` the
    count), then `closed_run = run_id`; then `_write_notices`; then one commit. Nothing
    is committed before it, and an error is not caught here: the caller rolls back. A
    state that writes nothing opens no transaction.

    `restored` is the restore step's answer of this run; each row comes back with
    `closed_again`, how many of its postings this run closed again. The pending rows
    are the listed employers not ended, with `d`, the number the digest shows: the
    count, plus 1 when the run writes a notice on a date not yet counted, at most
    `WAIT_DAYS`. In state `off` nothing is listed and `without_route` is None.
    """
    trigger, today = conn.execute(
        "SELECT trigger, substr(started_at, 1, 10) FROM run WHERE id = ?",
        (run_id,)).fetchone()
    values = {"state": "off", "ended": [],
              "restored": _closed_again(conn, run_id, restored), "pending": [],
              "held_total": 0, "without_route": None, "limit": LIMIT,
              "wait_days": WAIT_DAYS, "failed_step": None, "error": None}
    if act:
        info = status(conn, run_id)
        due_total = info["due_total"]
        if trigger != "schedule":
            state = "not_scheduled"
        elif defer:
            state = "deferred"
        elif due_total > LIMIT:
            state = "held"
        else:
            state = "acted"
        ending = state == "acted"
        rest = [row for row in info["pending"] if not (ending and row["due"])]
        pending = []
        for row in rest:
            d = row["days"]
            if state in _WRITING and not _dated(conn, row, run_id, today):
                d += 1
            values_row = {**row, "d": min(d, WAIT_DAYS)}
            pending.append({key: values_row[key] for key in REPORT_PENDING_KEYS})
        if ending:
            values["ended"] = [_end(conn, run_id, row)
                               for row in info["pending"] if row["due"]]
        if state in _WRITING:
            _write_notices(conn, run_id, rest)
            conn.commit()
        values.update(state=state, pending=pending, without_route=info["without_route"],
                      held_total=due_total if state == "held" else 0)
    return {key: values[key] for key in REPORT_KEYS}


def _closed_again(conn, run_id: int, restored: list[dict]) -> list[dict]:
    """The restored rows, each with `closed_again`: how many of its postings carry
    `closed_run = run_id`."""
    closed = {r[0] for r in conn.execute("SELECT id FROM posting WHERE closed_run = ?",
                                         (run_id,))}
    return [{**{key: row[key] for key in RESTORED_KEYS},
             "closed_again": sum(1 for posting_id in row["posting_ids"]
                                 if posting_id in closed)}
            for row in restored]


def _dated(conn, row: dict, run_id: int, today: str) -> bool:
    """Whether the dates counted before `run_id` for the employer of `row` already
    include `today`."""
    sql = (_COUNT_HEAD + _COUNT_BEFORE + _COUNT_TAIL
           + "\n  AND substr(r.started_at, 1, 10) = :today")
    return conn.execute(sql, {"e": row["employer_id"], "anchor": row["anchor_run"],
                              "this_run": run_id, "today": today}).fetchone()[0] > 0


def _end(conn, run_id: int, row: dict) -> dict:
    """End the open postings of the due employer of `row` (a `status` pending row): one
    `ended` event each, then `closed_run = run_id`. No commit. Answers its `ended` row,
    the triaged postings named in id order."""
    employer_id = row["employer_id"]
    posting_ids = [r[0] for r in conn.execute(_OPEN_POSTINGS, {"e": employer_id})]
    chosen = set(posting_ids)
    triaged = [{"title": title, "state": state} for posting_id, title, state in
               conn.execute("""SELECT p.id, p.title, t.state
                               FROM triage t JOIN posting p ON p.id = t.posting_id
                               WHERE p.employer_id = ? ORDER BY p.id""", (employer_id,))
               if posting_id in chosen]
    conn.executemany(
        """INSERT INTO no_route_event (run_id, posting_id, employer_id, kind, why,
                                       anchor_run, run_days)
           VALUES (?, ?, ?, 'ended', ?, ?, ?)""",
        [(run_id, posting_id, employer_id, _WHY_ENDED, row["anchor_run"], row["days"])
         for posting_id in posting_ids])
    conn.execute("UPDATE posting SET closed_run = ?"
                 " WHERE employer_id = ? AND closed_run IS NULL",
                 (run_id, employer_id))
    values = {"employer_id": employer_id, "display_name": row["display_name"],
              "count": len(posting_ids), "last_seen": row["last_seen"],
              "last_polled": row["last_polled"], "why": _WHY_ENDED, "triaged": triaged}
    return {key: values[key] for key in ENDED_KEYS}


def _write_notices(conn, run_id: int, rows: list[dict]) -> None:
    """One `no_route_notice` of run `run_id` per `status` pending row in `rows`, with
    its anchor and open count; no commit. A seam of its own, so that a test can make
    the end step fail after the endings."""
    conn.executemany(
        """INSERT INTO no_route_notice (run_id, employer_id, anchor_run, open_count)
           VALUES (?, ?, ?, ?)""",
        [(run_id, row["employer_id"], row["anchor_run"], row["open_count"])
         for row in rows])


def failed(step: str, exc: BaseException, restored: list[dict]) -> dict:
    """`report["no_route"]` of a run whose rule raised at `step` ('restore' or 'end'):
    nothing ended or pending, the restore step's rows (if it completed) with
    `closed_again` unknown, and the error, on one line: every run of whitespace in the
    message is one space, so that a message of several lines cannot split the
    digest's failure line. A plain dictionary that queries nothing, so that it cannot
    raise in its turn."""
    return {"state": "failed", "ended": [],
            "restored": [{**row, "closed_again": None} for row in restored],
            "pending": [], "held_total": 0, "without_route": None, "limit": LIMIT,
            "wait_days": WAIT_DAYS, "failed_step": step,
            "error": type(exc).__name__ + ": " + re.sub(r"\s+", " ", str(exc))}


# The events of one run and one kind, one row per posting, grouped by `for_run`.
# Both steps insert a run's events in posting-id order within each employer: the
# restore step reads the held postings ordered by employer and then by id, and `_end`
# reads the open postings of each employer ordered by id. The posting id at the end
# of the ordering below only makes that order explicit.
_EVENTS_OF_RUN = """SELECT ev.employer_id AS employer_id, e.display_name AS display_name,
       ev.posting_id AS posting_id, ev.why AS why
FROM no_route_event ev JOIN employer e ON e.id = ev.employer_id
WHERE ev.run_id = :run
  AND ev.kind = :kind
ORDER BY e.display_name, ev.employer_id, ev.posting_id"""

# The notices of one run: the employers it listed in TO BE ENDED.
_NOTICES_OF_RUN = """SELECT n.employer_id AS employer_id, e.display_name AS display_name,
       n.open_count AS open_count, n.anchor_run AS anchor_run
FROM no_route_notice n JOIN employer e ON e.id = n.employer_id
WHERE n.run_id = :run
ORDER BY e.display_name, n.employer_id"""

# `last_polled` of an employer as it stood at the end of a run: a later poll is not
# counted. Bound to (employer id, run id).
_LAST_POLLED_BY = """SELECT max(substr(r.started_at, 1, 10))
FROM source_poll sp JOIN source s ON s.id = sp.source_id JOIN run r ON r.id = sp.run_id
WHERE s.employer_id = ?
  AND sp.run_id <= ?"""


def for_run(conn, run_id: int) -> dict:
    """`report["no_route"]` of run `run_id`, for its rebuilt digest (keys `REPORT_KEYS`).

    `ended` and `restored` are grouped from the run's events and `pending` from the
    run's notices, each in the order `close_out` gives. `last_seen` and `last_polled`
    are read as they stood at the end of that run: the latest sighting (or
    `last_seen_run`) of the ended postings and the latest poll, both no later than
    the run. `triaged` and `closed_again` are read as the rows stand now.

    The `d` of a pending row counts from the anchor stored on that run's own notice,
    never from the employer's anchor now: a later poll moves the anchor past the
    notices, and counting from it would give 0. A notice whose count before the run
    had reached `WAIT_DAYS` can exist only in a held run (in any other run a due
    employer is ended and gets no notice), so the state is `held` when there is one,
    else `rebuilt`. `without_route`, read before the endings, is not stored: always
    None. With the tables absent, or no rows for the run, the lists are empty.
    """
    values = {"state": "rebuilt", "ended": [], "restored": [], "pending": [], "held_total": 0,
              "without_route": None, "limit": LIMIT, "wait_days": WAIT_DAYS,
              "failed_step": None, "error": None}
    if not (_has_table(conn, "no_route_event") and _has_table(conn, "no_route_notice")):
        return {key: values[key] for key in REPORT_KEYS}
    today = conn.execute("SELECT (SELECT substr(started_at, 1, 10) FROM run WHERE id = ?)",
                         (run_id,)).fetchone()[0]
    values["ended"] = [_ended_of_run(conn, run_id, row)
                       for row in _events_of_run(conn, run_id, "ended")]
    restored = [{"employer_id": row["employer_id"], "display_name": row["display_name"],
                 "restored": len(row["posting_ids"]), "why": row["why"],
                 "posting_ids": row["posting_ids"]}
                for row in _events_of_run(conn, run_id, "restored")]
    values["restored"] = _closed_again(conn, run_id, restored)
    pending = []
    for notice in _dicts(conn.execute(_NOTICES_OF_RUN, {"run": run_id})):
        anchor = notice["anchor_run"]   # that run's own anchor, never the current one
        before = _days(conn, notice["employer_id"], anchor, run_id)
        dated = _dated(conn, {"employer_id": notice["employer_id"], "anchor_run": anchor},
                       run_id, today)
        row = {**notice, "d": min(before + (0 if dated else 1), WAIT_DAYS),
               "due": before >= WAIT_DAYS,
               "last_polled": _last_polled_by(conn, notice["employer_id"], run_id)}
        pending.append({key: row[key] for key in REPORT_PENDING_KEYS})
    values["pending"] = pending
    if any(row["due"] for row in pending):
        values.update(state="held",
                      held_total=sum(row["open_count"] for row in pending if row["due"]))
    return {key: values[key] for key in REPORT_KEYS}


def _events_of_run(conn, run_id: int, kind: str) -> list[dict]:
    """The `kind` events of run `run_id`, one row per employer in name order:
    `employer_id`, `display_name`, `why` and `posting_ids` in id order."""
    grouped: dict[int, dict] = {}
    for event in _dicts(conn.execute(_EVENTS_OF_RUN, {"run": run_id, "kind": kind})):
        row = grouped.setdefault(event["employer_id"], {
            "employer_id": event["employer_id"], "display_name": event["display_name"],
            "why": event["why"], "posting_ids": []})
        row["posting_ids"].append(event["posting_id"])
    return list(grouped.values())


def _last_polled_by(conn, employer_id: int, run_id: int) -> str | None:
    return conn.execute(_LAST_POLLED_BY, (employer_id, run_id)).fetchone()[0]


def _ended_of_run(conn, run_id: int, row: dict) -> dict:
    """The `ended` row of one employer ended in run `run_id`, from its grouped events."""
    ids = row["posting_ids"]
    marks = ", ".join("?" * len(ids))
    # The latest run no later than this one that saw one of these postings: the last
    # sighting, or `last_seen_run` for a posting that has none (a later sighting has
    # moved `last_seen_run` past this run, but the sighting rows stay).
    # An employer ended in a run has no poll and no sighting in that same run: it is
    # ended only after `WAIT_DAYS` noticed dates since its last poll, and a run never
    # counts its own notice. So the bound on the sighting's run could as well be
    # strict: no sighting of that run exists for it to include.
    last_seen = conn.execute(
        f"""SELECT substr(r.started_at, 1, 10) FROM run r WHERE r.id = (
              SELECT max(seen) FROM (
                SELECT g.run_id AS seen FROM sighting g
                 WHERE g.posting_id IN ({marks}) AND g.run_id <= ?
                UNION ALL
                SELECT p.last_seen_run FROM posting p
                 WHERE p.id IN ({marks}) AND p.last_seen_run <= ?))""",
        (*ids, run_id, *ids, run_id)).fetchone()
    triaged = [{"title": title, "state": state} for title, state in conn.execute(
        f"""SELECT p.title, t.state FROM triage t JOIN posting p ON p.id = t.posting_id
            WHERE t.posting_id IN ({marks}) ORDER BY p.id""", ids)]
    values = {**row, "count": len(ids), "last_seen": last_seen[0] if last_seen else None,
              "last_polled": _last_polled_by(conn, row["employer_id"], run_id),
              "triaged": triaged}
    return {key: values[key] for key in ENDED_KEYS}
