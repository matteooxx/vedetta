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
"""
from __future__ import annotations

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


def check(items, known_keys) -> None:
    """Raise AdapterError if these items must not reach reconcile. Returns None."""
    if not items:
        return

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
    for item in items:
        if item.platform_key is not None and str(item.platform_key) in known:
            return
        if not item.resighting and item.title:
            return
    raise AdapterError(
        f"none of the {_plural(len(items), 'posting', 'postings')} returned can be "
        f"placed: each is without a title, or a re-sighting of a key this source has "
        f"no record of; {NOTHING_KEPT}")
