"""The SEEDED AND WORKABLE block of the digest, its subject bit and the same-run note.

A source's first poll records what its board already holds as history (seeding), and
those postings stay out of NEW AND WORKABLE. Kept out entirely, a workable posting a
newly watched source carried on its first day was never named anywhere in mail: no
later run reports it, because it is not new any more. So the seeding run's digest
names each workable seeded posting once, in a block of its own after the NEW list,
and its subject counts them. A seeded posting that a source already watched also
sighted on the same run carries a note: it may be genuinely new, found first by the
new source only because of the polling order (D46).

What these tests hold down, on reports built here and rendered:

* the block lists the workable seeded rows only, best first, at most 40 lines, then
  the rest counted and pointed to the run's page;
* it sits after the whole NEW list and before EXCLUDED, and is absent when no seeded
  row is workable;
* the subject says "N seeded (W workable)", "(0 workable)" included;
* the SEEDED paragraph says how many pass the rules;
* the note is printed on the seeded rows that carry the flag, and nowhere else;
* a report without seeded rows renders exactly as it did before the block existed.

The live and rebuilt runs that compute the flag are in `tests/test_rebuild_seeding.py`.
Every employer here is invented.
"""
from __future__ import annotations

import itertools
from datetime import datetime, timezone

import pytest

from vedetta.digest import render

NOTE = " [also seen this run by an established source: possibly new]"
HEADING = "SEEDED AND WORKABLE"
NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
_IDS = itertools.count(1)


class _Frozen(datetime):
    """`datetime` with `now` held at NOW: the digest's date line, as the goldens do."""

    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(render, "datetime", _Frozen)


def _posting(employer, title, score=0, *, workable=True, location="Dublin, Ireland",
             published="2026-12-10", same=None, pipeline=False):
    labels = [{"kind": "cluster", "severity": "positive", "explain": "platform work",
               "value": None}]
    if pipeline:
        labels.append({"kind": "pipeline", "severity": "info",
                       "explain": "a talent pool", "value": None})
    row = {"posting_id": next(_IDS), "employer": employer,
           "channel": None, "title": title, "location": location,
           "url": f"https://{employer.split()[0].lower()}.invalid/jobs/1",
           "published_at": published, "labels": labels, "score": score,
           "platform": "first", "skills": None, "workable": workable,
           "blocked_by": [] if workable else ["outside your locations"]}
    if same is not None:
        row["same_run_established"] = same
    return row


def _report(new=(), seeded=None, excluded=(), reasons=None):
    report = {"run_id": 7, "seeding": False,
              "polls": [{"employer": "Example Corp", "platform": "first",
                         "outcome": "ok", "count": 3, "note": None, "seeding": False,
                         "source_id": 1}],
              "new": list(new), "excluded": list(excluded),
              "excluded_reasons": reasons or {}, "closed": 0, "sources": 1,
              "unwatched": []}
    if seeded is not None:
        report["seeded"] = list(seeded)
    return report


def _lines(body: str) -> list[str]:
    return body.splitlines()


def _block(body: str) -> list[str]:
    """The lines of the block between its rule and its blank line; [] without it."""
    lines = _lines(body)
    starts = [i for i, line in enumerate(lines) if line.startswith(HEADING + " (")]
    if not starts:
        return []
    assert len(starts) == 1, starts
    assert lines[starts[0] + 1] == "-" * 62
    block = []
    for line in lines[starts[0] + 2:]:
        if not line:
            break
        block.append(line)
    return block


def _entry(employer, title, where="Dublin, Ireland", when="2026-12-10", note=""):
    return f"  - {employer} - {title}{note} | {where} | published {when}"


def _many(n, workable=True):
    return [_posting(f"Newcomer {i:02d}", f"Engineer {i:02d}", workable=workable,
                     same=False) for i in range(n)]


# ----------------------------------------------------------------- the block itself

def test_the_block_lists_only_the_workable_seeded_rows():
    seeded = [_posting("Newcomer Inc", "Data Engineer", 3, same=False),
              _posting("Newcomer Inc", "Support Engineer", 1, workable=False,
                       location="Toronto, Canada", same=False)]
    body = render.render_text(_report(seeded=seeded))

    assert f"{HEADING} (1)" in _lines(body)
    assert _block(body) == [_entry("Newcomer Inc", "Data Engineer")]
    assert "Support Engineer" not in body


def test_exactly_40_workable_print_40_lines_and_no_remainder():
    body = render.render_text(_report(seeded=_many(40)))

    block = _block(body)
    assert f"{HEADING} (40)" in _lines(body)
    assert len(block) == 40
    assert all(line.startswith("  - Newcomer ") for line in block)
    assert "more" not in body


def test_41_workable_print_40_lines_and_the_remainder():
    body = render.render_text(_report(seeded=_many(41)))

    block = _block(body)
    assert f"{HEADING} (41)" in _lines(body)
    assert len(block) == 42
    assert all(line.startswith("  - Newcomer ") for line in block[:40])
    assert block[40:] == [
        "  ... and 1 more. The run's page in the interface links to",
        "  the postings this run saw first."]
    assert "all" not in " ".join(block[40:]).split()


def test_the_block_is_best_first_and_a_tie_goes_by_employer_then_title():
    seeded = [_posting("Zeta Ltd", "Platform Engineer", 2, same=False),
              _posting("Low Co", "Data Engineer", -3, same=False),
              _posting("Alpha Corp", "Site Reliability Engineer", 2, same=False),
              _posting("Alpha Corp", "Backend Developer", 2, same=False),
              _posting("Top Inc", "Data Engineer", 9, same=False)]
    body = render.render_text(_report(seeded=seeded))

    assert _block(body) == [
        _entry("Top Inc", "Data Engineer"),
        _entry("Alpha Corp", "Backend Developer"),
        _entry("Alpha Corp", "Site Reliability Engineer"),
        _entry("Zeta Ltd", "Platform Engineer"),
        _entry("Low Co", "Data Engineer")]


def test_the_block_comes_after_the_whole_new_list_and_before_excluded():
    new = [_posting("Example Corp", "Backend Developer", 4),
           _posting("Example Corp", "Mobile Developer", -2)]
    excluded = [_posting("Sample Ltd", "Platform Engineer", workable=False,
                         location="Toronto, Canada")]
    seeded = [_posting("Newcomer Inc", "Data Engineer", 1, same=False)]
    body = render.render_text(_report(new=new, seeded=seeded, excluded=excluded,
                                      reasons={"outside your locations": 1}))
    lines = _lines(body)

    lower = lines.index("Lower ranked - shown, not hidden")
    last_new = lines.index("* Example Corp - Mobile Developer")
    block = lines.index(f"{HEADING} (1)")
    gone = lines.index("EXCLUDED BY YOUR PROFILE (1)")
    assert lines.index("NEW AND WORKABLE (2)") < lower < last_new < block < gone
    # The NEW entry's own lines end with its blank line before the block starts.
    assert lines[block - 1] == ""
    assert lines[block + 3] == ""


def test_the_fallbacks_for_a_missing_location_and_date():
    seeded = [_posting("Newcomer Inc", "Data Engineer", location=None, published=None,
                       same=False)]
    body = render.render_text(_report(seeded=seeded))

    assert _block(body) == [_entry("Newcomer Inc", "Data Engineer",
                                   where="location not stated",
                                   when="date not supplied")]


# ---------------------------------------------------------- subject and paragraph

def test_the_subject_counts_the_seeded_and_the_workable_among_them():
    seeded = [_posting("Newcomer Inc", "Data Engineer", same=False),
              _posting("Newcomer Inc", "Support Engineer", workable=False, same=False),
              _posting("Newcomer Inc", "Platform Engineer", same=False)]
    assert render.subject(_report(seeded=seeded)) == \
        "Vedetta: nothing new, 3 seeded (2 workable)"


def test_no_workable_seeded_row_says_so_and_prints_no_block():
    seeded = [_posting("Newcomer Inc", "Support Engineer", workable=False, same=False),
              _posting("Newcomer Inc", "Data Engineer", workable=False, same=False)]
    report = _report(seeded=seeded)
    body = render.render_text(report)
    lines = _lines(body)

    assert render.subject(report) == "Vedetta: nothing new, 2 seeded (0 workable)"
    start = lines.index("SEEDED 2 existing postings from 1 newly")
    assert lines[start:start + 6] == [
        "SEEDED 2 existing postings from 1 newly",
        "watched source(s): Newcomer Inc.",
        "They are recorded as history, not reported as news. Anything these",
        "sources publish from now on appears below like everything else.",
        "None of them pass your rules.",
        ""]
    assert HEADING not in body


def test_the_seeded_paragraph_says_how_many_pass_the_rules():
    seeded = [_posting("Newcomer Inc", "Data Engineer", same=False),
              _posting("Other Newcomer", "Support Engineer", workable=False,
                       same=False),
              _posting("Newcomer Inc", "Platform Engineer", same=False)]
    lines = _lines(render.render_text(_report(seeded=seeded)))

    start = lines.index("SEEDED 3 existing postings from 2 newly")
    assert lines[start:start + 6] == [
        "SEEDED 3 existing postings from 2 newly",
        "watched source(s): Newcomer Inc, Other Newcomer.",
        "They are recorded as history, not reported as news. Anything these",
        "sources publish from now on appears below like everything else.",
        "2 of them pass your rules: listed once below.",
        ""]


# ------------------------------------------------------------------ the same-run note

def test_the_note_is_on_the_flagged_seeded_rows_only():
    new = [_posting("Example Corp", "Backend Developer", 4, same=True)]
    seeded = [_posting("Example Corp", "Platform Engineer", 2, same=True),
              _posting("Newcomer Inc", "Data Engineer", 1, same=False)]
    body = render.render_text(_report(new=new, seeded=seeded))

    assert _block(body) == [
        _entry("Example Corp", "Platform Engineer", note=NOTE),
        _entry("Newcomer Inc", "Data Engineer")]
    # A NEW entry never carries it, whatever its row holds.
    assert "* Example Corp - Backend Developer" in _lines(body)
    assert body.count(NOTE) == 1


def test_the_note_follows_the_title_where_the_new_list_puts_its_flag():
    seeded = [_posting("Example Corp", "Talent Pool", 1, same=True, pipeline=True)]
    assert _block(render.render_text(_report(seeded=seeded))) == [
        _entry("Example Corp", "Talent Pool", note=NOTE)]


# ------------------------------------------------------------ without seeded rows

# Rendered by the digest before the block existed, with the clock frozen: the bytes a
# report without seeded rows must still produce.
GOLDEN_WITHOUT_SEEDED = "\n".join([
    "Vedetta - run 7 - 2026-12-15 12:00 UTC",
    "==============================================================",
    "",
    "NEW AND WORKABLE (2)",
    "--------------------------------------------------------------",
    "* Example Corp - Backend Developer [pipeline, not an opening]",
    "    Dublin, Ireland | published 2026-12-10 | score +4",
    "    [fits] platform work | [note] a talent pool",
    "    https://example.invalid/jobs/1",
    "",
    "",
    "Lower ranked - shown, not hidden",
    "--------------------------------------------------------------",
    "* Example Corp - Mobile Developer",
    "    location not stated | published date not supplied | score -2",
    "    [fits] platform work",
    "    https://example.invalid/jobs/1",
    "",
    "EXCLUDED BY YOUR PROFILE (1)",
    "--------------------------------------------------------------",
    "     1  outside your locations",
    "",
    "  Listed in full below, not dropped. If any of these should have",
    "  reached you, the fix is one line in profile.yaml.",
    "",
    "  - Sample Ltd - Platform Engineer | Toronto, Canada",
    "",
    "SOURCE HEALTH",
    "--------------------------------------------------------------",
    "1 ok, 0 returned nothing, 0 failed, 1 configured",
    "",
    "--------------------------------------------------------------",
    "Ranking is a transparent sum over the labels above. Nothing was",
    "dropped: anything your profile excluded is listed, with the reason.",
    "Disagree by editing rules.yaml or profile.yaml.",
])


def _without_seeded(seeded):
    new = [_posting("Example Corp", "Backend Developer", 4, pipeline=True),
           _posting("Example Corp", "Mobile Developer", -2, location=None,
                    published=None)]
    excluded = [_posting("Sample Ltd", "Platform Engineer", workable=False,
                         location="Toronto, Canada")]
    return _report(new=new, seeded=seeded, excluded=excluded,
                   reasons={"outside your locations": 1})


@pytest.mark.parametrize("seeded", [[], None], ids=["empty", "absent"])
def test_a_run_without_seeded_rows_renders_as_before(seeded):
    report = _without_seeded(seeded)
    assert render.render_text(report) == GOLDEN_WITHOUT_SEEDED
    assert render.subject(report) == "Vedetta: 2 new, 1 excluded"
