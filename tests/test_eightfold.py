"""The Eightfold adapter, against a stand-in board built from the measured shape.

No network: every request goes to an `httpx.MockTransport` answering as the board
was measured answering - ten positions a page, newest first, `count` on every page,
the `{"status", "error", "data", "metadata"}` envelope, and a detail per position.
Invented employer and `.invalid` hosts only.
"""
from __future__ import annotations

import json
import math
import random
from itertools import groupby

import httpx
import pytest

from vedetta import config as config_mod
from vedetta import configstore
from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.adapters import ADAPTERS, capture
from vedetta.adapters import eightfold as ef
from vedetta.adapters.base import (TRACE_GRAMMAR, TRACE_PREFIX, Adapter, AdapterError,
                                   split_trace, with_trace)
from vedetta.digest import rebuild, render

SOURCE = {"identifier": "bottega", "domain": "bottega.invalid"}
HOST = "bottega.eightfold.ai"
POSTED = 1764547200          # 2025-12-01T00:00:00Z
ADVERT = "<p>Keeps the cellar at a <b>steady</b> temperature &amp; humidity.</p>"


def envelope(data, status=200, message=""):
    return {"status": status, "error": {"message": message, "body": ""},
            "data": data, "metadata": None}


def position(n: int) -> dict:
    return {"id": n, "displayJobId": f"R-{n}", "atsJobId": f"A-{n}",
            "name": f" Role {n} ", "locations": ["Nowhere North", "Nowhere South",
                                                  "Nowhere North"],
            "standardizedLocations": ["Multiple Locations"], "postedTs": POSTED,
            "creationTs": POSTED, "department": "Cellar",
            "positionUrl": f"/careers/job/{n}"}


class Board:
    """The board as a list of positions, newest first. `listing` and `detail` may
    be replaced per test; `sent` records every request."""

    def __init__(self, n: int):
        self.positions = [position(i) for i in range(n, 0, -1)]
        self.sent: list[httpx.Request] = []
        self.first_429 = False
        self.on_page = None        # called with the start, before answering

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        assert request.url.host == HOST, request.url
        assert request.url.params["domain"] == "bottega.invalid"
        if self.first_429 and len(self.sent) == 1:
            return httpx.Response(429, text="<html>Too Many</html>")
        if request.url.path == "/api/pcsx/search":
            return self.listing(int(request.url.params["start"]))
        if request.url.path == "/api/pcsx/position_details":
            return self.detail(int(request.url.params["position_id"]))
        return httpx.Response(404)

    def listing(self, start: int) -> httpx.Response:
        if self.on_page is not None:
            self.on_page(start)
        page = self.positions[start:start + ef.PAGE]
        return httpx.Response(200, json=envelope(
            {"positions": page, "count": len(self.positions)}))

    def detail(self, n: int) -> httpx.Response:
        found = [p for p in self.positions if p["id"] == n]
        if not found:
            return httpx.Response(404, json={"status": 404})
        return httpx.Response(200, json=envelope(
            {**found[0], "jobDescription": ADVERT, "location": "Nowhere North",
             "publicUrl": f"https://careers.bottega.invalid/job/{n}"}))

    def listed(self) -> list[int]:
        return [int(r.url.params["start"]) for r in self.sent
                if r.url.path == "/api/pcsx/search"]

    def detailed(self) -> list[int]:
        return [int(r.url.params["position_id"]) for r in self.sent
                if r.url.path == "/api/pcsx/position_details"]


@pytest.fixture
def sleeps(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr(ef.time, "sleep", slept.append)
    return slept


def fetch(board, source=None, **kw):
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(board)
    items = adapter.fetch(dict(source or SOURCE), **kw)
    return adapter, items


# --- the whole listing ------------------------------------------------------------


def test_the_whole_listing_is_paged_and_every_new_posting_read(sleeps):
    board = Board(25)
    adapter, items = fetch(board, known_keys=set(), detail_budget=None)

    assert board.listed() == [0, 8, 16]
    assert [p.platform_key for p in items] == [str(n) for n in range(25, 0, -1)]
    assert sorted(board.detailed()) == list(range(1, 26))
    first = items[0]
    assert first.title == "Role 25"
    assert first.location == "Nowhere North; Nowhere South"
    assert first.url == f"https://{HOST}/careers/job/25"
    assert first.published_at == "2025-12-01"
    assert first.text == ("Role 25 \nNowhere North; Nowhere South \nKeeps the cellar "
                          "at a steady temperature & humidity.")
    assert first.raw["displayJobId"] == "R-25"
    assert adapter.notes == [] and not adapter.incomplete
    # Two pauses between three pages, one after each of the 25 details.
    assert sleeps == [ef.POLITE_DELAY] * (2 + 25)


def test_a_board_of_a_round_number_costs_no_empty_page(sleeps):
    board = Board(26)
    _adapter, items = fetch(board, known_keys=set(), detail_budget=None)
    # The page at 16 is full and ends at the declared 26: no request at 24 for a
    # page that could only repeat it.
    assert board.listed() == [0, 8, 16]
    assert len(items) == 26


def test_an_empty_board_is_one_request_and_an_empty_list(sleeps):
    board = Board(0)
    adapter, items = fetch(board)
    assert items == [] and board.listed() == [0] and not adapter.incomplete


def test_a_known_posting_is_resighted_from_the_listing_alone(sleeps):
    board = Board(12)
    adapter, items = fetch(board, known_keys={str(n) for n in range(1, 13)},
                           detail_budget=150)
    assert board.detailed() == []
    assert all(p.resighting for p in items) and len(items) == 12
    # The same address as when the detail is read.
    assert items[0].url == f"https://{HOST}/careers/job/12"
    assert not adapter.incomplete


def test_past_the_budget_new_postings_are_deferred_and_the_poll_is_partial(sleeps):
    board = Board(12)
    adapter, items = fetch(board, known_keys={"12"}, detail_budget=3)
    assert len(board.detailed()) == 3
    assert [p.platform_key for p in items] == ["12", "11", "10", "9"]
    assert items[0].resighting and not items[1].resighting
    assert adapter.incomplete
    assert len(adapter.deferrals) == 8, adapter.deferrals
    assert adapter.deferrals[0] == f"https://{HOST}/careers/job/8"


def test_a_first_reading_has_no_budget_and_reads_everything(sleeps):
    board = Board(31)
    adapter, items = fetch(board, known_keys=None, detail_budget=None)
    assert len(board.detailed()) == 31 and len(items) == 31
    assert not adapter.incomplete and adapter.deferrals == []


# --- the first-request 429 ---------------------------------------------------------


def test_the_first_request_429_is_asked_once_more_and_not_reported(sleeps):
    """Operator's decision of 2026-12-08: the bare 429 every poll's first request
    meets is expected, so a re-ask answered 200 leaves no note. The capture still
    holds both exchanges."""
    board = Board(3)
    board.first_429 = True
    adapter, items = fetch(board, known_keys={"1", "2", "3"}, detail_budget=150)
    assert board.listed() == [0, 0]
    assert len(items) == 3
    assert sleeps[0] == ef.FIRST_429_WAIT
    assert adapter.notes == []
    assert not adapter.incomplete


def _answers(*statuses):
    """A stand-in answering the listing with these statuses in turn, then the board."""
    board = Board(3)
    queue = list(statuses)

    def answer(request):
        if queue and request.url.path == "/api/pcsx/search":
            status, headers = queue.pop(0)
            board.sent.append(request)
            return httpx.Response(status, headers=headers, text="<html></html>")
        return board(request)
    return board, answer


@pytest.mark.parametrize("statuses,said", [
    ([(503, {}), (429, {})], "answered HTTP 503, HTTP 429 with no Retry-After "
                             "before answering 200"),
    ([(429, {}), (503, {})], "answered HTTP 429 with no Retry-After, HTTP 503 "
                             "before answering 200"),
    ([(429, {"retry-after": "2"})], "answered HTTP 429 before answering 200"),
    ([(429, {"retry-after": "2"}), (429, {})],
     "answered HTTP 429, HTTP 429 with no Retry-After before answering 200"),
], ids=["503 then bare 429", "bare 429 then 503", "429 with Retry-After",
        "429 with Retry-After then bare 429"])
def test_any_other_retry_is_still_said(statuses, said, sleeps):
    board, answer = _answers(*statuses)
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(answer)
    items = adapter.fetch(dict(SOURCE), known_keys={"1", "2", "3"},
                          detail_budget=150)
    assert len(items) == 3
    assert adapter.notes == [f"the listing at start 0 {said}; the retry is what "
                             f"produced this listing"]


def test_a_re_ask_answered_with_something_else_than_200_is_still_said(sleeps):
    """Only the re-ask that worked is quiet: one answered 404 is the listing's
    failure, and the note says what came before it."""
    board, answer = _answers((429, {}), (404, {}))
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(answer)
    with pytest.raises(AdapterError, match="listing not found"):
        adapter.fetch(dict(SOURCE))
    assert adapter.notes == [
        "the listing at start 0 answered HTTP 429 with no Retry-After and then 404; "
        "the attempts were spent and this is the answer we kept"]


def test_a_429_twice_is_a_refusal_with_the_refusal_note(sleeps):
    board = Board(3)
    board.listing = lambda start: httpx.Response(429, text="<html>Too Many</html>")
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(board)
    with pytest.raises(AdapterError, match="HTTP 429"):
        adapter.fetch(dict(SOURCE))
    assert board.listed() == [0, 0]
    assert sleeps == [ef.FIRST_429_WAIT]
    assert len(adapter.notes) == 1
    assert adapter.notes[0].startswith("1 request was refused with 429 and no "
                                       "Retry-After")
    assert ("the listing at start 0 (after HTTP 429 with no Retry-After)"
            in adapter.notes[0])


def test_a_challenged_429_is_never_asked_again(sleeps):
    board = Board(3)
    board.listing = lambda start: httpx.Response(
        429, headers={"cf-mitigated": "challenge"}, text="<html></html>")
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(board)
    with pytest.raises(AdapterError, match="HTTP 429"):
        adapter.fetch(dict(SOURCE))
    assert board.listed() == [0]
    assert sleeps == []


@pytest.mark.parametrize("platform", sorted(set(ADAPTERS) - {"eightfold"}))
def test_every_other_adapter_still_refuses_a_bare_429_at_once(platform, sleeps):
    """The re-ask is the Eightfold adapter's alone: on any other adapter the bare
    429 is sent once, refused, and noted, exactly as before."""
    assert ADAPTERS[platform].ask_again_after_bare_429 is None
    adapter = ADAPTERS[platform]()
    sent = []
    adapter.identify({})
    with httpx.Client(transport=httpx.MockTransport(
            lambda r: sent.append(r) or httpx.Response(429))) as client:
        response = adapter.retrying(lambda: client.get("https://x.invalid/"),
                                    what="the page")
    assert response.status_code == 429 and len(sent) == 1 and sleeps == []
    assert adapter.notes == ["1 request was refused with 429 and no Retry-After, "
                             "so it was not asked again: the page"]
    assert Adapter.ask_again_after_bare_429 is None


# --- a listing that moves ----------------------------------------------------------


def test_a_posting_added_mid_walk_is_seen_twice_kept_once_and_the_poll_whole(sleeps):
    """A posting published during the walk pushes the list down: the next page
    repeats one more entry, links, and nothing is lost. The new posting was not on
    the first page's view, so it is not owed to this poll; the next one reads it."""
    board = Board(25)

    def grow(start):
        if start == 8 and board.positions[0]["id"] != 99:
            board.positions.insert(0, position(99))
    board.on_page = grow
    adapter, items = fetch(board, known_keys={str(n) for n in range(1, 26)},
                           detail_budget=150)
    keys = [p.platform_key for p in items]
    assert len(keys) == len(set(keys)) == 26, keys
    # The new posting raised the count past what the top answered at first, so the
    # top was asked again at the end and it was read there.
    assert "99" in keys and board.listed()[-1] == 0
    assert not adapter.incomplete and adapter.notes == []


def test_a_posting_removed_behind_the_read_point_costs_nothing(sleeps):
    """The removal pulls the list up by one; the overlap of two still links, so the
    posting that moved onto the part already read is read anyway."""
    board = Board(25)

    def shrink(start):
        if start == 8 and len(board.positions) == 25:
            del board.positions[0]
    board.on_page = shrink
    adapter, items = fetch(board, known_keys={str(n) for n in range(1, 26)},
                           detail_budget=150)
    keys = {p.platform_key for p in items}
    assert keys == {str(n) for n in range(1, 26)}
    assert not adapter.incomplete and adapter.notes == []


def test_a_board_serving_fewer_than_it_declares_raises(sleeps):
    board = Board(25)
    board.listing = lambda start: httpx.Response(200, json=envelope(
        {"positions": board.positions[:10][start:start + ef.PAGE], "count": 25}))
    with pytest.raises(AdapterError, match="listing stopped at 10 of 25"):
        fetch(board, known_keys=set(), detail_budget=0)
    # The short page links (its first entry was read) and ends the walk.
    assert board.listed() == [0, 8]


def test_the_request_cap_is_said_and_the_poll_partial(sleeps, monkeypatch):
    monkeypatch.setattr(ef, "MAX_REQUESTS", 2)
    board = Board(35)
    adapter, items = fetch(board, known_keys={str(n) for n in range(1, 36)},
                           detail_budget=150)
    assert board.listed() == [0, 8] and len(items) == 18
    assert adapter.incomplete
    assert adapter.notes == [
        "stopped at this adapter's own cap of 2 listing requests (18 postings read, "
        "the board declaring 35) - not a fault and not the whole board either, so "
        "the 18 returned are used and nothing is closed from this poll; raise "
        "MAX_REQUESTS to read the rest"]


def test_a_steady_board_costs_one_request_per_step_and_no_step_back(sleeps):
    """Starts 0, 8, 16 ... - each page two before the previous end - and nothing
    asked twice. 95 postings: twelve requests, the last a short page."""
    board = Board(95)
    adapter, items = fetch(board, known_keys={str(n) for n in range(1, 96)},
                           detail_budget=150)
    assert board.listed() == list(range(0, 89, 8))
    assert len(items) == 95 and not adapter.incomplete


def test_a_page_that_cannot_be_linked_is_said_and_the_walk_goes_on(sleeps):
    """A view thirty postings richer answers the first pages, then the poorer one
    answers for good: twenty positions back is the most a step back reaches, so the
    first poorer page cannot be joined. One note, the poll partial, and the walk
    goes on to the end of the board."""
    world = TwoViews(95, 30, lambda i: i < 6)
    adapter, collected, stable = walk(world)
    assert adapter.incomplete
    said = [n for n in adapter.notes if "could not be linked" in n]
    assert len(said) == 1, adapter.notes
    assert said[0].startswith("1 listing page(s) could not be linked to what was "
                              "already read, the first at start ")
    assert min(collected) == 1     # the walk reached the end of the board


def test_a_page_whose_first_entry_is_keyless_links_by_its_first_keyed_one(sleeps):
    """The keyless entry cannot show the page joins; the first keyed entry after it
    can. Counted once, though two pages carry it."""
    board = Board(20)
    del board.positions[8]["id"]
    adapter, items = fetch(board, known_keys={str(n) for n in range(1, 21)},
                           detail_budget=150)
    assert board.listed() == [0, 8, 16]
    assert len(items) == 19
    assert adapter.notes == ["1 posting came without an 'id' and not recorded: "
                             "without it there is no key to record a posting under"]


def test_an_id_twice_with_another_title_is_said_and_the_poll_partial(sleeps):
    board = Board(15)
    board.positions[12] = {**position(15), "name": "Another Role"}
    adapter, items = fetch(board, known_keys={str(n) for n in range(1, 16)},
                           detail_budget=150)
    assert adapter.incomplete
    assert any("1 id(s) came twice in the listing with a different title" in n
               for n in adapter.notes), adapter.notes


@pytest.mark.parametrize("cap", [2, 100], ids=["request cap", "walk ends"])
def test_the_clash_note_is_written_once_on_either_path_out_of_the_walk(cap, sleeps,
                                                                       monkeypatch):
    """The note has two call sites: the cap path, which returns, and the one every
    other path reaches. Either way it is said once."""
    monkeypatch.setattr(ef, "MAX_REQUESTS", cap)
    board = Board(35)
    board.positions[12] = {**board.positions[0], "name": "Another Role"}
    adapter, _items = fetch(board, known_keys={str(n) for n in range(1, 41)},
                            detail_budget=150)
    said = [n for n in adapter.notes if "came twice in the listing" in n]
    assert len(said) == 1, adapter.notes


# --- two views: the property -------------------------------------------------------
#
# The board serves two views of one list, alternating between requests: the poorer
# one, and a richer one with k more postings at the top. Postings may also be added
# at the top or removed anywhere during the walk. The property: every posting on
# EVERY view answered during the walk is collected, or the poll is partial. Never an
# `ok` poll missing one.

class TwoViews:
    def __init__(self, n, k, rich, events=None):
        self.base = list(range(n, 0, -1))
        self.extra = list(range(10_000 + k, 10_000, -1))
        self.rich = rich              # request number -> True when the richer answers
        self.events = events or {}    # request number -> callable(self, start)
        self.answered: list[set] = []
        self.fresh = iter(range(50_000, 60_000))
        # What a source would have on record: the poorer view, before the walk.
        self.recorded = {str(i) for i in self.base}

    def __call__(self, request):
        if request.url.path == "/api/pcsx/position_details":
            return httpx.Response(404, json={"status": 404})
        number = len(self.answered)
        start = int(request.url.params["start"])
        if number in self.events:
            self.events[number](self, start)
        view = (self.extra + self.base) if self.rich(number) else list(self.base)
        self.answered.append(set(view))
        page = [{"id": i, "name": f"Role {i}", "locations": ["Nowhere"],
                 "positionUrl": f"/careers/job/{i}"} for i in view[start:start + 10]]
        return httpx.Response(200, json=envelope({"positions": page,
                                                  "count": len(view)}))

    def remove(self, index):
        if 0 <= index < len(self.base):
            del self.base[index]

    def add_top(self):
        self.base.insert(0, next(self.fresh))


# Every id a stand-in below can serve, all known: re-sightings only, no detail asked,
# so nothing is deferred and `incomplete` speaks of the listing alone.
EVERY_ID = {str(i) for i in range(1, 60_000)}


def walk(world, known=None, open_keys=None):
    """One poll of `world`. On record: the poorer view as it was before the walk,
    unless `known` says otherwise; `open_keys` as the runner sets it (None: not
    given). Details answer 404 and are read without budget, so nothing is deferred
    and `incomplete` speaks of the listing alone."""
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(world)
    adapter.open_keys = open_keys
    items = adapter.fetch(dict(SOURCE), known_keys=world.recorded if known is None
                          else known, detail_budget=None)
    collected = {int(p.platform_key) for p in items}
    stable = set.intersection(*world.answered)
    return adapter, collected, stable


def _schedules(seed):
    rng = random.Random(seed)
    coin = [rng.random() < 0.5 for _ in range(2000)]
    return {
        "alternate, richer first": lambda i: i % 2 == 0,
        "alternate, poorer first": lambda i: i % 2 == 1,
        "two richer, one poorer": lambda i: i % 3 != 2,
        "one richer, two poorer": lambda i: i % 3 == 0,
        "poorer, then richer for good": lambda i: i >= 3,
        "richer, then poorer for good": lambda i: i < 3,
        f"coin, seed {seed}": lambda i: coin[i],
    }


# k 9-12, 15 and 25 were dropped for time (review of 2026-12-08): every mutation
# they killed is killed by what stays.
@pytest.mark.parametrize("k", list(range(1, 9)))
def test_every_posting_on_both_views_is_collected_or_the_poll_is_partial(
        k, sleeps,
        monkeypatch):
    # A cap of 200 keeps a walk that cannot finish short; the property holds at
    # any cap, because reaching it is said and makes the poll partial.
    monkeypatch.setattr(ef, "MAX_REQUESTS", 200)
    for n in (37, 95, 200):
        for seed in range(3):
            for name, rich in _schedules(seed).items():
                world = TwoViews(n, k, rich)
                adapter, collected, stable = walk(world)
                missing = stable - collected
                assert not missing or adapter.incomplete, (
                    f"n={n} k={k} {name}: an ok poll missed {sorted(missing)[:5]}")
                if k <= 8:
                    # Within this, a view flip is joined by the overlap or by a
                    # step back: the poll is whole, not merely honest.
                    assert not adapter.incomplete, (n, k, name, adapter.notes)
                    assert not missing
                assert not any("held postings past" in note
                               for note in adapter.notes), (n, k, name)


def _remove_behind(world, start):
    world.remove(start - 3)


def _remove_at_anchor(world, start):
    world.remove(start)


def _remove_ahead(world, start):
    world.remove(start + 15)


def _add_top(world, start):
    world.add_top()


def _both(world, start):
    world.add_top()
    world.remove(start - 2)


@pytest.mark.parametrize("event", [_remove_behind, _remove_at_anchor, _remove_ahead,
                                   _add_top, _both], ids=lambda f: f.__name__[1:])
def test_postings_added_or_removed_during_the_walk_keep_the_property(
        event, sleeps,
        monkeypatch):
    # A cap of 200 keeps a walk that cannot finish short; the property holds at
    # any cap, because reaching it is said and makes the poll partial.
    monkeypatch.setattr(ef, "MAX_REQUESTS", 200)
    for seed in range(12):
        rng = random.Random(seed)
        k = rng.choice([0, 1, 4, 9])
        n = rng.choice([37, 95])
        when = {rng.randrange(1, 12) for _ in range(rng.randrange(1, 4))}
        for name, rich in _schedules(seed).items():
            world = TwoViews(n, k, rich, {w: event for w in when})
            adapter, collected, stable = walk(world)
            missing = stable - collected
            assert not missing or adapter.incomplete, (
                f"seed={seed} n={n} k={k} at {sorted(when)} {name}: an ok poll "
                f"missed {sorted(missing)[:5]}")


def test_once_the_views_agree_again_the_walk_takes_full_steps(sleeps):
    """The poorer view answers once, then never again. Steps measured against the
    poorest view of the whole walk would gain four less on every page from then on;
    measured against the recent answers, the walk is back to full steps once the
    poorer answer is `RECENT` requests old. 200 postings: 25 requests in full steps,
    29 here (a step back and four shorter steps); about 50 the other way."""
    world = TwoViews(200, 4, lambda i: i != 1)
    adapter, collected, stable = walk(world)
    assert stable <= collected and not adapter.incomplete
    assert len(world.answered) <= 32, len(world.answered)


def test_a_step_back_that_reaches_the_top_links_there(sleeps):
    """Twelve postings are taken down from the top after the first page: the next
    page and two steps back all begin with postings never read, and the third step
    back reaches start 0. Nothing comes before the top, so that page joins whatever
    it holds, and the walk is whole. On record: the 48 that stay - twelve gone from
    the top looks exactly like a view twelve richer, so had the two never read been
    on record, the poll would rightly be partial (the next test)."""
    world = TwoViews(60, 0, lambda i: False,
                     {1: lambda w, start: [w.remove(0) for _ in range(12)]})
    adapter, collected, stable = walk(world, known={str(i) for i in range(1, 49)})
    assert stable <= collected
    assert not adapter.incomplete, adapter.notes


def test_a_top_that_cannot_be_read_in_full_with_postings_on_record_unseen_is_partial(
        sleeps):
    """The same walk with all sixty on record: two of the twelve taken down were
    never read, and nothing can tell them from postings of a fuller view's top."""
    world = TwoViews(60, 0, lambda i: False,
                     {1: lambda w, start: [w.remove(0) for _ in range(12)]})
    adapter, collected, stable = walk(world, known={str(i) for i in range(1, 61)})
    assert adapter.incomplete
    assert adapter.notes == [
        "the top of the board's fullest view (60 postings) could not be read in full, "
        "and 2 posting(s) on record were not seen; the newest may be among them, so "
        "nothing is closed from this poll"]


# --- the top's check counts open postings only (backlog D31) ----------------------
#
# The walk of the test above: sixty on record, twelve taken down from the top after
# the first page, two of them - 49 and 50 - never read. What changes below is only
# which of the sixty are still open.

def _top_unreadable():
    return TwoViews(60, 0, lambda i: False,
                    {1: lambda w, start: [w.remove(0) for _ in range(12)]})


ALL_SIXTY = {str(i) for i in range(1, 61)}
NEVER_READ = {"49", "50"}


def test_closed_postings_unseen_at_an_unreadable_top_leave_the_poll_whole(sleeps):
    """The two never read are closed already: an `ok` poll cannot close them again,
    so nothing is at stake and the poll is whole - the escape the check has."""
    world = _top_unreadable()
    adapter, collected, _stable = walk(world, known=ALL_SIXTY)
    assert ALL_SIXTY - {str(i) for i in collected} == NEVER_READ    # precondition
    assert adapter.incomplete, "precondition: with every key open the poll is SHORT"

    world = _top_unreadable()
    adapter, collected, _stable = walk(world, known=ALL_SIXTY,
                                       open_keys=ALL_SIXTY - NEVER_READ)
    assert ALL_SIXTY - {str(i) for i in collected} == NEVER_READ
    assert not adapter.incomplete, adapter.notes
    assert adapter.notes == []


def test_no_open_posting_on_record_at_an_unreadable_top_leaves_the_poll_whole(sleeps):
    """Every posting on record is closed: `open_keys` is given and empty, which is
    not "not given" - nothing open is at stake, so the poll is whole, not checked
    against every known key."""
    world = _top_unreadable()
    adapter, collected, _stable = walk(world, known=ALL_SIXTY, open_keys=set())
    assert ALL_SIXTY - {str(i) for i in collected} == NEVER_READ    # precondition
    assert not adapter.incomplete, adapter.notes
    assert adapter.notes == []


def test_an_open_posting_unseen_at_an_unreadable_top_still_makes_the_poll_partial(
        sleeps):
    """One of the two never read is closed, the other still open: that one could be
    at the top of a view never read, so the poll is SHORT and the note counts it -
    and only it."""
    world = _top_unreadable()
    adapter, _collected, _stable = walk(world, known=ALL_SIXTY,
                                        open_keys=ALL_SIXTY - {"49"})
    assert adapter.incomplete
    assert adapter.notes == [
        "the top of the board's fullest view (60 postings) could not be read in full, "
        "and 1 posting(s) on record were not seen; the newest may be among them, so "
        "nothing is closed from this poll"]


def test_a_closed_posting_back_on_the_board_is_resighted_not_read_again(sleeps):
    """`open_keys` is for the top's check only. A closed posting back on the listing
    is still a key on record: re-sighted from the listing, no advert asked, so the
    runner finds it by its key and reopens it (`run.reconcile`, rule 1)."""
    board = Board(12)
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(board)
    adapter.open_keys = {str(n) for n in range(1, 12)}          # 12 is closed
    items = adapter.fetch(dict(SOURCE), known_keys={str(n) for n in range(1, 13)},
                          detail_budget=150)
    back = [i for i in items if i.platform_key == "12"]
    assert len(back) == 1 and back[0].resighting
    assert board.detailed() == []
    assert not adapter.incomplete and adapter.notes == []


# --- the same, through the runner and its database ---------------------------------

def _source_with_history(conn, closed: set[str], recorded=None) -> dict:
    """An Eightfold source that has recorded ALL_SIXTY (or `recorded`), each its own
    posting, the ones in `closed` closed since. Returns the source as the runner reads
    it."""
    conn.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                 "VALUES (70, 'bottega', 'Bottega', 'private', 1)")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, "
                 "endpoint, params, enabled, verified_on) VALUES (70, 70, "
                 "'eightfold', 'bottega', ?, ?, 1, '2026-01-01')",
                 (f"https://{HOST}/careers", json.dumps({"domain": "bottega.invalid"})))
    conn.commit()
    earlier = run_mod.start_run(conn, trigger="test", seeding=True)
    for key in sorted(ALL_SIXTY if recorded is None else recorded, key=int):
        posting = conn.execute(
            "INSERT INTO posting (employer_id, title, title_norm, first_seen_run, "
            "last_seen_run, closed_run) VALUES (70, ?, ?, ?, ?, ?)",
            (f"Role {key}", f"role {key}", earlier, earlier,
             earlier if key in closed else None)).lastrowid
        conn.execute("INSERT INTO sighting (run_id, source_id, posting_id, "
                     "platform_key, content_hash) VALUES (?, 70, ?, ?, 'h')",
                     (earlier, posting, key))
    run_mod.finish_run(conn, earlier)
    conn.commit()
    return run_mod.verified_sources(conn)[0]


def _poll(tmp_path, closed):
    conn = db_mod.connect(tmp_path / "t.db")
    source = _source_with_history(conn, closed)
    recorder = capture.Recorder(tmp_path / "captures",
                                inner=httpx.MockTransport(_top_unreadable()))
    run_id = run_mod.start_run(conn, trigger="test", seeding=False)
    outcome, items, note = run_mod.poll(conn, run_id, source, recorder=recorder)
    stored = conn.execute("SELECT outcome, note FROM source_poll WHERE run_id=?",
                          (run_id,)).fetchone()
    conn.close()
    # The row holds the note and, after it, the walk's trace, which the poll does not
    # return (since 2026-12-20): until then the row equalled the returned note.
    mailed, trace = split_trace(stored["note"])
    assert (stored["outcome"], mailed) == (outcome, note)
    assert trace and trace.startswith(TRACE_PREFIX)
    return outcome, note, recorder


def test_the_runner_leaves_closed_postings_out_of_the_tops_check(tmp_path, sleeps):
    outcome, note, _recorder = _poll(tmp_path, closed=NEVER_READ)
    assert (outcome, note) == ("ok", None)


def test_the_runner_still_makes_a_poll_partial_for_an_open_posting_unseen(
        tmp_path, sleeps):
    outcome, note, _recorder = _poll(tmp_path, closed={"49"})
    assert outcome == "partial"
    assert note == (
        "the top of the board's fullest view (60 postings) could not be read in full, "
        "and 1 posting(s) on record were not seen; the newest may be among them, so "
        "nothing is closed from this poll")


def test_a_poll_that_left_closed_postings_out_replays_identical(tmp_path, sleeps):
    """The open keys are an input of the poll: the capture keeps them, and replay
    hands them back, or it would replay this poll SHORT and call the adapter
    changed."""
    outcome, _note, recorder = _poll(tmp_path, closed=NEVER_READ)
    assert outcome == "ok"
    document = json.loads(recorder.written[0].read_text(encoding="utf-8"))
    assert set(document["open_keys"]) == ALL_SIXTY - NEVER_READ
    assert set(document["known_keys"]) == ALL_SIXTY
    replayed = capture.replay_capture(document, "eightfold")
    assert replayed.status == "identical", replayed.details


def test_a_capture_without_open_keys_replays_as_before(tmp_path, sleeps):
    """A capture made before `open_keys` existed has none: replayed as not given,
    every known key open, which is how it was recorded."""
    _outcome, _note, recorder = _poll(tmp_path, closed=NEVER_READ)
    document = json.loads(recorder.written[0].read_text(encoding="utf-8"))
    del document["open_keys"]
    replayed = capture.replay_capture(document, "eightfold")
    assert replayed.status == "differs"
    assert replayed.details == [
        "notes: stored [], replayed [\"the top of the board's fullest view (60 "
        "postings) could not be read in full, and 2 posting(s) on record were not "
        "seen; the newest may be among them, so nothing is closed from this poll\"]",
        "incomplete: stored false, replayed true"], replayed.details


def test_open_keys_count_each_key_once_and_open_if_any_posting_is(tmp_path):
    """Sightings to postings is many to one, and one key may have been sighted under
    two postings: the open keys are DISTINCT, open when ANY posting of the key is,
    a subset of the known keys, and the two differ by exactly the closed-only keys."""
    conn = db_mod.connect(tmp_path / "t.db")
    conn.execute("INSERT INTO employer (id, key, display_name) VALUES (1, 'bottega', "
                 "'Bottega')")
    for sid in (1, 2):
        conn.execute("INSERT INTO source (id, employer_id, platform, identifier) "
                     "VALUES (?, 1, 'eightfold', ?)", (sid, f"bottega-{sid}"))
    runs = [run_mod.start_run(conn, trigger="test", seeding=False) for _ in range(2)]

    def posting(closed):
        return conn.execute(
            "INSERT INTO posting (employer_id, title, title_norm, first_seen_run, "
            "last_seen_run, closed_run) VALUES (1, 'Role', 'role', ?, ?, ?)",
            (runs[0], runs[1], runs[1] if closed else None)).lastrowid

    def sight(run, source, posting_id, key):
        conn.execute("INSERT INTO sighting (run_id, source_id, posting_id, "
                     "platform_key, content_hash) VALUES (?, ?, ?, ?, 'h')",
                     (run, source, posting_id, key))

    open_one, closed_one = posting(False), posting(True)
    for run in runs:
        sight(run, 1, open_one, "a")            # open, sighted twice
        sight(run, 1, closed_one, "b")          # closed, sighted twice
    sight(runs[0], 1, posting(True), "c")       # closed first ...
    sight(runs[1], 1, posting(False), "c")      # ... then under an open one
    sight(runs[0], 1, posting(False), "d")      # open first ...
    sight(runs[1], 1, posting(True), "d")       # ... then under a closed one
    sight(runs[0], 2, posting(False), "e")      # open, another source
    conn.commit()

    known = run_mod.known_keys(conn, 1)
    opened = run_mod.open_keys(conn, 1)
    conn.close()
    assert known == {"a", "b", "c", "d"}
    assert opened == {"a", "c", "d"}
    assert opened <= known and known - opened == {"b"}


def test_a_walk_begun_on_the_poorer_view_is_not_called_short(sleeps):
    """The total is compared with the smallest count seen, and the top is asked
    again at the end until the fuller view answers it: the walk that read the poorer
    view at the top ends with all N+k, and is whole."""
    world = TwoViews(95, 4, lambda i: i % 2 == 1)
    adapter, collected, stable = walk(world)
    assert len(collected) == 99 and stable <= collected
    assert not adapter.incomplete and adapter.notes == []


# --- a switch of snapshot (measured 2026-12-16) ------------------------------------
#
# Around the daily run the board's `count` and first page changed only at multiples of
# ten minutes and held in between: a snapshot replaced whole, old and new answers never
# interleaved. A walk that sees the switch is dropped and the listing read again from
# the top on the new snapshot - once.

RESTARTED = ("the board switched to a new copy of its listing while it was being read, "
             "so the listing was read again from the top")


class Snapshots(Board):
    """The board as measured on 2026-12-16: one snapshot at a time, replaced whole
    before the listing requests numbered in `at` (0 the first), by the function there.
    Every answer after a switch, details included, comes from the new snapshot."""

    def __init__(self, n, at):
        super().__init__(n)
        self.at = at

    def listing(self, start):
        number = len(self.listed()) - 1          # this request is already in `sent`
        if number in self.at:
            self.positions = self.at[number](self.positions)
        return super().listing(start)


def _taken_down(*places, added=()):
    """A switch: the postings at these places taken down, `added` put at the top."""
    def switch(positions):
        gone = {positions[i]["id"] for i in places}
        return [position(n) for n in added] + [p for p in positions
                                               if p["id"] not in gone]
    return switch


# Thirteen taken down, as at the switch of 2026-12-16 that left that day's poll SHORT:
# five above the point the walk has read to when the switch meets its eleventh request
# (start 80), eight below. One posting added at the top. Then a second switch, thirteen
# more taken down, at the walk's 46th request - in the walk read again.
FIRST_SWITCH = _taken_down(3, 20, 40, 60, 75, 100, 150, 200, 250, 300, 350, 380, 395,
                           added=(999,))
SECOND_SWITCH = _taken_down(2, 30, 90, 120, 140, 160, 200, 220, 260, 300, 330, 360, 370)
FOUR_HUNDRED = {str(n) for n in range(1, 401)}


def _snapshots(at):
    """One poll of a board of 400, all of them on record and open, switching at `at`."""
    board = Snapshots(400, at)
    adapter, items = fetch(board, known_keys=FOUR_HUNDRED, detail_budget=None)
    return board, adapter, items


# The five of the thirteen above the point the dropped walk had read to: places 3, 20,
# 40, 60 and 75 of the board of 400.
READ_BY_THE_DROPPED_WALK = {"397", "380", "360", "340", "325"}


def test_a_walk_that_meets_a_switch_reads_the_new_snapshot_whole_from_the_top(sleeps):
    """Rewritten 2026-12-17 (union rule): the new snapshot whole, and besides it the
    open postings on record the dropped walk read - here five of the thirteen taken
    down - re-sighted, so they are closed a day later, not never; the eight it had not
    read are closed by this poll."""
    board, adapter, items = _snapshots({10: FIRST_SWITCH})
    keys = {p.platform_key for p in items}
    assert keys == {str(p["id"]) for p in board.positions} | READ_BY_THE_DROPPED_WALK
    assert len(items) == 388 + 5 and "999" in keys
    assert all(p.resighting for p in items if p.platform_key in READ_BY_THE_DROPPED_WALK)
    assert not adapter.incomplete, adapter.notes
    assert adapter.notes == [RESTARTED]
    # The walk dropped: ten requests on the old snapshot, then the new count on sixteen
    # answers in a row (requests 10 to 25, a step back among them). The walk read
    # again: the new snapshot of 388 from the top, 49 requests, none asked twice.
    listed = board.listed()
    assert listed[:12] == [0, 8, 16, 24, 32, 40, 48, 56, 64, 72, 80, 75]
    assert len(listed) == 26 + 49
    assert listed[26:] == list(range(0, 385, 8))
    # What it costs: 75 listing requests of the 700 allowed, a pause before each but
    # the first, and one detail - the posting added - with its pause.
    assert board.detailed() == [999]
    assert sleeps == [ef.POLITE_DELAY] * (len(listed) - 1 + 1)


def test_a_second_switch_during_the_walk_read_again_ends_short_as_before(sleeps):
    """The walk read again does not restart: the second switch is met by the rules
    every walk has, and with thirteen gone the fuller view's check makes it SHORT.
    Rewritten 2026-12-17 (union rule): what the dropped walk read counts as seen, so 15
    open postings on record are unseen, not 21 - the 13 of the first switch less the five
    it read, and the 8 of the second below where the walk read again had read, less the
    one at place 160, which the dropped walk's answers after the first switch had
    read."""
    board, adapter, items = _snapshots({10: FIRST_SWITCH, 45: SECOND_SWITCH})
    assert adapter.incomplete
    assert adapter.notes == [
        RESTARTED,
        "the top of the board's fullest view (388 postings) could not be read in full, "
        "and 15 posting(s) on record were not seen; the newest may be among them, so "
        "nothing is closed from this poll"]
    assert len(board.listed()) == 26 + 49


@pytest.mark.parametrize("rich", [
    lambda i: i == 20,
    lambda i: 20 <= i < 32,
    lambda i: i % 2 == 0 or i >= 20,
], ids=["one stale answer deep in the walk",
        "twelve stale answers in a row deep in the walk",
        "two copies in turn, then one of them for good"])
def test_stale_answers_and_copies_in_turn_do_not_restart_the_walk(rich, sleeps):
    """A count that comes back to one already seen, or a new one on fewer answers in a
    row than `SWITCH_RUN`, is the interleaving the walk already survives: no restart,
    and the outcome the rules above give - whole."""
    world = TwoViews(400, 3, rich)
    adapter, collected, stable = walk(world)
    assert RESTARTED not in adapter.notes
    assert stable <= collected
    assert not adapter.incomplete and adapter.notes == []


class LaggingCopy(TwoViews):
    """The rhythm measured on 2026-12-09 at the measured size: a current copy, and a
    stale one still holding three postings taken down in the middle of the list (between
    about positions 130 and 1,450), answering when `stale(number)` says so. All 2,120
    of the stale copy are on record and open, the three taken down included."""

    def __init__(self, stale, n=2120, places=(130, 700, 1450)):
        super().__init__(0, 0, lambda i: False)
        self.full = list(range(n, 0, -1))
        self.gone = {self.full[i] for i in places}
        self.current = [i for i in self.full if i not in self.gone]
        self.stale = stale
        self.recorded = {str(i) for i in self.full}

    def __call__(self, request):
        if request.url.path == "/api/pcsx/position_details":
            return httpx.Response(404, json={"status": 404})
        number = len(self.answered)
        start = int(request.url.params["start"])
        view = self.full if self.stale(number) else self.current
        self.answered.append(set(view))
        page = [{"id": i, "name": f"Role {i}", "locations": ["Nowhere"],
                 "positionUrl": f"/careers/job/{i}"} for i in view[start:start + 10]]
        return httpx.Response(200, json=envelope({"positions": page,
                                                  "count": len(view)}))


@pytest.mark.parametrize("more", [20, 40, 90, 150])
def test_the_rhythm_of_2026_12_09_still_ends_whole(more, sleeps):
    """The first twelve answers from the stale copy, one more at answer `more`, and two
    near the 180th. From the thirteenth answer the current copy's count is new to the
    walk, so sixteen of it in a row restart the walk (unless the one more comes first,
    at 20). The walk read again meets the stale count again, but the stale copy's top
    was read by the dropped walk: carried, it needs no re-ask, and the poll ends whole,
    as it did before the restart existed. Without the tops carried, eight re-asks meet
    only the current copy, the three taken down are open postings on record unseen,
    and the poll is SHORT."""
    world = LaggingCopy(lambda i: i < 12 or i in (more, 178, 182))
    adapter, collected, stable = walk(world)
    assert not adapter.incomplete, adapter.notes
    assert adapter.notes == ([] if more == 20 else [RESTARTED])
    assert {int(k) for k in world.recorded} - collected <= world.gone
    assert set(world.current) <= collected
    # 267 requests without a restart - what the real board's walk cost that day - and
    # the 28 of the dropped walk (twelve stale, sixteen current) on top with one.
    assert len(world.answered) == (267 if more == 20 else 294)


def _walk_marking_the_restart(world, known, monkeypatch):
    """`walk`, the number of answers the dropped walk had had when the walk was read
    again (None without a restart), and the ids on the pages the dropped walk took in
    (`_absorb`) - what it read."""
    at = []
    read: set[int] = set()
    restart = ef.EightfoldAdapter._restart
    absorb = ef.EightfoldAdapter._absorb

    def marked(self, *args):
        at.append(len(world.answered))
        return restart(self, *args)

    def taken_in(page, *rest):
        if not at:
            read.update(entry["id"] for entry in page if entry.get("id") is not None)
        return absorb(page, *rest)
    monkeypatch.setattr(ef.EightfoldAdapter, "_restart", marked)
    monkeypatch.setattr(ef.EightfoldAdapter, "_absorb", staticmethod(taken_in))
    adapter, collected, _stable = walk(world, known=known)
    return adapter, collected, (at[0] if at else None), (read if at else set())


@pytest.mark.parametrize("k", [2, 4, 8, 11])
def test_an_ok_poll_that_restarted_saw_every_posting_on_record_its_second_walk_met(
        k, sleeps, monkeypatch):
    """The property of `test_an_ok_poll_saw_every_posting_on_record_present_on_any_view`,
    at a size where the walk restarts. What is checked (union rule, 2026-12-17): an `ok`
    poll that restarted collected every posting on record that the dropped walk READ,
    and every one that a copy answered DURING THE WALK READ AGAIN. What it may miss -
    close - is a posting on record that only the dropped walk's answers held, on pages
    it never read. Views that change for good, "richer, then poorer for good", restart
    on a board of 400, and the richer view's own postings, read at the top by the
    dropped walk, are kept; so are they when the richer view comes back later, "richer
    for three, poorer to the fortieth, then richer". When the walk read again reads its
    top on the poorer view and the richer answers deeper in it, the top is asked again
    as on any walk. The poll is whole in these while the views are within a page of
    each other."""
    restarted = 0
    for seed in range(2):
        for name, rich in {**_schedules(seed),
                           "richer for twenty, then by turns":
                               lambda i: 20 <= i < 40 or (i >= 40 and i % 3 == 1),
                           "richer for sixteen, then by turns":
                               lambda i: 20 <= i < 36 or (i >= 40 and i % 3 == 1),
                           "richer for three, poorer to the fortieth, then richer":
                               lambda i: i < 3 or i >= 40,
                           }.items():
            world = TwoViews(400, k, rich)
            known = world.recorded | {str(i) for i in world.extra}
            adapter, collected, at, read = _walk_marking_the_restart(world, known,
                                                                     monkeypatch)
            met = set.union(*world.answered[at or 0:])
            missing = ({int(i) for i in known} & (met | read)) - collected
            assert not missing or adapter.incomplete, (
                f"k={k} {name}: an ok poll missed {sorted(missing)[:5]}")
            restarted += at is not None
            if name == "richer, then poorer for good":
                # The richer view's own postings were answered only before the restart,
                # read at the top by the dropped walk: kept, nothing missed.
                assert at is not None and not adapter.incomplete, adapter.notes
                owed = {int(i) for i in known} & set.union(*world.answered)
                assert set(world.extra) <= read and owed <= collected
            if name == "richer for sixteen, then by turns":
                # Restarted as the sixteenth richer answer came, so the walk read again
                # begins on the poorer view: its top re-asked at the end reads the
                # richer view's own postings - all of them while the views are within a
                # page of each other; past that the check of the top makes it SHORT.
                assert at == 36
                if k <= 8:
                    assert not adapter.incomplete, adapter.notes
                    assert set(world.extra) <= collected
            if name == "richer for three, poorer to the fortieth, then richer":
                # The richer top was read by the dropped walk only, and the richer view
                # answers again in the walk read again, whose top is not asked again:
                # its own postings, on record, are kept from the dropped walk.
                assert at is not None
                if k <= 8:
                    assert not adapter.incomplete, adapter.notes
                    assert set(world.extra) <= collected
    assert restarted >= 2


def test_a_posting_taken_off_the_top_and_put_back_during_the_walk_read_again_is_kept(
        sleeps):
    """The case review found on 2026-12-17: the top posting P read by the dropped walk
    is taken down - the new count, sixteen answers, a restart, the top read again
    without P - and put back while the walk is read again. The count with P was read at
    the top by the dropped walk, so the top is not asked again; P, on record, open and
    read by the dropped walk, is kept and re-sighted, not closed. Were P gone for good,
    that would keep it open one day longer - the safe side."""
    top = position(400)

    def put_back(positions):
        return [top] + positions
    board = Snapshots(400, {10: _taken_down(0), 40: put_back})
    adapter, items = fetch(board, known_keys=FOUR_HUNDRED, detail_budget=None)
    assert adapter.notes == [RESTARTED] and not adapter.incomplete
    assert {p.platform_key for p in items} == FOUR_HUNDRED
    assert [p.resighting for p in items if p.platform_key == "400"] == [True]
    assert board.detailed() == []
    # P was put back after the walk read again had read its own top without it.
    assert board.listed()[26] == 0 and board.listed()[27:].count(0) == 0


def _put(n, place):
    """A switch that puts posting `n` back at `place`."""
    return lambda positions: positions[:place] + [position(n)] + positions[place:]


@pytest.mark.parametrize("at, gone", [
    ({10: _taken_down(0, 120, 240), 40: _put(400, 0)}, "400"),
    ({10: _taken_down(50), 40: _put(350, 0)}, "350"),
    ({10: _taken_down(30), 40: _put(370, 30)}, "370"),
    ({10: _taken_down(60), 40: _put(340, 60)}, "340"),
], ids=["off the top with two more, put back at the top with another count",
        "from mid-list, put back at the top",
        "put back at its own place, 30",
        "put back at its own place, 60"])
def test_a_posting_taken_down_and_put_back_is_not_closed(at, gone, sleeps):
    """The cases of the third review (2026-12-17), each a wrong closure in the code of
    that morning: a posting on record the dropped walk read is taken down at the switch
    and put back while the walk is read again, where that walk does not read it - its
    top not asked again, or its place already passed. Read by the dropped walk, it is
    kept: re-sighted, not closed, and the poll is whole."""
    board, adapter, items = _snapshots(at)
    assert adapter.notes == [RESTARTED] and not adapter.incomplete
    assert {p.platform_key for p in items} == {str(p["id"]) for p in board.positions}
    assert [p.resighting for p in items if p.platform_key == gone] == [True]


def test_only_open_postings_on_record_are_kept_from_the_dropped_walk(sleeps):
    """Three postings the dropped walk read are taken down at the switch: one not on
    record, one on record but closed, one on record and open. Only the open one is
    kept, re-sighted. The one not on record would otherwise be read as new and
    recorded; the closed one re-sighted, and so reopened."""
    board = Snapshots(400, {10: _taken_down(3, 20, 40)})
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(board)
    adapter.open_keys = FOUR_HUNDRED - {"397", "380"}             # 380 closed
    items = adapter.fetch(dict(SOURCE), known_keys=FOUR_HUNDRED - {"397"},
                          detail_budget=None)
    keys = {p.platform_key for p in items}
    assert adapter.notes == [RESTARTED] and not adapter.incomplete
    assert "397" not in keys and board.detailed() == [], (keys - FOUR_HUNDRED)
    assert "380" not in keys, "a closed posting the dropped walk read was re-sighted"
    assert [p.resighting for p in items if p.platform_key == "360"] == [True]


def test_postings_kept_from_the_dropped_walk_do_not_make_a_short_listing_whole(sleeps):
    """After the switch the board declares three more postings than it serves. The five
    kept from the dropped walk would cover that shortfall; they are not counted against
    the declared `count`, so the listing is still said to be short and the poll is
    partial."""
    class Overstating(Snapshots):
        def listing(self, start):
            response = super().listing(start)
            if len(self.listed()) > 10:
                body = response.json()
                body["data"]["count"] += 3
                return httpx.Response(200, json=body)
            return response
    board = Overstating(400, {10: FIRST_SWITCH})
    adapter, items = fetch(board, known_keys=FOUR_HUNDRED, detail_budget=None)
    assert adapter.notes[0] == RESTARTED
    assert adapter.incomplete
    assert any(n.startswith("listing was 3 short of its declared 391 postings")
               for n in adapter.notes), adapter.notes


@pytest.mark.parametrize("cap, restarted", [(26, False), (31, True)],
                         ids=["switch seen at the cap", "five requests left"])
def test_the_request_cap_counts_the_dropped_walk_too(cap, restarted, sleeps,
                                                     monkeypatch):
    """The cap is the poll's: a switch seen with no request left is not restarted on,
    and a walk read again has only what the dropped one left."""
    monkeypatch.setattr(ef, "MAX_REQUESTS", cap)
    board, adapter, items = _snapshots({10: FIRST_SWITCH})
    assert len(board.listed()) == cap
    assert adapter.incomplete
    assert (RESTARTED in adapter.notes) is restarted
    assert adapter.notes[-1].startswith(
        f"stopped at this adapter's own cap of {cap} listing requests")


def test_a_poll_that_restarted_replays_identical(tmp_path, sleeps):
    """Through the runner, recorded, and replayed: the restart turns on the answers
    alone, so the capture replays it as it ran."""
    conn = db_mod.connect(tmp_path / "t.db")
    source = _source_with_history(conn, closed=set(), recorded=FOUR_HUNDRED)
    recorder = capture.Recorder(tmp_path / "captures", inner=httpx.MockTransport(
        Snapshots(400, {10: FIRST_SWITCH})))
    run_id = run_mod.start_run(conn, trigger="test", seeding=False)
    outcome, items, note = run_mod.poll(conn, run_id, source, recorder=recorder)
    conn.close()
    # 388 of the new snapshot and the five the dropped walk read, kept (union rule).
    assert (outcome, note, len(items)) == ("ok", RESTARTED, 388 + 5)
    document = json.loads(recorder.written[0].read_text(encoding="utf-8"))
    listing = [e for e in document["exchanges"] if "/api/pcsx/search" in e["url"]]
    assert len(listing) == 26 + 49
    replayed = capture.replay_capture(document, "eightfold")
    assert replayed.status == "identical", replayed.details


# --- one client for the whole poll -------------------------------------------------


def test_the_whole_poll_is_one_client_and_costs_one_refusal(sleeps):
    """The board sets a session cookie and refuses a request without it. One client
    per poll - its cookie jar kept from the first answer to the last detail - costs
    exactly one 429; a client per request would be refused every time."""
    board = Board(12)
    refused = []

    def gate(request):
        if "sid=granted" not in request.headers.get("cookie", ""):
            refused.append(request)
            board.sent.append(request)
            return httpx.Response(429, text="<html>Too Many</html>",
                                  headers={"set-cookie": "sid=granted; Path=/"})
        return board(request)
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(gate)
    items = adapter.fetch(dict(SOURCE), known_keys=set(), detail_budget=None)
    assert len(refused) == 1
    assert len(items) == 12 and len(board.detailed()) == 12
    assert adapter.notes == [] and not adapter.incomplete


def test_a_cookie_lost_mid_poll_costs_a_second_refusal_and_that_one_is_said(sleeps):
    """Only a poll's first bare-429-then-200 goes unsaid. The board here forgets the
    session after the fifth answer and asks for a new one: that re-ask is said, so a
    session lost mid-poll - a wait per request otherwise - leaves a trace."""
    board = Board(12)
    state = {"cookie": "sid=one", "answered": 0}

    def gate(request):
        if state["cookie"] not in request.headers.get("cookie", ""):
            board.sent.append(request)
            return httpx.Response(429, text="<html>Too Many</html>",
                                  headers={"set-cookie": f"{state['cookie']}; Path=/"})
        state["answered"] += 1
        if state["answered"] == 5:
            state["cookie"] = "sid=two"
        return board(request)
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(gate)
    items = adapter.fetch(dict(SOURCE), known_keys=set(), detail_budget=None)
    assert len(items) == 12
    assert len(adapter.notes) == 1, adapter.notes
    assert adapter.notes[0].endswith("answered HTTP 429 with no Retry-After before "
                                     "answering 200; the retry is what produced this "
                                     "listing")
    assert not adapter.incomplete


# --- positions without an id, in a run ---------------------------------------------


@pytest.mark.parametrize("at", [0, 61, 64, 190])
def test_a_run_of_keyless_positions_does_not_hold_the_walk(at, sleeps):
    """Eight positions in a row without an id: no page that starts inside them can
    link, but the walk must still end in about a steady walk's requests, say the
    keyless postings, and be partial - never run on to the request cap."""
    board = Board(200)
    for i in range(at, min(at + 8, 200)):
        board.positions[i]["id"] = None
    adapter, items = fetch(board, known_keys={str(n) for n in range(1, 201)},
                           detail_budget=150)
    assert len(board.listed()) <= 60, len(board.listed())
    assert adapter.incomplete
    assert any("came without an 'id'" in n for n in adapter.notes), adapter.notes
    assert any(n.startswith("8 postings came without an 'id'")
               for n in adapter.notes), adapter.notes
    assert not any("own cap" in n for n in adapter.notes), adapter.notes


def test_one_keyless_posting_in_the_overlap_is_counted_once(sleeps):
    """A position without an id in the second slot of the overlap (index 9) is read
    by two pages: it is one posting, and the note says one."""
    board = Board(60)
    board.positions[9]["id"] = None
    adapter, items = fetch(board, known_keys={str(n) for n in range(1, 61)},
                           detail_budget=150)
    assert len(items) == 59
    assert adapter.notes == ["1 posting came without an 'id' and not recorded: "
                             "without it there is no key to record a posting under"]


def _keyless_said(notes):
    """The number the keyless note gives, or 0 without one."""
    for note in notes:
        if "came without an 'id'" in note:
            return int(note.split()[0])
    return 0


@pytest.mark.parametrize("pattern", [(1,), (2,), (1, 0, 1), (8,)], ids=str)
def test_each_position_without_an_id_is_counted_once_on_one_view(pattern, sleeps):
    """On one steady view the number is exact, wherever the blanks fall - in the
    overlap's first or second slot, at the top, at the end. `pattern` lays the
    blanks from each start: (1, 0, 1) is a blank, a posting, a blank; (8,) a run."""
    for at in range(0, 34):
        board = Board(34)
        blanks = set()
        place = at
        for i, width in enumerate(pattern):
            if i % 2 == 0:
                blanks |= set(range(place, min(place + width, 34)))
            place += width if width else 1
        for i in blanks:
            board.positions[i]["id"] = None
        adapter, items = fetch(board, known_keys={str(n) for n in range(1, 35)},
                               detail_budget=None)
        assert len(items) == 34 - len(blanks), at
        assert _keyless_said(adapter.notes) == len(blanks), (at, adapter.notes)


@pytest.mark.parametrize("blanks", [{9}, {8}, {8, 9}, {16, 17}, {9, 17, 25},
                                    set(range(61, 69))], ids=sorted)
def test_a_walk_stopped_early_counts_each_position_without_an_id_once(blanks, sleeps,
                                                                     monkeypatch):
    """Stopped at a small request cap, the walk has read only part of the board, so
    the count cannot lean on the board's size: each position read twice by
    overlapping pages - in the overlap's first or second slot, at the head of a
    page, inside a run - must be told as one by its place."""
    monkeypatch.setattr(ef, "MAX_REQUESTS", 12)
    board = Board(200)
    for i in blanks:
        board.positions[i]["id"] = None
    adapter, items = fetch(board, known_keys=set(), detail_budget=0)
    assert any("own cap" in n for n in adapter.notes)
    assert _keyless_said(adapter.notes) == len(blanks), adapter.notes


class KeylessRun(TwoViews):
    """Two views of one list in which `length` positions in a row, from `at` in the
    poorer view, carry no id."""

    def __init__(self, n, k, rich, at, length):
        super().__init__(n, k, rich)
        self.blank = set(self.base[at:at + length])
        self.served: set[int] = set()   # the blanks some answer held

    def __call__(self, request):
        response = super().__call__(request)
        if request.url.path != "/api/pcsx/search":
            return response
        body = response.json()
        for entry in body["data"]["positions"]:
            if entry["id"] in self.blank:
                # What it was stays beside it, for a test to see; the adapter
                # reads only `id`.
                self.served.add(entry["id"])
                entry["_was"], entry["id"] = entry["id"], None
        return httpx.Response(200, json=body)


@pytest.mark.parametrize("length", [8, 25])
def test_keyless_runs_with_two_views_end_well_below_the_cap(length, sleeps,
                                                             monkeypatch):
    """Runs of positions without an id, at many places, with two views 1 to 6
    apart on every rhythm: the walk ends in a small multiple of a steady walk's
    requests, never on the cap, and is partial - a keyless position is a posting
    that cannot be recorded, so nothing may be closed on that poll."""
    monkeypatch.setattr(ef, "MAX_REQUESTS", 200)
    most = 0
    for at in (0, 3, 9, 37, 61, 64, 110):
        for k in range(1, 7):
            for name, rich in _schedules(at + k).items():
                world = KeylessRun(120, k, rich, at, length)
                adapter, collected, stable = walk(world)
                asked = len(world.answered)
                most = max(most, asked)
                # A steady walk of 120 is 15 requests; four times that at most.
                assert asked <= 60, (length, at, k, name, asked)
                assert adapter.incomplete, (length, at, k, name, adapter.notes)
                assert not any("own cap" in n for n in adapter.notes)
                keyed = stable - world.blank
                assert keyed <= collected or adapter.incomplete
                # Never below the positions without an id that were read. Not the
                # run's length: a page taken inside a run after the views changed
                # can begin a little past what was read, and the blanks between
                # are never served - the poll is partial all the same.
                said = _keyless_said(adapter.notes)
                assert said >= len(world.served) >= 1, (length, at, k, name, said,
                                                        len(world.served))


def test_the_top_is_asked_again_up_to_eight_times(sleeps):
    """The fuller view answers once mid-walk and then only to the fifth re-ask of the
    top: eight re-asks reach it, and its own postings are read. With the richer
    view answering a share p of requests, a top never read costs (1-p)^(1+8)."""
    first = TwoViews(37, 2, lambda i: i == 2)
    walk(first)
    walked = len(first.answered) - ef.TOP_AGAIN     # every re-ask answered poorer
    world = TwoViews(37, 2, lambda i: i in (2, walked + 4))
    known = world.recorded | {str(i) for i in world.extra}
    adapter, collected, stable = walk(world, known=known)
    assert {10_001, 10_002} <= collected
    assert not adapter.incomplete, adapter.notes
    assert len(world.answered) == walked + 5


def test_a_keyless_posting_added_at_the_top_mid_walk_makes_the_poll_partial(sleeps):
    world = KeylessRun(20, 9, lambda i: i == 0, 0, 0)
    world.blank = set(range(50000, 50010))
    world.events = {1: lambda w, start: w.add_top()}
    adapter, collected, stable = walk(world)
    assert adapter.incomplete, adapter.notes
    assert any("came without an" in n for n in adapter.notes), adapter.notes


def test_a_keyless_posting_only_the_fuller_top_holds_makes_the_poll_partial(sleeps):
    """The fuller view's own top is read only when the top is asked again at the end:
    a posting there without an id is still a posting, counted, and the poll partial -
    an `ok` poll could close a posting on record that is still on the board."""
    world = KeylessRun(60, 1, lambda i: i >= 1, 0, 0)
    world.blank = {10001}
    known = world.recorded | {str(10001)}
    adapter, collected, stable = walk(world, known=known)
    assert adapter.incomplete
    assert any("came without an" in n for n in adapter.notes), adapter.notes


@pytest.mark.parametrize("n, k, length, at, name", [
    (40, 10, 12, 3, "one richer, two poorer"),
    (40, 9, 25, 0, "two richer, one poorer"),
    (40, 9, 12, 0, "alternate, poorer first"),
    (40, 9, 12, 3, "alternate, richer first"),
], ids=str)
def test_with_views_a_page_apart_a_run_is_counted_neither_below_nor_past_the_board(
        n, k, length, at, name, sleeps, monkeypatch):
    """Views further apart than a page, a long run without ids: the walk cannot tell
    every position read twice. It counts again rather than not at all - never below
    the blanks on the pages it kept (a page dropped for a step back is not read) -
    and never more than the fullest view holds beside the keyed postings collected."""
    monkeypatch.setattr(ef, "MAX_REQUESTS", 200)
    read = set()
    absorb = ef.EightfoldAdapter._absorb

    def kept(page, *rest):
        read.update(entry["_was"] for entry in page if "_was" in entry)
        return absorb(page, *rest)
    monkeypatch.setattr(ef.EightfoldAdapter, "_absorb", staticmethod(kept))
    world = KeylessRun(n, k, _schedules(at + k)[name], at, length)
    adapter, collected, stable = walk(world)
    said = _keyless_said(adapter.notes)
    assert 1 <= len(read) <= said <= n + k - len(collected), (
        len(read), said, n + k - len(collected))
    assert adapter.incomplete


# --- a count smaller than the board ------------------------------------------------


@pytest.mark.parametrize("declared", [15, 120, 199])
def test_a_full_page_past_the_declared_count_is_not_taken_for_the_end(declared, sleeps):
    """A count smaller than the list: the walk stops by the count, so it must say the
    board held more than it declared rather than pass as whole."""
    board = Board(200)
    board.listing = lambda start: httpx.Response(200, json=envelope(
        {"positions": board.positions[start:start + ef.PAGE], "count": declared}))
    adapter, items = fetch(board, known_keys={str(n) for n in range(1, 201)},
                           detail_budget=150)
    assert adapter.incomplete or len(items) == 200, (len(items), adapter.notes)


def test_a_position_without_an_id_past_the_declared_count_is_still_one(sleeps):
    """More keyed postings than the board declares leave no room in the count for
    the one without an id: it is still said, as one."""
    board = Board(200)
    board.positions[3]["id"] = None
    board.listing = lambda start: httpx.Response(200, json=envelope(
        {"positions": board.positions[start:start + ef.PAGE], "count": 15}))
    adapter, items = fetch(board, known_keys={str(n) for n in range(1, 201)},
                           detail_budget=None)
    assert _keyless_said(adapter.notes) == 1, adapter.notes
    assert adapter.incomplete


def test_a_board_of_exactly_ten_n_postings_ends_without_that_note(sleeps):
    """The equality case: a last full page ending exactly at the count is the end."""
    board = Board(26)
    adapter, items = fetch(board, known_keys={str(n) for n in range(1, 27)},
                           detail_budget=150)
    assert board.listed() == [0, 8, 16] and len(items) == 26
    assert not adapter.incomplete and adapter.notes == []


# --- the top of the fullest view ---------------------------------------------------


# k 11 stays: views more than a page apart, where the top's rule counts on its
# spread clause.
@pytest.mark.parametrize("k", list(range(1, 9)) + [11])
def test_an_ok_poll_saw_every_posting_on_record_present_on_any_view(k, sleeps,
                                                                    monkeypatch):
    """With the richer view's own postings ALSO on record - recorded on a day that
    view answered the top - an `ok` poll must have collected every posting on record
    that any view answered during the walk; otherwise one would be closed while
    open. A walk that cannot read the fuller view's top says so and is partial."""
    monkeypatch.setattr(ef, "MAX_REQUESTS", 200)
    for n in (37, 95):
        for seed in range(3):
            for name, rich in _schedules(seed).items():
                world = TwoViews(n, k, rich)
                known = world.recorded | {str(i) for i in world.extra}
                adapter, collected, stable = walk(world, known=known)
                on_any = set.union(*world.answered)
                owed = {int(i) for i in known} & on_any
                missing = owed - collected
                assert not missing or adapter.incomplete, (
                    f"n={n} k={k} {name}: an ok poll missed {sorted(missing)[:5]}")
                assert not any("held postings past" in note
                               for note in adapter.notes), adapter.notes


@pytest.mark.parametrize("count", [None, "25", 2.5, True], ids=repr)
def test_a_missing_or_odd_count_raises(count, sleeps):
    board = Board(5)
    data = {"positions": board.positions}
    if count is not None:
        data["count"] = count
    board.listing = lambda start: httpx.Response(200, json=envelope(data))
    with pytest.raises(AdapterError, match="no integer 'count'"):
        fetch(board)


# --- keys --------------------------------------------------------------------------


def test_one_keyless_position_is_counted_and_the_poll_partial(sleeps):
    board = Board(4)
    del board.positions[1]["id"]
    board.positions[2]["id"] = True
    adapter, items = fetch(board, known_keys={"4", "1"}, detail_budget=150)
    assert [p.platform_key for p in items] == ["4", "1"]
    assert adapter.incomplete
    assert adapter.notes == ["2 postings came without an 'id' and not recorded: "
                             "without it there is no key to record a posting under"]
    # displayJobId is there and is never used as a key.
    assert not any(p.platform_key.startswith("R-") for p in items)


@pytest.mark.parametrize("value", [" 12", "12 ", "", 12.0, True, None], ids=repr)
def test_an_id_that_is_not_a_clean_integer_or_string_is_no_key(value):
    assert ef._key({"id": value}) is None


def test_an_integer_id_and_its_string_are_one_key():
    assert ef._key({"id": 12}) == ef._key({"id": "12"}) == "12"


def test_a_position_that_is_not_an_object_raises(sleeps):
    board = Board(3)
    board.listing = lambda start: httpx.Response(200, json=envelope(
        {"positions": [position(1), "x"], "count": 2}))
    with pytest.raises(AdapterError, match="not an object"):
        fetch(board, known_keys=set(), detail_budget=None)


def test_a_string_id_from_the_network_is_sent_as_one_parameter(sleeps):
    hostile = "1&domain=elsewhere.invalid#/../x"
    sent = []

    def handler(request):
        sent.append(request)
        if request.url.path == "/api/pcsx/search":
            return httpx.Response(200, json=envelope(
                {"positions": [{**position(1), "id": hostile}], "count": 1}))
        return httpx.Response(404)
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(handler)
    adapter.fetch(dict(SOURCE), known_keys=set(), detail_budget=None)
    detail = sent[-1]
    assert detail.url.host == HOST and detail.url.path == "/api/pcsx/position_details"
    assert detail.url.params.get_list("position_id") == [hostile]
    assert detail.url.params.get_list("domain") == ["bottega.invalid"]


def test_every_position_keyless_raises(sleeps):
    board = Board(3)
    for p in board.positions:
        p["id"] = None
    with pytest.raises(AdapterError, match="all 3 postings came without an 'id'"):
        fetch(board)
    assert board.detailed() == []


# --- detail failures ---------------------------------------------------------------


def _connect(request):
    raise httpx.ConnectError("stand-in", request=request)


DETAIL_FAILURES = {
    "404": lambda n: httpx.Response(404, json={"status": 404}),
    "503 every time": lambda n: httpx.Response(503),
    "not JSON": lambda n: httpx.Response(200, text="<html></html>"),
    "envelope status 500": lambda n: httpx.Response(200, json=envelope(
        {"jobDescription": ADVERT}, status=500)),
    "error message": lambda n: httpx.Response(200, json=envelope(
        {"jobDescription": ADVERT}, message="no such position")),
    "no jobDescription": lambda n: httpx.Response(200, json=envelope({"id": n})),
    "connection refused": None,
}


@pytest.mark.parametrize("failure", sorted(DETAIL_FAILURES))
def test_a_detail_that_fails_keeps_the_posting_on_its_listing_text(failure, sleeps):
    board = Board(2)
    answer = DETAIL_FAILURES[failure]
    if answer is None:
        def refuse(request):
            if request.url.path == "/api/pcsx/position_details":
                _connect(request)
            return Board.__call__(board, request)
        transport = refuse
    else:
        board.detail = answer
        transport = board
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(transport)
    items = adapter.fetch(dict(SOURCE), known_keys=set(), detail_budget=150)
    assert [p.platform_key for p in items] == ["2", "1"]
    assert items[0].text == "Role 2 \nNowhere North; Nowhere South"
    assert items[0].url == f"https://{HOST}/careers/job/2"
    assert not adapter.incomplete
    if failure == "503 every time":
        # The retry helper's own account, as on every adapter; nothing else. One
        # note for the poll sums both adverts, and claims no rescue for either.
        assert len(adapter.notes) == 1, adapter.notes
        assert adapter.notes[0].startswith(
            "2 retried requests are summed here: 0 answered 200 on a retry, 2 kept "
            "an answer that was not 200."), adapter.notes
        assert adapter.notes[0].endswith("this is the answer we kept"), adapter.notes
    else:
        assert adapter.notes == []


# --- the envelope ------------------------------------------------------------------


def test_a_listing_whose_envelope_says_failure_raises_with_a_clean_capped_message(
        sleeps):
    board = Board(2)
    said = "tenant\x00 disabled\n" + "x" * 500
    board.listing = lambda start: httpx.Response(200, json=envelope(
        {"positions": [], "count": 0}, status=403, message=said))
    with pytest.raises(AdapterError) as info:
        fetch(board)
    text = str(info.value)
    assert "status 403" in text and "tenant disabled x" in text
    assert "\x00" not in text and "\n" not in text
    assert len(text) < 300 and text.endswith("...")


def test_a_200_envelope_with_an_error_message_raises(sleeps):
    board = Board(2)
    board.listing = lambda start: httpx.Response(200, json=envelope(
        {"positions": [], "count": 0}, message="domain unknown"))
    with pytest.raises(AdapterError, match="domain unknown"):
        fetch(board)


# --- the source --------------------------------------------------------------------


@pytest.mark.parametrize("source,word", [
    ({"identifier": "bottega"}, "needs its 'domain'"),
    ({"identifier": "bottega", "domain": ""}, "needs its 'domain'"),
    ({"identifier": "bottega", "domain": None}, "needs its 'domain'"),
    ({"identifier": "bottega", "domain": "bottega"}, "bare domain"),
    ({"identifier": "bottega", "domain": "https://bottega.invalid"}, "bare domain"),
    ({"identifier": "bottega", "domain": "bottega.invalid/x?y=1"}, "bare domain"),
    ({"identifier": "bottega", "domain": "bottega.invalid:8443"}, "bare domain"),
    ({"identifier": "bottega", "domain": ["bottega.invalid"]}, "bare domain"),
    ({"identifier": "evil.invalid/x", "domain": "bottega.invalid"}, "tenant alone"),
    ({"identifier": "bottega.evil", "domain": "bottega.invalid"}, "tenant alone"),
    ({"identifier": "https://bottega", "domain": "bottega.invalid"}, "tenant alone"),
    ({"identifier": "-bottega", "domain": "bottega.invalid"}, "tenant alone"),
    ({"identifier": "bottega\n", "domain": "bottega.invalid"}, "tenant alone"),
    ({"identifier": "\u212aelvin", "domain": "bottega.invalid"}, "tenant alone"),
    ({"identifier": "bottega", "domain": "bottega.invalid\n"}, "bare domain"),
    ({"identifier": "bottega", "domain": "\u017fottega.invalid"}, "bare domain"),
], ids=repr)
def test_a_source_that_does_not_name_one_board_sends_nothing(source, word, sleeps):
    board = Board(2)
    with pytest.raises(AdapterError) as info:
        fetch(board, source=source)
    assert word in str(info.value)
    assert board.sent == []


def test_the_endpoint_is_not_read(sleeps):
    board = Board(1)
    _adapter, items = fetch(board, source={
        **SOURCE, "endpoint": "https://elsewhere.invalid/careers"},
        known_keys={"1"}, detail_budget=150)
    assert {r.url.host for r in board.sent} == {HOST} and len(items) == 1


@pytest.mark.parametrize("value", [POSTED * 1000, -1, 0, "1764547200", True, None,
                                   946684799, 4102444800], ids=repr)
def test_an_implausible_postedTs_gives_no_date(value, sleeps):
    board = Board(1)
    board.positions[0]["postedTs"] = value
    _adapter, items = fetch(board, known_keys=set(), detail_budget=150)
    assert items[0].published_at is None


@pytest.mark.parametrize("path", [None, "careers/job/1", "//evil.invalid/job/1",
                                  "https://evil.invalid/job/1"], ids=repr)
def test_a_positionUrl_that_is_not_a_path_gives_no_address(path, sleeps):
    board = Board(1)
    board.positions[0]["positionUrl"] = path
    _adapter, items = fetch(board, known_keys=set(), detail_budget=150)
    assert items[0].url is None


def _watchlist(**source) -> str:
    import yaml
    return yaml.safe_dump({"employers": [{"key": "bottega", "sources": [
        {"identifier": "bottega", "platform": "eightfold", **source}]}]})


def test_the_watchlist_takes_domain_on_eightfold_and_only_there():
    configstore.validate("watchlist", _watchlist(
        domain="bottega.invalid", endpoint="https://bottega.eightfold.ai/careers",
        identify_as="browser"))
    with pytest.raises(configstore.ConfigError, match="'domain'"):
        configstore.validate("watchlist", yaml_greenhouse())
    with pytest.raises(configstore.ConfigError, match="'job_url_pattern'"):
        configstore.validate("watchlist", _watchlist(domain="bottega.invalid",
                                                     job_url_pattern="/job/"))


def yaml_greenhouse() -> str:
    import yaml
    return yaml.safe_dump({"employers": [{"key": "bottega", "sources": [
        {"identifier": "bottega", "platform": "greenhouse",
         "domain": "bottega.invalid"}]}]})


# --- record and replay -------------------------------------------------------------


def test_a_recorded_poll_replays_identical(tmp_path, offline_config, sleeps):
    board = Board(13)
    board.first_429 = True
    cfg = config_mod.load(tmp_path, offline_config)
    conn = db_mod.connect(tmp_path / "t.db")
    conn.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                 "VALUES (70, 'bottega', 'Bottega', 'private', 1)")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, "
                 "endpoint, params, enabled, verified_on) VALUES (70, 70, "
                 "'eightfold', 'bottega', ?, ?, 1, '2026-01-01')",
                 (f"https://{HOST}/careers", json.dumps({"domain": "bottega.invalid"})))
    conn.commit()
    recorder = capture.Recorder(tmp_path / "captures", inner=httpx.MockTransport(board))
    run_id = run_mod.start_run(conn, trigger="test", seeding=False)
    report = run_mod.execute_in(conn, cfg, run_id, recorder=recorder)
    conn.close()
    poll = report["polls"][0]
    assert poll["outcome"] == "ok" and poll["count"] == 13, poll
    # The expected first refusal is not reported; the capture keeps it (below).
    assert poll["note"] is None, poll["note"]

    document = json.loads(recorder.written[0].read_text(encoding="utf-8"))
    # The 429 and its re-ask at start 0, the page at 8, and the thirteen details.
    assert [e["status"] for e in document["exchanges"]][:3] == [429, 200, 200]
    assert len(document["exchanges"]) == 1 + 2 + 13
    outcome = capture.replay_capture(document, "eightfold")
    assert outcome.status == "identical", outcome.details
    assert outcome.replayed[0][0].text.endswith("steady temperature & humidity.")


# --- the walk's trace, stored but never mailed (2026-12-20) -------------------------
#
# Every poll leaves `adapter.trace`, one line of facts about how it went, stored after
# the note in `source_poll.note` and kept out of the email. Time here is a fake clock:
# a pause moves it by what was asked of `sleep`, an answer by ANSWER seconds.

ANSWER = 0.25


class Clock:
    def __init__(self):
        self.now = 1000.0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(ef.time, "sleep", c.sleep)
    monkeypatch.setattr(ef.time, "monotonic", c.monotonic)
    return c


def timed(answer, clock):
    """`answer`, each request taking ANSWER seconds of the clock."""
    def respond(request):
        clock.now += ANSWER
        return answer(request)
    return respond


def traced(answer, clock, **kw):
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(timed(answer, clock))
    items = adapter.fetch(dict(SOURCE), **kw)
    return adapter, items


def test_a_plain_walk_leaves_its_trace_and_no_note(clock):
    """Three pages: two pauses and three answers, 2.75 s. Twenty-five adverts, an
    answer and a pause each, 31.25 s. One count, met three times."""
    board = Board(25)
    adapter, items = traced(board, clock, known_keys=set(), detail_budget=None)
    assert len(items) == 25 and adapter.notes == [] and not adapter.incomplete
    assert len(board.listed()) == 3
    assert adapter.trace == ("walk: 3 listing pages read in 3 s | counts 25 x3 | "
                             "0 retry waits, 0 s | 25 adverts read in 31 s")
    assert TRACE_GRAMMAR.fullmatch(adapter.trace)


def test_a_walk_that_restarted_says_both_walks(clock):
    """The switch of the test above with that name: 26 pages on the old snapshot, the
    new count on the last 16 of them, then 49 on the new one. 74 pauses and 75
    answers, 92.75 s; one advert, 1.25 s."""
    board = Snapshots(400, {10: FIRST_SWITCH})
    adapter, items = traced(board, clock, known_keys=FOUR_HUNDRED, detail_budget=None)
    assert adapter.notes == [RESTARTED] and len(items) == 388 + 5
    assert len(board.listed()) == 26 + 49
    assert adapter.trace == (
        "walk: 75 listing pages read (26 before the restart, 49 after) in 93 s | "
        "counts 400 x10, 388 x16 then 388 x49 | 0 retry waits, 0 s | 1 advert read "
        "in 1 s")
    assert TRACE_GRAMMAR.fullmatch(adapter.trace)


def test_copies_answering_in_turn_write_at_most_eight_runs(clock):
    """Two views in turn change the count on every answer: one run each. The trace
    spells out eight and counts the rest, whatever the walk's length."""
    world = TwoViews(400, 3, lambda i: i % 2 == 0)
    adapter, _items = traced(world, clock, known_keys=world.recorded,
                             detail_budget=None)
    served = [len(view) for view in world.answered]
    runs = [f"{count} x{len(list(group))}" for count, group in groupby(served)]
    assert len(runs) > 8, "precondition: more runs than the cap"
    said = ", ".join(runs[:8]) + f", ... {len(runs) - 8} more runs"
    assert f"walk: {len(served)} listing pages read in " in adapter.trace
    assert f" | counts {said} | " in adapter.trace
    assert len(adapter.trace) < 200, adapter.trace


@pytest.mark.parametrize("world, waits", [
    ("first request", "1 retry wait, 6 s"),
    ("429 asking 2 s, then 503", "2 retry waits, 5 s"),
])
def test_the_waits_before_a_retry_are_counted_and_summed(world, waits, clock):
    """The bare 429 of a poll's first request waits FIRST_429_WAIT; a 429 asking 2 s
    then a 503 wait 2 s and BACKOFF doubled, 3 s. A page asked again is one page:
    the board saw one request more per wait."""
    if world == "first request":
        board = Board(3)
        board.first_429 = True
        answer = board
    else:
        board, answer = _answers((429, {"Retry-After": "2"}), (503, {}))
    adapter, items = traced(answer, clock, known_keys={"1", "2", "3"},
                            detail_budget=150)
    assert len(items) == 3
    assert adapter.trace.startswith("walk: 1 listing page read in ")
    assert f" | {waits} | " in adapter.trace
    assert len(board.listed()) == 1 + int(waits[0])
    assert TRACE_GRAMMAR.fullmatch(adapter.trace)


def test_a_wait_sleep_refuses_keeps_the_poll_error_and_still_leaves_a_trace(
        clock, monkeypatch):
    """`Retry-After: nan` passes `_retry_after` and `sleep` refuses it, as the real
    one does. That ValueError is the poll's error and must leave `fetch` unchanged:
    the trace, built in its `finally`, counts the wait and sums none of it."""
    def sleep(seconds):
        if math.isnan(seconds):
            raise ValueError("Invalid value NaN (not a number)")
        clock.sleep(seconds)
    monkeypatch.setattr(ef.time, "sleep", sleep)
    board, answer = _answers((429, {"Retry-After": "nan"}))
    adapter = ef.EightfoldAdapter()
    adapter.transport = httpx.MockTransport(timed(answer, clock))
    with pytest.raises(ValueError, match=r"^Invalid value NaN \(not a number\)$"):
        adapter.fetch(dict(SOURCE), known_keys=set(), detail_budget=150)
    assert len(board.listed()) == 1
    assert adapter.trace == ("walk: 0 listing pages read in 0 s | counts none | 1 "
                             "retry wait, 0 s | 0 adverts read in 0 s")
    assert TRACE_GRAMMAR.fullmatch(adapter.trace)


# --- the trace through the runner: stored, never mailed ---------------------------

def _bottega(conn):
    conn.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                 "VALUES (70, 'bottega', 'Bottega', 'private', 1)")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, "
                 "endpoint, params, enabled, verified_on) VALUES (70, 70, "
                 "'eightfold', 'bottega', ?, ?, 1, '2026-01-01')",
                 (f"https://{HOST}/careers", json.dumps({"domain": "bottega.invalid"})))
    conn.commit()


def _health(body: str) -> list[str]:
    """The digest's SOURCE HEALTH section, up to the blank line that ends it."""
    lines = body.splitlines()
    start = lines.index("SOURCE HEALTH")
    end = lines.index("", start)
    return lines[start:end]


def _run_traced(tmp_path, offline_config, monkeypatch, answer, history=None):
    """One run of the runner over Bottega answered by `answer`: the report, the stored
    note, and the digest live and rebuilt."""
    cfg = config_mod.load(tmp_path, offline_config)
    conn = db_mod.connect(tmp_path / "t.db")
    if history is None:
        _bottega(conn)
    else:
        _source_with_history(conn, closed=history)
    monkeypatch.setattr(ef.EightfoldAdapter, "transport", httpx.MockTransport(answer))
    run_id = run_mod.start_run(conn, trigger="test", seeding=False)
    report = run_mod.execute_in(conn, cfg, run_id)
    stored = conn.execute("SELECT note FROM source_poll WHERE run_id=?",
                          (run_id,)).fetchone()[0]
    rebuilt = rebuild.report_for(conn, cfg, run_id)
    conn.close()
    return report, stored, rebuilt


def test_a_clean_poll_stores_its_trace_and_mails_no_note(tmp_path, offline_config,
                                                         monkeypatch, sleeps):
    report, stored, rebuilt = _run_traced(tmp_path, offline_config, monkeypatch,
                                          Board(13))
    poll = report["polls"][0]
    assert poll["outcome"] == "ok" and poll["note"] is None
    assert stored.startswith(TRACE_PREFIX) and TRACE_GRAMMAR.fullmatch(stored)
    assert "| counts 13 x2 |" in stored
    body = render.render_text(report)
    assert "NOTE    Bottega" not in body and TRACE_PREFIX not in body
    # Rebuilt from the row, which holds the trace: the same section as mailed.
    assert rebuilt["polls"][0]["note"] is None
    assert _health(render.render_text(rebuilt)) == _health(body)
    # And a report carrying the stored note as it is prints no NOTE line either.
    as_stored = {**report, "polls": [{**poll, "note": stored}]}
    assert _health(render.render_text(as_stored)) == _health(body)


def test_a_noted_poll_stores_note_then_trace_and_mails_the_note_alone(
        tmp_path, offline_config, monkeypatch, sleeps):
    """The SHORT poll of the top's check, through a whole run."""
    report, stored, rebuilt = _run_traced(tmp_path, offline_config, monkeypatch,
                                          _top_unreadable(), history={"49"})
    poll = report["polls"][0]
    assert poll["outcome"] == "partial"
    assert poll["note"].startswith("the top of the board's fullest view")
    assert stored.startswith(poll["note"] + "; " + TRACE_PREFIX)
    assert split_trace(stored) == (poll["note"], stored[len(poll["note"]) + 2:])
    body = render.render_text(report)
    assert "SHORT   Bottega (eightfold)" in body and TRACE_PREFIX not in body
    assert rebuilt["polls"][0]["note"] == poll["note"]
    rebuilt_body = render.render_text(rebuilt)
    assert TRACE_PREFIX not in rebuilt_body
    assert _health(rebuilt_body) == _health(body)
    as_stored = {**report, "polls": [{**poll, "note": stored}]}
    assert _health(render.render_text(as_stored)) == _health(body)


def test_a_posting_the_runner_could_not_place_keeps_the_trace_last(
        tmp_path, offline_config, monkeypatch, sleeps):
    """The runner adds its own note after the poll (`_unplaced_note`): it goes before
    the stored trace, which stays last, and only it reaches the digest."""
    board = Board(3)
    board.positions[0]["name"] = ""
    report, stored, _rebuilt = _run_traced(tmp_path, offline_config, monkeypatch,
                                           board)
    note = report["polls"][0]["note"]
    assert note.startswith("1 new posting(s) served with no title")
    mailed, trace = split_trace(stored)
    assert mailed == note and trace and trace.startswith(TRACE_PREFIX)
    assert TRACE_PREFIX not in render.render_text(report)


def _raising(start_failing):
    board = Board(25)
    real = board.listing

    def listing(start):
        if start == 16:
            return start_failing()
        return real(start)
    board.listing = listing
    return board


def _unexpected():
    raise ValueError("a stand-in fault")


@pytest.mark.parametrize("failing", [lambda: httpx.Response(404), _unexpected],
                         ids=["adapter error", "unexpected error"])
def test_a_failed_poll_stores_the_trace_of_how_far_it_got(failing, tmp_path,
                                                          offline_config, monkeypatch,
                                                          sleeps):
    """Both ways a poll fails: the two pages read before the third failed are in the
    row, and the FAILED line of the digest is as it was, without them."""
    report, stored, rebuilt = _run_traced(tmp_path, offline_config, monkeypatch,
                                          _raising(failing))
    poll = report["polls"][0]
    assert poll["outcome"] == "error" and poll["note"] is None
    assert stored.startswith("walk: 2 listing pages read in ")
    assert "| counts 25 x2 |" in stored and TRACE_GRAMMAR.fullmatch(stored)
    assert TRACE_PREFIX not in render.render_text(report)
    assert TRACE_PREFIX not in render.render_text(rebuilt)


@pytest.mark.parametrize("stored", [
    "walk: through the cellar",
    "the listing at start 0 answered; walk: 3 listing pages read in 3 s | counts 25 x3"
    " | 0 retry waits, 0 s | 25 adverts read in 31 s, and more",
    "walk: 3 listing pages read in 3 s | counts 25 x3 | 0 retry waits, 0 s | 25 "
    "adverts read in 31 s; and a sentence after it",
], ids=["the prefix alone", "a trace with more after it", "not the last part"])
def test_a_note_that_only_looks_like_a_trace_is_mailed_whole(stored):
    """Told by the whole grammar, never by the prefix: a note loses nothing to it."""
    assert split_trace(stored) == (stored, None)


def test_note_and_trace_part_and_join_again():
    trace = ("walk: 1 listing page read in 0 s | counts none | 1 retry wait, 6 s | 0 "
             "adverts read in 0 s")
    for note in (None, "a note", "one; two"):
        assert split_trace(with_trace(note, trace)) == (note, trace)
        assert split_trace(with_trace(note, None)) == (note, None)
