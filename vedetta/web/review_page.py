"""The review's own page: `/ai-review`, its three buttons, and the two hooks through
which the rest of the interface mentions it (the navigation link and the dashboard
line).

**Off is decided by a `stat`, before anything else** (ADR-0018, A7). `offered` asks
whether `config/review.yaml` exists, with `pathlib` and no import of the review; only
when it does are its settings loaded. A review that is off - no file, or a file that
is not enabled and has no problems to report - has no pieces at all: every route here
answers Flask's plain `abort(404)` before any import of the review, any database open
and any template render, and the two hooks add nothing to the pages around them, so
an installation that never switches the review on gets main's pages byte for byte.
`review.example.yaml` never counts: with no `review.yaml` the review is off.

**Nothing of `vedetta.review` is imported at module level, and that is the whole
shape of this file.** `web/app.py` imports this module and `app = create_app()` runs
at import (the last line of that file), so one top-level `from ..review import worker`
here would make `/postings` and `/health` stop answering on an installation where the
review package is broken or half-deployed - guarantee G10, and the reason the review
is a separate package at all. The routes import what they need inside themselves,
after the gate, and an import that fails degrades the page to one sentence instead
of a 500.

**Nothing here creates the database.** Every route asks `have_database` - the
interface's own, passed in by `create_app` - before its first connection, and with
no database says so and opens nothing.

**Two connections, and they are not interchangeable.** `store.connect` installs an
authorizer that refuses a write to anything but the three review tables *per
connection*, so the review is read through its own connection and everything else -
the posting list, the triage states, `facets.total` - through the plain one. Reading
the postings through the review's connection would work today and raise
`not authorized` the day something on this page writes triage; writing triage through
it raises now.

**What this page may not do**, because the reader already depends on the pages it
sits beside:

* no cap, no filter, no collapse. Within each group the order is `p.id DESC`, the
  workable list's own order, and there is no `LIMIT`: `facets.page` caps at 200 and
  this page must not, because a posting folded out of view behind a visible number is
  a fold and a posting dropped without one is the failure this project exists to
  prevent;
* an unreviewed or a failed posting is **never** shown as not recommended - the
  groups are built from `store._population`'s own partition, not from the absence of
  a score;
* no score without its marks, and **no accuracy claim of any kind**. Nothing here is
  validated against the reader's judgement and the page says so in words;
* no triage and no bulk action. `queue`, `unqueue` and `retry` - one posting at a
  time - are the only writes.

**The score is recomputed from the stored `asked` snapshot, never from the live
file.** `verdict.verdict(asked["criteria"], marks, asked["recommend_at"])`: an edit to
`review.yaml` must not change what a stored review says, and the snapshot is the only
thing that makes a review reproducible a year later.

**The current review of a posting is `store.current`** - the latest `ok` row whose
`uncut_hash` is the posting's own. `store.latest_ok` is a different question and its
row is shown **only** with the "the text changed since this review" tag; showing it
plainly is precisely the defect `current` exists to prevent.

**Four private names of the review are used on purpose**, as `cli.py` documents for
its own: `store._population`, `store._refusal`, `worker._queued` and `worker._now`.
The alternative is worse in each case. `_population` is the walk `store.coverage`
counts, so taking the groups from it makes the accounting line balance *by
construction* rather than by two implementations agreeing; `_refusal` is
`store.retry_refusal`'s rule asked of one of those records, so the page decides where
"Try again" appears from the same pass and by the same rule `store.retry` enforces;
`_queued` is what a worker could really take next, read **before** `unqueue` and never
after, because asked afterwards it answers 0 every time; and `_now` is the review's
one clock. A second definition of any of them is a second answer to one question.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

from flask import Blueprint, abort, flash, redirect, render_template, url_for

from .. import db as db_mod
from .. import facets
from .. import triage as triage_mod

# The file that switches the review on. Its existence is the first question every
# piece of the review asks, with a `stat` (see `offered`).
REVIEW_FILE = "review.yaml"

# "Queue 25 older". There is deliberately no "all": a batch of twenty-five is most of
# an hour of model calls, and N is explicit everywhere in this feature.
QUEUE_BATCH = 25

# What the page and the dashboard line say while `review.yaml` enables the review and
# this process has no live worker thread: the file was switched on, or repaired, after
# the interface started, or the thread has stopped. The worker is started only at
# start-up (ADR-0018, A7), so the sentence says what to do about it.
NO_WORKER = ("The AI review is enabled, but no worker is running in this interface. "
             "The worker starts only when the interface starts, so a review switched "
             "on or repaired since then takes effect at the next restart of the "
             "interface; until then nothing is reviewed automatically and queued "
             "rows wait.")

# The group for a review that recommended a posting **without checking a single one of
# its own claims against the advert**. Written once and read in three places - `GROUPS`
# below, `collect`'s choice of group and `_disagreements` - because the third is a
# coupling a new group breaks silently: the disagreement list reads the verdict, not
# the group, and a posting here is still one the model recommended.
#
# `verdict.recommended` is `not (against and (must_against or below))` and `against` is
# built from marks that are **verified** `not_met`, so a review with nothing verified
# can only be recommended, whatever its score. That is frozen G6 arithmetic and this
# page prints it faithfully; what this group changes is only how far away a reader can
# see the distinction. Measured: with no mark verified every mark is valued as a
# silence, so the score is exactly 50 of a ceiling of 100 - the figure a reader is most
# likely to mistake for a middling opinion about the job.
RECOMMENDED_UNCHECKED = "recommended-unchecked"

# The groups, in the order the page prints them, with the sentence each one needs.
# Recommended and Not recommended come first and are rendered by the same macro with
# the same styling: the page must not make one of them easier to read than the other.
GROUPS = (
    ("recommended", "Recommended",
     "A review of the words stored now, which did not find a verified reason "
     "against, and which checked at least one of its own claims against the advert. "
     "It is not a judgement that you would want this job."),
    (RECOMMENDED_UNCHECKED, "Recommended, and nothing was checked",
     "The model recommended these without checking a single one of its own claims "
     "against the advert: not one mark is tied to words that were found in the text "
     "it was sent, so every mark is valued as a silence. The arithmetic is the one "
     "above and is not weakened here - a recommendation does not look at how much "
     "was verified - and these are postings it recommended, so they are in the "
     "disagreement list above like any other. Read them as an unchecked opinion."),
    ("not-recommended", "Not recommended",
     "A review of the words stored now, which found at least one criterion it could "
     "quote the advert against. Read the quotes: they prove the words are there, "
     "never that they justify the mark."),
    ("stale", "Reviewed, then the text changed",
     "The advert's stored words are not the words these reviews were made of, so "
     "each one is shown with that said. They are deliberately not grouped with the "
     "reviews above. One that has failed three times since that review is retired: "
     "its card says so, and Try again asks for it once more."),
    ("failed", "Tried and failed",
     "Three attempts on these postings ended in a failure of the posting - an "
     "unreadable reply, a cut-off answer, a timeout. They carry no score and are "
     "not an opinion about the job. Each is retired: neither the automatic review "
     "nor Queue picks it again. Try again, beside each one that is not already in "
     "the queue, asks once more for that posting alone."),
    ("waiting", "Not reviewed yet",
     "No review and nothing spent, the ones already in the queue included - a queued "
     "row has been asked for and not answered, so it counts here. The thread works "
     "them a few at a time."),
    ("unreadable", "Stored, but the arithmetic could not be recomputed",
     "These rows are `ok` and their snapshot or their marks cannot be added up, so "
     "no score is shown and none is guessed. The reason is printed under each one."),
)

# What the three input bases mean, in words rather than as a stored token.
BASIS_WORDS = {
    "full-text": "the advert's stored text, with its title and location",
    "title-fallback": "the title and location only - the stored text was the title "
                      "again, so there was no advert to read",
    "title-only": "the title and location only - no text was stored for this posting",
}


def configured(config_dir) -> bool:
    """Whether `config/review.yaml` exists. A `stat`, and nothing of the review is
    imported to ask it.

    The first question of every piece of the review - each route, the two hooks and
    the worker's start - so that an installation with no `review.yaml` never imports
    `vedetta.review` at all (ADR-0018, A7). The example beside it is not asked about.
    """
    return (Path(config_dir) / REVIEW_FILE).exists()


def offered(config_dir):
    """The review's loaded settings when its pieces are offered; None when it is off.

    Off is no `review.yaml` - answered by `configured`, before any import - or a file
    that is neither enabled nor has problems to report. Offered is a file that
    enables the review, or one with problems: a review that cannot say whether it is
    on must not become invisible, because the file with the mistake in it is what the
    reader needs to reach.

    A file that exists has to be loaded to say that it is off, so from here on the
    review's `settings` is imported. If the package cannot be imported this raises,
    and each caller says what it does about that.
    """
    if not configured(config_dir):
        return None
    from ..review import settings as review_settings
    loaded = review_settings.load(config_dir)
    return loaded if (loaded.enabled or loaded.problems) else None


# The worker thread the interface's entry point started (`web/__main__.py`), or None.
# Kept so that the page can tell "enabled" from "enabled and actually working": the
# thread is started only at start-up and stops for good when it finds the review off.
_worker = None


def remember_worker(thread) -> None:
    """Record the thread `worker.start` returned, None included."""
    global _worker
    _worker = thread


def worker_running() -> bool:
    """Whether this process has a live review worker thread."""
    return _worker is not None and _worker.is_alive()


NO_DATABASE = ("there is no database yet, or the file is empty - so there is nothing "
               "to read and nothing was created. On an installation whose volume is "
               "not mounted this is the honest answer; /health reports the database "
               "itself.")


def _error_is_current(cycle, error_at) -> bool:
    """Whether the worker's last recorded error is still the **current** state.

    **Two different questions.** `ERROR_KEY` is never cleared, by the worker's design
    (`worker.loop`), so that a stranding that happened once is not invisible five
    seconds later. Reading "an error is recorded" as "the review is failing now"
    would therefore print a permanent red banner after one transient failure - and a
    banner that can never go away tells a reader nothing.

    So: the error is **current** when no cycle has completed since it. The worker
    writes `CYCLE_KEY` at the end of a cycle that worked and `ERROR_AT_KEY` at the
    moment one failed, so a later cycle stamp is proof that the thread recovered.
    The error is still reported either way - it is never erased - but only a current
    one is shown as the state now.

    Unknown counts as current: a missing or unparseable stamp is reported loudly
    rather than quietly forgiven.
    """
    if not error_at:
        return True
    if not cycle:
        return True
    try:
        last = datetime.fromisoformat(str(cycle))
        failed = datetime.fromisoformat(str(error_at))
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    if failed.tzinfo is None:
        failed = failed.replace(tzinfo=timezone.utc)
    return not last > failed


def _decimal(value) -> str:
    """A `Fraction` as a decimal a reader can check, and never a rounded lie.

    Exact when the value is exact to one place, otherwise prefixed with `~`. The
    arithmetic on this page is meant to be followed by hand, so a figure that has
    been rounded must say so.
    """
    if value.denominator == 1:
        return str(value.numerator)
    if (value * 10).denominator == 1:
        return f"{float(value):.1f}"
    return f"~{float(value):.1f}"


def _marks_view(found, stored) -> list[dict]:
    """Each mark of a `Verdict`, with the advert's own words beside it.

    `found` is `Verdict.marks` - the arithmetic - and `stored` is the row's own marks
    JSON, which is where the quote and the model's sentence live. Matched by folded
    id, the way `verdict()` matches them, so a criterion written `Remote` in the file
    and `remote` by the model is one mark here too.
    """
    by_folded = {}
    for key, entry in (stored or {}).items():
        if isinstance(key, str) and isinstance(entry, dict):
            by_folded[key.strip().casefold()] = entry
    out = []
    for mark in found:
        entry = by_folded.get(mark.id.strip().casefold(), {})
        quote = entry.get("quote")
        why = entry.get("why")
        out.append({
            "id": mark.id,
            "weight": _decimal(mark.weight),
            "must": mark.must,
            "given": mark.given,
            "state": mark.state,
            "verified": mark.verified,
            # `unsupported` is the state only the code produces: the model quoted
            # something and the quotation was not in the bytes it was sent, so the
            # mark is valued as a silence. The word is printed instead of the quote.
            "unsupported": mark.state == "unsupported",
            "quote": quote if isinstance(quote, str) and quote.strip() else "",
            "why": why if isinstance(why, str) and why.strip() else "",
            "points": _decimal(mark.weight * mark.value),
            "best_points": _decimal(mark.weight * mark.best),
        })
    return out


def _review_view(verdict_mod, row, *, stale: bool) -> dict:
    """One stored `ok` row as the page prints it: the arithmetic, and where it came
    from.

    The score comes from the row's `asked` snapshot and from nothing else. A row whose
    snapshot or marks cannot be added up is returned with `error` set and **no score
    at all**: a guess here would be a judgement of a posting that nobody made.
    """
    view = {"row": row, "stale": stale, "error": None, "verdict": None, "marks": [],
            "basis_words": BASIS_WORDS.get(row.get("input_basis") or "",
                                           "an input basis this build does not know"),
            "checked": 0}
    try:
        asked = json.loads(row.get("asked") or "")
        stored = json.loads(row.get("marks") or "")
        if not isinstance(asked, dict) or not isinstance(stored, dict):
            raise ValueError("the snapshot and the marks must each be a JSON object")
        found = verdict_mod.verdict(asked.get("criteria"), stored,
                                    asked.get("recommend_at"))
    except Exception as exc:
        # Never a 500 and never a score: a row that cannot be added up is said out
        # loud. `verdict()` raises on exactly the cases where a number would be
        # invented - a mark matching no criterion, a criterion with no mark, a bar
        # outside 0..100 - and each of its messages names the fix.
        view["error"] = f"{type(exc).__name__}: {exc}"
        return view
    view["verdict"] = found
    view["asked"] = asked
    view["marks"] = _marks_view(found.marks, stored)
    view["checked"] = sum(1 for mark in found.marks if mark.verified)
    view["score"] = found.score
    view["ceiling"] = found.ceiling
    view["exact_score"] = _decimal(found.exact_score)
    view["exact_ceiling"] = _decimal(found.exact_ceiling)
    view["recommend_at"] = _decimal(found.recommend_at)
    view["weight_total"] = _decimal(found.weight_total)
    view["points"] = _decimal(
        sum((mark.weight * mark.value for mark in found.marks), Fraction(0)))
    view["best_points"] = _decimal(
        sum((mark.weight * mark.best for mark in found.marks), Fraction(0)))
    return view


def _postings(conn) -> dict:
    """Every open workable posting's display fields, by id.

    A **LEFT JOIN** on employer, deliberately: an inner join would silently drop a
    posting whose employer row has gone, and a posting dropped without a number is
    the one thing this page may not do. `facets.page`'s own query inner-joins, which
    is why the accounting line compares this walk with `facets.total` rather than
    assuming they agree.
    """
    rows = conn.execute(
        """SELECT p.id AS id, p.title AS title, p.location AS location, p.url AS url,
                  p.published_at AS published_at,
                  e.display_name AS employer,
                  (SELECT state FROM triage t WHERE t.posting_id = p.id) AS triage
           FROM posting p LEFT JOIN employer e ON e.id = p.employer_id
           WHERE p.workable = 1 AND p.closed_run IS NULL""").fetchall()
    return {int(row["id"]): dict(row) for row in rows}


def collect(conn, review_conn, *, loaded, lock_path, now) -> dict:
    """Everything the page prints, read and never written.

    `conn` is the plain connection and `review_conn` the review's own authorized one;
    see the module docstring on why they are two.

    The groups come from `store._population`, which is the walk `store.coverage`
    counts, so the accounting line balances by construction: `recommended`,
    `recommended-unchecked`, `not-recommended` and `unreadable` are between them
    exactly `coverage["reviewed"]`, and the other three groups are the other three
    buckets. The alternative - a second query with the same conditions written out
    again - is two answers to one question, which drift.

    `recommended-unchecked` is a split of `recommended` and of nothing else, so it
    moves no posting into or out of `reviewed`: `store.coverage` does not know this
    group exists and must not need to.

    **Where "Try again" appears** is `store._refusal` of the same record (ADR-0018,
    A8): a retired posting whose current text has no `ok` review and that has nothing
    requested or running. Asked of the one pass, never one `retry_refusal` per row,
    and the same rule `store.retry` asks again when the button is pressed.
    """
    from ..review import store, verdict as verdict_mod, worker
    status = worker.status(review_conn, loaded=loaded, lock_path=lock_path, now=now)
    display = _postings(conn)
    groups = {key: [] for key, _label, _blurb in GROUPS}
    undisplayed = 0

    for record in store._population(review_conn):
        posting_id = int(record["id"])
        if posting_id not in display:
            # Counted, never dropped, and it makes the accounting line fail to
            # balance. The two walks ask the same two conditions of the same table,
            # so one of them answering about fewer postings than the other means a
            # cap, a filter or a join has crept into one - which is the one class of
            # change this page exists to make impossible. A card with a made-up title
            # and no complaint would hide exactly that.
            undisplayed += 1
        card = dict(display.get(posting_id) or {})
        card.setdefault("title", f"Posting {posting_id}, which the postings query did "
                                 f"not return")
        card["id"] = posting_id
        card["in_flight"] = bool(record["in_flight"])
        card["triage_label"] = (triage_mod.label_of(card.get("triage"))
                                if card.get("triage") else "")
        # The stage's own tone rather than one colour for all of them: `Not for me`
        # in green read as agreement with a posting the reader had thrown out.
        card["triage_tone"] = (triage_mod.tone_of(card.get("triage"))
                               if card.get("triage") else "info")
        card["review"] = None
        reviewed = record["hash"] in record["ok_hashes"]
        # Retired, and said on the card, whichever group it lands in (ADR-0018, A8).
        # A posting whose text changed back to reviewed words is shown as any
        # reviewed posting is, so it carries neither the word nor the button.
        card["retired"] = bool(record["spent"]) and not reviewed
        card["retry"] = store._refusal(record) is None

        if reviewed:
            # `store.current` and never `latest_ok`: the review of the words that are
            # stored now. The population has already said one exists.
            row = store.current(review_conn, posting_id)
            card["review"] = (None if row is None
                              else _review_view(verdict_mod, row, stale=False))
            if card["review"] is None or card["review"]["error"] is not None:
                group = "unreadable"
            elif not card["review"]["verdict"].recommended:
                # The question below is asked of recommended reviews **only**, and
                # not out of caution: a not-recommended verdict requires a verified
                # `not_met` by construction - `verdict.recommended` is
                # `not (against and ...)` and `against` holds only marks that are
                # verified `not_met` - so it always has at least one verified mark.
                # Asking it here would be asking something that cannot happen.
                group = "not-recommended"
            elif card["review"]["checked"]:
                group = "recommended"
            else:
                # Recommended with nothing verified: its own group, so that a reader
                # sees the distinction from a distance instead of having to open the
                # card. The number is `_review_view`'s own `checked`, which is also
                # what prints the per-card tag, so the group and the tag cannot come
                # to disagree about the same review. A sub-list was the other road
                # and was refused: it would list a posting twice, and "no posting is
                # hidden and none is duplicated" is a tested guarantee of this page.
                group = RECOMMENDED_UNCHECKED
        elif record["ok_rows"]:
            # Reviewed once, and not of these words. The row is `latest_ok`, shown
            # only ever with its tag - which is what `stale=True` carries into the
            # template.
            row = store.latest_ok(review_conn, posting_id)
            card["review"] = (None if row is None
                              else _review_view(verdict_mod, row, stale=True))
            group = "stale"
        elif record["spent"]:
            group = "failed"
        else:
            group = "waiting"
        groups[group].append(card)

    # `p.id DESC` within every group: the workable list's own order, so a reader who
    # knows one page knows the other.
    for cards in groups.values():
        cards.sort(key=lambda card: card["id"], reverse=True)

    coverage = status["coverage"]
    counted = sum(len(cards) for cards in groups.values())
    workable = facets.total(conn, facets.Selection())
    accounting = {
        "workable": workable,
        "reviewed": coverage["reviewed"],
        "waiting": coverage["waiting"],
        "failed": coverage["failed"],
        "stale": coverage["stale"],
        "in_flight": coverage["in_flight"],
        "unreadable": len(groups["unreadable"]),
        "sum": coverage["reviewed"] + coverage["waiting"] + coverage["failed"]
               + coverage["stale"],
        "listed": counted,
        "undisplayed": undisplayed,
    }
    # Said rather than hidden. The four buckets are meant to partition the workable
    # population; if they ever do not, the number on this page and the number on the
    # postings page disagree, and a reader must be told which is which rather than
    # shown one of them as the truth.
    accounting["balances"] = (accounting["sum"] == workable == counted
                              and not undisplayed)

    triaged = sum(1 for key in groups for card in groups[key] if card.get("triage"))
    return {
        "status": status,
        "loaded": loaded,
        "groups": groups,
        "groups_order": GROUPS,
        "accounting": accounting,
        "triaged": triaged,
        # Whether the recorded error is the state now or a past event the worker has
        # recovered from. One definition, shared with the dashboard line: see
        # `_error_is_current`.
        "error_current": bool(status["error"]) and _error_is_current(
            status["cycle"], status["error_at"]),
        "disagree": _disagreements(groups),
        "queue_batch": QUEUE_BATCH,
        # Enabled with no live thread: the page says so, in `NO_WORKER`'s words.
        "no_worker": (NO_WORKER if loaded.enabled and not worker_running()
                      else None),
    }


def _disagreements(groups) -> dict:
    """Where the reader and the review do not agree. **Listed, never a percentage.**

    "Moved forward" is any stage of the ladder that is not terminal, and "dismissed"
    is the one stage that means the reader said no - read off `triage.STAGES` rather
    than written out here, so this cannot drift from the ladder. `rejected` is in
    neither: the employer said no, which is not the reader disagreeing with anything.

    A percentage is refused on purpose. Production holds two triage rows; an
    agreement rate over two decisions is a number that would be believed and means
    nothing, and no figure here is an accuracy claim.

    **This reads the verdict and not the group**, which is why
    `RECOMMENDED_UNCHECKED` is read here beside `recommended`. A posting in that
    group is still one the model recommended - the group says only that it checked
    none of its own claims - so leaving it out would quietly shorten "postings you
    dismissed that it recommended" the day the group was added, and shortening that
    list is exactly the kind of thing nobody notices. The two are concatenated and
    sorted back into `p.id DESC`, because what the reader sees here is one list and
    the page has one order.
    """
    forward = []
    dismissed = []
    for card in groups["not-recommended"]:
        stage = triage_mod.BY_KEY.get(card.get("triage") or "")
        if stage is not None and not stage.terminal:
            forward.append(card)
    recommended = sorted(groups["recommended"] + groups[RECOMMENDED_UNCHECKED],
                         key=lambda card: card["id"], reverse=True)
    for card in recommended:
        if (card.get("triage") or "") == "dismissed":
            dismissed.append(card)
    return {"forward": forward, "dismissed": dismissed}




# ---- the hook that reads the review for a page that is not this one ---------------

def glance(cfg, config_dir, have_database) -> dict:
    """One line for the dashboard: `{"show", "line", "tone"}`. Never raises.

    `show` is False whenever the review is off (`offered`): no line at all, so the
    dashboard of an installation that never switched the review on is main's
    dashboard, byte for byte. The first question is `configured`'s `stat`, so with no
    `review.yaml` nothing of the review is imported and nothing is opened. With the
    file there and the package unimportable, the line says so: somebody wanted the
    review, and their image is missing it.

    `have_database` is the interface's own (`web.app.have_database`), asked before
    the one connection this opens, so that the line cannot create the database.

    **State only, and no counts - the counts were measured and withdrawn.** This used
    to print the four coverage buckets, which walks the whole open workable
    population and hashes every stored advert. At 388 postings that is invisible; at
    6,000 it took the dashboard from **0.065 s to 0.840 s**, and the dashboard is the
    page a reader loads constantly, for information they did not ask for. So this
    line answers only the questions a reader cannot get anywhere else - is it on, is
    a worker running it, is anything holding it back, did the thread record an error
    - and the counts live one click away on the page whose job they are.
    """
    hidden = {"show": False, "line": "", "tone": "muted"}
    if not configured(config_dir):
        return hidden
    try:
        loaded = offered(config_dir)
    except Exception as exc:
        return {"show": True, "tone": "blocking",
                "line": f"The AI review is unavailable: its package could not be "
                        f"imported ({type(exc).__name__}: {exc}). Everything else on "
                        f"this page is unaffected."}
    if loaded is None:
        return hidden
    if loaded.problems:
        return {"show": True, "tone": "blocking",
                "line": f"The AI review is reviewing nothing: review.yaml cannot "
                        f"be used. {loaded.problems[0]}"}
    if not worker_running():
        # Before any connection: there is no thread to report on.
        return {"show": True, "tone": "warning", "line": NO_WORKER}
    if not have_database(cfg):
        # No connection, and nothing created.
        return {"show": True, "tone": "blocking",
                "line": f"The AI review has nothing to read: {NO_DATABASE}"}
    try:
        from ..review import store, worker
        conn = store.connect(cfg.db_path)
        try:
            # `blocked` and two state reads, and deliberately nothing that walks the
            # postings: see the docstring. `blocked` itself only reaches the
            # population when the day's cap is already spent.
            guard = worker.blocked(conn, loaded=loaded,
                                   lock_path=Path(cfg.db_path).parent
                                   / worker.LOCK_NAME, now=worker._now)
            error = store.state_get(conn, worker.ERROR_KEY) or None
            current = error is not None and _error_is_current(
                store.state_get(conn, worker.CYCLE_KEY),
                store.state_get(conn, worker.ERROR_AT_KEY) or None)
        finally:
            conn.close()
    except Exception as exc:
        return {"show": True, "tone": "blocking",
                "line": f"The AI review could not be read "
                        f"({type(exc).__name__}: {exc})."}
    line = "The AI review is on."
    tone = "muted"
    if guard is not None:
        line += f" Nothing is being reviewed right now: {guard.detail}"
        tone = "warning"
    if current:
        line += f" The worker's last cycle failed: {error}"
        tone = "blocking"
    elif error:
        line += (f" A cycle has completed since the last recorded error, which is "
                 f"kept rather than cleared: {error}")
    return {"show": True, "line": line, "tone": tone}


def blueprint(load_config, config_dir, have_database) -> Blueprint:
    """The page's routes. Importing this module imports nothing of the review.

    `load_config`, `config_dir` and `have_database` are passed in from `create_app`
    rather than found here, so that this module has no second idea of where the
    configuration lives or of what counts as a database - and so that reloading
    `web.app` under a different `VEDETTA_CONFIG_DIR`, which is how the suite builds a
    client, cannot leave this file pointing at the previous test's directory.

    **Every route starts with the same gate**, `offered`, and answers a plain
    `abort(404)` when the review is off: before any import of the review when there
    is no `review.yaml`, and in every case before any database open and any template
    render (ADR-0018, A7). Then `have_database`, before the first connection: with no
    database a route opens nothing, writes nothing and says so.
    """
    bp = Blueprint("review_page", __name__)

    def _gate(refused):
        """(loaded, None) when the review is offered, or (None, a sentence) when its
        package cannot be used. Aborts with a plain 404 when the review is off."""
        try:
            loaded = offered(config_dir)
        except Exception as exc:
            return None, (f"{refused}: the review package could not be imported "
                          f"({type(exc).__name__}: {exc}).")
        if loaded is None:
            abort(404)
        return loaded, None

    def _open(cfg):
        """The two connections, in one place, once `have_database` has said yes.

        The second connection is opened inside a `try` that closes the first: a
        `store.connect` that raises after `db.connect` has succeeded would otherwise
        leak the plain connection on every request that hits it, and the one shape
        where that happens is a database the authorizer or the migration cannot cope
        with - exactly when the interface is being asked for repeatedly.
        """
        from ..review import store, worker
        conn = db_mod.connect(cfg.db_path)
        try:
            review_conn = store.connect(cfg.db_path)
        except BaseException:
            conn.close()
            raise
        lock_path = Path(cfg.db_path).parent / worker.LOCK_NAME
        return conn, review_conn, worker, lock_path

    @bp.route("/ai-review")
    def page():
        loaded, unavailable = _gate("There is nothing to show here")
        if unavailable:
            # The one honest answer when the package is not there: a sentence, a 200,
            # and no traceback. The rest of the interface is unaffected, which is the
            # whole point of the review being a package of its own.
            return render_template("review.html", view=None, unavailable=(
                f"{unavailable} The watch itself, the postings list and the digest "
                f"are unaffected."))
        cfg = load_config()
        if not have_database(cfg):
            # A reader opening this page on an unmounted volume must not conjure a
            # database either.
            return render_template("review.html", view=None, unavailable=(
                f"The review has nothing to show: {NO_DATABASE}"))
        conn, review_conn, worker, lock_path = _open(cfg)
        try:
            view = collect(conn, review_conn, loaded=loaded, lock_path=lock_path,
                           now=worker._now)
        finally:
            conn.close()
            review_conn.close()
        return render_template("review.html", view=view, unavailable=None)

    def _review_connection(refused):
        """The review's own connection for a button, or a redirect saying why there is
        none. Asked only once the gate has passed."""
        cfg = load_config()
        if not have_database(cfg):
            flash(f"{refused}: {NO_DATABASE}", "error")
            return None, redirect(url_for("dashboard"))
        from ..review import store
        return store.connect(cfg.db_path), None

    @bp.post("/ai-review/queue")
    def queue_older():
        """Queue the newest `QUEUE_BATCH` unasked postings. Writes rows, sends nothing.

        No model is called here and no day's budget is charged: queueing is not an
        attempt. The thread works the rows a few at a time, which is the only shape
        in which twenty-five model calls survive without a browser holding a request
        open for an hour. Refused, before any connection, while `review.yaml` has
        problems: a queued row would never be worked.
        """
        refused = "Nothing was queued"
        loaded, unavailable = _gate(refused)
        if unavailable:
            flash(unavailable, "error")
            return redirect(url_for("dashboard"))
        if loaded.problems:
            flash(f"{refused}: review.yaml cannot be used, so a queued row would "
                  f"never be worked. {loaded.problems[0]}", "error")
            return redirect(url_for("review_page.page"))
        review_conn, answer = _review_connection(refused)
        if answer is not None:
            return answer
        from ..review import worker
        try:
            _do_queue(review_conn, worker)
        finally:
            review_conn.close()
        return redirect(url_for("review_page.page"))

    @bp.post("/ai-review/clear")
    def clear_queue():
        """Cancel every queued attempt that has not started.

        Offered with the review on and with a `review.yaml` that has problems - a
        stuck queue is something a reader can act on - and a plain 404 while the
        review is off, like every other piece of it (ADR-0018, A7): no new write while
        it is off. `vedetta ai-review --unqueue --apply` clears the rows then.
        """
        refused = "Nothing was cleared"
        _loaded, unavailable = _gate(refused)
        if unavailable:
            flash(unavailable, "error")
            return redirect(url_for("dashboard"))
        review_conn, answer = _review_connection(refused)
        if answer is not None:
            return answer
        from ..review import worker
        try:
            _do_clear(review_conn, worker)
        finally:
            review_conn.close()
        return redirect(url_for("review_page.page"))

    @bp.post("/ai-review/retry/<int:posting_id>")
    def retry(posting_id: int):
        """"Try again": one `reader` row for one retired posting (ADR-0018, A8).

        Writes one row and sends nothing. Refused while `review.yaml` has problems,
        before any connection, as Queue is: the row would never be worked. Otherwise
        `store.retry` asks `store.retry_refusal`'s rule and writes the row in one
        transaction, so two presses, or a press and `vedetta ai-review --retry`, make
        one row and not two; each of its refusals is said on the page.
        """
        refused = "Nothing was asked for"
        loaded, unavailable = _gate(refused)
        if unavailable:
            flash(unavailable, "error")
            return redirect(url_for("dashboard"))
        if loaded.problems:
            flash(f"{refused}: review.yaml cannot be used, so the row would never be "
                  f"worked. {loaded.problems[0]}", "error")
            return redirect(url_for("review_page.page"))
        review_conn, answer = _review_connection(refused)
        if answer is not None:
            return answer
        from ..review import store, worker
        try:
            _do_retry(review_conn, store, worker, posting_id)
        finally:
            review_conn.close()
        return redirect(url_for("review_page.page"))

    return bp


def _do_queue(review_conn, worker) -> None:
    """`worker.queue`, and what to say about each way it can end."""
    try:
        found = worker.queue(review_conn, limit=QUEUE_BATCH, trigger="backlog",
                             now=worker._now, apply=True)
    except worker.PartlyQueued as exc:
        # Each row is committed on its own precisely so that a partial queue is a
        # real queue. Saying nothing would invite the reader to queue them all again.
        flash(f"Stopped after writing {len(exc.rows)} of {len(exc.postings)} row(s), "
              f"which ARE queued: {exc}. Press the button again to queue what is "
              f"left; nothing is ever queued twice.", "error")
        return
    except ValueError as exc:
        flash(f"Nothing was queued: {exc}", "error")
        return
    if not found["postings"]:
        flash("Nothing to queue: every open workable posting is already reviewed, "
              "already in flight, or out of attempts.", "warn")
        return
    flash(f"Queued {len(found['rows'])} posting(s), newest first, with the trigger "
          f"'backlog'. No model was called here and no row was sent: the worker takes "
          f"them a few at a time, so this page will fill in over the next while.",
          "ok")


def _do_clear(review_conn, worker) -> None:
    """`worker.unqueue`, with `_queued` read **before** it and never after.

    That order is the whole of this function. `_queued` is "the rows a worker could
    take next" and after `unqueue(apply=True)` there are none of them left, so asking
    afterwards answers 0 every time and labels every row as stranded - which is
    what the command line once did, measured on a copy of production data.

    `cancelled` may be **shorter** than `rows`: `store.cancel` carries its guard in
    the UPDATE, so a row a worker started between the read and the write simply does
    not move, and the difference is reported as "left alone" rather than as a
    cancelled attempt that was really being made.
    """
    takeable = {review_id for review_id, _posting, _trigger
                in worker._queued(review_conn)}
    found = worker.unqueue(review_conn, now=worker._now, apply=True)
    rows = found["rows"]
    if not rows:
        flash("There was nothing in the queue to clear.", "warn")
        return
    cancelled = len(found["cancelled"])
    stranded = len([1 for review_id, _posting, _trigger in rows
                    if review_id not in takeable])
    started = len(rows) - cancelled
    parts = [f"Cleared {cancelled} of {len(rows)} queued attempt(s). The rows are "
             f"kept, with the outcome 'cancelled': nothing is deleted, so the record "
             f"shows what was asked for and withdrawn. It costs each posting none of "
             f"its three attempts, and they can be queued again at once."]
    if started:
        parts.append(f"{started} were left alone: a worker had started them between "
                     f"the moment this read the queue and the moment it wrote, so "
                     f"they are calls in flight and not queued rows.")
    if stranded:
        parts.append(f"{stranded} of them had a posting that has been closed or made "
                     f"unworkable since it was queued: no worker would ever have "
                     f"reached those rows, and this button is the only thing that "
                     f"could clear them.")
    flash(" ".join(parts), "ok")


def _do_retry(review_conn, store, worker, posting_id) -> None:
    """`store.retry`, and what to say about each way it can end.

    `store.retry` asks `store.retry_refusal` and writes the row inside one `BEGIN
    IMMEDIATE`, on a connection with no transaction open - this one, fresh from
    `store.connect` and used for nothing else. A refusal is said in its own words and
    nothing is written; a database that stays locked past the busy timeout is said
    as such, as `vedetta ai-review --retry --apply` says it.
    """
    try:
        review_id, why = store.retry(review_conn, posting_id, now=worker._now())
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc):
            raise
        flash(f"Nothing was asked for: the database stayed locked for "
              f"{store.BUSY_TIMEOUT_MS // 1000}s - something else is writing to it. "
              f"Nothing was written; press Try again later.", "error")
        return
    if why is not None:
        flash(f"Nothing was asked for: {why} Nothing was written.", "warn")
        return
    flash(f"Asked again for posting {posting_id}: one requested row (ai_review "
          f"{review_id}) with the trigger 'reader', which buys at most one attempt and "
          f"is not charged to the daily limit. No model was called here: the worker "
          f"takes it on a later cycle. If it fails the posting stays retired; if it "
          f"succeeds its count of failures is cleared.", "ok")
