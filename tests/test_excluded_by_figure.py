"""EXCLUDED BY YOUR PROFILE: the postings excluded only by a figure read from the advert.

A rule that reads a figure from the advert (an `extract` rule, such as the example's
`seniority-far-above`) excludes a posting once its id is under `exclude_if`. When the
figure is misread - a company's age, a salary band, a number in boilerplate - the
posting would be one line of the plain list, with no reason, figure or link.
So the EXCLUDED block names those postings first, each with the reason, the figure
and the link, and leaves them out of the plain list after it.

What these tests hold down, on reports built here and rendered, and on one run made
for real with fake boards and rebuilt from the database:

* a posting qualifies when it has at least one blocking label (a label whose
  `explain` is one of its `blocked_by` reasons), every blocking label was produced
  by `rules` and carries a value, and every reason that excludes the posting is carried
  by one of its labels;
* the two heading lines and the three lines of an entry, word for word and in order;
  the link line is left out for a posting without one;
* at most 40 entries, the rest counted; the plain list holds the excluded postings
  not named above, capped at 40, with its own remainder;
* the block ends with one blank line in every case;
* with nothing that qualifies, the digest is byte for byte what it was before the
  list existed, live and rebuilt, and the subject never changes;
* the live and the rebuilt digest of one run name the same postings the same way.

Every employer here is invented.
"""
from __future__ import annotations

import itertools
import os
from datetime import datetime, timezone

import pytest

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.adapters.base import RawPosting
from vedetta.digest import rebuild, render

NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
RULE = "-" * 62
_IDS = itertools.count(1)

HEADING = ["  Excluded only by a figure read from the advert ({n}). A misread",
           "  figure hides a posting: check each against its advert."]
INTRO = ["  Listed in full below, not dropped. If any of these should have",
         "  reached you, the fix is one line in profile.yaml."]

FIGURE = "asks for 5 or more years of experience - figure read:"
OTHER_FIGURE = "asks for a degree level above yours - level read:"
LOCATION_OUT = "outside where you can work (Canada)"
LEVEL = "the title asks for a level above yours (principal)"


class _Frozen(datetime):
    """`datetime` with `now` held at NOW: the digest's date line, as the goldens do."""

    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(render, "datetime", _Frozen)


# --- building reports ------------------------------------------------------------------

def _label(explain, *, value=None, produced_by="rules", severity="blocking",
           rule_id="some-rule", kind="gate"):
    return {"rule_id": rule_id, "kind": kind, "severity": severity, "explain": explain,
            "value": value, "produced_by": produced_by, "confidence": None,
            "weight": None}


def _figure(value="6", explain=FIGURE):
    return _label(explain, value=value, rule_id="years-far")


# A label every row carries and none of them is blocked by: a blocking-label test that
# looked at every label instead of the blocking ones would see a profile label here.
PREFERRED = _label("in a preferred location (Ireland)", produced_by="profile",
                   severity="positive", rule_id="location-preferred", kind="geography")


def _row(employer, title, labels, blocked_by, *, location="Dublin, Ireland",
         url="default"):
    pid = next(_IDS)
    return {"posting_id": pid, "employer": employer, "channel": None, "title": title,
            "location": location,
            "url": (f"https://jobs.{employer.split()[0].lower()}.invalid/{pid}"
                    if url == "default" else url),
            "published_at": "2026-12-10", "labels": [PREFERRED] + list(labels),
            "score": 0, "platform": "first", "skills": None, "workable": False,
            "blocked_by": list(blocked_by)}


def _by_figure(employer, title, value="6", **kwargs):
    """A posting excluded by one figure rule and nothing else: it qualifies."""
    return _row(employer, title, [_figure(value)], [FIGURE], **kwargs)


def _by_location(employer, title, **kwargs):
    """A posting excluded by its location alone: it never qualifies."""
    out = _label(LOCATION_OUT, produced_by="profile", rule_id="location-excluded",
                 kind="geography")
    return _row(employer, title, [out], [LOCATION_OUT], **kwargs)


def _report(excluded, *, new=(), rebuilt=False):
    reasons: dict[str, int] = {}
    for posting in excluded:
        for reason in posting["blocked_by"]:
            reasons[reason] = reasons.get(reason, 0) + 1
    report = {"run_id": 7, "seeding": False,
              "polls": [{"employer": "Example Corp", "platform": "first",
                         "outcome": "ok", "count": 3, "note": None, "seeding": False,
                         "source_id": 1}],
              "new": list(new), "seeded": [], "excluded": list(excluded),
              "excluded_reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1])),
              "closed": 0, "sources": 1, "unwatched": []}
    if rebuilt:
        report["rebuilt"] = True
    return report


def _block(body: str) -> list[str]:
    """The EXCLUDED block: from its heading to the line before SOURCE HEALTH (or the
    next heading), blank lines included. [] without it."""
    lines = body.splitlines()
    starts = [i for i, line in enumerate(lines) if line.startswith("EXCLUDED BY YOUR")]
    if not starts:
        return []
    assert len(starts) == 1, starts
    out = []
    for i in range(starts[0], len(lines)):
        if i > starts[0] + 1 and i + 1 < len(lines) and lines[i + 1] == RULE:
            break
        out.append(lines[i])
    return out


def _after_intro(body: str) -> list[str]:
    """The block's lines after the fixed two-line paragraph and its blank line."""
    block = _block(body)
    at = block.index(INTRO[1])
    assert block[at + 1] == ""
    return block[at + 2:]


def _entry(posting, labels_line, *, url=True):
    lines = [f"  - {posting['employer']} - {posting['title']} | {posting['location']}",
             f"    {labels_line}"]
    if url:
        lines.append(f"    {posting['url']}")
    return lines


def _plain(posting):
    return f"  - {posting['employer']} - {posting['title']} | {posting['location']}"


# --- who qualifies -----------------------------------------------------------------------

def test_a_posting_excluded_only_by_a_figure_is_named_with_figure_and_link():
    """The heading, then the title line, the reason with the figure and the link, a
    blank line, then the plain list without the posting named above."""
    named = _by_figure("Example Corp", "Platform Engineer", "6")
    other = _by_location("Sample Ltd", "Data Engineer", location="Toronto, Canada")
    body = render.render_text(_report([named, other]))
    assert _after_intro(body) == [
        HEADING[0].format(n=1), HEADING[1],
        *_entry(named, f"[blocks] {FIGURE} 6"),
        "",
        _plain(other),
        "",
    ]
    assert body.count("Platform Engineer") == 1, "named twice in the digest"


def test_a_posting_also_excluded_by_its_location_is_not_named():
    both = _row("Example Corp", "Platform Engineer",
                [_figure("7"),
                 _label(LOCATION_OUT, produced_by="profile", rule_id="location-excluded")],
                [FIGURE, LOCATION_OUT], location="Toronto, Canada")
    body = render.render_text(_report([both]))
    assert "Excluded only by a figure" not in body
    assert _after_intro(body) == [_plain(both), ""]


def test_a_profile_label_with_a_value_does_not_qualify():
    """`level-too-senior` carries the word it read as its value, and is the
    profile's: a value alone is not a figure read from the advert."""
    level = _row("Example Corp", "Principal Engineer",
                 [_label(LEVEL, value="principal", produced_by="profile",
                         rule_id="level-too-senior")], [LEVEL])
    body = render.render_text(_report([level]))
    assert "Excluded only by a figure" not in body
    assert _after_intro(body) == [_plain(level), ""]


def test_a_rules_label_without_a_value_does_not_qualify():
    """A `when` rule (no figure) that excludes: nothing was read that could be
    misread, and the reason line would show no figure."""
    gate = _row("Example Corp", "Platform Engineer",
                [_label("requires a security clearance", rule_id="needs-clearance")],
                ["requires a security clearance"])
    body = render.render_text(_report([gate]))
    assert "Excluded only by a figure" not in body
    assert _after_intro(body) == [_plain(gate), ""]


def test_a_rules_label_with_an_empty_value_does_not_qualify():
    """A value must be truthy, the test `_labels_line` makes before printing it: an
    empty string is no figure, and the reason line would print none."""
    empty = _row("Example Corp", "Platform Engineer", [_figure("")], [FIGURE])
    body = render.render_text(_report([empty]))
    assert "Excluded only by a figure" not in body
    assert _after_intro(body) == [_plain(empty), ""]


def test_an_entry_without_a_location_says_so_as_the_plain_list_does():
    """The entry's first line is the plain list's line, fallback included."""
    nowhere = _by_figure("Example Corp", "Platform Engineer", "6", location=None)
    other = _by_location("Sample Ltd", "Data Engineer", location=None)
    body = render.render_text(_report([nowhere, other]))
    assert _after_intro(body) == [
        HEADING[0].format(n=1), HEADING[1],
        "  - Example Corp - Platform Engineer | location not stated",
        f"    [blocks] {FIGURE} 6",
        f"    {nowhere['url']}",
        "",
        "  - Sample Ltd - Data Engineer | location not stated",
        "",
    ]


def test_a_posting_with_no_blocking_label_does_not_qualify():
    """Its reason names no label it carries - the shape of the excluded posting in the
    golden digest of `vedetta/api`. Without "at least one blocking label" it would
    qualify, because every one of its zero blocking labels passes."""
    odd = _row("Example Corp", "Senior Manager",
               [_label("Asks for 10 years", value="10", rule_id="years")], ["years"])
    body = render.render_text(_report([odd]))
    assert "Excluded only by a figure" not in body
    assert _after_intro(body) == [_plain(odd), ""]


def test_an_excluded_posting_with_no_reason_at_all_is_not_named():
    """No `blocked_by` and so no blocking label: every one of its zero reasons is
    carried and every one of its zero blocking labels passes, yet nothing says a figure
    excluded it, though it carries a figure label."""
    bare = _row("Example Corp", "Platform Engineer", [_figure("7")], [])
    body = render.render_text(_report([bare]))
    assert "Excluded only by a figure" not in body
    assert _after_intro(body) == [_plain(bare), ""]


def test_two_figure_rules_both_with_values_qualify_and_print_only_the_blocking_labels():
    """Every blocking label passes, so the posting qualifies; the reason line is the
    blocking labels alone, in label order, not the row's other labels."""
    warning = _label("asks for more years than you have:", value="6",
                     severity="warning", rule_id="years-warn")
    two = _row("Example Corp", "Platform Engineer",
               [warning, _figure("6"), _figure("3", OTHER_FIGURE)],
               [FIGURE, OTHER_FIGURE])
    body = render.render_text(_report([two]))
    assert _after_intro(body) == [
        HEADING[0].format(n=1), HEADING[1],
        *_entry(two, f"[blocks] {FIGURE} 6 | [blocks] {OTHER_FIGURE} 3"),
        "",
    ]


def test_an_entry_without_a_link_has_two_lines():
    """A posting stored without a url, as the NEW list prints it: no link line, and
    nothing in its place."""
    bare = _by_figure("Example Corp", "Platform Engineer", "8", url=None)
    linked = _by_figure("Sample Ltd", "Data Engineer", "9")
    body = render.render_text(_report([bare, linked]))
    assert _after_intro(body) == [
        HEADING[0].format(n=2), HEADING[1],
        *_entry(bare, f"[blocks] {FIGURE} 8", url=False),
        *_entry(linked, f"[blocks] {FIGURE} 9"),
        "",
    ]


# --- the caps ----------------------------------------------------------------------------

def _many_by_figure(n):
    return [_by_figure(f"Figure Co {i:02d}", f"Engineer {i:02d}", str(5 + i % 6))
            for i in range(n)]


def _many_by_location(n):
    return [_by_location(f"Elsewhere Co {i:02d}", f"Analyst {i:02d}",
                         location="Toronto, Canada") for i in range(n)]


def test_41_qualifying_name_40_and_the_41st_stays_in_a_long_plain_list():
    """41 qualify and 45 do not: 40 entries, "1 more of these", then a plain list of
    46 - the 41st first, in report order - printed 40, "6 more"."""
    figures, others = _many_by_figure(41), _many_by_location(45)
    body = render.render_text(_report(figures + others))
    lines = _after_intro(body)
    expected = [HEADING[0].format(n=41), HEADING[1]]
    for posting in figures[:40]:
        expected += _entry(posting, f"[blocks] {FIGURE} {posting['labels'][1]['value']}")
    expected += ["  ... and 1 more of these, all visible in the interface", ""]
    expected += [_plain(p) for p in (figures[40:] + others)[:40]]
    expected += ["  ... and 6 more, all visible in the interface", ""]
    assert lines == expected
    assert _block(body)[0] == "EXCLUDED BY YOUR PROFILE (86)"
    assert f"    {LOCATION_OUT}" not in lines
    assert any(line == f"    45  {LOCATION_OUT}" for line in _block(body))
    assert any(line == f"    41  {FIGURE}" for line in _block(body))


def test_exactly_40_qualifying_print_no_remainder_line():
    figures = _many_by_figure(40)
    lines = _after_intro(render.render_text(_report(figures)))
    assert len([line for line in lines if line.startswith("  - ")]) == 40
    assert not any("more of these" in line for line in lines)
    assert lines[-1] == "" and lines[-2] == f"    {figures[-1]['url']}"


def test_a_plain_list_of_exactly_40_beside_a_named_one_has_no_remainder_line():
    """One named, 40 others: the plain list fills its cap and says nothing more, and
    the block still ends with one blank line."""
    named = _by_figure("Example Corp", "Platform Engineer")
    others = _many_by_location(40)
    body = render.render_text(_report([named] + others))
    lines = _after_intro(body)
    assert lines == [
        HEADING[0].format(n=1), HEADING[1],
        *_entry(named, f"[blocks] {FIGURE} 6"),
        "",
        *[_plain(p) for p in others],
        "",
    ]
    assert not any(line.startswith("  ... and") for line in lines)


def test_a_reason_no_label_carries_keeps_a_figure_posting_out_of_the_named_list():
    """A figure label qualifies, but a second reason has no label: something else may
    have excluded it, so it is not named, and the block is the plain one."""
    stale = _row("Example Corp", "Platform Engineer", [_figure("7")],
                 [FIGURE, LOCATION_OUT])
    body = render.render_text(_report([stale]))
    assert "Excluded only by a figure" not in body
    assert _after_intro(body) == [_plain(stale), ""]


def test_every_excluded_posting_named_above_leaves_one_blank_line_at_the_end():
    """The plain list is empty: the block still ends with exactly one blank line
    before SOURCE HEALTH."""
    figures = _many_by_figure(3)
    body = render.render_text(_report(figures))
    lines = body.splitlines()
    at = lines.index("SOURCE HEALTH")
    assert lines[at - 1] == "" and lines[at - 2] == f"    {figures[-1]['url']}"
    assert _after_intro(body)[-1] == ""
    assert _after_intro(body)[-2] != ""


# --- nothing that qualifies: the digest as it was ---------------------------------------

# Rendered by the digest before the list existed, with the clock frozen: the bytes a
# report with nothing to name must still produce. The excluded rows cover the three
# ways of not qualifying: another reason as well, a figure-less rule, and no blocking
# label at all.
GOLDEN_LIVE = "\n".join([
    "Vedetta - run 7 - 2026-12-15 12:00 UTC",
    "==============================================================",
    "",
    "NEW AND WORKABLE (0)",
    "--------------------------------------------------------------",
    "None that your profile says you could take on. The ones that",
    "were excluded are listed further down with the reason.",
    "EXCLUDED BY YOUR PROFILE (3)",
    "--------------------------------------------------------------",
    "     1  asks for 5 or more years of experience - figure read:",
    "     1  outside where you can work (Canada)",
    "     1  requires a security clearance",
    "     1  years",
    "",
    "  Listed in full below, not dropped. If any of these should have",
    "  reached you, the fix is one line in profile.yaml.",
    "",
    "  - Example Corp - Platform Engineer | Toronto, Canada",
    "  - Sample Ltd - Data Engineer | Dublin, Ireland",
    "  - Fictional Labs - Senior Manager | Galway, Ireland",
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

GOLDEN_REBUILT_HEAD = "\n".join([
    "Vedetta - run 7 - 2026-12-15 12:00 UTC",
    "==============================================================",
    "",
    "REBUILT AFTER THE FACT. This run's digest was never delivered,",
    "so it has been reassembled from the database. The postings were",
    "first seen on the date of the run above, NOT today: check each",
    "one is still open before spending time on it.",
    "The NOT WATCHED list is not rebuilt: it describes today, not that run.",
    "The closed count is not rebuilt either: it is reported as zero.",
    "A rebuilt digest carries no list of sources still polled but",
    "absent from the watchlist file.",
    "",
])


def _nothing_to_name(rebuilt=False):
    both = _row("Example Corp", "Platform Engineer",
                [_figure("7"),
                 _label(LOCATION_OUT, produced_by="profile", rule_id="location-excluded")],
                [FIGURE, LOCATION_OUT], location="Toronto, Canada")
    gate = _row("Sample Ltd", "Data Engineer",
                [_label("requires a security clearance", rule_id="needs-clearance")],
                ["requires a security clearance"])
    odd = _row("Fictional Labs", "Senior Manager",
               [_label("Asks for 10 years", value="10", rule_id="years")], ["years"],
               location="Galway, Ireland")
    return _report([both, gate, odd], rebuilt=rebuilt)


def test_a_live_digest_with_nothing_to_name_is_unchanged():
    report = _nothing_to_name()
    assert render.render_text(report) == GOLDEN_LIVE
    assert render.subject(report) == "Vedetta: nothing new, 3 excluded"


def test_a_rebuilt_digest_with_nothing_to_name_is_unchanged():
    report = _nothing_to_name(rebuilt=True)
    _, _, tail = GOLDEN_LIVE.partition("\n\n")
    assert render.render_text(report) == GOLDEN_REBUILT_HEAD + "\n" + tail
    assert render.subject(report) == "Vedetta [rebuilt]: nothing new, 3 excluded"


def test_the_subject_does_not_change_when_postings_are_named():
    report = _report([_by_figure("Example Corp", "Platform Engineer"),
                      _by_location("Sample Ltd", "Data Engineer")])
    assert render.subject(report) == "Vedetta: nothing new, 2 excluded"


# --- a live run and its rebuild -----------------------------------------------------------

HERE = "Dublin, Ireland"
ELSEWHERE = "Toronto, Canada"
YEARS = "We ask for {n} years of experience in production systems."


@pytest.fixture()
def world(tmp_path, offline_config, monkeypatch):
    """The example configuration with `seniority-far-above` under `exclude_if`, and
    one fake board that serves a text with each posting."""
    path = os.path.join(offline_config, "profile.example.yaml")
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    assert "  # - seniority-far-above\n" in text, "the example profile changed"
    with open(os.path.join(offline_config, "profile.yaml"), "w", encoding="utf-8") as out:
        out.write(text.replace("  # - seniority-far-above\n", "  - seniority-far-above\n"))
    cfg = config_mod.load(tmp_path, offline_config)
    assert "seniority-far-above" in cfg.profile.exclude_if
    conn = db_mod.connect(cfg.db_path)
    conn.execute("INSERT INTO employer (id, key, display_name) VALUES (1, 'example-corp',"
                 " 'Example Corp')")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, verified_on)"
                 " VALUES (1, 1, 'first', 'examplecorp', '2026-12-22')")
    conn.commit()
    listing: list = []

    class Board:
        def __init__(self):
            self.notes = []
            self.incomplete = False

        def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
            return list(listing)

    monkeypatch.setitem(run_mod.ADAPTERS, "first", Board)
    yield cfg, conn, listing
    conn.close()


def _posting(key, title, location, text, url=True):
    return RawPosting(platform_key=key, title=title, location=location, text=text,
                      url=f"https://jobs.example.invalid/{key}" if url else None)


def _named_lines(report) -> list[str]:
    lines = _after_intro(render.render_text(report))
    if not lines or not lines[0].startswith("  Excluded only by a figure"):
        return []
    return lines[:lines.index("")]


def test_the_live_and_the_rebuilt_digest_name_the_same_postings(world):
    cfg, conn, listing = world
    listing.append(_posting("seed", "Infrastructure Engineer", HERE, "Nothing here."))
    run_mod.execute(conn, cfg, trigger="schedule")          # the source seeds
    listing[:] = [
        _posting("a", "Cloud Engineer", HERE, YEARS.format(n=7)),
        _posting("b", "Platform Engineer", HERE, YEARS.format(n=7),
                 url=False),
        _posting("c", "Site Reliability Engineer", ELSEWHERE, YEARS.format(n=7)),
        _posting("d", "DevOps Engineer", HERE, "Nothing here either."),
    ]
    live = run_mod.execute(conn, cfg, trigger="manual")
    rebuilt = rebuild.report_for(conn, cfg, live["run_id"])
    assert sorted(p["title"] for p in live["excluded"]) == sorted(
        p["title"] for p in rebuilt["excluded"]) == [
        "Cloud Engineer", "Platform Engineer", "Site Reliability Engineer"]

    named = _named_lines(live)
    assert named == _named_lines(rebuilt)
    figure = next(line for line in named if line.startswith("    [blocks]"))
    assert named == [
        HEADING[0].format(n=2), HEADING[1],
        f"  - Example Corp - Cloud Engineer | {HERE}", figure,
        "    https://jobs.example.invalid/a",
        f"  - Example Corp - Platform Engineer | {HERE}", figure,
    ]
    assert figure.endswith(" - figure read: 7")
    for report in (live, rebuilt):
        plain = _after_intro(render.render_text(report))[len(named) + 1:]
        assert plain == [f"  - Example Corp - Site Reliability Engineer | {ELSEWHERE}",
                         ""]


# --- a reason that no label carries -----------------------------------------------------

def _first_run_then(world, listing_now):
    cfg, conn, listing = world
    listing.append(_posting("seed", "Infrastructure Engineer", HERE, "Nothing here."))
    run_mod.execute(conn, cfg, trigger="schedule")          # the source seeds
    listing[:] = listing_now
    live = run_mod.execute(conn, cfg, trigger="manual")
    return cfg, conn, live


def test_a_reason_left_behind_by_a_relabel_without_a_profile_names_nothing(world):
    """Excluded live by a figure and by its location; a relabel with a profile that is
    not configured removes the location label and leaves its reason in `blocked_by`.
    Rebuilt, the posting's one blocking label is the figure's, but its location may
    have excluded it too: no heading, live or rebuilt."""
    cfg, conn, live = _first_run_then(world, [
        _posting("c", "Site Reliability Engineer", ELSEWHERE, YEARS.format(n=7))])
    assert [p["title"] for p in live["excluded"]] == ["Site Reliability Engineer"]
    assert len(live["excluded"][0]["blocked_by"]) == 2
    assert "Excluded only by a figure" not in render.render_text(live)

    bare = config_mod.Config(root=cfg.root, settings=cfg.settings, rules=cfg.rules,
                             profile_doc={})
    assert not bare.profile.configured
    run_mod.relabel(conn, bare)
    rebuilt = rebuild.report_for(conn, cfg, live["run_id"])
    posting = rebuilt["excluded"][0]
    assert len(posting["blocked_by"]) == 2
    assert [label["produced_by"] for label in render._blocking_labels(posting)] == ["rules"]
    body = render.render_text(rebuilt)
    assert "Excluded only by a figure" not in body
    assert _after_intro(body) == [_plain(posting), ""]


def test_a_reason_containing_a_semicolon_is_split_by_a_rebuild_and_names_nothing(world):
    """A second reason whose wording contains "; " is stored joined with the first
    and read back as three: the figure label carries one of them, no label carries
    the others. Live it is two reasons, both carried, one of them without a figure."""
    cfg, conn, listing = world
    cfg.rules["rules"].append({
        "id": "needs-visa", "kind": "gate", "severity": "blocking", "field": "body",
        "when": r"(?i)work permit", "explain": "needs a work permit; no sponsorship"})
    cfg.profile_doc["exclude_if"].append("needs-visa")
    cfg, conn, live = _first_run_then(world, [
        _posting("a", "Cloud Engineer", HERE,
                 YEARS.format(n=7) + " You need a work permit.")])
    assert [p["title"] for p in live["excluded"]] == ["Cloud Engineer"]
    assert len(live["excluded"][0]["blocked_by"]) == 2
    assert "Excluded only by a figure" not in render.render_text(live)

    rebuilt = rebuild.report_for(conn, cfg, live["run_id"])
    posting = rebuilt["excluded"][0]
    assert len(posting["blocked_by"]) == 3
    assert [label["produced_by"] for label in render._blocking_labels(posting)] == ["rules"]
    body = render.render_text(rebuilt)
    assert "Excluded only by a figure" not in body
    assert _after_intro(body) == [_plain(posting), ""]


# --- the postings a relabel folds, and which digest names them -----------------------------

def _titles_named(report) -> list[str]:
    """The titles under the heading: the first line of each entry, `  - Employer -
    Title | where`."""
    if not _block(render.render_text(report)):
        return []
    return [line.split(" - ", 2)[2].split(" | ")[0]
            for line in _named_lines(report) if line.startswith("  - ")]


def test_only_the_digest_rebuilt_for_the_run_that_saw_a_folded_posting_first_names_it(world):
    """The figure rule's id leaves `exclude_if`, three runs follow, then it returns
    and a relabel folds what they stored. A rebuilt digest reads the verdicts as they
    stand: the run that saw the posting first, and while its source was not seeding,
    names it; the seeding run that recorded another, and a run after, do not. A run
    made after the relabel names a new posting the same way."""
    cfg, conn, listing = world
    cfg.profile_doc["exclude_if"].remove("seniority-far-above")
    listing[:] = [_posting("s", "Infrastructure Engineer", HERE, YEARS.format(n=7))]
    seeding = run_mod.execute(conn, cfg, trigger="schedule")
    listing[:] += [_posting("a", "Cloud Engineer", HERE, YEARS.format(n=7))]
    first = run_mod.execute(conn, cfg, trigger="manual")
    listing[:] += [_posting("d", "DevOps Engineer", HERE, "Nothing here either.")]
    later = run_mod.execute(conn, cfg, trigger="manual")
    assert [p["title"] for p in first["new"]] == ["Cloud Engineer"]
    assert first["excluded"] == [] and later["excluded"] == []

    cfg.profile_doc["exclude_if"].append("seniority-far-above")
    stats = run_mod.relabel(conn, cfg)
    assert stats["to_excluded"] == 2        # the seeded posting and the other one

    assert _titles_named(rebuild.report_for(conn, cfg, first["run_id"])) == ["Cloud Engineer"]
    assert _titles_named(rebuild.report_for(conn, cfg, later["run_id"])) == []
    assert rebuild.report_for(conn, cfg, seeding["run_id"])["excluded"] == []
    assert "Excluded only by a figure" not in render.render_text(
        rebuild.report_for(conn, cfg, seeding["run_id"]))

    listing[:] += [_posting("n", "Network Engineer", HERE, YEARS.format(n=8))]
    after = run_mod.execute(conn, cfg, trigger="manual")
    assert _titles_named(after) == ["Network Engineer"]
    assert "Cloud Engineer" not in render.render_text(after)
