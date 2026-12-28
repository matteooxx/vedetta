"""What happens to a digest once a run has produced one.

This exists because the logic lived only in the command line. A run started from
the interface recorded its postings and queued nothing, so the novelty was spent
without anybody being told: press the button, 117 postings are seen for the first
time, and the scheduled run at 05:00 finds nothing new because they are already
known. Those 117 were never going to reach an inbox.

A silent loss, in the one project built to make silence impossible - and it got in
through the newest code path rather than through any of the adapters. Both callers
now go through this function, so the two cannot drift apart again.
"""
from __future__ import annotations

from dataclasses import dataclass

from .. import run as run_mod
from ..labels.engine import now_iso
from . import mail, outbox, render

NOT_KEPT = " The text could not be kept."
NOT_STAMPED = " The delivery time could not be kept."


@dataclass
class Outcome:
    """What was done with the digest, for the caller to report in its own voice."""
    action: str          # skipped | queued | sent | unsendable
    detail: str
    subject: str
    body: str


def compose(report: dict, config) -> tuple[str, str]:
    subject = render.subject(report, config.digest.get("subject_prefix", "Vedetta"))
    return subject, render.render_text(report, config)


def dispatch(conn, config, report: dict) -> Outcome:
    """Queue or send the digest for a finished run.

    A run where every source was being seeded has no news in it, so nothing goes
    out: that would mail somebody their own back catalogue. Every other run produces
    a digest, including a quiet one, because a missing email has to keep meaning
    that something is wrong. `report["seeding"]` is settled after the polls
    (`run._execute_in`): a source whose first poll failed or recorded nothing has
    seeded nothing, so a run with one is not a seeding run and its digest goes out.

    The text is kept in `digest_text` after the delivery step on every path, so a
    row never claims what did not happen, and a write that fails only adds a
    sentence to the outcome's detail: keeping the text never stops a digest.
    """
    subject, body = compose(report, config)
    run_id = report["run_id"]
    rebuilt = bool(report.get("rebuilt"))

    if report["seeding"] and not report["new"]:
        outcome = Outcome("skipped", "every source was seeded on this run: "
                                     "nothing sent, by design", subject, body)
        _keep(conn, outcome, run_id, rebuilt)
        return outcome

    if config.transport == "host":
        # Handed to the host rather than sent from here: the machine already has a
        # working mail configuration, so this application holds no credential of its
        # own. The scheduled runner delivers it and records the delivery, which also
        # means a delivery that fails is retried rather than lost.
        path = outbox.write(config.db_path, report["run_id"], subject, body)
        outcome = Outcome("queued", f"digest queued for the host transport: {path}",
                          subject, body)
        _keep(conn, outcome, run_id, rebuilt)
        return outcome

    try:
        result = mail.send(subject, body, config.digest)
    except mail.MailNotConfigured as exc:
        # Queued rather than only printed. An undelivered digest has to survive
        # somewhere a person can find it, and `vedetta outbox` is that place.
        path = outbox.write(config.db_path, report["run_id"], subject, body)
        outcome = Outcome("unsendable", f"mail not configured ({exc}); queued "
                                        f"instead: {path}", subject, body)
        _keep(conn, outcome, run_id, rebuilt)
        return outcome
    outcome = Outcome("sent", result, subject, body)
    row_id = _keep(conn, outcome, run_id, rebuilt)
    run_mod.mark_digest_sent(conn, report["run_id"])
    # After the delivery record, never before it: a failing stamp must not leave a
    # sent digest counted as never reported.
    if row_id is not None:
        try:
            stamp_sent(conn, row_id)
        except Exception:  # the kept text's delivery time only
            _discard_own_write(conn)
            outcome.detail += NOT_STAMPED
    return outcome


def _keep(conn, outcome: Outcome, run_id: int, rebuilt: bool) -> int | None:
    """Keep the outcome's text; on failure say so in its detail and return None.

    Every caller reaches `dispatch` with nothing uncommitted on the connection
    (tests/test_digest_text.py checks the three of them), so the rollback below
    discards only the failed row and releases the write lock it may hold.
    """
    try:
        return keep_text(conn, run_id, outcome.action, rebuilt,
                         outcome.subject, outcome.body)
    except Exception:  # the kept text only: the delivery step has already happened
        _discard_own_write(conn)
        outcome.detail += NOT_KEPT
        return None


def _discard_own_write(conn) -> None:
    try:
        conn.rollback()
    except Exception:  # nothing more can be done for the kept text here
        pass


# The SQL of `digest_text`, in one place: `dispatch`, `vedetta outbox --sent`,
# `vedetta digest --as-sent` and the run page all go through these.

def keep_text(conn, run_id: int, action: str, rebuilt: bool, subject: str,
              body: str) -> int:
    """Insert one kept text, with no delivery time, and commit it. Returns its id."""
    cur = conn.execute(
        "INSERT INTO digest_text (run_id, composed_at, action, rebuilt, subject, body) "
        "VALUES (?,?,?,?,?,?)",
        (run_id, now_iso(), action, int(rebuilt), subject, body))
    conn.commit()
    return cur.lastrowid


def stamp_sent(conn, row_id: int) -> None:
    """Record now as the delivery time of the kept text `row_id`, and commit."""
    conn.execute("UPDATE digest_text SET sent_at = ? WHERE id = ?", (now_iso(), row_id))
    conn.commit()


def stamp_delivered(conn, run_id: int) -> int | None:
    """Stamp the text the host delivered for run `run_id`: the latest one queued for
    it, by the host transport or because mail was not configured. A skipped or a
    sent text is never stamped here. Returns the id stamped, or None when no such
    text is kept."""
    row = conn.execute(
        "SELECT id FROM digest_text WHERE run_id = ? "
        "AND action IN ('queued', 'unsendable') ORDER BY id DESC LIMIT 1",
        (run_id,)).fetchone()
    if row is None:
        return None
    stamp_sent(conn, row[0])
    return row[0]


def latest_kept(conn, run_id: int) -> dict | None:
    """The kept text to show for run `run_id`: the latest one that was not skipped,
    or, when every one was, the latest of them. None when none is kept."""
    row = conn.execute(
        "SELECT id, run_id, composed_at, action, rebuilt, subject, body, sent_at "
        "FROM digest_text WHERE run_id = ? "
        "ORDER BY action = 'skipped', id DESC LIMIT 1", (run_id,)).fetchone()
    if row is None:
        return None
    return dict(zip(("id", "run_id", "composed_at", "action", "rebuilt", "subject",
                     "body", "sent_at"), tuple(row)))


def count_kept(conn, run_id: int) -> int:
    """How many texts are kept for run `run_id`."""
    return conn.execute("SELECT count(*) FROM digest_text WHERE run_id = ?",
                        (run_id,)).fetchone()[0]
