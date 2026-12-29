"""Polled sources the watchlist file no longer mentions (ADR-0024).

The sync only inserts and updates, so deleting an entry from the file leaves its
rows enabled and verified, and they are still polled. `run.unlisted` names each such
row; the digest, the dashboard and the Sources page show it every day; nothing is
switched off. Every employer, platform and board here is invented.
"""
from __future__ import annotations

import copy
import importlib
import os
import shutil
from datetime import date, datetime, timezone

import pytest
import yaml

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.api import reads
from vedetta.digest import rebuild, render

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLES = os.path.join(ROOT, "config")
NOW = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)

HEADING = "STILL POLLED, NOT IN THE WATCHLIST FILE (read: watchlist.yaml)"
CLOSING = ["  (deleting an entry switches nothing off; to stop one, put it back with",
           "  enabled: false; nothing was changed)"]
EMPLOYER_GONE = "the employer is not in the file"
SOURCE_GONE = "this source is not in the file, the employer is"
DASH_HEADING = "<h2>Still polled, not in the watchlist file</h2>"
DASH_SENTENCE = ("Deleting an entry from the file switches nothing off. To stop one, "
                 "put it back with enabled: false.")
TAG = '<span class="tag warning">not in the watchlist file</span>'
# A date or a timestamp is bound through sqlite3's default adapters, deprecated since
# Python 3.12 (ADR-0024, "What is not proven"): the warning is expected, and only it.
DATE_ADAPTER_WARNING = ("ignore:The default date(time)? adapter is deprecated"
                        ":DeprecationWarning")

# Platforms with no adapter in this build: a run polls them without reaching anybody
# (the poll is recorded as an error, "this build has no adapter").
FULL = {"employers": [
    {"key": "alpha-works", "display_name": "Alpha Works",
     "careers_url": "https://alpha.example.invalid/careers",
     "sources": [
         {"platform": "ulboard", "identifier": "alpha", "verified_on": "2026-12-01"},
         {"platform": "ulboard", "identifier": "alpha-two", "verified_on": "2026-12-01"},
     ]},
    {"key": "beta-labs", "display_name": "beta Labs",
     "sources": [
         {"platform": "ulother", "identifier": "beta-a", "verified_on": "2026-12-01"},
         {"platform": "ulboard", "identifier": "beta-z", "verified_on": "2026-12-01"},
     ]},
    {"key": "gamma-yard", "display_name": "Gamma Yard",
     "sources": [
         {"platform": "ulboard", "identifier": 4711, "verified_on": "2026-12-01"},
     ]},
    {"key": "delta-off", "display_name": "Delta Off", "enabled": False,
     "sources": [
         {"platform": "ulboard", "identifier": "delta", "verified_on": "2026-12-01"},
     ]},
    {"key": "epsilon-new", "display_name": "Epsilon New",
     "sources": [{"platform": "ulboard", "identifier": "epsilon"}]},
]}


class _Frozen(datetime):
    """`datetime` with `now` held at NOW: the digest's date line."""

    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(render, "datetime", _Frozen)


def _without(doc: dict, employer: str | None = None,
             source: tuple[str, str] | None = None) -> dict:
    """`doc` with one employer, or one (key, identifier) source, deleted."""
    doc = copy.deepcopy(doc)
    if employer is not None:
        doc["employers"] = [e for e in doc["employers"] if e["key"] != employer]
    if source is not None:
        for e in doc["employers"]:
            if e["key"] == source[0]:
                e["sources"] = [s for s in e["sources"] if s["identifier"] != source[1]]
    return doc


def _config_dir(tmp_path, watchlist, name: str = "watchlist.yaml") -> str:
    """A configuration directory: the shipped profile, rules and settings, and
    `watchlist` (a mapping, or YAML text) under `name`."""
    directory = tmp_path / "config"
    directory.mkdir(exist_ok=True)
    for other in ("profile", "rules", "settings"):
        shutil.copy(os.path.join(EXAMPLES, f"{other}.example.yaml"),
                    directory / f"{other}.example.yaml")
    for stale in ("watchlist.yaml", "watchlist.example.yaml"):
        (directory / stale).unlink(missing_ok=True)
    text = watchlist if isinstance(watchlist, str) else yaml.safe_dump(watchlist)
    (directory / name).write_text(text, encoding="utf-8")
    return str(directory)


def _load(tmp_path, watchlist, name: str = "watchlist.yaml"):
    return config_mod.load(tmp_path, _config_dir(tmp_path, watchlist, name))


def _synced(tmp_path, watchlist=FULL):
    """A database the full file was synced into, and its connection."""
    cfg = _load(tmp_path, watchlist)
    conn = db_mod.connect(cfg.db_path)
    config_mod.sync_watchlist(conn, cfg.watchlist)
    return conn


def _run(conn, cfg) -> tuple[int, dict]:
    run_id = run_mod.start_run(conn, "schedule", False)
    return run_id, run_mod.execute_in(conn, cfg, run_id)


def _enabled(conn) -> list[tuple]:
    return [tuple(r) for r in conn.execute(
        """SELECT e.key, s.identifier, e.enabled, s.enabled FROM source s
           JOIN employer e ON e.id = s.employer_id ORDER BY s.id""")]


def _seen(rows) -> list[tuple]:
    return [(r["employer_name"], r["platform"], r["identifier"], r["missing"])
            for r in rows]


def _block(body: str) -> list[str]:
    lines = body.splitlines()
    start = lines.index(next(line for line in lines if line.startswith("STILL POLLED")))
    end = lines.index(CLOSING[-1], start)
    return lines[start:end + 1]


def _report(unlisted, **extra) -> dict:
    report = {"run_id": 7, "seeding": False, "polls": [], "new": [], "seeded": [],
              "excluded": [], "excluded_reasons": {}, "closed": 0, "sources": 3,
              "unwatched": []}
    report.update(extra)
    if unlisted is not None:
        report["unlisted"] = unlisted
    return report


# ------------------------------------------------------------------ the run itself

def test_an_employer_deleted_from_the_file_is_still_polled_enabled_and_named(tmp_path):
    conn = _synced(tmp_path)
    before = _enabled(conn)
    cfg = _load(tmp_path, _without(FULL, employer="beta-labs"))
    config_mod.sync_watchlist(conn, cfg.watchlist)    # what `vedetta run` does first

    _run_id, report = _run(conn, cfg)

    assert _enabled(conn) == before
    polled = {(s["employer_key"], s["identifier"]) for s in run_mod.verified_sources(conn)}
    assert {("beta-labs", "beta-a"), ("beta-labs", "beta-z")} <= polled
    assert _seen(report["unlisted"]) == [
        ("beta Labs", "ulboard", "beta-z", "employer"),
        ("beta Labs", "ulother", "beta-a", "employer")]
    assert report["watchlist_file"] == "watchlist.yaml"
    assert "2 polled, not in watchlist file" in render.subject(report)
    assert _block(render.render_text(report)) == [
        HEADING,
        f"  beta Labs (ulboard beta-z): {EMPLOYER_GONE}",
        f"  beta Labs (ulother beta-a): {EMPLOYER_GONE}",
        *CLOSING]


def test_a_deleted_source_of_a_kept_employer_is_listed_as_source_missing(tmp_path):
    """Alpha Works keeps a second source on the same platform: the deleted one is
    still found, by its identifier."""
    conn = _synced(tmp_path)
    cfg = _load(tmp_path, _without(FULL, source=("alpha-works", "alpha-two")))

    rows = run_mod.unlisted(conn, cfg.watchlist)

    assert _seen(rows) == [("Alpha Works", "ulboard", "alpha-two", "source")]
    assert rows[0]["employer_key"] == "alpha-works"
    assert _block(render.render_text(_report(rows, watchlist_file="watchlist.yaml"))) == [
        HEADING, f"  Alpha Works (ulboard alpha-two): {SOURCE_GONE}", *CLOSING]


def test_an_employer_moved_source_is_listed_under_the_employer_left(tmp_path):
    """The same platform and identifier written under another employer: the sync
    adds a row for the new one and leaves the old row polled, so the old row is
    listed. The key is part of the comparison."""
    conn = _synced(tmp_path)
    doc = _without(FULL, source=("alpha-works", "alpha-two"))
    doc["employers"][1]["sources"].append(
        {"platform": "ulboard", "identifier": "alpha-two", "verified_on": "2026-12-01"})
    cfg = _load(tmp_path, doc)

    assert _seen(run_mod.unlisted(conn, cfg.watchlist)) == [
        ("Alpha Works", "ulboard", "alpha-two", "source")]


def test_a_disabled_or_unverified_row_absent_from_the_file_is_not_listed(tmp_path):
    """Only what the run polls: a switched-off employer, a switched-off source and a
    source nobody confirmed are not polled, so they are not listed either."""
    conn = _synced(tmp_path)
    x = conn.execute
    x("INSERT INTO employer (key, display_name, enabled) VALUES ('off-co', 'Off Co', 0)")
    x("INSERT INTO employer (key, display_name, enabled) VALUES ('on-co', 'On Co', 1)")
    for key, identifier, verified, enabled in [
            ("off-co", "off-routed", "2026-12-01", 1),      # employer switched off
            ("on-co", "on-switched", "2026-12-01", 0),      # source switched off
            ("on-co", "on-unconfirmed", None, 1),           # never confirmed
            ("on-co", "on-polled", "2026-12-01", 1)]:       # polled: listed
        x("INSERT INTO source (employer_id, platform, identifier, verified_on, enabled) "
          "VALUES ((SELECT id FROM employer WHERE key = ?), 'ulboard', ?, ?, ?)",
          (key, identifier, verified, enabled))
    conn.commit()
    cfg = _load(tmp_path, FULL)

    assert _seen(run_mod.unlisted(conn, cfg.watchlist)) == [
        ("On Co", "ulboard", "on-polled", "employer")]


@pytest.mark.parametrize("text", ["", "employers: []\n", "# all gone\n"],
                         ids=["empty", "no-employers", "comment-only"])
def test_an_empty_watchlist_lists_every_polled_row_and_disables_none(tmp_path, text):
    conn = _synced(tmp_path)
    before = _enabled(conn)
    cfg = _load(tmp_path, text)
    config_mod.sync_watchlist(conn, cfg.watchlist)
    changes = conn.total_changes

    rows = run_mod.unlisted(conn, cfg.watchlist)

    assert conn.total_changes == changes
    assert _enabled(conn) == before
    assert _seen(rows) == [
        ("Alpha Works", "ulboard", "alpha", "employer"),
        ("Alpha Works", "ulboard", "alpha-two", "employer"),
        ("beta Labs", "ulboard", "beta-z", "employer"),
        ("beta Labs", "ulother", "beta-a", "employer"),
        ("Gamma Yard", "ulboard", "4711", "employer")]


def test_a_complete_file_renders_the_digest_as_before(tmp_path):
    """Nothing in the file is missing: no block, no subject bit, and the body and
    subject are byte for byte those of a report from before the list existed."""
    conn = _synced(tmp_path)
    cfg = _load(tmp_path, FULL)
    _run_id, report = _run(conn, cfg)

    assert report["unlisted"] == []
    older = {k: v for k, v in report.items() if k not in ("unlisted", "watchlist_file")}
    assert render.render_text(report) == render.render_text(older)
    assert render.subject(report) == render.subject(older)
    assert "STILL POLLED" not in render.render_text(report)
    assert "not in watchlist file" not in render.subject(report)


def test_the_subject_counts_sources_and_sits_after_the_failing_ones(tmp_path):
    """One employer with two sources deleted is two: the bit counts rows. It comes
    right after "sources failing" and before "silent"."""
    rows = [{"employer_key": "beta-labs", "employer_name": "beta Labs",
             "platform": p, "identifier": i, "missing": "employer", "source_id": n}
            for n, (p, i) in enumerate([("ulboard", "beta-z"), ("ulother", "beta-a")])]
    polls = [{"employer": "Alpha Works", "platform": "ulboard", "outcome": "error",
              "count": 0, "note": None, "source_id": 1},
             {"employer": "Gamma Yard", "platform": "ulboard", "outcome": "error",
              "count": 0, "note": None, "source_id": 2}]
    silent = [{"source_id": 2, "runs": 12, "last_ok_run": None}]
    report = _report(rows, polls=polls, silent=silent)

    assert render.subject(report) == ("Vedetta: nothing new, 1 source failing, "
                                      "2 polled, not in watchlist file, 1 source silent")
    assert render.subject(_report(rows[:1])) == (
        "Vedetta: nothing new, 1 polled, not in watchlist file")
    assert render.subject(_report([])) == "Vedetta: nothing new"
    assert render.subject(_report(None)) == "Vedetta: nothing new"


def test_the_gap_says_not_in_the_watchlist_file_and_the_api_answer_does_not(tmp_path):
    """Epsilon New is in the file, Zeta Gone is not: only Zeta Gone's gap gains the
    words. Without a watchlist, and in the API's answer, every gap is as before."""
    conn = _synced(tmp_path)
    conn.execute("INSERT INTO employer (key, display_name) VALUES ('zeta-gone', 'Zeta Gone')")
    conn.commit()
    cfg = _load(tmp_path, FULL)

    gaps = {r["key"]: r["gap"] for r in run_mod.unwatched(conn, cfg.watchlist)}
    assert gaps == {"epsilon-new": "never confirmed",
                    "zeta-gone": "never confirmed, not in the watchlist file"}
    assert {r["key"]: r["gap"] for r in run_mod.unwatched(conn)} == {
        "epsilon-new": "never confirmed", "zeta-gone": "never confirmed"}
    answered = reads.sources(cfg.db_path)
    assert {r["key"]: r["gap"] for r in answered["unwatched"]} == {
        "epsilon-new": "never confirmed", "zeta-gone": "never confirmed"}

    _run_id, report = _run(conn, cfg)
    body = render.render_text(report)
    assert "      no open postings - never confirmed, not in the watchlist file" in body
    assert "      no open postings - never confirmed" in body.splitlines()


def test_the_example_file_is_named_when_it_is_the_file_read(tmp_path):
    conn = _synced(tmp_path)
    cfg = _load(tmp_path, _without(FULL, employer="gamma-yard"),
                name="watchlist.example.yaml")

    _run_id, report = _run(conn, cfg)

    assert report["watchlist_file"] == "watchlist.example.yaml"
    assert _block(render.render_text(report)) == [
        "STILL POLLED, NOT IN THE WATCHLIST FILE (read: watchlist.example.yaml)",
        f"  Gamma Yard (ulboard 4711): {EMPLOYER_GONE}", *CLOSING]


def test_rows_are_sorted_by_name_ignoring_case_then_platform_then_identifier(tmp_path):
    conn = _synced(tmp_path)
    cfg = _load(tmp_path, {"employers": [
        {"key": "alpha-works", "sources": [
            {"platform": "ulboard", "identifier": "alpha"}]},
        {"key": "beta-labs"}]})

    rows = run_mod.unlisted(conn, cfg.watchlist)

    assert _seen(rows) == [
        ("Alpha Works", "ulboard", "alpha-two", "source"),
        ("beta Labs", "ulboard", "beta-z", "source"),
        ("beta Labs", "ulother", "beta-a", "source"),
        ("Gamma Yard", "ulboard", "4711", "employer")]
    assert _block(render.render_text(_report(rows, watchlist_file="watchlist.yaml"))) == [
        HEADING,
        f"  Alpha Works (ulboard alpha-two): {SOURCE_GONE}",
        f"  beta Labs (ulboard beta-z): {SOURCE_GONE}",
        f"  beta Labs (ulother beta-a): {SOURCE_GONE}",
        f"  Gamma Yard (ulboard 4711): {EMPLOYER_GONE}",
        *CLOSING]


def test_the_block_comes_after_not_watched_and_is_absent_when_empty():
    unwatched = [{"display_name": "Zeta Gone", "careers_url": None,
                  "gap": "never confirmed"}]
    row = {"employer_name": "Alpha Works", "platform": "ulboard",
           "identifier": "alpha", "missing": "employer"}
    body = render.render_text(_report([row], unwatched=unwatched,
                                      watchlist_file="watchlist.yaml")).splitlines()
    note = body.index("  (listed so the gap is visible; absence here would look like silence)")
    assert body[note + 1:note + 6] == [
        "", HEADING, f"  Alpha Works (ulboard alpha): {EMPLOYER_GONE}", *CLOSING]

    for empty in ([], None):
        text = render.render_text(_report(empty, unwatched=unwatched))
        assert "STILL POLLED" not in text and "enabled: false; nothing was changed" not in text


def test_a_rebuilt_digest_carries_an_empty_list(tmp_path):
    conn = _synced(tmp_path)
    cfg = _load(tmp_path, _without(FULL, employer="beta-labs"))
    run_id, live = _run(conn, cfg)
    assert len(live["unlisted"]) == 2

    rebuilt = rebuild.report_for(conn, cfg, run_id)

    assert rebuilt["unlisted"] == []
    assert "STILL POLLED, NOT IN THE WATCHLIST FILE" not in render.render_text(rebuilt)
    assert "not in watchlist file" not in render.subject(rebuilt)


def test_unlisted_writes_nothing(tmp_path):
    conn = _synced(tmp_path)
    before = _enabled(conn)
    changes = conn.total_changes
    cfg = _load(tmp_path, {"employers": []})

    assert len(run_mod.unlisted(conn, cfg.watchlist)) == 5
    run_mod.unwatched(conn, cfg.watchlist)

    assert conn.total_changes == changes
    assert _enabled(conn) == before


# ---------------------------------------------- every shape the loader lets through

def _after_sync(tmp_path, text):
    """`text` synced as the file and then compared with itself: nothing it names
    may come back as unlisted."""
    cfg = _load(tmp_path, text)
    conn = db_mod.connect(cfg.db_path)
    config_mod.sync_watchlist(conn, cfg.watchlist)
    return conn, cfg


@pytest.mark.parametrize("text", [
    # an identifier YAML reads as a number, a boolean, a real
    "employers:\n- key: n-co\n  sources:\n  - {platform: ulboard, identifier: 4711,"
    " verified_on: '2026-12-01'}\n",
    "employers:\n- key: b-co\n  sources:\n  - {platform: ulboard, identifier: yes,"
    " verified_on: '2026-12-01'}\n",
    "employers:\n- key: f-co\n  sources:\n  - {platform: ulboard, identifier: 1.0e+20,"
    " verified_on: '2026-12-01'}\n",
    # a key YAML reads as a number, a real, a boolean, a date
    "employers:\n- key: 1234\n  sources:\n  - {platform: ulboard, identifier: k,"
    " verified_on: '2026-12-01'}\n",
    "employers:\n- key: 1.0e+20\n  sources:\n  - {platform: ulboard, identifier: k,"
    " verified_on: '2026-12-01'}\n",
    "employers:\n- key: on\n  sources:\n  - {platform: ulboard, identifier: k,"
    " verified_on: '2026-12-01'}\n",
    "employers:\n- key: 2026-11-30\n  sources:\n  - {platform: ulboard, identifier: k,"
    " verified_on: '2026-12-01'}\n",
    # a platform in capitals: stored and compared as written
    "employers:\n- key: c-co\n  sources:\n  - {platform: ULBoard, identifier: k,"
    " verified_on: '2026-12-01'}\n",
    # a platform YAML reads as a number
    "employers:\n- key: p-co\n  sources:\n  - {platform: 7, identifier: k,"
    " verified_on: '2026-12-01'}\n",
    # the same employer twice
    "employers:\n- key: d-co\n  sources:\n  - {platform: ulboard, identifier: one,"
    " verified_on: '2026-12-01'}\n- key: d-co\n  sources:\n  - {platform: ulboard,"
    " identifier: two, verified_on: '2026-12-01'}\n",
    # the same source twice
    "employers:\n- key: t-co\n  sources:\n  - {platform: ulboard, identifier: one,"
    " verified_on: '2026-12-01'}\n  - {platform: ulboard, identifier: one,"
    " verified_on: '2026-12-01'}\n",
    # every other scalar YAML loads, at each of the three places
    "employers:\n- key: s-co\n  sources:\n  - {platform: ulboard, identifier: sk,"
    " verified_on: '2026-12-01'}\n",
    "employers:\n- key: id-co\n  sources:\n  - {platform: ulboard, identifier: 2026-11-30,"
    " verified_on: '2026-12-01'}\n",
    "employers:\n- key: it-co\n  sources:\n  - platform: ulboard\n"
    "    identifier: 2026-11-30 10:00:00\n    verified_on: '2026-12-01'\n",
    "employers:\n- key: ib-co\n  sources:\n  - platform: ulboard\n"
    "    identifier: !!binary aGVsbG8=\n    verified_on: '2026-12-01'\n",
    "employers:\n- key: 2026-11-30 10:00:00\n  sources:\n  - {platform: ulboard,"
    " identifier: k, verified_on: '2026-12-01'}\n",
    "employers:\n- key: !!binary aGVsbG8=\n  sources:\n  - {platform: ulboard,"
    " identifier: k, verified_on: '2026-12-01'}\n",
    "employers:\n- key: pb-co\n  sources:\n  - {platform: yes, identifier: k,"
    " verified_on: '2026-12-01'}\n",
    "employers:\n- key: pf-co\n  sources:\n  - {platform: 1.0e+20, identifier: k,"
    " verified_on: '2026-12-01'}\n",
    "employers:\n- key: pd-co\n  sources:\n  - {platform: 2026-11-30, identifier: k,"
    " verified_on: '2026-12-01'}\n",
    "employers:\n- key: pt-co\n  sources:\n  - platform: 2026-11-30 10:00:00\n"
    "    identifier: k\n    verified_on: '2026-12-01'\n",
    "employers:\n- key: py-co\n  sources:\n  - platform: !!binary aGVsbG8=\n"
    "    identifier: k\n    verified_on: '2026-12-01'\n",
], ids=["identifier-int", "identifier-bool", "identifier-real", "key-int", "key-real",
        "key-bool", "key-date", "platform-capitals", "platform-int", "employer-twice",
        "source-twice", "strings", "identifier-date", "identifier-timestamp",
        "identifier-bytes", "key-timestamp", "key-bytes", "platform-bool",
        "platform-real", "platform-date", "platform-timestamp", "platform-bytes"])
@pytest.mark.filterwarnings(DATE_ADAPTER_WARNING)
def test_a_file_synced_as_it_is_lists_nothing(tmp_path, text):
    conn, cfg = _after_sync(tmp_path, text)
    assert len(run_mod.verified_sources(conn)) >= 1
    assert run_mod.unlisted(conn, cfg.watchlist) == []
    assert [r["gap"] for r in run_mod.unwatched(conn, cfg.watchlist)] == []


# The scalar each of the cases above carries, at the place it carries it: the YAML
# text loads as the type it claims to be.
SYNCED_KINDS = {
    "identifier-int": ("identifier", int), "identifier-bool": ("identifier", bool),
    "identifier-real": ("identifier", float), "key-int": ("key", int),
    "key-real": ("key", float), "key-bool": ("key", bool), "key-date": ("key", date),
    "platform-int": ("platform", int), "strings": ("key", str),
    "identifier-date": ("identifier", date),
    "identifier-timestamp": ("identifier", datetime),
    "identifier-bytes": ("identifier", bytes), "key-timestamp": ("key", datetime),
    "key-bytes": ("key", bytes), "platform-bool": ("platform", bool),
    "platform-real": ("platform", float), "platform-date": ("platform", date),
    "platform-timestamp": ("platform", datetime), "platform-bytes": ("platform", bytes),
}


def test_each_synced_case_carries_the_scalar_it_names():
    marks = test_a_file_synced_as_it_is_lists_nothing.pytestmark
    texts = next(m for m in marks if m.name == "parametrize")
    cases = dict(zip(texts.kwargs["ids"], texts.args[1]))
    for name, (place, kind) in SYNCED_KINDS.items():
        entry = yaml.safe_load(cases[name])["employers"][0]
        loaded = entry["key"] if place == "key" else entry["sources"][0][place]
        assert type(loaded) is kind, name


@pytest.mark.parametrize("identifier,text", [
    ("[one, two]", "['one', 'two']"), ("{k: one}", "{'k': 'one'}")],
    ids=["list", "mapping"])
def test_a_container_identifier_the_sync_stored_is_listed_as_not_in_the_file(
        tmp_path, identifier, text):
    """The sync stores a container identifier as its text; the comparison uses
    scalars only, so the row the sync wrote is not mentioned by its own file and is
    listed (ADR-0024): an error towards listing."""
    conn, cfg = _after_sync(
        tmp_path, "employers:\n- key: l-co\n  display_name: L Co\n  sources:\n"
                  f"  - {{platform: ulboard, identifier: {identifier},"
                  " verified_on: '2026-12-01'}\n")
    assert [s["identifier"] for s in run_mod.verified_sources(conn)] == [text]

    assert _seen(run_mod.unlisted(conn, cfg.watchlist)) == [
        ("L Co", "ulboard", text, "source")]
    assert [r["gap"] for r in run_mod.unwatched(conn, cfg.watchlist)] == []


def test_a_platform_written_in_another_case_is_another_source(tmp_path):
    """The sync stores the platform as written, so a file that changes its case adds
    a new row and leaves the old one polled: the old one is listed."""
    conn, _cfg = _after_sync(
        tmp_path, "employers:\n- key: c-co\n  display_name: C Co\n  sources:\n"
                  "  - {platform: ULBoard, identifier: k, verified_on: '2026-12-01'}\n")
    cfg = _load(tmp_path, "employers:\n- key: c-co\n  sources:\n"
                          "  - {platform: ulboard, identifier: k}\n")
    assert _seen(run_mod.unlisted(conn, cfg.watchlist)) == [
        ("C Co", "ULBoard", "k", "source")]


@pytest.mark.parametrize("sources", ["", "  sources: []\n", "  sources:\n"],
                         ids=["no-sources-key", "empty-list", "null"])
def test_an_employer_kept_without_sources_has_each_source_listed_as_missing(
        tmp_path, sources):
    conn = _synced(tmp_path)
    cfg = _load(tmp_path, "employers:\n- key: alpha-works\n" + sources
                + "- key: beta-labs\n- key: gamma-yard\n")
    assert _seen(run_mod.unlisted(conn, cfg.watchlist)) == [
        ("Alpha Works", "ulboard", "alpha", "source"),
        ("Alpha Works", "ulboard", "alpha-two", "source"),
        ("beta Labs", "ulboard", "beta-z", "source"),
        ("beta Labs", "ulother", "beta-a", "source"),
        ("Gamma Yard", "ulboard", "4711", "source")]


def test_an_entry_switched_off_in_the_file_is_in_the_file(tmp_path):
    """`enabled: false` written but not yet synced - what the dashboard reads between
    an edit and the next run: those rows are still polled, and still in the file."""
    conn = _synced(tmp_path)
    doc = copy.deepcopy(FULL)
    doc["employers"][0]["enabled"] = False
    doc["employers"][1]["sources"][0]["enabled"] = False
    cfg = _load(tmp_path, doc)

    assert run_mod.unlisted(conn, cfg.watchlist) == []
    assert {"alpha-works", "beta-labs"} <= {
        s["employer_key"] for s in run_mod.verified_sources(conn)}


@pytest.mark.parametrize("watchlist", [
    None, [], "text", 5, {"employers": None}, {"employers": "x"},
    {"employers": {"alpha-works": 1}}, {"employers": ["x", None, 3]},
    {"employers": [{"key": None}, {"key": ""}, {"display_name": "No Key"}]},
    {"employers": [{"key": ["alpha-works"]}, {"key": {"k": 1}}, {"key": 10 ** 30}]},
    {"employers": [{"key": "alpha-works", "sources": "x"}]},
    {"employers": [{"key": "alpha-works", "sources": {"platform": "ulboard"}}]},
    {"employers": [{"key": "alpha-works", "sources": 5}]},
    {"employers": [{"key": "alpha-works", "sources": [
        None, "s", {"platform": "ulboard"}, {"identifier": "alpha"},
        {"platform": ["ulboard"], "identifier": "alpha"}, {"platform": "", "identifier": "alpha"}]}]},
], ids=["none", "list", "string", "number", "employers-null", "employers-string",
        "employers-mapping", "entries-not-mappings", "keys-falsy", "keys-unstorable",
        "sources-string", "sources-mapping", "sources-number", "sources-unusable"])
def test_a_shape_the_sync_would_refuse_raises_nothing_and_mentions_nothing(
        tmp_path, watchlist):
    """The run syncs first, and the sync refuses these; the dashboard reads the
    file unsynced, so they must not raise here. What they do not name is listed."""
    conn = _synced(tmp_path)
    rows = run_mod.unlisted(conn, watchlist)
    assert len(rows) == 5
    keys = {r["employer_key"] for r in rows if r["missing"] == "source"}
    assert keys <= {"alpha-works"}
    assert all(r["missing"] == "employer" for r in rows
               if r["employer_key"] != "alpha-works")
    run_mod.unwatched(conn, watchlist)


# Every family of value yaml.safe_load produces, as YAML text and the type it loads as.
ODD_VALUES = {
    "surrogate": ('"\\ud800"', str),                   # a str UTF-8 cannot encode
    "low-surrogate": ('"\\udfff"', str),
    "surrogate-inside-a-string": ('"a\\udc80b"', str),
    "nul": ('"a\\0b"', str),
    "int-beyond-64-bits": ("123456789012345678901234567890", int),
    "int-beyond-str-limit": ("0x" + "f" * 5000, int),   # str() refuses it
    "nan": (".nan", float),
    "inf": (".inf", float),
    "date": ("2026-12-01", date),
    "timestamp": ("2026-12-01 10:00:00", datetime),
    "bytes": ("!!binary aGVsbG8=", bytes),
    "list": ("[alpha-works]", list),
    "mapping": ("{k: alpha-works}", dict),
    "set": ("!!set {alpha-works}", set),
    "none": ("null", type(None)),
}
ODD_PLACES = {
    # the key of an entry naming one of Beta Labs' sources
    "key": "- key: {v}\n  sources:\n  - platform: ulboard\n    identifier: beta-z\n",
    # Beta Labs written with a source whose platform, or identifier, is the value
    "platform": "- key: beta-labs\n  sources:\n  - platform: {v}\n    identifier: beta-z\n",
    "identifier": "- key: beta-labs\n  sources:\n  - platform: ulboard\n    identifier: {v}\n",
}
ODD_CASES = [pytest.param(place, value, id=f"{place}-{value}")
             for place in ODD_PLACES for value in ODD_VALUES]


def _odd_file(place: str, value: str) -> str:
    """Alpha Works as in FULL, and one entry carrying `value` at `place`."""
    text, kind = ODD_VALUES[value]
    doc = ("employers:\n- key: alpha-works\n  sources:\n"
           "  - {platform: ulboard, identifier: alpha}\n"
           "  - {platform: ulboard, identifier: alpha-two}\n"
           + ODD_PLACES[place].format(v=text))
    entry = yaml.safe_load(doc)["employers"][1]
    loaded = entry["key"] if place == "key" else entry["sources"][0][place]
    assert type(loaded) is kind     # the YAML text is the family it claims to be
    return doc


@pytest.mark.filterwarnings(DATE_ADAPTER_WARNING)
@pytest.mark.parametrize("place,value", ODD_CASES)
def test_a_value_of_any_family_raises_nothing_and_hides_no_other_row(
        tmp_path, place, value):
    """An entry the comparison cannot use mentions nothing: no exception, and every
    polled row it does not name is still listed. Beta Labs' rows are listed as their
    employer missing when the odd value is the key, as their source missing when it
    is the platform or the identifier; Gamma Yard's row is listed either way."""
    conn = _synced(tmp_path)
    watchlist = yaml.safe_load(_odd_file(place, value))

    rows = run_mod.unlisted(conn, watchlist)

    beta = "employer" if place == "key" else "source"
    assert _seen(rows) == [
        ("beta Labs", "ulboard", "beta-z", beta),
        ("beta Labs", "ulother", "beta-a", beta),
        ("Gamma Yard", "ulboard", "4711", "employer")]
    gaps = {r["key"]: r["gap"] for r in run_mod.unwatched(conn, watchlist)}
    assert gaps == {"epsilon-new": "never confirmed, not in the watchlist file"}


@pytest.mark.filterwarnings(DATE_ADAPTER_WARNING)
@pytest.mark.parametrize("place,value", ODD_CASES)
def test_a_value_of_any_family_leaves_both_pages_answering(web, place, value):
    client = web(_odd_file(place, value))

    dashboard = client.get("/")
    sources = client.get("/sources")

    assert dashboard.status_code == 200
    assert sources.status_code == 200
    rows = _source_rows(sources.data.decode("utf-8"))
    assert {identifier for identifier, row in rows.items() if TAG in row} == {
        "beta-z", "beta-a", "4711"}
    assert DASH_HEADING in dashboard.data.decode("utf-8")


class _FailsToConvert:
    """A connection whose conversion statement raises `error` for the value `bad`;
    everything else goes to the real connection."""
    def __init__(self, conn, bad, error):
        self._conn, self._bad, self._error = conn, bad, error

    def execute(self, sql, params=()):
        if sql == run_mod._AS_TEXT_COLUMN and params == (self._bad,):
            raise self._error
        return self._conn.execute(sql, params)


@pytest.mark.parametrize("bad", ["beta-labs", "ulboard"], ids=["key", "platform"])
def test_a_failure_of_the_conversion_outside_the_caught_set_propagates(tmp_path, bad):
    """The guards are narrow on purpose: only what SQLite or the encoder says of a
    value it cannot store is read as "mentions nothing"; anything else is a fault."""
    conn = _synced(tmp_path)
    watchlist = yaml.safe_load(
        "employers:\n- key: beta-labs\n  sources:\n"
        "  - platform: ulboard\n    identifier: beta-z\n")
    wrapped = _FailsToConvert(conn, bad, RuntimeError("broken"))

    with pytest.raises(RuntimeError, match="broken"):
        run_mod.unlisted(wrapped, watchlist)


class _LoudInt(int):
    def __str__(self):
        raise RuntimeError("loud")


class _LoudStr(str):
    def __str__(self):
        raise RuntimeError("loud")


@pytest.mark.parametrize("identifier", [_LoudInt(4711), _LoudStr("beta-z")],
                         ids=["int", "str"])
def test_a_failure_of_str_on_an_identifier_other_than_value_error_propagates(
        tmp_path, identifier):
    """Only the integer too long to write as text (ValueError) is read as "mentions
    nothing"; any other failure of str() on a scalar identifier is a fault."""
    conn = _synced(tmp_path)
    watchlist = {"employers": [{"key": "beta-labs", "sources": [
        {"platform": "ulboard", "identifier": identifier}]}]}

    with pytest.raises(RuntimeError, match="loud"):
        run_mod.unlisted(conn, watchlist)


POISON = "a container from the file must not be used"


def _poisoned(base: type) -> type:
    """A subclass of `base` that raises on every use but isinstance: text, repr,
    truth, length, iteration and hashing."""
    def refuse(self, *args):
        raise AssertionError(POISON)
    names = ("__str__", "__repr__", "__bool__", "__len__", "__iter__", "__hash__")
    return type(f"Poisoned{base.__name__.title()}", (base,),
                {name: refuse for name in names})


POISONED = {"list": lambda: _poisoned(list)(["beta-labs"]),
            "dict": lambda: _poisoned(dict)({"k": "beta-labs"}),
            "set": lambda: _poisoned(set)({"beta-labs"})}


def _beta_entry(place: str, value) -> dict:
    entry = {"key": "beta-labs",
             "sources": [{"platform": "ulboard", "identifier": "beta-z"}]}
    if place == "key":
        entry["key"] = value
    else:
        entry["sources"][0][place] = value
    return entry


def _alpha_only() -> dict:
    return {"employers": [{"key": "alpha-works", "sources": [
        {"platform": "ulboard", "identifier": "alpha"},
        {"platform": "ulboard", "identifier": "alpha-two"}]}]}


@pytest.mark.parametrize("kind", list(POISONED))
@pytest.mark.parametrize("place", ["key", "platform", "identifier"])
def test_a_container_from_the_file_is_never_used_and_mentions_nothing(
        tmp_path, place, kind):
    """A list, a mapping or a set as a key, a platform or an identifier is never
    turned into text, never bound, never tested for truth: the poisoned value raises
    on any of those. It mentions nothing, and every other row is listed as it is
    without the entry."""
    value = POISONED[kind]()
    assert isinstance(value, (list, dict, set))    # isinstance alone uses none of them
    assert not isinstance(value, (str, int, float, date, bytes))
    conn = _synced(tmp_path)
    without = run_mod.unlisted(conn, _alpha_only())
    watchlist = _alpha_only()
    watchlist["employers"].append(_beta_entry(place, value))

    rows = run_mod.unlisted(conn, watchlist)
    gaps = {r["key"]: r["gap"] for r in run_mod.unwatched(conn, watchlist)}

    beta = "employer" if place == "key" else "source"
    assert _seen(rows) == [
        ("beta Labs", "ulboard", "beta-z", beta),
        ("beta Labs", "ulother", "beta-a", beta),
        ("Gamma Yard", "ulboard", "4711", "employer")]
    assert [r for r in rows if r["employer_key"] != "beta-labs"] == [
        r for r in without if r["employer_key"] != "beta-labs"]
    if place == "key":
        assert rows == without
    assert gaps == {"epsilon-new": "never confirmed, not in the watchlist file"}


# An alias chain: each level a list of two aliases of the level below, so the value
# loads cheaply and shares its parts, but its text doubles at every level. Depth 22
# and never deeper: turned into text it is about 100 MB.
CHAIN_DEPTH = 22


def _chain_file(place: str) -> str:
    """Alpha Works as in FULL, and Beta Labs' entry carrying the chain at `place`."""
    levels = ["x0: &a0 [xxxxxxxxxxxxxxxx]"] + [
        f"x{n}: &a{n} [*a{n - 1}, *a{n - 1}]" for n in range(1, CHAIN_DEPTH + 1)]
    doc = ("\n".join(levels) + "\nemployers:\n- key: alpha-works\n  sources:\n"
           "  - {platform: ulboard, identifier: alpha}\n"
           "  - {platform: ulboard, identifier: alpha-two}\n"
           + ODD_PLACES[place].format(v=f"*a{CHAIN_DEPTH}"))
    loaded = yaml.safe_load(doc)
    entry = loaded["employers"][1]
    value = entry["key"] if place == "key" else entry["sources"][0][place]
    assert value is loaded[f"x{CHAIN_DEPTH}"] and value[0] is loaded[f"x{CHAIN_DEPTH - 1}"]
    return doc


@pytest.mark.parametrize("place", ["key", "platform", "identifier"])
def test_an_alias_chain_mentions_nothing(tmp_path, place):
    conn = _synced(tmp_path)
    watchlist = yaml.safe_load(_chain_file(place))

    rows = run_mod.unlisted(conn, watchlist)

    beta = "employer" if place == "key" else "source"
    assert _seen(rows) == [
        ("beta Labs", "ulboard", "beta-z", beta),
        ("beta Labs", "ulother", "beta-a", beta),
        ("Gamma Yard", "ulboard", "4711", "employer")]
    gaps = {r["key"]: r["gap"] for r in run_mod.unwatched(conn, watchlist)}
    assert gaps == {"epsilon-new": "never confirmed, not in the watchlist file"}


@pytest.mark.parametrize("place", ["key", "platform", "identifier"])
def test_an_alias_chain_leaves_both_pages_answering(web, place):
    client = web(_chain_file(place))

    dashboard = client.get("/")
    sources = client.get("/sources")

    assert dashboard.status_code == 200
    assert sources.status_code == 200
    rows = _source_rows(sources.data.decode("utf-8"))
    assert {identifier for identifier, row in rows.items() if TAG in row} == {
        "beta-z", "beta-a", "4711"}
    assert DASH_HEADING in dashboard.data.decode("utf-8")


def test_a_failure_of_the_polling_selection_propagates_out_of_unlisted(
        tmp_path, monkeypatch):
    conn = _synced(tmp_path)

    def broken(_conn):
        raise RuntimeError("selection failed")
    monkeypatch.setattr(run_mod, "verified_sources", broken)

    with pytest.raises(RuntimeError, match="selection failed"):
        run_mod.unlisted(conn, FULL)


# ------------------------------------------------------------ the web interface

@pytest.fixture()
def web(tmp_path, monkeypatch):
    """A function: (watchlist, name) -> a test client over the synced FULL database
    with `watchlist` as the file the interface reads."""
    def make(watchlist, name="watchlist.yaml"):
        conn = _synced(tmp_path)
        conn.execute("INSERT INTO employer (key, display_name) "
                     "VALUES ('zeta-gone', 'Zeta Gone')")
        conn.commit()
        conn.close()
        directory = _config_dir(tmp_path, watchlist, name)
        monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
        monkeypatch.setenv("VEDETTA_CONFIG_DIR", directory)
        from vedetta.web import app as app_module
        importlib.reload(app_module)
        application = app_module.create_app()
        application.config.update(TESTING=True)
        return application.test_client()
    return make


def _dash_block(page: str) -> str:
    start = page.index(DASH_HEADING)
    return page[start:page.index("</p>", start) + 4]


def test_the_dashboard_lists_the_rows_under_their_own_heading(web):
    client = web(_without(_without(FULL, employer="beta-labs"),
                          source=("alpha-works", "alpha-two")))
    page = client.get("/").data.decode("utf-8")
    block = _dash_block(page)

    assert page.index("<h2>Not watched</h2>") < page.index(DASH_HEADING)
    assert ("<thead><tr><th>Employer</th><th>Platform</th><th>Identifier</th>"
            "<th>Missing</th></tr></thead>") in block
    rows = [part.split("</tr>")[0] for part in block.split('<tr class="unlisted">')[1:]]
    cells = [[cell.split(">", 1)[1].split("</td>")[0]
              for cell in row.split("<td")[1:]] for row in rows]
    assert cells == [
        ["Alpha Works", "ulboard", "alpha-two", "source not in the file"],
        ["beta Labs", "ulboard", "beta-z", "employer not in the file"],
        ["beta Labs", "ulother", "beta-a", "employer not in the file"]]
    assert DASH_SENTENCE in block
    assert "File read: <code>watchlist.yaml</code>." in block
    assert "<form" not in block


def test_the_dashboard_names_the_example_file_when_it_is_read(web):
    page = web(_without(FULL, employer="gamma-yard"),
               name="watchlist.example.yaml").get("/").data.decode("utf-8")
    assert "File read: <code>watchlist.example.yaml</code>." in _dash_block(page)


def test_the_dashboard_shows_no_block_for_a_complete_file(web):
    page = web(FULL).get("/").data.decode("utf-8")
    assert DASH_HEADING not in page
    assert 'class="unlisted"' not in page
    assert DASH_SENTENCE not in page


def test_the_dashboard_gap_says_not_in_the_watchlist_file(web):
    page = web(FULL).get("/").data.decode("utf-8")
    start = page.index("<h2>Not watched</h2>")
    block = page[start:page.index("</table>", start)]
    assert '<td class="small">never confirmed, not in the watchlist file</td>' in block
    assert '<td class="small">never confirmed</td>' in block


def _source_rows(page: str) -> dict[str, str]:
    """Each row of the Sources table, by the identifier in it."""
    body = page[page.index("<tbody>"):page.index("</tbody>")]
    rows = {}
    for row in body.split("<tr>")[1:]:
        identifier = row.split('<td class="mono small">', 1)[1].split("</td>")[0]
        rows[identifier.strip()] = row
    return rows


def test_the_sources_page_tags_each_row_the_file_does_not_name(web):
    page = web(_without(FULL, source=("alpha-works", "alpha-two"))).get(
        "/sources").data.decode("utf-8")
    rows = _source_rows(page)
    assert {identifier for identifier, row in rows.items() if TAG in row} == {"alpha-two"}
    assert f"<td>Alpha Works {TAG}</td>" in rows["alpha-two"]
    assert "<td>Alpha Works</td>" in rows["alpha"]


def test_the_sources_page_tags_nothing_for_a_complete_file(web):
    page = web(FULL).get("/sources").data.decode("utf-8")
    assert len(_source_rows(page)) == 7
    assert "not in the watchlist file" not in page
