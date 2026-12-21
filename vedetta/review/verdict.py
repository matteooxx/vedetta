"""The arithmetic of a review: marks in, score, ceiling and recommendation out.

Pure standard library, on purpose. It imports nothing from `vedetta`, so it can be
tested without a database or a model and cannot break anything by being imported.
The rule is guarantee G6 of docs/decisions/ADR-0018-optional-ai-review.md and is
not restated here in other words.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction

# The vocabulary of the model's answers. `prompt.parse` reads it from here.
MARKS = ("met", "partly", "not_met", "unstated")
# A state only this code produces: the model never answers it.
UNSUPPORTED = "unsupported"

_HALF = Fraction(1, 2)
_ONE = Fraction(1)
_ZERO = Fraction(0)
# The value of each answer in the score, and in the ceiling when it is verified.
_VALUE = {"met": _ONE, "partly": _HALF, "unstated": _HALF, "not_met": _ZERO}


@dataclass(frozen=True)
class Mark:
    id: str
    weight: Fraction
    must: bool
    given: str
    verified: bool
    state: str
    value: Fraction
    best: Fraction


@dataclass(frozen=True)
class Verdict:
    score: int
    ceiling: int
    exact_score: Fraction
    exact_ceiling: Fraction
    recommend_at: Fraction
    weight_total: Fraction
    recommended: bool
    against: tuple[str, ...]
    must_against: tuple[str, ...]
    ceiling_below_bar: bool
    marks: tuple[Mark, ...]


def _is_number(value) -> bool:
    """A finite int or float. Not a bool, which YAML would let through as 1."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _fraction(value) -> Fraction:
    # Every figure is a Fraction, never a float. Fraction(1.01) is the binary float
    # nearest to 1.01, not a hundred and one hundredths, and a comparison against the
    # bar must not depend on which side of it a rounding error fell. str() gives the
    # decimal the reader wrote.
    return Fraction(str(value))


def _fold(text: str) -> str:
    return text.strip().casefold()


def verdict(criteria, marks, recommend_at) -> Verdict:
    """Add up `marks` against `criteria`. Raises ValueError rather than guess."""
    if not _is_number(recommend_at) or not 0 <= recommend_at <= 100:
        raise ValueError(
            f"recommend_at must be a number from 0 to 100; it is {recommend_at!r}. "
            f"Fix it in config/review.yaml, or in the stored snapshot if you are "
            f"recomputing a saved review.")
    bar = _fraction(recommend_at)

    if not isinstance(criteria, (list, tuple)):
        raise ValueError(
            f"criteria must be a list of criteria; it is {type(criteria).__name__}. "
            f"Pass the list as written under 'criteria', even for a single one.")
    if not criteria:
        raise ValueError(
            "nothing to add up: there are no criteria, so the weights sum to zero "
            "and there is no score. Give the review at least one criterion.")
    if not isinstance(marks, dict):
        raise ValueError(
            f"marks must be a mapping from criterion id to its mark; it is "
            f"{type(marks).__name__}. Pass the stored marks as they are.")

    parsed = []  # (id, folded id, weight, must), in the criteria's own order
    seen = {}
    for index, criterion in enumerate(criteria, start=1):
        if not isinstance(criterion, dict):
            raise ValueError(
                f"criterion {index} is not a mapping with id and weight. "
                f"Write it as 'id: ...' and 'weight: ...'.")
        cid = criterion.get("id")
        if not isinstance(cid, str) or not cid.strip():
            raise ValueError(
                f"criterion {index} has a missing, empty or non-text id ({cid!r}). "
                f"Give it an id in quotes.")
        name = cid.strip()
        folded = _fold(cid)
        if folded in seen:
            raise ValueError(
                f"criterion '{name}' has the same id as criterion '{seen[folded]}' "
                f"(ids are compared ignoring case). Rename one.")
        seen[folded] = name
        weight = criterion.get("weight")
        if not _is_number(weight) or weight <= 0:
            raise ValueError(
                f"criterion '{name}': weight must be a positive finite number; it "
                f"is {weight!r}. A zero weight leaves nothing to divide by, and a "
                f"negative weight inverts the ceiling: silence on it would push a "
                f"posting under the bar, which is the one thing the ceiling exists "
                f"to prevent. Give it a weight above zero.")
        must = criterion.get("must", False)
        if not isinstance(must, bool):
            raise ValueError(
                f"criterion '{name}': must is {must!r}, not true or false. "
                f"Write must: true, or leave it out.")
        parsed.append((name, folded, _fraction(weight), must))

    by_folded = {}
    for key, entry in marks.items():
        if not isinstance(key, str):
            raise ValueError(
                f"a mark is stored under {key!r}, which is not an id (text). "
                f"Recompute against the criteria the review was asked with.")
        folded = _fold(key)
        if folded in by_folded:
            raise ValueError(
                f"two marks share the id '{key.strip()}' (ids are compared "
                f"ignoring case). Keep one mark per criterion.")
        if folded not in seen:
            raise ValueError(
                f"mark '{key.strip()}' matches no criterion. The criteria changed "
                f"after the review ran: recompute against the criteria it was "
                f"asked with, or show it without a score.")
        by_folded[folded] = (key.strip(), entry)

    out = []
    for name, folded, weight, must in parsed:
        if folded not in by_folded:
            raise ValueError(
                f"criterion '{name}' has no mark. It was added after the review "
                f"ran; recompute against the criteria it was asked with, or show "
                f"the review without a score. A missing mark is not a silence.")
        entry = by_folded[folded][1]
        if not isinstance(entry, dict):
            raise ValueError(
                f"criterion '{name}': its mark entry is not a mapping with 'mark' "
                f"and 'verified' ({entry!r}).")
        given = entry.get("mark")
        if not isinstance(given, str) or given not in MARKS:
            raise ValueError(
                f"criterion '{name}': mark {given!r} is not one of "
                f"{', '.join(MARKS)}. Fix the stored mark.")
        verified = entry.get("verified")
        if not isinstance(verified, bool):
            raise ValueError(
                f"criterion '{name}': verified must be true or false; it is "
                f"{verified!r}. Fix the stored mark.")
        if given == "unstated":
            # Nothing was quoted, so nothing can have been verified.
            verified = False
            state, value, best = "unstated", _HALF, _ONE
        elif verified:
            state, value, best = given, _VALUE[given], _VALUE[given]
        else:
            # Quote not found: valued as a silence, never treated as verified.
            state, value, best = UNSUPPORTED, _HALF, _ONE
        out.append(Mark(name, weight, must, given, verified, state, value, best))

    total = sum((m.weight for m in out), _ZERO)
    exact_score = 100 * sum((m.weight * m.value for m in out), _ZERO) / total
    exact_ceiling = 100 * sum((m.weight * m.best for m in out), _ZERO) / total
    against = tuple(m.id for m in out if m.verified and m.state == "not_met")
    must_against = tuple(
        m.id for m in out if m.verified and m.state == "not_met" and m.must)
    below = exact_ceiling < bar
    recommended = not (against and (must_against or below))
    return Verdict(
        score=round(exact_score),
        ceiling=round(exact_ceiling),
        exact_score=exact_score,
        exact_ceiling=exact_ceiling,
        recommend_at=bar,
        weight_total=total,
        recommended=recommended,
        against=against,
        must_against=must_against,
        ceiling_below_bar=below,
        marks=tuple(out),
    )
