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

R1 and R2 raise. Anything else `check` has to say comes back in the `Verdict` it
returns: notes that `poll` joins into the poll's note, and a flag that `poll` ORs
with `adapter.incomplete`. A rule that only adds a note adds it to `notes`; the
signature does not change for it.
"""
from __future__ import annotations

from dataclasses import dataclass

from .adapters.base import AdapterError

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


PASSES = Verdict()


def check(items, known_keys) -> Verdict:
    """Raise AdapterError if these items must not reach reconcile (R1, R2); else
    return what the runner must add to the poll (R3)."""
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

    return _key_continuity(items, known)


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

    Stated residual, for a board larger than the detail budget. On the day of a key
    change, the adapters that read details (workday, smartrecruiters, sitemap) read
    only `budget` of the now-unknown postings and defer the rest; this poll is
    `partial` and closes nothing. On the next poll the keys read yesterday are
    known, come back as re-sightings, and are overlap: that poll is `ok`, and
    `close_missing` retires every posting of this employer not seen in it - which
    includes each still-unread posting, whose old key is no longer listed and whose
    new key has not been read yet. A deferral never sets `incomplete`, so nothing
    holds those closures back. Such a posting is reopened when its advert is
    finally read and reconcile rule 2 matches it on title and location; one whose
    title or location changed too stays closed and is created again as new.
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
