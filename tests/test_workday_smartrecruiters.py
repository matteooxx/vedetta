"""Tests for the Workday and SmartRecruiters adapters, with no network involved.

Both carry a trap that produces a *quietly partial* result, which is the worst kind
here: a board returning a third of its postings looks exactly like a smaller board.
"""
from __future__ import annotations

import json

import httpx
import pytest

from vedetta.adapters import workday as workday_mod
from vedetta.adapters.base import AdapterError
from vedetta.adapters.smartrecruiters import _labels, _location
from vedetta.adapters.workday import WorkdayAdapter
from vedetta.adapters.workday import _IS_COUNT, _plain, _posted_on, _public_base
from vedetta.places import extract


# --- Workday ---------------------------------------------------------------

def test_public_base_turns_the_api_url_into_a_human_one():
    endpoint = ("https://exampleoak.wd1.myworkdayjobs.com"
                "/wday/cxs/exampleoak/exampleoak/jobs")
    assert _public_base(endpoint) == (
        "https://exampleoak.wd1.myworkdayjobs.com/exampleoak")


def test_public_base_handles_a_site_name_that_differs_from_the_tenant():
    endpoint = ("https://examplepine.wd5.myworkdayjobs.com"
                "/wday/cxs/examplepine/external/jobs")
    assert _public_base(endpoint) == (
        "https://examplepine.wd5.myworkdayjobs.com/external")


@pytest.mark.parametrize("raw,offset_days", [
    ("Posted Today", 0),
    ("Posted Yesterday", 1),
    ("Posted 3 Days Ago", 3),
    ("Posted 2 Weeks Ago", 14),
    ("Posted 30+ Days Ago", 30),
])
def test_prose_dates_become_real_ones(raw, offset_days):
    """Workday reports recency as prose; the rest of the system orders by date."""
    from datetime import date, timedelta
    assert _posted_on(raw) == (date.today() - timedelta(days=offset_days)).isoformat()


def test_an_unrecognised_date_is_left_alone_rather_than_guessed():
    """A wrong date silently changes what counts as new."""
    assert _posted_on("sometime last spring") is None
    assert _posted_on(None) is None
    assert _posted_on(17) is None


@pytest.mark.parametrize("raw", ["2 Locations", "  3 locations ", "10 Locations"])
def test_a_location_count_is_recognised_as_not_a_place(raw):
    assert _IS_COUNT.match(raw)


@pytest.mark.parametrize("raw", ["Dublin, Ireland", "Remote", "Locations"])
def test_a_real_location_is_not_mistaken_for_a_count(raw):
    assert not _IS_COUNT.match(raw)


def test_a_location_count_carries_no_place_at_all():
    """Which is why the detail document has to be consulted.

    Left as it comes from the listing, a third of one real board had no filterable
    location whatsoever.
    """
    assert extract("2 Locations")[0] == []


def test_the_resolved_multi_location_string_parses():
    resolved = ("Austin, Texas, United States of America; "
                "San Francisco, California, United States of America")
    places, _, _ = extract(resolved)
    assert "Austin" in places and "San Francisco" in places
    assert "United States" in places


def test_description_html_is_flattened():
    assert _plain("<p>Fluent&nbsp;<b>German</b> required.</p>") == "Fluent German required."


# --- SmartRecruiters -------------------------------------------------------

def test_location_is_flattened_for_the_shared_place_parser():
    raw = {"city": "Brussels", "region": "Brussels-Capital", "country": "be"}
    assert _location(raw) == "Brussels, Brussels-Capital, be"


def test_the_flattened_form_resolves_the_country_code():
    """A two-letter country code is the platform's normal output, and the shared
    place parser already knows how to expand it - so the adapter does not."""
    places, _, _ = extract(_location({"city": "Warsaw", "country": "pl"}))
    assert places == ["Warsaw", "Poland"]


def test_remote_flag_is_appended_as_text():
    raw = {"city": "Strasbourg", "country": "fr", "remote": True}
    assert _location(raw).endswith("Remote")
    assert extract(_location(raw))[1] is True


def test_duplicate_parts_are_collapsed():
    assert _location({"city": "Luxembourg", "country": "Luxembourg"}) == "Luxembourg"


def test_missing_location_is_none():
    assert _location(None) is None
    assert _location({}) is None


def test_structured_fields_reach_the_rule_engine():
    """`experienceLevel` is a gate this platform states outright rather than leaving
    to be inferred from prose, so it has to be in the text the rules read."""
    entry = {"experienceLevel": {"label": "Student (High school)"},
             "typeOfEmployment": {"label": "Internship"},
             "department": {"label": "Engineering"}}
    text = _labels(entry)
    assert "Student (High school)" in text
    assert "Internship" in text
    assert "Engineering" in text


def test_labels_tolerate_missing_fields():
    assert _labels({}) == ""
    assert _labels({"experienceLevel": None, "function": "not a mapping"}) == ""


# --- The keyless rule in `fetch`, as Greenhouse, SmartRecruiters and Ashby keep it ---
#
# An entry with no externalPath, no bulletFields and no usable title has nothing to be
# keyed by: it is skipped, counted in ONE note, and the listing is marked incomplete,
# so nothing is closed on it. A listing of nothing else raises. Every key that was
# recorded before stays byte-identical. Invented employer, `.invalid` hosts.

WD_SOURCE = {"identifier": "bottega",
             "endpoint": "https://bottega.invalid/wday/cxs/bottega/site/jobs"}

WD_NOTE_ONE = ("1 posting came without an 'externalPath', 'bulletFields' or a title "
               "and not recorded: without one of them there is no key to record a "
               "posting under")

WD_BOARD = [
    {"title": "Cellar Hand", "externalPath": "/job/Nowhere/Cellar-Hand_R1",
     "locationsText": "Nowhere", "postedOn": "Posted Today"},
    {"title": "Taster", "bulletFields": ["R2", "Full time"],
     "locationsText": "Nowhere"},
    {"title": " Bottler ", "locationsText": "Nowhere"},
]
WD_KEYS = ["/job/Nowhere/Cellar-Hand_R1", "['R2', 'Full time']", " Bottler "]


def _wd(monkeypatch, entries):
    """A Workday adapter whose only transport is a stand-in board serving `entries`,
    PAGE at a time, to the listing POST, and a 404 to every advert. Returns the
    adapter and the list of requests it sent."""
    monkeypatch.setattr(workday_mod, "POLITE_DELAY", 0)
    sent: list[httpx.Request] = []

    def board(request):
        sent.append(request)
        if request.method == "POST":
            offset = json.loads(request.content)["offset"]
            return httpx.Response(200, json={
                "jobPostings": entries[offset:offset + workday_mod.PAGE],
                "total": len(entries)})
        return httpx.Response(404)

    adapter = WorkdayAdapter()
    adapter.transport = httpx.MockTransport(board)
    return adapter, sent


@pytest.mark.parametrize("keyless", [
    pytest.param({"title": None, "locationsText": "Nowhere"}, id="title-none"),
    pytest.param({"locationsText": "Nowhere"}, id="title-missing"),
    pytest.param({"title": "", "locationsText": "Nowhere"}, id="title-empty"),
    pytest.param({"title": "   ", "locationsText": "Nowhere"}, id="title-whitespace"),
])
def test_workday_an_entry_with_nothing_to_key_it_is_counted_not_silent(monkeypatch,
                                                                       keyless):
    reference, _ = _wd(monkeypatch, WD_BOARD)
    expected = reference.fetch(dict(WD_SOURCE))

    adapter, _ = _wd(monkeypatch, [WD_BOARD[0], keyless, *WD_BOARD[1:]])
    items = adapter.fetch(dict(WD_SOURCE))

    assert [i.platform_key for i in items] == WD_KEYS, (
        f"a keyless entry was emitted: {[i.platform_key for i in items]}")
    assert items == expected, "the keyed entries must come out exactly as without it"
    assert adapter.notes == [WD_NOTE_ONE], (
        f"a keyless entry was left out without a word: notes={adapter.notes}")
    assert adapter.incomplete is True


def test_workday_keys_recorded_before_are_byte_identical(monkeypatch):
    """The path; else str() of the bullet fields, a list rendered as str() renders
    it, even with no title at all; else the title, unstripped, and as text. Empty
    bullet fields - a list or a string - are no bullet fields: the title keys it,
    as it always has. A title that is not a string is keyed by its str()."""
    entries = [*WD_BOARD, {"bulletFields": ["R4"], "title": None},
               {"bulletFields": [], "title": "Racker"},
               {"bulletFields": "", "title": "Corker"},
               {"title": 0}]
    adapter, _ = _wd(monkeypatch, entries)
    items = adapter.fetch(dict(WD_SOURCE))
    assert [i.platform_key for i in items] == [*WD_KEYS, "['R4']", "Racker", "Corker",
                                               "0"]
    assert adapter.notes == [] and adapter.incomplete is False


def test_workday_keyless_entries_are_judged_over_every_page(monkeypatch):
    """A whole first page without keys, a keyed entry on the second: not the
    all-keyless failure, because that is judged over the listing, not per page."""
    first_page = [{"title": None} for _ in range(workday_mod.PAGE)]
    adapter, sent = _wd(monkeypatch, [*first_page, WD_BOARD[2]])
    items = adapter.fetch(dict(WD_SOURCE))
    assert [r.method for r in sent] == ["POST", "POST"]
    assert [i.platform_key for i in items] == [" Bottler "]
    assert adapter.notes == [WD_NOTE_ONE.replace(
        "1 posting came", f"{workday_mod.PAGE} postings came")]
    assert adapter.incomplete is True


def test_workday_a_listing_where_no_entry_has_a_key_is_a_failure_not_empty(
        monkeypatch):
    entries = [{"title": None} for _ in range(workday_mod.PAGE)] + [{"title": ""}]
    adapter, sent = _wd(monkeypatch, entries)
    with pytest.raises(AdapterError) as raised:
        adapter.fetch(dict(WD_SOURCE))
    assert str(raised.value) == (
        f"all {workday_mod.PAGE + 1} postings came without an 'externalPath', "
        "'bulletFields' or a title, the only things this adapter takes a key from - "
        "the response has changed shape")
    assert [r.method for r in sent] == ["POST", "POST"], (
        "both pages are read before the listing is judged, and no advert is asked for")


def test_workday_an_all_keyless_listing_is_failed_in_the_digest_never_empty(
        tmp_path, offline_config, monkeypatch):
    from vedetta import config as config_mod
    from vedetta import db as db_mod
    from vedetta import run as run_mod
    from vedetta.digest import render

    probe, _ = _wd(monkeypatch, [{"title": None}, {"title": "  "}])
    standin = type("_WorkdayOffline", (WorkdayAdapter,),
                   {"transport": probe.transport})
    monkeypatch.setitem(run_mod.ADAPTERS, "workday", standin)
    conn = db_mod.connect(tmp_path / "w.db")
    conn.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                 "VALUES (1, 'bottega', 'Bottega', 'private', 1)")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, endpoint, "
                 "enabled, verified_on) VALUES (1, 1, 'workday', 'bottega', ?, 1, "
                 "'2026-01-01')", (WD_SOURCE["endpoint"],))
    conn.commit()
    cfg = config_mod.load(tmp_path, offline_config)
    run_id = run_mod.start_run(conn, "test", False)
    report = run_mod.execute_in(conn, cfg, run_id)
    conn.close()

    [poll] = report["polls"]
    assert poll["outcome"] == "error", poll
    body = render.render_text(report)
    lines = body.splitlines()
    failed = lines.index("  FAILED  Bottega (workday)")
    assert "all 2 postings came without an 'externalPath', 'bulletFields' or a title" \
        in lines[failed + 1], lines[failed:failed + 3]
    assert "EMPTY" not in body


def test_workday_keyless_beside_keyed_entries_all_deferred_is_a_note_not_a_failure(
        monkeypatch):
    """Nothing comes back - the keyed entry was left for a later poll by the budget -
    but the listing was not all keyless: the all-keyless failure is judged over the
    listing, never over what this poll emitted."""
    adapter, _ = _wd(monkeypatch, [{"title": None}, WD_BOARD[0]])
    items = adapter.fetch(dict(WD_SOURCE), known_keys=set(), detail_budget=0)
    assert items == []
    assert len(adapter.notes) == 2, adapter.notes
    assert adapter.notes[0].startswith(
        "1 advert was not read and not recorded on this poll: the detail budget of 0 "
        "was spent."), adapter.notes[0]
    assert adapter.notes[1] == WD_NOTE_ONE
    # Set twice over: by the keyless entry, and by the deferral. The variant below
    # has no keyless entry, so there it can come from the deferral alone.
    assert adapter.incomplete is True


def test_workday_a_deferral_alone_makes_the_listing_incomplete(monkeypatch):
    """The same board without its keyless entry: nothing else can set `incomplete`,
    so the deferral does - the poll is `partial` and closes nothing (D27)."""
    adapter, _ = _wd(monkeypatch, [WD_BOARD[0]])
    items = adapter.fetch(dict(WD_SOURCE), known_keys=set(), detail_budget=0)
    assert items == []
    assert len(adapter.notes) == 1, adapter.notes
    assert adapter.notes[0].startswith(
        "1 advert was not read and not recorded on this poll: the detail budget of 0 "
        "was spent."), adapter.notes[0]
    assert adapter.incomplete is True, "set by the deferral alone"
