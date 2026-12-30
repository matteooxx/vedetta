"""One note per poll for the requests `retrying` had to ask again (D9).

Each retried request used to append a note of its own. A detail read goes through
`retrying` for every new posting, so a flapping board left one note per advert: about
150 notes and 16 KB in a single `source_poll.note` at the production budget. The
retried requests are now summed into ONE note, rewritten in place, the way `refused()`
sums its refusals.

What must survive the summing is the distinction `_retry_note` draws. On 18 November
2026 a real poll's notes said "the retry is what produced this listing" about adverts
whose every attempt had answered 429. So the two kinds are counted apart, and that
phrase appears only inside the quoted sentence of a request whose last answer was 200.
"""
from __future__ import annotations

import re
import sqlite3

import pytest

from vedetta.adapters import base as base_mod
from vedetta.adapters.base import Adapter
from vedetta.adapters.smartrecruiters import SmartRecruitersAdapter
from vedetta.adapters.workday import WorkdayAdapter

RESCUED = "the retry is what produced this listing"
SPENT = "the attempts were spent"
SUMMED = "retried requests are summed here"


class _Response:
    """Only what `retrying` reads, and what a detail read parses."""

    def __init__(self, status: int, headers: dict | None = None):
        self.status_code = status
        self.headers = headers or {}

    def json(self):
        return {}


@pytest.fixture
def no_waiting(monkeypatch):
    """Record the sleeps instead of serving them, so the test measures the decision."""
    slept: list[float] = []
    monkeypatch.setattr(base_mod.time, "sleep", lambda s: slept.append(s))
    return slept


def _ask(adapter: Adapter, statuses: list[int], what: str):
    """One request through `retrying`, answered by `statuses` in turn (the last one
    repeated). Returns the response `retrying` handed back."""
    answers = [_Response(s) for s in statuses]
    calls = {"n": 0}

    def send():
        calls["n"] += 1
        return answers[min(calls["n"] - 1, len(answers) - 1)]

    return adapter.retrying(send, what=what)


def _rescued(what: str) -> str:
    return f"{what} answered HTTP 503 before answering 200; {RESCUED}"


def _spent(what: str) -> str:
    return (f"{what} answered HTTP 503, HTTP 503 and then 503; {SPENT} and this is "
            f"the answer we kept")


def _the_phrase_is_only_in_a_200_example(notes: list[str]) -> None:
    """The invariant, checked on whatever the notes are: the rescue phrase sits only
    inside a quoted sentence that says the request answered 200, and never in a note
    whose count of 200s is 0."""
    for note in notes:
        if re.match(rf"\d+ {SUMMED}: 0 answered ", note):
            assert RESCUED not in note, note
        at = note.find(RESCUED)
        while at != -1:
            assert note[:at].endswith("before answering 200; "), note
            at = note.find(RESCUED, at + 1)


# --- the flood becomes one line ---------------------------------------------

def test_150_retried_requests_leave_one_note_stating_both_counts(no_waiting):
    a = Adapter()
    for i in range(150):
        what = f"the advert at /job/Role-{i}"
        _ask(a, [503, 503, 503] if i % 3 == 2 else [503, 200], what)
    assert len(a.notes) == 1, f"{len(a.notes)} notes, not one"
    assert a.notes[0] == (
        "150 retried requests are summed here: 100 answered 200 on a retry, 50 kept "
        "an answer that was not 200. For example: the advert at /job/Role-0 answered "
        "HTTP 503 before answering 200; the retry is what produced this listing; the "
        "advert at /job/Role-2 answered HTTP 503, HTTP 503 and then 503; the attempts "
        "were spent and this is the answer we kept")
    assert len(a.notes[0]) < 600, len(a.notes[0])
    assert a.notes[0].count(SUMMED) == 1
    assert a.incomplete is False, "a retry never makes the listing incomplete"


def test_with_no_200_the_rescue_phrase_appears_nowhere(no_waiting):
    a = Adapter()
    for i in range(3):
        _ask(a, [503, 503, 503], f"the advert at /job/Gone-{i}")
    assert a.notes == [
        "3 retried requests are summed here: 0 answered 200 on a retry, 3 kept an "
        "answer that was not 200. For example: " + _spent("the advert at /job/Gone-0")]
    assert not any(RESCUED in n for n in a.notes), a.notes
    _the_phrase_is_only_in_a_200_example(a.notes)
    assert a.incomplete is False


def test_with_only_200s_nothing_says_the_attempts_were_spent(no_waiting):
    a = Adapter()
    for i in range(4):
        _ask(a, [503, 200], f"the advert at /job/Back-{i}")
    assert a.notes == [
        "4 retried requests are summed here: 4 answered 200 on a retry, 0 kept an "
        "answer that was not 200. For example: " + _rescued("the advert at /job/Back-0")]
    assert not any(SPENT in n for n in a.notes), a.notes
    _the_phrase_is_only_in_a_200_example(a.notes)
    assert a.incomplete is False


def test_the_examples_are_the_first_of_each_kind_verbatim(no_waiting):
    a = Adapter()
    _ask(a, [503, 503, 503], "the advert at /job/A")
    _ask(a, [503, 200], "the advert at /job/B")
    _ask(a, [503, 503, 503], "the advert at /job/C")
    _ask(a, [503, 200], "the advert at /job/D")
    assert a.notes == [
        "4 retried requests are summed here: 2 answered 200 on a retry, 2 kept an "
        "answer that was not 200. For example: " + _rescued("the advert at /job/B")
        + "; " + _spent("the advert at /job/A")]
    _the_phrase_is_only_in_a_200_example(a.notes)


def test_the_two_kinds_are_never_merged_whatever_came_first(no_waiting):
    """A 200 first and spent requests after: the count of 200s stays 1."""
    a = Adapter()
    _ask(a, [503, 200], "the advert at /job/First")
    for i in range(5):
        _ask(a, [503, 503, 503], f"the advert at /job/Spent-{i}")
    assert a.notes[0].startswith(
        "6 retried requests are summed here: 1 answered 200 on a retry, 5 kept an "
        "answer that was not 200. For example: "), a.notes[0]
    _the_phrase_is_only_in_a_200_example(a.notes)


def test_a_request_that_ends_on_a_status_not_retried_is_not_counted_as_a_200(
        no_waiting):
    """A 503 and then a 404 is an advert that has gone, and a 503 and then a 403 one
    that is shut: neither status is retried, so `retrying` stops there with attempts
    left. They kept an answer that was not 200, and a note counting them as answered
    200 would claim a rescue that never happened. Only the 200 is counted as one."""
    a = Adapter()
    _ask(a, [503, 404], "the advert at /job/Gone")
    _ask(a, [503, 200], "the advert at /job/Back")
    _ask(a, [503, 403], "the advert at /job/Shut")
    assert a.notes == [
        "3 retried requests are summed here: 1 answered 200 on a retry, 2 kept an "
        "answer that was not 200. For example: " + _rescued("the advert at /job/Back")
        + "; the advert at /job/Gone answered HTTP 503 and then 404; the attempts "
        "were spent and this is the answer we kept"]
    _the_phrase_is_only_in_a_200_example(a.notes)
    assert a.incomplete is False


def test_a_2xx_that_is_not_200_is_not_counted_as_a_200(no_waiting):
    """A 503 and then a 204, or a 503 and then a 201, ends on a status that is not
    retried and not 200. Only a 200 is the rescue, so those two count as answers
    kept, and the one 200 beside them is the only request counted as answered 200."""
    a = Adapter()
    _ask(a, [503, 204], "the advert at /job/Empty")
    _ask(a, [503, 200], "the advert at /job/Back")
    _ask(a, [503, 201], "the advert at /job/Made")
    assert a.notes == [
        "3 retried requests are summed here: 1 answered 200 on a retry, 2 kept an "
        "answer that was not 200. For example: " + _rescued("the advert at /job/Back")
        + "; the advert at /job/Empty answered HTTP 503 and then 204; the attempts "
        "were spent and this is the answer we kept"]
    _the_phrase_is_only_in_a_200_example(a.notes)
    assert a.incomplete is False


# --- one request reads exactly as it always did -----------------------------

@pytest.mark.parametrize("statuses, expected", [
    ([503, 200], "the listing answered HTTP 503 before answering 200; the retry is "
                 "what produced this listing"),
    ([503, 503, 503], "the listing answered HTTP 503, HTTP 503 and then 503; the "
                      "attempts were spent and this is the answer we kept"),
], ids=["answered-200", "attempts-spent"])
def test_a_single_retried_request_leaves_its_own_sentence(statuses, expected,
                                                          no_waiting):
    a = Adapter()
    _ask(a, statuses, "the listing")
    assert a.notes == [expected], "byte for byte the sentence it always was"
    assert a.incomplete is False


# --- the note keeps its place and touches no other ----------------------------

def test_the_note_keeps_its_index_among_other_notes(no_waiting):
    a = Adapter()
    a.identify({"identify_as": "browser"})
    a.client().close()                       # writes the identity note first
    identity = a.notes[0]
    assert identity == a.identity_note
    _ask(a, [503, 200], "the advert at /job/One")
    assert a.notes == [identity, _rescued("the advert at /job/One")]
    a.refused("the advert at /job/No")
    a.note("a plain note")
    _ask(a, [503, 503, 503], "the advert at /job/Two")
    _ask(a, [503, 200], "the advert at /job/Three")
    assert a.notes == [
        identity,
        "3 retried requests are summed here: 2 answered 200 on a retry, 1 kept an "
        "answer that was not 200. For example: " + _rescued("the advert at /job/One")
        + "; " + _spent("the advert at /job/Two"),
        "1 request was refused with 429 and no Retry-After, so it was not asked "
        "again: the advert at /job/No",
        "a plain note",
    ]
    assert a.incomplete is False


# --- the first bare-429 re-ask stays unsaid, and uncounted --------------------

def _bare_429(what: str) -> str:
    return (f"{what} answered HTTP 429 with no Retry-After before answering 200; "
            f"{RESCUED}")


def test_the_unsaid_re_ask_is_not_counted_and_a_second_one_is(no_waiting):
    a = Adapter()
    a.ask_again_after_bare_429 = 0.5
    _ask(a, [429, 200], "the listing")
    assert a.notes == [], "the poll's first re-ask after a bare 429 is not said"
    _ask(a, [503, 200], "the advert at /job/One")
    assert a.notes == [_rescued("the advert at /job/One")], (
        "one request recorded, so its own sentence: the unsaid one is not counted")
    _ask(a, [429, 200], "the advert at /job/Two")
    assert a.notes == [
        "2 retried requests are summed here: 2 answered 200 on a retry, 0 kept an "
        "answer that was not 200. For example: " + _rescued("the advert at /job/One")]
    assert a.incomplete is False


def test_an_unsaid_re_ask_never_lends_its_200_to_a_poll_of_spent_requests(no_waiting):
    a = Adapter()
    a.ask_again_after_bare_429 = 0.5
    _ask(a, [429, 200], "the listing")
    _ask(a, [503, 503, 503], "the advert at /job/A")
    _ask(a, [503, 503, 503], "the advert at /job/B")
    assert a.notes == [
        "2 retried requests are summed here: 0 answered 200 on a retry, 2 kept an "
        "answer that was not 200. For example: " + _spent("the advert at /job/A")]
    assert _bare_429("the listing") not in a.notes[0]
    _the_phrase_is_only_in_a_200_example(a.notes)


# --- through the two per-advert callers ---------------------------------------

class _FlappingBoard:
    """Every advert answers 503 on its first request; most then answer 200, every
    fourth keeps answering 503. Implements only `get`, the verb both detail reads use."""

    def __init__(self):
        self.asked: dict[str, int] = {}

    def get(self, url, params=None):
        self.asked[url] = self.asked.get(url, 0) + 1
        index = int(url.rstrip("/").rsplit("-", 1)[1])
        if self.asked[url] == 1 or index % 4 == 3:
            return _Response(503)
        return _Response(200)


ADVERTS = 20
BACKLOG_QUERY = "SELECT ? LIKE '%the advert %answered%'"


def _read_smartrecruiters(board):
    adapter = SmartRecruitersAdapter()
    for i in range(ADVERTS):
        key = f"post-{i}"
        entry = dict(id=key, name=f"Role {i}", location=dict(city="Town", country="xx"))
        adapter._read_entry(board, "bottega", entry, key)
    return adapter, "the advert for post-"


def _read_workday(board):
    adapter = WorkdayAdapter()
    base = "https://bottega.invalid/wday/cxs/bottega/Careers"
    for i in range(ADVERTS):
        path = f"/job/Town/Role-{i}"
        entry = {"title": f"Role {i}", "externalPath": path, "locationsText": "Town"}
        adapter._read_entry(board, base, entry, path,
                            f"https://bottega.invalid/Careers{path}")
    return adapter, "the advert at /job/Town/Role-"


@pytest.mark.parametrize("read", [_read_smartrecruiters, _read_workday],
                         ids=["smartrecruiters", "workday"])
def test_a_flapping_board_of_many_adverts_leaves_one_note(read, no_waiting):
    adapter, prefix = read(_FlappingBoard())
    assert len(adapter.notes) == 1, f"{len(adapter.notes)} notes, not one"
    note = adapter.notes[0]
    assert note == (
        f"{ADVERTS} retried requests are summed here: 15 answered 200 on a retry, 5 "
        f"kept an answer that was not 200. For example: {_rescued(prefix + '0')}; "
        f"{_spent(prefix + '3')}")
    assert len(note) < 600
    assert adapter.incomplete is False
    _the_phrase_is_only_in_a_200_example(adapter.notes)
    # The backlog's query for these notes still finds the summed one.
    assert "the advert " in note and "answered" in note
    assert sqlite3.connect(":memory:").execute(BACKLOG_QUERY, (note,)).fetchone() == (1,)
