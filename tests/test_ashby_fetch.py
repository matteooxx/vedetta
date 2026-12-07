"""``fetch`` for Ashby, on stand-in clients, and one pass through the runner.

No network, and no real board: the fixture is written here, with the fields a real
response carries rather than the ones Ashby's documentation lists - the documentation
leaves out `id`, which is the platform key, and its JSON example does not parse.

Board names and employers are invented. The UUIDs are invented too.
"""
from __future__ import annotations

import copy

import httpx
import pytest

from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.adapters import ADAPTERS
from vedetta.adapters import base as base_mod
from vedetta.adapters.ashby import AshbyAdapter
from vedetta.adapters.base import AdapterError
from vedetta.profile import Profile


class _Response:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.headers = {}   # read by `retrying` on a retryable status

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Base:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _AshbyClient(_Base):
    """One GET per poll, which is all the adapter sends. A list of responses is
    served in order, for the retry case."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.urls = []

    def get(self, url):
        self.urls.append(url)
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        return response


ID_A = "0b6f3c1e-1111-4a2b-9c3d-000000000001"
ID_B = "0b6f3c1e-2222-4a2b-9c3d-000000000002"
ID_C = "0b6f3c1e-3333-4a2b-9c3d-000000000003"


def _job(job_id=ID_A, **over):
    """A complete posting, keys in the order a real response gives them."""
    job = {
        "id": job_id,
        "title": " Platform Engineer ",
        "department": "Engineering",
        "team": "Infrastructure",
        "employmentType": "FullTime",
        "location": "Paris",
        "shouldDisplayCompensationOnJobPostings": False,
        "secondaryLocations": [],
        "publishedAt": "2026-03-04T14:29:08.532+00:00",
        "isListed": True,
        "isRemote": False,
        "workplaceType": "OnSite",
        "address": {"postalAddress": {
            "addressLocality": "Paris", "addressRegion": "Ile-de-France",
            "addressCountry": "France", "postalCode": "75002"}},
        "jobUrl": f"https://jobs.ashbyhq.com/acme/{job_id}",
        "applyUrl": f"https://jobs.ashbyhq.com/acme/{job_id}/application",
        "descriptionHtml": "<p>Fluent <strong>French</strong> and Go</p>",
        "descriptionPlain": "Fluent French and Go",
    }
    job.update(over)
    return job


def _board(*jobs):
    return {"jobs": list(jobs), "apiVersion": "1"}


def _ashby(monkeypatch, *responses):
    adapter = AshbyAdapter()
    client = _AshbyClient(*responses)
    monkeypatch.setattr(adapter, "client", lambda: client)
    return adapter, client


# --- the key -----------------------------------------------------------------

def test_a_complete_posting_is_keyed_on_its_id(monkeypatch):
    job = _job()
    adapter, client = _ashby(monkeypatch, _Response(_board(job)))
    seen = []
    items = adapter.fetch(dict(identifier="acme"), known_keys=set(),
                          detail_budget=None, progress=lambda *a: seen.append(a))
    assert len(items) == 1
    item = items[0]
    assert item.platform_key == ID_A
    assert item.title == "Platform Engineer"
    assert item.url == f"https://jobs.ashbyhq.com/acme/{ID_A}"
    assert item.published_at == "2026-03-04T14:29:08.532+00:00"
    assert item.raw == job, "raw is the posting whole, as it arrived"
    assert item.resighting is False
    assert client.urls == ["https://api.ashbyhq.com/posting-api/job-board/acme"]
    assert seen == [(1, 1)]
    assert adapter.notes == [] and adapter.incomplete is False


def test_the_key_does_not_follow_the_url(monkeypatch):
    """The id is the key, not anything derived from `jobUrl`. A board renamed, or a
    URL the platform reshapes, must not make every posting new again."""
    moved = _job(jobUrl=f"https://jobs.ashbyhq.com/acme-renamed/{ID_A}?src=x")
    no_url = _job(ID_B, jobUrl=None)
    adapter, _ = _ashby(monkeypatch, _Response(_board(moved, no_url)))
    items = adapter.fetch(dict(identifier="acme"))
    assert [i.platform_key for i in items] == [ID_A, ID_B]
    # The URL emitted is the one the platform gave, moved or not: the key stays put,
    # the link follows the platform.
    assert items[0].url == f"https://jobs.ashbyhq.com/acme-renamed/{ID_A}?src=x"
    # Without a jobUrl the public page is built from the id, in the measured shape.
    assert items[1].url == f"https://jobs.ashbyhq.com/acme/{ID_B}"


@pytest.mark.parametrize("missing", [
    pytest.param(lambda j: j.pop("id"), id="omitted"),
    pytest.param(lambda j: j.update(id=None), id="null"),
    pytest.param(lambda j: j.update(id=""), id="empty"),
    pytest.param(lambda j: j.update(id="   "), id="blank"),
])
def test_a_posting_without_an_id_is_skipped_counted_and_says_so(monkeypatch, missing):
    keyless = _job(ID_B, title="No Key Here")
    missing(keyless)
    adapter, _ = _ashby(monkeypatch, _Response(_board(_job(), keyless)))
    items = adapter.fetch(dict(identifier="acme"))
    assert [i.platform_key for i in items] == [ID_A]
    assert all(i.title != "No Key Here" for i in items)
    assert len(adapter.notes) == 1
    assert adapter.notes[0].startswith("1 posting came without an 'id'")
    # The listing is short of the board, so nothing may be closed on it.
    assert adapter.incomplete is True


@pytest.mark.parametrize("entry", [
    pytest.param(None, id="null"),
    pytest.param("a string", id="string"),
    pytest.param(42, id="number"),
    pytest.param([ID_B], id="list"),
])
def test_an_entry_that_is_not_a_mapping_costs_that_entry_not_the_board(monkeypatch,
                                                                         entry):
    """A `jobs` entry that is not an object has no id: it is counted as keyless like
    any other, and the postings around it are still emitted."""
    adapter, _ = _ashby(monkeypatch, _Response(_board(_job(), entry, _job(ID_C))))
    items = adapter.fetch(dict(identifier="acme"))
    assert [i.platform_key for i in items] == [ID_A, ID_C]
    assert adapter.notes == ["1 posting came without an 'id' and not recorded: "
                             "without one there is no stable key to record a posting "
                             "under"]
    assert adapter.incomplete is True


def test_several_postings_without_an_id_are_counted_in_one_note(monkeypatch):
    jobs = [_job(), _job(None), _job(None, title="Other"), _job(ID_C)]
    del jobs[2]["id"]
    adapter, _ = _ashby(monkeypatch, _Response(_board(*jobs)))
    items = adapter.fetch(dict(identifier="acme"))
    assert [i.platform_key for i in items] == [ID_A, ID_C]
    assert adapter.notes == ["2 postings came without an 'id' and not recorded: "
                             "without one there is no stable key to record a posting "
                             "under"]


def test_a_board_where_no_posting_has_an_id_is_a_failure_not_an_empty_board(
        monkeypatch):
    """`id` is undocumented. If it goes, it goes from every posting, and that must
    read as the adapter no longer fitting the response, never as a quiet employer."""
    jobs = [_job(), _job(ID_B)]
    for job in jobs:
        del job["id"]
    adapter, _ = _ashby(monkeypatch, _Response(_board(*jobs)))
    with pytest.raises(AdapterError, match="all 2 postings came without an 'id'"):
        adapter.fetch(dict(identifier="acme"))


# --- isListed ---------------------------------------------------------------

def test_an_unlisted_posting_is_left_out_and_counted(monkeypatch):
    jobs = [_job(), _job(ID_B, isListed=False), _job(ID_C, isListed=False)]
    adapter, _ = _ashby(monkeypatch, _Response(_board(*jobs)))
    items = adapter.fetch(dict(identifier="acme"))
    assert [i.platform_key for i in items] == [ID_A]
    assert adapter.notes == ["2 postings marked isListed=false, reachable only by "
                             "direct link, left out"]
    # The board itself leaves them out: the listing is whole, closures go on.
    assert adapter.incomplete is False


def test_one_unlisted_posting_is_said_in_the_singular(monkeypatch):
    adapter, _ = _ashby(monkeypatch, _Response(_board(_job(), _job(ID_B, isListed=False))))
    adapter.fetch(dict(identifier="acme"))
    assert adapter.notes == ["1 posting marked isListed=false, reachable only by "
                             "direct link, left out"]


@pytest.mark.parametrize("flag", [
    pytest.param("omit", id="omitted"),
    pytest.param(None, id="null"),
])
def test_only_an_explicit_false_unlists_a_posting(monkeypatch, flag):
    """A missing flag is not a reason to hide a posting."""
    job = _job()
    if flag == "omit":
        del job["isListed"]
    else:
        job["isListed"] = flag
    adapter, _ = _ashby(monkeypatch, _Response(_board(job)))
    assert [i.platform_key for i in adapter.fetch(dict(identifier="acme"))] == [ID_A]
    assert adapter.notes == []


# --- text --------------------------------------------------------------------

def test_text_is_title_location_and_the_plain_description_never_the_html(monkeypatch):
    adapter, _ = _ashby(monkeypatch, _Response(_board(_job())))
    text = adapter.fetch(dict(identifier="acme"))[0].text
    assert text == "Platform Engineer \nParis, France \nFluent French and Go"
    assert "<" not in text and "strong" not in text


# --- the identifier ----------------------------------------------------------

def test_an_identifier_with_a_dot_is_used_as_written(monkeypatch):
    """A board name may contain a dot; it is part of the name."""
    job = _job(jobUrl=None)
    adapter, client = _ashby(monkeypatch, _Response(_board(job)))
    items = adapter.fetch(dict(identifier="acme.io"))
    assert client.urls == ["https://api.ashbyhq.com/posting-api/job-board/acme.io"]
    assert items[0].url == f"https://jobs.ashbyhq.com/acme.io/{ID_A}"


def test_a_recorded_endpoint_wins_over_the_identifier(monkeypatch):
    adapter, client = _ashby(monkeypatch, _Response(_board(_job())))
    adapter.fetch(dict(identifier="acme", endpoint="https://mirror.invalid/board"))
    assert client.urls == ["https://mirror.invalid/board"]


# --- absent and null fields ---------------------------------------------------

def test_a_posting_with_only_an_id_and_a_title_omitted_everything_else(monkeypatch):
    adapter, _ = _ashby(monkeypatch, _Response(_board({"id": ID_A, "title": "Chef"})))
    (item,) = adapter.fetch(dict(identifier="acme"))
    assert item.platform_key == ID_A
    assert item.location is None
    assert item.published_at is None
    assert item.url == f"https://jobs.ashbyhq.com/acme/{ID_A}"
    assert item.text == "Chef"


def test_a_posting_whose_fields_are_all_null(monkeypatch):
    job = {key: None for key in _job()}
    job.update(id=ID_A)
    adapter, _ = _ashby(monkeypatch, _Response(_board(job)))
    (item,) = adapter.fetch(dict(identifier="acme"))
    assert item.platform_key == ID_A
    # No title: emitted anyway, so the runner drops it WITH a note on the poll
    # rather than the adapter dropping it without one.
    assert item.title == ""
    assert item.location is None
    assert item.published_at is None
    assert item.text == ""


@pytest.mark.parametrize("address", [
    pytest.param(None, id="null"),
    pytest.param({}, id="empty"),
    pytest.param({"postalAddress": None}, id="null-postal"),
    pytest.param({"postalAddress": {"addressLocality": "Paris"}}, id="no-country"),
    pytest.param({"postalAddress": {"addressCountry": None}}, id="null-country"),
])
def test_an_address_with_parts_missing_leaves_the_label_alone(monkeypatch, address):
    adapter, _ = _ashby(monkeypatch, _Response(_board(_job(address=address))))
    assert adapter.fetch(dict(identifier="acme"))[0].location == "Paris"


def test_secondary_locations_with_sub_keys_missing(monkeypatch):
    """The measured case: inside `secondaryLocations` some sub-keys are really absent
    - `addressRegion` for some countries. Every entry still gives what it has."""
    job = _job(secondaryLocations=[
        # no addressRegion, as measured
        {"location": "Lyon",
         "address": {"postalAddress": {"addressLocality": "Lyon",
                                       "addressCountry": "France"}}},
        # the label already names the country: not repeated
        {"location": "Singapore",
         "address": {"postalAddress": {"addressCountry": "Singapore"}}},
        # no address at all
        {"location": "Berlin, Germany"},
        # an address and no label
        {"address": {"postalAddress": {"addressLocality": "Lisbon",
                                       "addressCountry": "Portugal"}}},
        # the postal fields directly under `address`
        {"location": "Dublin", "address": {"addressCountry": "Ireland"}},
        # nothing usable
        {"location": None, "address": None},
        {},
        "not a mapping",
    ])
    adapter, _ = _ashby(monkeypatch, _Response(_board(job)))
    assert adapter.fetch(dict(identifier="acme"))[0].location == (
        "Paris, France; Lyon, France; Singapore; Berlin, Germany; "
        "Lisbon, Portugal; Dublin, Ireland; not a mapping")


def test_secondary_locations_null(monkeypatch):
    adapter, _ = _ashby(monkeypatch, _Response(_board(_job(secondaryLocations=None))))
    assert adapter.fetch(dict(identifier="acme"))[0].location == "Paris, France"


# --- the location and B2b ---------------------------------------------------

US_EXCLUDED = Profile.from_dict({"locations": {"acceptable": ["France"],
                                               "excluded": ["United States"]}})


def _us(label, country="United States"):
    return _job(location=label, address={"postalAddress": {
        "addressLocality": label.split(",")[0], "addressCountry": country}})


def test_a_label_without_a_country_gets_the_addresss_country(monkeypatch):
    """Backlog B2b: a location naming no country defeats the exclusions. This label
    is judged *unknown* on its own - checked below, so the test cannot pass on the
    strength of the city table - and excluded once the address's country is added."""
    label = "Springfield, IL"
    assert US_EXCLUDED.location_verdict(label)[0] == "unknown", (
        "precondition: the label alone must be the B2b case")
    adapter, _ = _ashby(monkeypatch, _Response(_board(_us(label))))
    location = adapter.fetch(dict(identifier="acme"))[0].location
    assert location == "Springfield, IL, United States"
    assert US_EXCLUDED.location_verdict(location) == ("excluded", "United States")


def test_a_remote_label_gets_its_country_too(monkeypatch):
    """"Remote" alone reads acceptable, country unstated. Ashby knows the country."""
    job = _us("Remote")
    job.update(isRemote=True, workplaceType="Remote")
    adapter, _ = _ashby(monkeypatch, _Response(_board(job)))
    location = adapter.fetch(dict(identifier="acme"))[0].location
    assert location == "Remote, United States"
    assert US_EXCLUDED.location_verdict(location)[0] == "excluded"


def test_a_country_written_as_a_code_is_not_mistaken_for_part_of_a_city(monkeypatch):
    """"US" is a substring of "Houston"; only a whole word counts as already said."""
    adapter, _ = _ashby(monkeypatch, _Response(_board(_us("Houston", country="US"))))
    assert adapter.fetch(dict(identifier="acme"))[0].location == "Houston, US"


def test_a_three_part_label_without_a_country_still_gets_it(monkeypatch):
    """Two commas are not a sign the country is already there. On its own this label
    reads "remote, country unstated" - acceptable - and is the B2b case again."""
    label = "Springfield, IL, Remote"
    assert US_EXCLUDED.location_verdict(label)[0] == "acceptable", (
        "precondition: the label alone must hide the country")
    adapter, _ = _ashby(monkeypatch, _Response(_board(_us(label))))
    location = adapter.fetch(dict(identifier="acme"))[0].location
    assert location == "Springfield, IL, Remote, United States"
    assert US_EXCLUDED.location_verdict(location) == ("excluded", "United States")


CANADA_EXCLUDED = Profile.from_dict({"locations": {"acceptable": ["United States"],
                                                   "excluded": ["Canada"]}})


def test_without_a_label_the_region_is_kept_and_ca_is_california(monkeypatch):
    """No label, so the address is all there is. `addressRegion` "CA" beside
    `addressCountry` "USA" is California - the values a real response gives. It is
    kept as written, and the country beside it is what decides: never Canada."""
    job = _job(location=None, address={"postalAddress": {
        "addressLocality": "San Mateo", "addressRegion": "CA", "addressCountry": "USA"}})
    adapter, _ = _ashby(monkeypatch, _Response(_board(job)))
    location = adapter.fetch(dict(identifier="acme"))[0].location
    assert location == "San Mateo, CA, USA"
    assert CANADA_EXCLUDED.location_verdict(location) == ("acceptable", "United States")


@pytest.mark.parametrize("postal, expected", [
    # The region names a country and no country is given: the region is the only
    # place the country is said, and dropping it would leave nothing to judge.
    pytest.param({"addressRegion": "Spain"}, "Spain", id="region-only"),
    pytest.param({"addressLocality": "Madrid", "addressRegion": "Spain"},
                 "Madrid, Spain", id="locality-and-region"),
    # The region repeats the country: said once.
    pytest.param({"addressRegion": "Ireland", "addressCountry": "Ireland"},
                 "Ireland", id="region-is-the-country"),
])
def test_without_a_label_a_region_that_names_a_country_is_kept(monkeypatch, postal,
                                                               expected):
    job = _job(location=None, address={"postalAddress": postal})
    adapter, _ = _ashby(monkeypatch, _Response(_board(job)))
    assert adapter.fetch(dict(identifier="acme"))[0].location == expected


def test_a_label_that_names_its_country_is_not_repeated(monkeypatch):
    job = _job(location="Austin, Texas, United States",
               address={"postalAddress": {"addressCountry": "United States"}})
    adapter, _ = _ashby(monkeypatch, _Response(_board(job)))
    assert adapter.fetch(dict(identifier="acme"))[0].location == (
        "Austin, Texas, United States")


def test_adding_the_country_never_hides_a_region_the_label_opened(monkeypatch):
    """The label is kept, never replaced by the address: a role open to a region
    whose address is one office stays judged by the region too."""
    job = _job(location="Remote - EMEA",
               address={"postalAddress": {"addressCountry": "United States"}})
    adapter, _ = _ashby(monkeypatch, _Response(_board(job)))
    location = adapter.fetch(dict(identifier="acme"))[0].location
    assert location == "Remote - EMEA, United States"
    assert US_EXCLUDED.location_verdict(location)[0] == "acceptable"


@pytest.mark.parametrize("flags", [
    pytest.param(dict(isRemote=True), id="isRemote"),
    pytest.param(dict(isRemote=None, workplaceType="Remote"), id="workplaceType"),
])
def test_a_remote_posting_says_remote_once(monkeypatch, flags):
    adapter, _ = _ashby(monkeypatch, _Response(_board(_job(**flags))))
    assert adapter.fetch(dict(identifier="acme"))[0].location == "Paris, France; Remote"


def test_a_hybrid_posting_is_not_called_remote(monkeypatch):
    adapter, _ = _ashby(monkeypatch, _Response(_board(_job(workplaceType="Hybrid"))))
    assert adapter.fetch(dict(identifier="acme"))[0].location == "Paris, France"


# --- what the platform answers ------------------------------------------------

def test_a_404_names_the_identifier_not_the_employer(monkeypatch):
    adapter, _ = _ashby(monkeypatch, _Response({}, status=404))
    with pytest.raises(AdapterError) as err:
        adapter.fetch(dict(identifier="nope"))
    assert err.value.http_status == 404
    assert "'nope'" in str(err.value)
    assert "the identifier is wrong, not the employer quiet" in str(err.value)


def test_another_non_200_is_an_error_with_its_status(monkeypatch):
    adapter, client = _ashby(monkeypatch, _Response({}, status=403))
    with pytest.raises(AdapterError) as err:
        adapter.fetch(dict(identifier="acme"))
    assert (str(err.value), err.value.http_status) == ("HTTP 403", 403)
    assert len(client.urls) == 1, "a 403 is not asked again"


def test_a_transient_503_is_asked_again(monkeypatch):
    monkeypatch.setattr(base_mod.time, "sleep", lambda s: None)
    adapter, client = _ashby(monkeypatch, _Response({}, status=503),
                             _Response(_board(_job())))
    items = adapter.fetch(dict(identifier="acme"))
    assert [i.platform_key for i in items] == [ID_A]
    assert len(client.urls) == 2
    assert adapter.notes and "HTTP 503" in adapter.notes[0]
    assert adapter.incomplete is False


def test_a_transport_failure_on_every_attempt_is_an_adapter_error(monkeypatch):
    monkeypatch.setattr(base_mod.time, "sleep", lambda s: None)
    adapter, _ = _ashby(monkeypatch, httpx.ConnectError("down"))
    with pytest.raises(AdapterError, match="transport: ConnectError"):
        adapter.fetch(dict(identifier="acme"))


def test_a_body_that_is_not_json(monkeypatch):
    adapter, _ = _ashby(monkeypatch, _Response(ValueError("Expecting value")))
    with pytest.raises(AdapterError, match="not JSON"):
        adapter.fetch(dict(identifier="acme"))


@pytest.mark.parametrize("payload", [
    pytest.param({"apiVersion": "1"}, id="no-jobs-key"),
    pytest.param({"jobs": None, "apiVersion": "1"}, id="jobs-null"),
    pytest.param([], id="a-list"),
    pytest.param("jobs", id="a-string"),
])
def test_json_without_a_jobs_list_is_an_error(monkeypatch, payload):
    adapter, _ = _ashby(monkeypatch, _Response(payload))
    with pytest.raises(AdapterError, match="no 'jobs' list"):
        adapter.fetch(dict(identifier="acme"))


def test_an_empty_board_is_not_an_error(monkeypatch):
    adapter, _ = _ashby(monkeypatch, _Response(_board()))
    seen = []
    assert adapter.fetch(dict(identifier="acme"), progress=lambda *a: seen.append(a)) == []
    assert adapter.notes == [] and adapter.incomplete is False
    assert seen == [(0, 0)]


# --- registry and watchlist ----------------------------------------------------

def test_the_adapter_is_registered_under_ashby():
    assert ADAPTERS["ashby"] is AshbyAdapter
    assert run_mod.ADAPTERS["ashby"] is AshbyAdapter


def test_a_watchlist_source_shaped_like_the_live_ones_still_saves():
    """The live `ashby` sources carry platform, identifier, discovered_by and
    verified_note, nothing else. Once the adapter exists they are checked against
    its params; with none declared, they must still save."""
    import yaml
    from vedetta import configstore
    configstore.validate("watchlist", yaml.safe_dump({"employers": [{
        "key": "acme", "sources": [{
            "platform": "ashby", "identifier": "acme.io",
            "discovered_by": "careers page marker", "verified_note": "208 postings"}]}]}))


# --- through the runner --------------------------------------------------------

@pytest.fixture()
def conn(tmp_path):
    connection = db_mod.connect(tmp_path / "v.db")
    connection.execute(
        "INSERT INTO employer (id, key, display_name) VALUES (1,'x','Example')")
    connection.execute(
        "INSERT INTO source (id, employer_id, platform, identifier, verified_on) "
        "VALUES (1,1,'ashby','acme.io','2026-12-07')")
    connection.commit()
    yield connection
    connection.close()


def _source(conn):
    return db_mod.source_dict(conn.execute(
        "SELECT s.*, e.display_name AS employer_name, e.channel AS channel "
        "FROM source s JOIN employer e ON e.id = s.employer_id WHERE s.id = 1"
    ).fetchone())


def _serve(monkeypatch, board):
    client = _AshbyClient(_Response(board))
    monkeypatch.setattr(AshbyAdapter, "client", lambda self: client)
    return client


def _store_an_older_posting(conn):
    run_id = run_mod.start_run(conn, "manual", False)
    conn.execute(
        "INSERT INTO posting (id, employer_id, title, title_norm, first_seen_run, "
        "last_seen_run) VALUES (99,1,'Gone Missing','gone missing',?,?)",
        (run_id, run_id))
    conn.commit()


def test_a_title_edit_on_the_platform_is_the_same_posting_next_run(conn, monkeypatch):
    """What the id buys, end to end: the title and the URL both change between two
    runs and the posting is still the one already recorded, not a new one."""
    source = _source(conn)
    _serve(monkeypatch, _board(_job()))
    first = run_mod.start_run(conn, "manual", False)
    _, (item,), _ = run_mod.poll(conn, first, source)
    posting_id, is_new = run_mod.reconcile(conn, first, source, item)
    run_mod.record_sighting(conn, first, source, posting_id, item)
    assert is_new

    _serve(monkeypatch, _board(_job(title="Senior Platform Engineer",
                                    jobUrl="https://jobs.ashbyhq.com/elsewhere/x")))
    second = run_mod.start_run(conn, "manual", False)
    _, (again,), _ = run_mod.poll(conn, second, source)
    assert run_mod.reconcile(conn, second, source, again) == (posting_id, False)


def test_a_keyless_posting_makes_the_poll_partial_and_closes_nothing(conn, monkeypatch):
    _store_an_older_posting(conn)
    keyless = _job(ID_B)
    del keyless["id"]
    _serve(monkeypatch, _board(_job(), keyless))
    run_id = run_mod.start_run(conn, "manual", False)
    outcome, items, note = run_mod.poll(conn, run_id, _source(conn))
    assert (outcome, len(items)) == ("partial", 1)
    assert note.startswith("1 posting came without an 'id'")
    row = conn.execute("SELECT outcome, note FROM source_poll WHERE run_id=?",
                       (run_id,)).fetchone()
    assert (row["outcome"], row["note"]) == ("partial", note)
    assert run_mod.close_missing(conn, run_id) == 0


def test_an_unlisted_posting_leaves_the_poll_ok_and_closures_go_on(conn, monkeypatch):
    _store_an_older_posting(conn)
    _serve(monkeypatch, _board(_job(), _job(ID_B, isListed=False)))
    run_id = run_mod.start_run(conn, "manual", False)
    outcome, items, note = run_mod.poll(conn, run_id, _source(conn))
    assert (outcome, len(items)) == ("ok", 1)
    assert note == ("1 posting marked isListed=false, reachable only by direct link, "
                    "left out")
    assert run_mod.close_missing(conn, run_id) == 1


def test_a_board_without_ids_is_an_error_poll(conn, monkeypatch):
    jobs = [_job(), _job(ID_B)]
    for job in jobs:
        del job["id"]
    _serve(monkeypatch, _board(*jobs))
    run_id = run_mod.start_run(conn, "manual", False)
    outcome, items, _ = run_mod.poll(conn, run_id, _source(conn))
    assert (outcome, items) == ("error", [])
    error = conn.execute("SELECT error FROM source_poll WHERE run_id=?",
                         (run_id,)).fetchone()[0]
    assert "came without an 'id'" in error


def test_the_fixture_is_not_mutated_by_fetch(monkeypatch):
    """`raw` is the posting as it arrived; the adapter must not edit it in place."""
    job = _job(secondaryLocations=[{"location": "Lyon"}])
    before = copy.deepcopy(job)
    adapter, _ = _ashby(monkeypatch, _Response(_board(job)))
    adapter.fetch(dict(identifier="acme"))
    assert job == before
