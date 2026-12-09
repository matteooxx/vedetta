"""``fetch`` end to end for Greenhouse and SmartRecruiters, on stand-in clients.

No network. Each stand-in implements only the verbs its adapter calls, as in
test_partial_listings.py.
"""
from __future__ import annotations

import httpx
import pytest

from vedetta.adapters import smartrecruiters, workday as workday_mod
from vedetta.adapters.base import AdapterError
from vedetta.adapters.greenhouse import GreenhouseAdapter
from vedetta.adapters.smartrecruiters import SmartRecruitersAdapter
from vedetta.adapters.workday import WorkdayAdapter


class _Response:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class _Base:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# --- Greenhouse -------------------------------------------------------------

class _GreenhouseClient(_Base):
    def __init__(self, response):
        self.response = response
        self.urls = []

    def get(self, url):
        self.urls.append(url)
        return self.response


JOBS = dict(jobs=[
    dict(id=101, title=" Backend Engineer ", location=dict(name="Dublin, Ireland"),
         absolute_url="https://boards.example/101", first_published="2026-01-02",
         updated_at="2026-02-02",
         content="&lt;p&gt;Fluent&nbsp;German &amp; Python&lt;/p&gt;"),
    dict(id=102, title="Designer", location=None,
         absolute_url="https://boards.example/102", updated_at="2026-03-03"),
])


def _greenhouse(monkeypatch, response):
    adapter = GreenhouseAdapter()
    client = _GreenhouseClient(response)
    monkeypatch.setattr(adapter, "client", lambda: client)
    return adapter, client


def test_greenhouse_fetch_returns_one_posting_per_job(monkeypatch):
    adapter, client = _greenhouse(monkeypatch, _Response(JOBS))
    seen = []
    items = adapter.fetch(dict(identifier="acme"), known_keys=set(), detail_budget=None,
                          progress=lambda *a: seen.append(a))
    assert [i.platform_key for i in items] == ["101", "102"]
    first, second = items
    assert first.title == "Backend Engineer"
    assert first.location == "Dublin, Ireland"
    assert first.url == "https://boards.example/101"
    assert first.published_at == "2026-01-02"          # first_published wins
    assert second.published_at == "2026-03-03"         # falls back to updated_at
    assert "Fluent German & Python" in first.text      # escaped HTML flattened
    assert "<p>" not in first.text
    assert client.urls == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs"
                           "?content=true"]
    assert seen == [(2, 2)]


def test_greenhouse_fetch_runs_without_the_optional_arguments(monkeypatch):
    adapter, _ = _greenhouse(monkeypatch, _Response(JOBS))
    assert len(adapter.fetch(dict(identifier="acme"))) == 2


def test_greenhouse_a_404_names_the_identifier_not_the_employer(monkeypatch):
    adapter, _ = _greenhouse(monkeypatch, _Response({}, status=404))
    with pytest.raises(AdapterError) as err:
        adapter.fetch(dict(identifier="nope"))
    assert err.value.http_status == 404


def test_greenhouse_a_payload_without_jobs_is_an_error(monkeypatch):
    adapter, _ = _greenhouse(monkeypatch, _Response(dict(meta={})))
    with pytest.raises(AdapterError):
        adapter.fetch(dict(identifier="acme"))


# --- SmartRecruiters --------------------------------------------------------

class _SRClient(_Base):
    def __init__(self, listing, details):
        self.listing = listing
        self.details = details
        self.detail_calls = []

    def get(self, url, params=None):
        if params is not None:
            offset = params["offset"]
            page = self.listing[offset: offset + params["limit"]]
            return _Response(dict(content=page, totalFound=len(self.listing)))
        posting = url.rsplit("/", 1)[1]
        self.detail_calls.append(posting)
        if posting not in self.details:
            return _Response({}, status=404)
        sections = dict(jobDescription=dict(text=self.details[posting]))
        return _Response(dict(jobAd=dict(sections=sections)))


LISTING = [
    dict(id="a1", name="Data Analyst",
         location=dict(city="Berlin", country="de"),
         releasedDate="2026-04-01",
         experienceLevel=dict(label="Associate")),
    dict(id="b2", name="Chef", location=dict(city="Lyon", remote=True),
         createdOn="2026-05-01"),
    dict(id="c3", name="Nurse", location=dict(city="Cork")),
]
DETAILS = dict(a1="<p>Needs SQL</p>", b2="<b>Knife skills</b>", c3="Night shifts")


def _sr(monkeypatch, client):
    monkeypatch.setattr(smartrecruiters, "POLITE_DELAY", 0)
    adapter = SmartRecruitersAdapter()
    monkeypatch.setattr(adapter, "client", lambda: client)
    return adapter


def test_smartrecruiters_fetch_reads_the_advert_for_each_new_posting(monkeypatch):
    client = _SRClient(LISTING, DETAILS)
    seen = []
    items = _sr(monkeypatch, client).fetch(
        dict(identifier="acme"), known_keys=set(), detail_budget=None,
        progress=lambda *a: seen.append(a))
    assert [i.platform_key for i in items] == ["a1", "b2", "c3"]
    a1 = items[0]
    assert a1.title == "Data Analyst"
    assert a1.url == "https://jobs.smartrecruiters.com/acme/a1"
    assert a1.published_at == "2026-04-01"
    assert "Needs SQL" in a1.text and "<p>" not in a1.text
    assert "Associate" in a1.text                       # experienceLevel reaches the text
    assert items[1].published_at == "2026-05-01"        # createdOn fallback
    assert "Remote" in items[1].location
    assert client.detail_calls == ["a1", "b2", "c3"]
    assert seen[0] == (0, None, "listing postings")
    assert seen[-1] == (3, 3, "adverts read")


def test_smartrecruiters_a_known_posting_is_a_minimal_entry_and_not_reread(monkeypatch):
    client = _SRClient(LISTING, DETAILS)
    items = _sr(monkeypatch, client).fetch(dict(identifier="acme"), known_keys={"b2"})
    by_key = {i.platform_key: i for i in items}
    assert set(by_key) == {"a1", "b2", "c3"}            # still present, so not "closed"
    assert by_key["b2"].title == "" and by_key["b2"].text == ""
    assert "b2" not in client.detail_calls


def test_smartrecruiters_past_the_detail_budget_a_posting_is_left_out_and_declared(
        monkeypatch):
    client = _SRClient(LISTING, DETAILS)
    adapter = _sr(monkeypatch, client)
    items = adapter.fetch(dict(identifier="acme"), detail_budget=1)
    assert [i.platform_key for i in items] == ["a1"]
    assert client.detail_calls == ["a1"]
    assert len(adapter.notes) == 1, adapter.notes
    note = adapter.notes[0]
    assert note.startswith("2 adverts were not read and not recorded on this poll")
    assert "detail budget of 1" in note
    assert "https://jobs.smartrecruiters.com/acme/b2" in note
    assert "https://jobs.smartrecruiters.com/acme/c3" in note
    assert adapter.incomplete is True, "a deferral sets incomplete"

    # A later poll: a1 is known, so the budget goes to b2.
    client = _SRClient(LISTING, DETAILS)
    adapter = _sr(monkeypatch, client)
    items = adapter.fetch(dict(identifier="acme"), known_keys={"a1"}, detail_budget=1)
    assert client.detail_calls == ["b2"]
    by_key = {i.platform_key: i for i in items}
    assert set(by_key) == {"a1", "b2"}
    assert by_key["a1"].resighting
    assert "Knife skills" in by_key["b2"].text
    assert len(adapter.notes) == 1
    assert "https://jobs.smartrecruiters.com/acme/c3" in adapter.notes[0]


def test_smartrecruiters_a_failed_detail_does_not_drop_the_posting(monkeypatch):
    client = _SRClient(LISTING, {})                     # every detail answers 404
    items = _sr(monkeypatch, client).fetch(dict(identifier="acme"))
    assert [i.platform_key for i in items] == ["a1", "b2", "c3"]


def test_smartrecruiters_a_404_listing_is_an_error(monkeypatch):
    class Gone(_Base):
        def get(self, url, params=None):
            return _Response({}, status=404)

    with pytest.raises(AdapterError) as err:
        _sr(monkeypatch, Gone()).fetch(dict(identifier="nope"))
    assert err.value.http_status == 404
# --- SmartRecruiters: the advert read goes through `retrying` ----------------
#
# `_detail` used to call `client.get` directly, the only detail read in the project
# that did not go through `Adapter.retrying`. It does now, and that changes an
# ORDINARY poll of this platform as much as it changes the command that re-reads a
# refused advert: these two tests are about the ordinary poll.
#
# They drive `run.poll` rather than `fetch` directly, because what is at stake is what
# the poll is RECORDED as - `ok` with the posting kept, against `error` with the whole
# employer failed for the day - and that distinction does not exist at `fetch` level.


class _SRDetailResponse:
    """A detail answer that also has `headers`, which `_Response` above does not.

    No stand-in in the suite needed them until now: `retrying` reads
    `response.headers` only inside `_retry_after` (`base.py:91`), which is reached
    past the `status not in RETRY_ON` check (`base.py:389`), and every other stand-in
    answers 200 or 404. A 429 reaches it, so this one carries them.
    """

    def __init__(self, status, headers=None):
        self.status_code = status
        self.headers = headers or {}

    def json(self):
        return {}


ONE = [dict(id="a1", name="Data Analyst", location=dict(city="Berlin", country="de"),
            releasedDate="2026-04-01")]


class _SROneAdvert(_Base):
    """One posting on the listing, so "how many times was the advert asked for" is a
    count of requests and not an average. The listing always answers; what the advert
    does is the subclass's business."""

    def __init__(self):
        self.detail_calls = []

    def get(self, url, params=None):
        if params is not None:
            return _Response(dict(content=list(ONE), totalFound=len(ONE)))
        self.detail_calls.append(url)
        return self.advert()


class _SRRefusing(_SROneAdvert):
    def advert(self):
        return _SRDetailResponse(429)            # and no Retry-After: a refusal


class _SRUnreachable(_SROneAdvert):
    def advert(self):
        raise httpx.ConnectError("no route to host")


@pytest.fixture
def no_waiting(monkeypatch):
    """Record the backoff instead of serving it.

    `retrying` sleeps BACKOFF, doubled each time, between attempts
    (`base.py:416`); without this the second test waits 4.5 real seconds. Copied from
    tests/test_retry_and_user_agent.py, which patches the same one place.
    """
    from vedetta.adapters import base as base_mod

    slept: list[float] = []
    monkeypatch.setattr(base_mod.time, "sleep", lambda s: slept.append(s))
    return slept


def _poll(tmp_path, monkeypatch, client):
    """Run one `run.poll` of a SmartRecruiters source over `client`.

    Returns (outcome, items, note, the adapter the poll used, the recorded row).
    """
    from vedetta import db as db_mod
    from vedetta import run as run_mod

    monkeypatch.setattr(smartrecruiters, "POLITE_DELAY", 0)
    used = []

    def _client(self):
        used.append(self)
        return client

    monkeypatch.setitem(run_mod.ADAPTERS, "smartrecruiters",
                        type("_SROffline", (SmartRecruitersAdapter,),
                             {"client": _client}))

    conn = db_mod.connect(tmp_path / "t.db")
    conn.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                 "VALUES (1, 'acme', 'Acme', 'private', 1)")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, endpoint, "
                 "enabled, verified_on) VALUES (1, 1, 'smartrecruiters', 'acme', "
                 "'https://api.smartrecruiters.com/', 1, '2026-01-01')")
    conn.commit()
    run_id = run_mod.start_run(conn, trigger="test", seeding=False)
    outcome, items, note = run_mod.poll(
        conn, run_id, {"id": 1, "employer_id": 1, "platform": "smartrecruiters",
                       "identifier": "acme", "endpoint": None,
                       "employer_name": "Acme", "params": None})
    row = conn.execute("SELECT outcome, item_count FROM source_poll WHERE run_id=?",
                       (run_id,)).fetchone()
    return outcome, items, note, used[-1], tuple(row)


def test_smartrecruiters_an_advert_refused_with_429_is_asked_for_once(
        tmp_path, monkeypatch, no_waiting):
    """A 429 with no `Retry-After` is a refusal, and it is asked for ONCE.

    Before the detail went through `retrying` this was the one read in the project
    that would have asked a refusing tenant three times - the exact behaviour
    `RETRY_ON`'s comment calls "how a polite crawler becomes a blocked one".

    The requests are COUNTED. Reading it off the note would prove the note and not the
    number of times somebody else's server was knocked on.
    """
    client = _SRRefusing()
    outcome, items, note, adapter, row = _poll(tmp_path, monkeypatch, client)

    assert len(client.detail_calls) == 1, client.detail_calls
    assert [s for s in no_waiting if s] == [], "nothing was slept over either"
    # And stopping early did not stop saying so: for a swallowed non-200 this note is
    # the only trace that the advert was refused rather than absent.
    assert note and "refused with 429 and no Retry-After" in note
    assert "not asked again" in note
    assert "the advert for a1" in note, "and it says which request was refused"
    # The posting is kept, with fewer labels. A refusal is not a failed poll.
    assert outcome == "ok" and row == ("ok", 1)
    assert [i.platform_key for i in items] == ["a1"]


def test_smartrecruiters_an_advert_that_never_connects_leaves_the_poll_ok(
        tmp_path, monkeypatch, no_waiting):
    """Three dropped connections cost one posting its labels, not the employer its day.

    This is the case that needs `AdapterError` caught in `_detail`. `retrying` RAISES
    it only when the transport fails on the last attempt (`base.py:384-385`); a run of
    5xx answers is returned instead (`base.py:389-392`), so a 5xx stand-in would leave
    the catch unproven. Without the catch the exception reaches `run.poll`, the source
    is recorded `error`, the digest reports the employer as failing, and
    `close_missing` will not retire any of its postings - all for one advert.
    """
    client = _SRUnreachable()
    outcome, items, note, adapter, row = _poll(tmp_path, monkeypatch, client)

    assert len(client.detail_calls) == 3, "three attempts, as RETRIES says"
    assert [s for s in no_waiting if s] == [1.5, 3.0], "BACKOFF, doubled, between them"
    assert outcome == "ok", (outcome, note)
    assert row == ("ok", 1), "and the poll is recorded with its posting"
    assert [i.platform_key for i in items] == ["a1"]
    assert items[0].title == "Data Analyst", "recorded whole, minus the advert"
    # Not `partial`: the LISTING was complete. Setting incomplete over an unread
    # advert would stop this source ever closing a posting again.
    assert adapter.incomplete is False


# --- the status contract of the shared advert read ---------------------------
#
# `_read_entry` returns the posting AND the final status of the detail request, and
# the coming `reread-text` command tells "they refused us" from "we never reached
# them" from "they answered and had no advert" by that status alone. So the status is
# asserted HERE, as a returned value, and not through a downstream effect: there is no
# downstream yet, which is exactly why it needs its own test.
#
# `None` means one thing: the transport failed on the last attempt and `retrying`
# raised `AdapterError` (`base.py:384-385`). Everything else carries the status the
# platform answered with. The trap this pins is the one that was live until Window 2:
# `_detail` handled a malformed body in the SAME `except` clause as a transport
# failure, so a 200 whose JSON is broken came back indistinguishable from silence -
# and a row where the tenant DID answer would be reported as never reached.
#
# Both adapters, because both had that clause and both were split.


class _Advert:
    """One canned answer to an advert request.

    It carries `headers` because `retrying` reads them through `_retry_after`
    (`base.py:91`) for any status in `RETRY_ON`, and 503 below is one.
    """

    def __init__(self, status, unparsable=False, payload=None):
        self.status_code = status
        self.headers = {}
        self._unparsable = unparsable
        # `{}` by default, and `payload` is taken as given even when it is falsy: a
        # body of `[]` is one of the things under test.
        self._payload = {} if payload is None else payload

    def json(self):
        if self._unparsable:
            # What a body that is not JSON really raises: httpx's JSONDecodeError is
            # a ValueError. An HTML interstitial served with status 200 is the shape
            # this was measured in.
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._payload


class _OneAdvert(_Base):
    """Answers every advert request with the same thing, and counts the requests."""

    def __init__(self, advert):
        self.advert = advert
        self.calls = 0

    def get(self, url, params=None):
        self.calls += 1
        return self.advert


WD_BASE = "https://acme.wd3.myworkdayjobs.com/wday/cxs/acme/Careers"


def _sr_reads(client):
    """SmartRecruiters' shared read of one listing entry.

    Returns (posting, status, the text the listing alone produces, the adapter) - the
    adapter because `notes` is read off it, and it is the one the read really used.
    """
    entry = dict(id="a1", name="Data Analyst",
                 location=dict(city="Berlin", country="de"),
                 releasedDate="2026-04-01")
    adapter = SmartRecruitersAdapter()
    posting, status = adapter._read_entry(client, "acme", entry, "a1")
    return posting, status, " \n".join(["Data Analyst", "Berlin, de"]), adapter


def _wd_reads(client):
    """Workday's shared read of one listing entry, same four things."""
    entry = {"title": "Role 1", "externalPath": "/job/Dublin/Role-1",
             "locationsText": "Dublin, Ireland", "postedOn": "Posted Today"}
    adapter = WorkdayAdapter()
    posting, status = adapter._read_entry(
        client, WD_BASE, entry, "/job/Dublin/Role-1",
        "https://acme.wd3.myworkdayjobs.com/Careers/job/Dublin/Role-1")
    return posting, status, " \n".join(["Role 1", "Dublin, Ireland"]), adapter


BOTH = pytest.mark.parametrize("reads", [_sr_reads, _wd_reads],
                               ids=["smartrecruiters", "workday"])


@BOTH
def test_an_advert_whose_200_will_not_parse_keeps_its_200(reads, no_waiting):
    """A body that will not parse is a RESPONSE, and its status is 200.

    The platform answered; the answer held no advert. Reporting that as the `None` of
    a transport failure would have the re-read command say "we never reached them"
    about a tenant that did answer - a row filed under the one bucket that means the
    opposite of what happened. This is the assertion the re-merged `except` clause
    dies to, and nothing else in the suite makes it.
    """
    client = _OneAdvert(_Advert(200, unparsable=True))
    posting, status, listing_only, _adapter = reads(client)

    assert status == 200, "the status the platform answered with, not a silence"
    assert status is not None, "and emphatically not None, which means no response"
    assert client.calls == 1, "a 200 is not retried"
    # The posting survives with fewer labels, which is the whole reason a failed
    # detail is swallowed: dropping it would turn a minor fault into a missing opening.
    assert posting.text == listing_only, (
        "the posting keeps the text its listing row produced, and nothing more")


@BOTH
@pytest.mark.parametrize("status, requests", [(404, 1), (503, 3)],
                         ids=["404-never-retried", "503-attempts-spent"])
def test_an_advert_that_answers_a_non_200_keeps_that_status(reads, status, requests,
                                                            no_waiting):
    """A non-200 keeps its own status, which is the other half of the contract.

    The 503 case is the one worth spelling out: a run of 5xx that lasts past the last
    attempt is RETURNED by `retrying` (`base.py:389-392`), not raised, so it has a
    real status of its own. Collapsing it to `None` would file a board that answered
    "temporarily unavailable" three times as a board we never reached.
    """
    client = _OneAdvert(_Advert(status))
    posting, got, listing_only, adapter = reads(client)

    assert got == status
    assert got is not None
    assert client.calls == requests
    assert posting.text == listing_only

    # The note path is reached here and nothing in the suite was looking at it.
    #
    # What is asserted is only what survives the fix for D9 in
    # docs/improvements-backlog.md: ONE retried advert leaves ONE note, naming itself.
    # How many notes N retried adverts leave is the flood D9 is about - 150 notes and
    # ~16 KB in a single `source_poll.note` at the production budget - and pinning
    # that number here would pin the behaviour we intend to change.
    if got == 503:
        assert len(adapter.notes) == 1, adapter.notes
        assert "503" in adapter.notes[0], adapter.notes[0]
        assert posting.platform_key in adapter.notes[0], (
            "the note says which advert it is about")
    else:
        assert adapter.notes == [], "a 404 is not retried, so there is nothing to note"


def test_a_workday_entry_with_no_path_is_never_asked_about(no_waiting):
    """A listing entry with no `externalPath` has no advert, so none is requested.

    This is the branch the extraction created, and `NOT_ASKED` is what it reports.

    Three of these assertions are about the VALUE rather than the name, because
    `status == NOT_ASKED` on its own is a tautology: it survives setting the constant
    to `None` (which means "a request was sent and the transport failed"), to `200`
    (which means "they answered") and to `0` (which is falsy, so `if status:` folds it
    into `None`). Each of those breaks something real, so each has an assertion.
    """
    client = _OneAdvert(_Advert(200))
    entry = {"title": "Role 9", "locationsText": "Dublin, Ireland",
             "postedOn": "Posted Today", "bulletFields": ["R909"]}
    posting, status = WorkdayAdapter()._read_entry(client, WD_BASE, entry,
                                                   "['R909']", None)

    # Nothing was asked - not asked and ignored. With the `if path:` guard gone this
    # GETs the bare CXS base URL and appends whatever comes back as this posting's
    # advert text, which is the wrong-text hazard this whole window exists to close.
    assert client.calls == 0, "there is no advert to ask for, so nothing is requested"

    assert status == workday_mod.NOT_ASKED
    assert status is not None, (
        "`None` means a request was sent and the transport failed on the last "
        "attempt; nothing was sent at all here")
    assert not 100 <= status <= 599, (
        "and it must not collide with any status a server can answer with")
    assert bool(status) is True, (
        "and it must not be falsy, or `if status:` collapses it with `None`")

    # The posting is still emitted, from the listing alone, exactly as before.
    assert posting.text == " \n".join(["Role 9", "Dublin, Ireland"])
    assert posting.platform_key == "['R909']"


@BOTH
def test_an_advert_whose_200_is_not_a_json_object_keeps_its_200(reads, no_waiting):
    """A body that parses to a list is a response too, and it must not raise.

    `payload.get(...)` sits outside the `try`, so before the guard a JSON array came
    out of the adapter as `AttributeError: 'list' object has no attribute 'get'`, and
    `run.py:156` records that as the WHOLE employer failing for the day - the outcome
    the `AdapterError` catch prevents, reached through another door. Task 9 reads
    adverts in bulk, where one such advert would abort the whole command.

    That this test does not raise is half of what it asserts.
    """
    client = _OneAdvert(_Advert(200, payload=["not", "an", "object"]))
    posting, status, listing_only, _adapter = reads(client)

    assert status == 200, "they answered; the answer just held no advert"
    assert status is not None
    assert posting.text == listing_only, (
        "the posting keeps the text its listing row produced, and nothing more")


# --- The keyless rule, mirrored from the Ashby adapter (plan step 3) ---------------
#
# A record the platform serves without its key is never emitted under a made-up one:
# it is skipped, counted in ONE note, and the listing is marked incomplete so nothing
# is closed on it. A response where EVERY record lacks its key is a changed shape and
# raises, never reads as an empty board. Invented employer, `.invalid` hosts.

GH_NOTE_ONE = ("1 posting came without an 'id' and not recorded: without one there "
               "is no stable key to record a posting under")
SR_NOTE_ONE = ("1 posting came without an 'id' or a 'uuid' and not recorded: without "
               "one there is no stable key to record a posting under")

GH_BOARD = [
    dict(id=501, title="Cellar Hand", location=dict(name="Nowhere North"),
         absolute_url="https://bottega.invalid/jobs/501", updated_at="2026-06-01",
         content="&lt;p&gt;Keeps the casks turning&lt;/p&gt;"),
    dict(id=502, title="Taster", location=None,
         absolute_url="https://bottega.invalid/jobs/502",
         first_published="2026-06-02"),
]


def _gh_keyless(how):
    job = dict(title="No Key Here", location=dict(name="Nowhere South"),
               absolute_url="https://bottega.invalid/jobs/none")
    if how == "null":
        job["id"] = None
    return job


@pytest.mark.parametrize("how", ["omitted", "null"])
def test_greenhouse_a_job_without_an_id_is_skipped_counted_and_says_so(monkeypatch,
                                                                       how):
    reference, _ = _greenhouse(monkeypatch, _Response(dict(jobs=GH_BOARD)))
    expected = reference.fetch(dict(identifier="bottega"))

    board = [GH_BOARD[0], _gh_keyless(how), GH_BOARD[1]]
    adapter, _ = _greenhouse(monkeypatch, _Response(dict(jobs=board)))
    items = adapter.fetch(dict(identifier="bottega"))

    assert [i.platform_key for i in items] == ["501", "502"], (
        f"a job without an id was emitted: {[i.platform_key for i in items]}")
    assert items == expected, "the keyed jobs must come out exactly as without it"
    assert adapter.notes == [GH_NOTE_ONE]
    assert adapter.incomplete is True


def test_greenhouse_several_jobs_without_an_id_are_counted_in_one_note(monkeypatch):
    board = [_gh_keyless("omitted"), GH_BOARD[0], _gh_keyless("null")]
    adapter, _ = _greenhouse(monkeypatch, _Response(dict(jobs=board)))
    items = adapter.fetch(dict(identifier="bottega"))
    assert [i.platform_key for i in items] == ["501"]
    assert adapter.notes == [GH_NOTE_ONE.replace("1 posting came", "2 postings came")]


def test_greenhouse_a_board_where_no_job_has_an_id_is_a_failure_not_an_empty_board(
        monkeypatch):
    board = [_gh_keyless("omitted"), _gh_keyless("null")]
    adapter, _ = _greenhouse(monkeypatch, _Response(dict(jobs=board)))
    with pytest.raises(AdapterError, match="all 2 postings came without an 'id'"):
        adapter.fetch(dict(identifier="bottega"))


def test_greenhouse_a_falsy_id_is_still_a_key_and_only_none_is_keyless(monkeypatch):
    """Only a missing or null id is keyless. An id of 0 is a key like any other,
    and `str()` of it is what has always been recorded."""
    board = [dict(id=0, title="Zero"), dict(id="abc", title="Letters"),
             dict(id=7, title="Seven")]
    adapter, _ = _greenhouse(monkeypatch, _Response(dict(jobs=board)))
    items = adapter.fetch(dict(identifier="bottega"))
    assert [i.platform_key for i in items] == ["0", "abc", "7"]
    assert adapter.notes == []
    assert adapter.incomplete is False


def test_greenhouse_an_empty_string_id_is_emitted_unchanged(monkeypatch):
    # The adapter does not decide what an empty key means: it passes `str(id)` on as
    # it always has. The runner's guard (R1, `vedetta/boundary.py`) refuses a poll
    # carrying an empty key, so that is where this is dealt with.
    board = [dict(id="", title="Blank"), dict(id=8, title="Eight")]
    adapter, _ = _greenhouse(monkeypatch, _Response(dict(jobs=board)))
    items = adapter.fetch(dict(identifier="bottega"))
    assert [i.platform_key for i in items] == ["", "8"]
    assert adapter.notes == []
    assert adapter.incomplete is False


def test_greenhouse_an_empty_board_is_still_empty(monkeypatch):
    adapter, _ = _greenhouse(monkeypatch, _Response(dict(jobs=[])))
    assert adapter.fetch(dict(identifier="bottega")) == []
    assert adapter.notes == [] and adapter.incomplete is False


SR_LISTING = [
    dict(id="k1", name="Cellar Hand", location=dict(city="Nowhere", country="zz"),
         releasedDate="2026-06-01"),
    dict(uuid="u-2", name="Taster", location=dict(city="Nowhere")),
]
SR_DETAILS = {"k1": "<p>Keeps the casks turning</p>", "u-2": "Tastes things"}


@pytest.mark.parametrize("keyless", [
    pytest.param(dict(name="No Key Here"), id="omitted"),
    pytest.param(dict(id=None, uuid=None, name="No Key Here"), id="null"),
    pytest.param(dict(id="", name="No Key Here"), id="empty"),
])
def test_smartrecruiters_an_entry_without_a_key_is_counted_not_silent(monkeypatch,
                                                                      keyless):
    expected = _sr(monkeypatch, _SRClient(SR_LISTING, SR_DETAILS)).fetch(
        dict(identifier="bottega"))

    client = _SRClient([SR_LISTING[0], keyless, SR_LISTING[1]], SR_DETAILS)
    adapter = _sr(monkeypatch, client)
    items = adapter.fetch(dict(identifier="bottega"))

    assert [i.platform_key for i in items] == ["k1", "u-2"]
    assert items == expected, "the keyed entries must come out exactly as without it"
    assert adapter.notes == [SR_NOTE_ONE], (
        f"a keyless entry was left out without a word: notes={adapter.notes}")
    assert adapter.incomplete is True


def test_smartrecruiters_keyless_entries_are_judged_over_every_page(monkeypatch):
    """A whole first page without keys, keyed postings on the second: not the
    all-keyless failure, because that is judged over the listing, not per page."""
    first_page = [dict(name=f"Nameless {i}") for i in range(smartrecruiters.PAGE)]
    client = _SRClient(first_page + [SR_LISTING[0]], SR_DETAILS)
    adapter = _sr(monkeypatch, client)
    items = adapter.fetch(dict(identifier="bottega"))
    assert [i.platform_key for i in items] == ["k1"]
    assert adapter.notes == [SR_NOTE_ONE.replace(
        "1 posting came", f"{smartrecruiters.PAGE} postings came")]
    assert adapter.incomplete is True


def test_smartrecruiters_a_listing_where_no_entry_has_a_key_is_a_failure_not_empty(
        monkeypatch):
    client = _SRClient([dict(name="A"), dict(id="", uuid=None, name="B")], {})
    adapter = _sr(monkeypatch, client)
    with pytest.raises(AdapterError,
                       match="all 2 postings came without an 'id' or a 'uuid'"):
        adapter.fetch(dict(identifier="bottega"))
    assert client.detail_calls == [], "no advert is asked for on a keyless listing"


def test_smartrecruiters_read_entry_on_a_keyed_entry_is_unchanged(monkeypatch):
    """`_read_entry` is shared with the re-read command and must not move: the
    keyless rule lives in the `fetch` loop only. Pinned to what it returned before
    the rule was added."""
    monkeypatch.setattr(smartrecruiters, "POLITE_DELAY", 0)
    entry = dict(id="k7", name=" Cellar Hand ",
                 location=dict(city="Nowhere", country="zz"),
                 releasedDate="2026-06-01", experienceLevel=dict(label="Entry level"))
    client = _SRClient([entry], dict(k7="<p>Keeps the casks turning.</p>"))
    adapter = SmartRecruitersAdapter()

    posting, status = adapter._read_entry(client, "bottega", entry, "k7")

    assert adapter.notes == [], f"_read_entry wrote a note: {adapter.notes}"
    assert adapter.incomplete is False
    assert status == 200
    assert posting.platform_key == "k7"
    assert posting.title == "Cellar Hand"
    assert posting.location == "Nowhere, zz"
    assert posting.url == SmartRecruitersAdapter._public_url(entry, "bottega")
    assert posting.published_at == "2026-06-01"
    assert posting.text == ("Cellar Hand \nNowhere, zz \nEntry level \n"
                            "Keeps the casks turning.")
    assert posting.raw is entry
    assert posting.resighting is False
