"""vedetta's side of the boundary with the adapters: what a poll may hand to reconcile.

An adapter's contract (`Adapter.fetch`) says each opening has one non-empty key and
that a poll returning items returns at least one the runner can place. Nothing
checked either. A key that stopped identifying one opening does not fail anything
downstream: `reconcile` rule 1 finds the sighting the first item of the poll has just
written and merges every later item carrying the same key into it, and the UNIQUE
(run, source, key) constraint on `sighting` drops their rows under INSERT OR IGNORE.
Openings disappear into one another with no error and no note. A poll none of whose
items can be placed records nothing, reads as `ok`, and lets `close_missing` retire
every posting of that employer.

`check` is called by `run.poll` right after `fetch`, inside the `try`. It raises
`AdapterError`, which that `try` already records as an `error` poll, keeping the
adapter's notes: nothing from the poll is recorded and, because `close_missing` treats
an `error` poll as unhealthy, nothing of that employer is closed. It never edits the
items and never touches the adapter - the suite's stand-in adapters implement only
`notes` and `incomplete`, and the replay tool calls it with no adapter at all.

* R1, key collapse. Over the items that are not re-sightings: a key that is empty
  (None, "", or only whitespace), or one key carried by two or more items whose
  (title, location, url) differ. Exact duplicates are tolerated, as they always have
  been: pagination produces them, and merging them is right.
* R2, nothing placeable. The items are not empty and none can be placed, by exactly
  reconcile's rules: an item is placed if its key is already recorded for this
  source (rule 1, whatever it carries), or if it is not a re-sighting and has a
  title. An empty list is not this module's business: the poll is `empty`.
* R3, key continuity. The source has keys on record, the poll returns at least
  KEY_CHANGE_FLOOR distinct keys, and not one of them is on record. Not an error: the
  items are recorded - which is what keeps it from recurring, since the next poll
  finds these keys known - and `check` returns a note and `partial`, so nothing of
  this employer is closed on the strength of a listing whose keys no longer line up
  with the ones recorded.
* R4, field drift. A note only: never `partial`, never an error. For a field among
  location, url, publication date and advert body: at least DRIFT_MIN_FRESH fresh
  postings came, none has it, and every one of the last DRIFT_HISTORY postings first
  recorded from this source had it. Read from the database, through the `history`
  `check` is handed; without one (the replay tool has no database) R4 is not
  evaluated, and the Verdict says so.

R1 and R2 raise. Anything else `check` has to say comes back in the `Verdict` it
returns: notes that `poll` joins into the poll's note, and a flag that `poll` ORs
with `adapter.incomplete`. A rule that only adds a note adds it to `notes`; what
it returns does not change for it. What a rule reads may: R4 needed the source's
history, hence `history`.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .adapters.base import AdapterError

# R4, field drift: a note when at least DRIFT_MIN_FRESH fresh postings lack a field
# that each of this source's last DRIFT_HISTORY first-recorded postings had.
# Measured read-only on a copy of production on 2026-12-08, by simulating the rule
# (this module's `drifted`) over history: 20,059 postings, each with its lowest-id
# sighting in its first_seen_run (0 exceptions, 0 without a sighting), and 1,268 past
# polls that created at least one posting. The three plain fields were simulated on
# all 1,268; the body on 381 only - in the other 887 a new posting's stored text is
# neither `first-sight` nor `title-fallback`, so what it carried is not known. Over the
# whole grid, DRIFT_HISTORY 5, 10, 20, 50 by DRIFT_MIN_FRESH 1, 2, 3, 5, 10, the rule
# fired on no poll for any field, in all twenty cells: location 0, url 0,
# published_at 0, body 0.
#
# So the plan's rule, the smallest pair that fires on no past poll, gives 5 and 1 -
# taken by that rule, NOT because the data showed an edge: nothing fired anywhere, so
# there was no firing to read and no edge to sit inside. What that leaves unproven:
# no real drift has ever been seen, so this rule has never been observed to fire on
# real data; the body was simulated on 381 of 1,268 polls - and among the 887 it
# could not see are the postings whose advert failed to load at first sight and was
# re-read later (their text is now `late-read`), which is the most likely way a body
# goes missing in practice, so zero body firings is weak evidence; and the simulation
# counts as fresh only the postings a poll created, so near the minimum it can only
# fire less often than the live rule would. With a minimum of 1, ONE new posting lacking a
# field that the last five all had makes a note. That is cheap - a NOTE line, never
# `partial`, never an error - and both numbers are the operator's to raise.
#
# Cost, measured on the same copy (40 sources, 724,076 sightings): the history query
# as built (`HISTORY_QUERY`) took a median of 0.101 s per source, 3.022 s at most,
# 14.6 s for all 40; the plan's form without the IN, a median of 1.191 s, 1.464 s at
# most, 48.2 s. It is a full scan of `sighting` either way, so it grows with that
# table, on every poll R1 and R2 let through.
DRIFT_HISTORY = 5
DRIFT_MIN_FRESH = 1

# How much of one key an error message quotes. A key can be an advert's path.
KEY_QUOTE = 60


def _empty(key) -> bool:
    return key is None or not str(key).strip()


def _quoted(key) -> str:
    text = str(key)
    if len(text) > KEY_QUOTE:
        text = text[:KEY_QUOTE] + "..."
    return repr(text)


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


NOTHING_KEPT = ("nothing from this poll was recorded and nothing of this employer "
                "was closed")

# R3 fires only when a poll returns at least this many distinct keys, none on record.
# Measured read-only on a copy of production on 2026-12-08: 2,708 past polls of a
# source that already had keys recorded. In none of them did the keys returned have
# zero overlap with that source's earlier keys; the nearest was one poll in which 24
# of its 64 keys were already known. The plan's rule is 1 + the largest such poll
# size, with a minimum of 2; with no such poll the largest size is 0, so
# max(1 + 0, 2) = 2, the minimum. The minimum is there
# because a one-key turnover is how a one-posting board behaves - its one opening
# closes and another opens - and that is not a change of key scheme. The edges, from
# the same copy: 74 past polls returned exactly 1 key, which this floor never
# judges, and 18 returned exactly 2, the smallest poll it does.
#
# On those 2,708 polls R3 would have fired on none, at this floor or any other: the
# floor decides what a future poll must look like, not how often it fired before.
KEY_CHANGE_FLOOR = 2


@dataclass(frozen=True)
class Verdict:
    """What `check` has to say of a poll it lets through.

    `notes` are joined into the poll's note, after the adapter's own. `partial` is
    ORed with `adapter.incomplete`: True records the poll `partial`, so nothing of
    this employer is closed on it.
    """
    notes: tuple[str, ...] = ()
    partial: bool = False
    # Rules that could not be evaluated on this poll, by name: R4 without a history.
    # Says nothing about the poll; it says what was not looked at.
    unevaluated: tuple[str, ...] = ()


PASSES = Verdict()


def check(items, known_keys, history=None) -> Verdict:
    """Raise AdapterError if these items must not reach reconcile (R1, R2); else
    return what the runner must add to the poll (R3, R4).

    `history`, when given, is called with no argument, once, and only on a poll R1
    and R2 let through: it returns this source's first-recorded postings, newest
    first (`read_history`). None - the replay tool - leaves R4 unevaluated."""
    if not items:
        return PASSES

    fresh = [item for item in items if not item.resighting]

    # R1. An empty key first: it is the same failure for any number of items.
    empty = sum(1 for item in fresh if _empty(item.platform_key))
    if empty:
        raise AdapterError(
            f"{_plural(empty, 'posting came', 'postings came')} with an empty key - "
            f"a key that identifies no opening, under which every such posting would "
            f"be recorded as one; {NOTHING_KEPT}")

    # Keys compared as the database compares them: `platform_key` is a TEXT column,
    # so 5 and "5" are one key there and must be one key here. `str()` also keeps
    # an unhashable key from raising TypeError instead of failing the poll properly.
    seen: dict = {}
    for item in fresh:
        seen.setdefault(str(item.platform_key), set()).add(
            (item.title, item.location, item.url))
    collided = [key for key, shapes in seen.items() if len(shapes) > 1]
    if collided:
        sharing = sum(1 for item in fresh if str(item.platform_key) in collided)
        raise AdapterError(
            f"{sharing} postings share {_plural(len(collided), 'key', 'keys')} with "
            f"a different title, location or url (for example {_quoted(collided[0])})"
            f" - the key no longer identifies one opening, and recording them would "
            f"merge different openings into one; {NOTHING_KEPT}")

    # R2. Exactly reconcile's test, in its order: rule 1 on the key first, then a
    # re-sighting is never created, then a posting needs a title.
    # A None key never matches rule 1 - `platform_key = NULL` is never true - even
    # where "None" is a recorded key, so it is not turned into the string here.
    known = {str(key) for key in (known_keys or ())}
    if not any(_placeable(item, known) for item in items):
        raise AdapterError(
            f"none of the {_plural(len(items), 'posting', 'postings')} returned can "
            f"be placed: each is without a title, or a re-sighting of a key this "
            f"source has no record of; {NOTHING_KEPT}")

    verdict = _key_continuity(items, known)
    return _field_drift(items, known, history, verdict)


def _placeable(item, known) -> bool:
    if item.platform_key is not None and str(item.platform_key) in known:
        return True
    return bool(not item.resighting and item.title)


def _key_continuity(items, known) -> Verdict:
    """R3. Reached only past R2, so at least one item is placeable; and with no key
    known, every placeable item is fresh with a title - all of it is recorded.

    "Distinct keys" and "known" are compared as text, as `platform_key` is stored.
    A None key is left out of both: it never matches a recorded key in reconcile,
    so it is not a key this poll returned. A re-sighting carries a key the adapter
    found among the known ones, so one re-sighting is overlap and R3 cannot fire:
    it fires only on a poll with no re-sighting at all.

    The source's first poll has nothing on record and never fires it.

    A board larger than the detail budget. On the day of a key change, the adapters
    that read details (workday, smartrecruiters, sitemap) read only `budget` of the
    now-unknown postings and defer the rest; this poll is `partial` and closes
    nothing. On the next poll the keys read yesterday are known, come back as
    re-sightings, and are overlap, so this rule passes - and until 2026-12-08 that
    poll was `ok` and `close_missing` retired every posting whose new key was still
    unread. Now a deferral sets `incomplete` (`Adapter.deferred`, D27): every poll
    of the drain is `partial` and closes nothing, and the first poll that defers
    nothing is `ok` and closes what is really gone. The same holds when one old key
    survives and this rule never fires. A posting whose title or location changed
    with its key is still not matched by reconcile rule 2: it is created as new.
    """
    if not known:
        return PASSES
    returned = {str(item.platform_key) for item in items
                if item.platform_key is not None}
    if len(returned) < KEY_CHANGE_FLOOR or returned & known:
        return PASSES
    return Verdict(notes=(
        f"none of the {len(returned)} keys this poll returned is among the "
        f"{len(known)} this source has on record - the platform may have changed "
        f"how it identifies an opening. The postings were recorded, an unchanged "
        f"title and location joining its earlier record; nothing of this employer "
        f"was closed on this poll, and the next poll is compared with these keys",),
        partial=True)


# --- R4, field drift -----------------------------------------------------------------

R4 = "field drift (R4)"

# In the order a note names them.
DRIFT_FIELDS = ("location", "url", "published_at", "body")
_FIELD_WORDS = {"location": "a location", "url": "a url",
                "published_at": "a publication date", "body": "an advert body"}


@dataclass(frozen=True)
class Earlier:
    """One posting first recorded from this source, as `posting` and `posting_text`
    hold it. `text` is its `first-sight` text, None when it has no such row."""
    title: str | None
    location: str | None
    url: str | None
    published_at: str | None
    text: str | None


def _present(value) -> bool:
    return value is not None and bool(str(value).strip())


def _collapsed(text) -> str:
    return " ".join(str(text).split())


def has_body(text, title, location) -> bool:
    """An advert body: a text that is more than its title and location. Compared
    whitespace-collapsed, because the adapters join title, location and body with
    " \\n" and a title can carry its own doubled spaces."""
    if not _present(text):
        return False
    bare = " ".join(part for part in (title, location) if part)
    return _collapsed(text) != _collapsed(bare)


def _has(field, title, location, url, published_at, text) -> bool:
    if field == "body":
        return has_body(text, title, location)
    return _present({"location": location, "url": url,
                     "published_at": published_at}[field])


def drifted(fresh, earlier, history=None, min_fresh=None):
    """The fields R4 fires on, in DRIFT_FIELDS order; [] when none.

    `fresh`: the poll's fresh items (RawPosting-like). `earlier`: this source's
    first-recorded postings, newest first (`Earlier`), at least the last `history`
    of them and the last `history` with a `first-sight` text.

    A field fires when at least `min_fresh` items are fresh, not one of them has it,
    and every one of the last `history` earlier postings had it. For the body, the
    earlier postings are those with a `first-sight` text: a `title-fallback` text was
    written when the adapter gave none, and says nothing about what it used to send.
    Fewer than `history` such postings - a source too new to have a habit - is not
    evidence, and the field does not fire: "every one of the last N" needs N.

    None means the module constant, read at call time.
    """
    history = DRIFT_HISTORY if history is None else history
    min_fresh = DRIFT_MIN_FRESH if min_fresh is None else min_fresh
    if len(fresh) < min_fresh:
        return []
    recent = list(earlier[:history])
    with_text = [row for row in earlier if row.text is not None][:history]
    fields = []
    for field in DRIFT_FIELDS:
        rows = with_text if field == "body" else recent
        if len(rows) < history:
            continue
        if any(_has(field, i.title, i.location, i.url, i.published_at, i.text)
               for i in fresh):
            continue
        if all(_has(field, r.title, r.location, r.url, r.published_at, r.text)
               for r in rows):
            fields.append(field)
    return fields


def _fresh(items, known) -> list:
    """Not re-sighted, with a title, under a key not yet known: what reconcile could
    create. One per key - an exact duplicate is one posting, and R1 has already
    refused any key that carries two different ones."""
    by_key: dict = {}
    for item in items:
        if item.resighting or not item.title or str(item.platform_key) in known:
            continue
        by_key.setdefault(str(item.platform_key), item)
    return list(by_key.values())


def _field_drift(items, known, history, verdict) -> Verdict:
    """R4: adds a note to `verdict`, never `partial`. An R3 poll can carry it too."""
    if history is None:
        return Verdict(verdict.notes, verdict.partial, (*verdict.unevaluated, R4))
    fresh = _fresh(items, known)
    # Only the read is guarded, and only against the database: R4 can add nothing but
    # a note, so a history it cannot read leaves it unevaluated rather than failing
    # a poll whose items are fine. Anything else - a fault in this code - surfaces.
    # The exception's message is not quoted: it can carry a path.
    try:
        earlier = history()
    except sqlite3.Error as exc:
        return Verdict(
            (*verdict.notes,
             f"{R4} not evaluated: reading this source's history failed "
             f"({type(exc).__name__}); the postings were recorded as they came"),
            verdict.partial, (*verdict.unevaluated, R4))
    fields = drifted(fresh, earlier)
    if not fields:
        return verdict
    words = [_FIELD_WORDS[field] for field in fields]
    named = words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"
    it = "it" if len(fields) == 1 else "them"
    who = "the new posting" if len(fresh) == 1 else f"all {len(fresh)} new postings"
    note = (f"{who} in this poll came without {named}, though each of the last "
            f"{DRIFT_HISTORY} postings first recorded from this source had {it} - "
            f"the platform may have stopped sending {it}, or moved {it}; the postings "
            f"were recorded as they came")
    return Verdict((*verdict.notes, note), verdict.partial, verdict.unevaluated)


# One query per poll, for all four fields. A posting is "first recorded from this
# source" when its lowest-id sighting is on it - the collapse `backfill.py` uses -
# because fields are written only when a posting is created (`reconcile`), and a
# second source attached by rule 2 does not update them: only postings created here
# say anything about what this source sends.
#
# `first` must group every sighting of each candidate posting. When this query was
# written nothing indexed `sighting.posting_id`, and none was to be added (a schema
# change), so it scanned the table. The `sighting_posting` index now answers that
# grouping (`vedetta/db.py`), and the query was left as it was. The IN restricts the
# grouping to postings this source has sighted at all, which the (source_id,
# platform_key) index answers; it changes the cost of the grouping, not the result.
# Two windows serve two histories in one pass: the last `n` postings, and the last
# `n` with a `first-sight` text (the body's history).
HISTORY_QUERY = """
WITH first AS (
    SELECT posting_id, min(id) AS sighting_id FROM sighting
    WHERE posting_id IN (SELECT posting_id FROM sighting WHERE source_id = :source)
    GROUP BY posting_id),
mine AS (
    SELECT f.sighting_id, p.title, p.location, p.url, p.published_at, t.text
    FROM first f
    JOIN sighting s ON s.id = f.sighting_id
    JOIN posting p ON p.id = f.posting_id
    LEFT JOIN posting_text t ON t.posting_id = p.id AND t.origin = 'first-sight'
    WHERE s.source_id = :source),
ranked AS (
    SELECT *,
           row_number() OVER (ORDER BY sighting_id DESC) AS nth,
           row_number() OVER (PARTITION BY text IS NULL
                              ORDER BY sighting_id DESC) AS nth_kind
    FROM mine)
SELECT title, location, url, published_at, text FROM ranked
WHERE nth <= :n OR (text IS NOT NULL AND nth_kind <= :n)
ORDER BY sighting_id DESC
"""


def read_history(conn, source_id: int, n: int | None = None) -> list[Earlier]:
    """This source's first-recorded postings, newest first: the last `n`, and the
    last `n` with a `first-sight` text. `n` defaults to DRIFT_HISTORY, read now."""
    n = DRIFT_HISTORY if n is None else n
    return [Earlier(*row) for row in conn.execute(
        HISTORY_QUERY, {"source": source_id, "n": n})]
