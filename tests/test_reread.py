"""`reread-text`: ask again for the advert of a posting whose text is its listing row.

Twenty rows in production are listing-only because their advert was refused with 429
and no `Retry-After`. This command re-reads them through the adapters' own
`_read_entry` and, when nothing comes back, files each row under what the tenant
actually did. The whole value of the command is that filing, so the tests are built
around it.

How this file is built, and why:

* postings reach the database through `run.execute_in`, with fake listing adapters
  registered in `run.ADAPTERS` - exactly as `tests/test_relabel.py` does it. A thin
  row is a `RawPosting` whose `text` is the listing join and whose `raw` is the
  listing entry, which is precisely what the real adapter emits when the detail
  request fails. A state built by hand would prove the hand.
* the re-read itself goes through the REAL adapter, subclassed with only `client`
  replaced, registered in `reread.ADAPTERS` - the same dictionary object
  (`adapters/__init__.py:6-10`).
* where a test claims a row was untouched, or that a dry run wrote nothing, it
  compares `_dump` of the database before against after. A counter reads 0 whether
  or not something was written somewhere the test never looked;
  `tests/test_relabel.py:771-774` is the pattern.
* rows that go through `retrying`'s backoff use `no_waiting`, or the test sleeps
  4.5 real seconds per row (`adapters/base.py:416`).
"""
from __future__ import annotations

import copy
import json
import sqlite3

import httpx
import pytest

from vedetta import cli as cli_mod
from vedetta import db as db_mod
from vedetta import reread as reread_mod
from vedetta import run as run_mod
from vedetta.adapters import smartrecruiters as sr_mod
from vedetta.adapters import workday as workday_mod
from vedetta.adapters.base import RawPosting
from vedetta.adapters.smartrecruiters import SmartRecruitersAdapter
from vedetta.adapters.workday import WorkdayAdapter
from vedetta.config import Config

# --- the configuration ------------------------------------------------------------

RULES = {
    "profile": {},
    "rules": [
        # Reads the BODY, and is in `exclude_if` below: the rule the flip test needs.
        {"id": "needs-clearance", "kind": "gate", "severity": "blocking",
         "field": "body", "when": r"(?i)security clearance",
         "explain": "requires a security clearance"},
        {"id": "platform-track", "kind": "cluster", "severity": "positive",
         "when": r"(?i)kubernetes", "explain": "platform work"},
    ],
}

PROFILE = {
    "experience": {"accept_level": ["senior"]},
    "locations": {"preferred": ["Ireland"]},
    # Non-empty, so `profile.configured` is True (`profile.py:106-108`) and the
    # in-memory judging runs under the same guard `label_posting` applies.
    "exclude_if": ["needs-clearance"],
}

# --- the two platforms' listing entries -------------------------------------------

WD_ENDPOINT = "https://acme.wd3.myworkdayjobs.com/wday/cxs/acme/Careers/jobs"
WD_BASE = "https://acme.wd3.myworkdayjobs.com/wday/cxs/acme/Careers"
WD_PATH = "/job/Dublin/Platform-Engineer_R101"
WD_ENTRY = {"title": "Platform Engineer", "externalPath": WD_PATH,
            "locationsText": "Dublin, Ireland", "postedOn": "Posted Today",
            "bulletFields": ["R101"]}
# The listing hiding a multi-site posting behind a COUNT. `_IS_COUNT` matches
# it (`workday.py:28`), so `_read_entry` substitutes the detail document's
# real places for it - which changes the text with no advert in sight.
WD_COUNTED = {"title": "Platform Engineer", "externalPath": WD_PATH,
              "locationsText": "2 Locations", "postedOn": "Posted Today",
              "bulletFields": ["R101"]}

# The same board's entry for a posting Workday served with no `externalPath`: there
# is no advert to ask for, which is what NOT_ASKED reports (`workday.py:34-59`).
WD_PATHLESS = {"title": "Platform Engineer", "locationsText": "Dublin, Ireland",
               "postedOn": "Posted Today", "bulletFields": ["R909"]}

SR_ID = "744000012345678"
# A title of its own per platform, and that is not decoration: the same title
# and location at the same employer is reconcile rule 2 (`run.py:249-260`),
# and the first version of this file had the Greenhouse and the Workday
# posting merge into ONE whose first sighting was the Greenhouse one. The
# platform filter then did exactly what it should and the test measured
# nothing.
SR_ENTRY = {"id": SR_ID, "name": "Reliability Engineer",
            "location": {"city": "Dublin", "country": "ie", "remote": False},
            "department": {"label": "Engineering"},
            "releasedDate": "2026-11-01T09:00:00.000Z"}

ADVERT = ("You will run Kubernetes clusters for our customers. Candidates must hold "
          "an active security clearance.")

# Deliberately NOT the same words as ADVERT. A full row whose stored body
# already matched what the tenant answers would be left byte-identical even
# with the selection guard dropped, and the mutation for that guard would
# have nothing to turn red.
FULL_BODY = "You will run Kubernetes clusters. No clearance is required."

# Makes the serialised `raw` longer than 200,000 characters. The run now stores it
# whole; the test that uses it cuts the stored cell to 200,000 itself, which is the
# shape the old run path left behind - the one `raw` this command must not crash on.
PADDING = "Lorem ipsum dolor sit amet. " * 8000


def _thin_workday(entry=None) -> RawPosting:
    """What the real adapter emits when the advert request got nothing back.

    `text` is the listing join and nothing else, and `raw` is the listing entry:
    `_read_entry` appends no body when `_detail` returns none (`workday.py:275-278`).
    """
    entry = WD_ENTRY if entry is None else entry
    path = entry.get("externalPath") or ""
    return RawPosting(
        platform_key=path or str(entry.get("bulletFields")),
        title=entry["title"], location=entry["locationsText"],
        url=("https://acme.wd3.myworkdayjobs.com/Careers" + path) if path else None,
        published_at="2026-11-01",
        text=" \n".join([entry["title"], entry["locationsText"]]),
        raw=entry)


def _full_workday() -> RawPosting:
    """The same board's posting whose advert WAS read: not this command's business."""
    entry = dict(WD_ENTRY, externalPath="/job/Cork/Staff-Engineer_R202",
                 title="Staff Engineer", bulletFields=["R202"])
    return RawPosting(
        platform_key=entry["externalPath"], title=entry["title"],
        location=entry["locationsText"],
        url="https://acme.wd3.myworkdayjobs.com/Careers" + entry["externalPath"],
        published_at="2026-11-01",
        text=" \n".join([entry["title"], entry["locationsText"], FULL_BODY]),
        raw=entry)


def _thin_smartrecruiters() -> RawPosting:
    return RawPosting(
        platform_key=SR_ID, title=SR_ENTRY["name"], location="Dublin, ie",
        url=f"https://jobs.smartrecruiters.com/acme/{SR_ID}",
        published_at=SR_ENTRY["releasedDate"],
        text=" \n".join(["Reliability Engineer", "Dublin, ie",
                         "Engineering"]),
        raw=SR_ENTRY)


def _short_greenhouse(title: str = "Data Engineer") -> RawPosting:
    """Greenhouse, and short. `backfill-text`'s business, never this command's.

    `title` is a parameter for one case only: given the Workday row's title it
    reconciles into the same posting by rule 2, which is how the unaccounted
    population is built.
    """
    return RawPosting(
        platform_key="101", title=title, location="Dublin, Ireland",
        url="https://boards.greenhouse.io/acme/jobs/101",
        published_at="2026-11-01", text=title,
        raw={"id": 101, "title": title})


# --- stand-in HTTP clients --------------------------------------------------------

class _Detail:
    """One canned answer to an advert request.

    `headers` is real because `retrying` reads `Retry-After` off it through
    `_retry_after` (`base.py:91`) for every status in RETRY_ON, and 429 and 503 are
    both in it. Empty here: a 429 with no `Retry-After` is the refusal this command
    was built for.
    """

    def __init__(self, status, payload=None):
        self.status_code = status
        self.headers = {}
        self._payload = {} if payload is None else payload

    def json(self):
        return self._payload


class _Tenant:
    """Answers advert requests from a script, and remembers what was asked.

    A script shorter than the number of attempts repeats its last entry, so "503 on
    all three attempts" is one entry and "503, 503, then 429" is three. An entry that
    is an exception is raised, which is how a transport failure is served.
    """

    def __init__(self, answers):
        self.answers = list(answers)
        self.asked: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, params=None):
        self.asked.append(url)
        answer = self.answers[min(len(self.asked) - 1, len(self.answers) - 1)]
        if isinstance(answer, Exception):
            raise answer
        return answer


ADVERT_200 = _Detail(200, {"jobPostingInfo": {"jobDescription": f"<p>{ADVERT}</p>"}})
# A 200 that holds no advert: they answered, and the answer was empty. No location
# either, so the listing's location is not replaced and the text cannot change.
# That last clause is what makes this the EASY half of "no advert"; the hard
# half is PLACE_NO_ADVERT below, where the text does change.
EMPTY_200 = _Detail(200, {"jobPostingInfo": {"jobDescription": ""}})

# A 200 that holds no advert and a real place. Against WD_COUNTED this
# substitutes the location, so the text changes while no advert is read - the
# one way a row can look rewritten without having gained anything.
PLACE_NO_ADVERT = _Detail(200, {"jobPostingInfo": {
    "jobDescription": "", "location": "Dublin, Ireland"}})


@pytest.fixture
def no_waiting(monkeypatch):
    """Record the backoff instead of serving it (`base.py:416`)."""
    from vedetta.adapters import base as base_mod

    slept: list[float] = []
    monkeypatch.setattr(base_mod.time, "sleep", lambda s: slept.append(s))
    return slept


@pytest.fixture(autouse=True)
def no_polite_delay(monkeypatch):
    """Both adapters sleep POLITE_DELAY per advert read, read as a global."""
    monkeypatch.setattr(workday_mod, "POLITE_DELAY", 0)
    monkeypatch.setattr(sr_mod, "POLITE_DELAY", 0)


# --- building the database --------------------------------------------------------

class _Listing:
    """A fake listing adapter: returns whatever `items` holds, like test_relabel's."""
    platform = "stub"
    items: list = []

    def __init__(self):
        self.notes = []
        self.incomplete = False

    def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
        return list(self.items)


def _serve(monkeypatch, platform: str, items: list) -> None:
    cls = type(f"_Fake_{platform}", (_Listing,),
               {"platform": platform, "items": list(items)})
    monkeypatch.setitem(run_mod.ADAPTERS, platform, cls)


def _setup(tmp_path, monkeypatch, workday=(), smartrecruiters=(), greenhouse=()):
    """A database with these postings in it, collected through a real run."""
    cfg = Config(root=tmp_path, settings={}, rules=copy.deepcopy(RULES),
                 profile_doc=copy.deepcopy(PROFILE))
    conn = db_mod.connect(cfg.db_path)
    conn.execute(
        "INSERT INTO employer (id, key, display_name) VALUES (1, 'acme', 'Acme')")
    for platform, items, endpoint in (("workday", workday, WD_ENDPOINT),
                                      ("smartrecruiters", smartrecruiters, None),
                                      ("greenhouse", greenhouse, None)):
        if not items:
            continue
        conn.execute(
            "INSERT INTO source (employer_id, platform, identifier, endpoint, "
            "verified_on) VALUES (1, ?, ?, ?, '2026-10-08')",
            (platform, f"acme-{platform}", endpoint))
        _serve(monkeypatch, platform, items)
    conn.commit()
    run_mod.execute_in(conn, cfg, run_mod.start_run(conn, "manual", False))
    conn.commit()
    return conn, cfg


def _offline(monkeypatch, platform: str, adapter_cls, tenant) -> None:
    """The REAL adapter, with only its HTTP client replaced."""
    cls = type(f"_{platform}_offline", (adapter_cls,),
               {"client": lambda self: tenant})
    monkeypatch.setitem(reread_mod.ADAPTERS, platform, cls)


def _run_reread(conn, cfg, monkeypatch, workday=None, smartrecruiters=None,
                apply=False, limit=reread_mod.DEFAULT_LIMIT):
    if workday is not None:
        _offline(monkeypatch, "workday", WorkdayAdapter, workday)
    if smartrecruiters is not None:
        _offline(monkeypatch, "smartrecruiters", SmartRecruitersAdapter,
                 smartrecruiters)
    return reread_mod.reread(conn, cfg, apply=apply, limit=limit)


def _dump(path) -> list[str]:
    """Every row of the database as SQL. Compared whole, never counted."""
    connection = sqlite3.connect(str(path))
    try:
        return list(connection.iterdump())
    finally:
        connection.close()


def _text_row(conn, title: str) -> tuple:
    row = conn.execute(
        "SELECT t.text, t.origin FROM posting_text t JOIN posting p "
        "ON p.id = t.posting_id WHERE p.title=?", (title,)).fetchone()
    return (None, None) if row is None else (row[0], row[1])


def _precondition(condition: bool, message: str) -> None:
    """Not an assert, so a broken setup is never mistaken for a real result."""
    if not condition:
        pytest.fail(f"precondition: {message}")


# --- the selection join is the adapters' own, not a second formula ----------------

def test_the_selection_join_is_what_the_adapters_really_produce(no_waiting):
    """`listing_text` is a comparison, and this is what pins it to the adapters.

    It decides only which rows are ASKED about - every text the command writes comes
    from `_read_entry` - but a join that drifted would select the wrong rows, so it
    is asserted equal to what `_read_entry` really returns for a read that got no
    advert, on both platforms and on both Workday branches.
    """
    asked, got = WorkdayAdapter()._read_entry(
        _Tenant([_Detail(404)]), WD_BASE, WD_ENTRY, WD_PATH, None)
    assert asked.text == reread_mod.listing_text("workday", WD_ENTRY)
    assert got == 404, "a 404 is the read that got no advert"

    never, got = WorkdayAdapter()._read_entry(
        _Tenant([_Detail(404)]), WD_BASE, WD_PATHLESS, "['R909']", None)
    assert never.text == reread_mod.listing_text("workday", WD_PATHLESS)
    assert got == workday_mod.NOT_ASKED

    sr, got = SmartRecruitersAdapter()._read_entry(
        _Tenant([_Detail(404)]), "acme-smartrecruiters", SR_ENTRY, SR_ID)
    assert sr.text == reread_mod.listing_text("smartrecruiters", SR_ENTRY)
    assert got == 404

    # And the thin rows this file builds really are listing-only, or every test
    # below would be selecting nothing.
    _precondition(
        _thin_workday().text == reread_mod.listing_text("workday", WD_ENTRY),
        "the thin Workday row is not listing-only")
    _precondition(
        _thin_smartrecruiters().text == reread_mod.listing_text("smartrecruiters",
                                                                SR_ENTRY),
        "the thin SmartRecruiters row is not listing-only")


# --- the seven rows ---------------------------------------------------------------

SEVEN = [
    pytest.param([ADVERT_200], "rewritten", 1, id="200-with-a-real-advert"),
    pytest.param([_Detail(429)], "refused", 1, id="429-no-retry-after-attempt-one"),
    pytest.param([_Detail(503), _Detail(503), _Detail(429)], "refused", 3,
                 id="503-503-then-429"),
    pytest.param([_Detail(404)], "no_advert", 1, id="404"),
    pytest.param([EMPTY_200], "no_advert", 1, id="200-with-nothing-but-the-listing"),
    pytest.param([httpx.ConnectError("no route to host")], "not_heard", 3,
                 id="transport-fails-all-three-attempts"),
    pytest.param([_Detail(503)], "not_heard", 3, id="503-all-three-attempts"),
]


@pytest.mark.parametrize("answers, bucket, requests", SEVEN)
def test_the_seven_rows(tmp_path, monkeypatch, no_waiting, answers, bucket,
                        requests):
    """One thin Workday row per path through the command, with --apply on.

    Run with --apply deliberately: "the row is left byte-identical" is only a claim
    worth making about a run that was allowed to write. The whole database is
    compared, not the row - a counter would read 0 either way.

    Row three, `503, 503, then 429`, is what the first design of this classifier got
    wrong: it classified by `self.refusals`, which `retrying` never appends to when
    the 429 arrives on the LAST attempt (`base.py:389-392`), so a board that refused
    us filed as a board with no advert.
    """
    conn, cfg = _setup(tmp_path, monkeypatch, workday=[_thin_workday()])
    before = _dump(cfg.db_path)
    tenant = _Tenant(answers)

    report = _run_reread(conn, cfg, monkeypatch, workday=tenant, apply=True)

    assert report.thin == 1, "the row was selected at all"
    assert getattr(report, bucket) == 1, (
        f"expected {bucket}, got "
        + repr({k: getattr(report, k) for k in reread_mod.OUTCOMES}))
    assert report.asked == 1, "and it landed in exactly one bucket"
    assert len(tenant.asked) == requests, (
        f"{requests} attempt(s) through `retrying`, not {len(tenant.asked)}")

    after = _dump(cfg.db_path)
    if bucket == "rewritten":
        assert report.written == 1
        text, origin = _text_row(conn, "Platform Engineer")
        assert ADVERT in text, "the advert the tenant answered with"
        assert origin == reread_mod.ORIGIN
        # Nothing but that one text row moved: no sighting, no label, no location.
        assert ([line for line in after if "posting_text" not in line]
                == [line for line in before if "posting_text" not in line])
    else:
        assert report.written == 0
        assert after == before, (
            "the row is left byte-identical, and so is everything else")


# --- a place without an advert is not a rewrite -----------------------------------

def test_a_place_without_an_advert_is_not_a_rewrite(tmp_path, monkeypatch,
                                                    no_waiting):
    """The one case the plan's seven rows do not cover, and the costliest.

    Workday hides a multi-site posting behind "2 Locations" and `_read_entry`
    substitutes the detail document's real places for that count
    (`workday.py:281-283`). So a 200 whose `jobDescription` is EMPTY still changes
    the text. Reading that as a rewrite would say "the advert was read" where none
    was, write the row, stamp it `late-read`, leave `posting.location` disagreeing
    with the text - and, the part that decides it, remove the row from this
    command's population FOR EVER, because its stored text would never equal its
    listing join again.

    The second run below is the assertion that pins that permanence. No counter
    catches it: the first run's numbers are identical either way until you ask
    again.
    """
    conn, cfg = _setup(tmp_path, monkeypatch, workday=[_thin_workday(WD_COUNTED)])
    _precondition(bool(workday_mod._IS_COUNT.match("2 Locations")),
                  "'2 Locations' is not read as a count, so nothing substitutes")
    stored = _text_row(conn, "Platform Engineer")[0]
    _precondition(stored == "Platform Engineer \n2 Locations",
                  f"the thin row is not the counted listing join: {stored!r}")

    # The trap, made explicit. The re-read text really does differ from the stored
    # text, so the `posting.text != row["stored_text"]` half of the guard is True
    # here: only the comparison against the posting's OWN listing parts saves it.
    probe, probe_status = WorkdayAdapter()._read_entry(
        _Tenant([PLACE_NO_ADVERT]), WD_BASE, WD_COUNTED, WD_PATH, None)
    _precondition(probe_status == 200, "the document did not answer 200")
    _precondition(probe.text != stored,
                  "the re-read text equals the stored text, so this test cannot "
                  "tell the two halves of the guard apart")
    _precondition(probe.location == "Dublin, Ireland",
                  "the location was not substituted, so there is no trap to catch")

    before = _dump(cfg.db_path)
    first = _Tenant([PLACE_NO_ADVERT])
    report = _run_reread(conn, cfg, monkeypatch, workday=first, apply=True)

    assert report.rewritten == 0, "no advert was read, so nothing was rewritten"
    assert report.no_advert == 1, "they answered, and the answer held no advert"
    assert report.written == 0
    assert report.flips == [], "and nothing is offered to the operator to relabel"
    assert len(first.asked) == 1
    assert _dump(cfg.db_path) == before, "the row is left byte-identical"

    # Asked again, which is the point: a document with no description today may
    # carry one tomorrow. Had the first run written, this would read thin 0 / full 1.
    second = _Tenant([PLACE_NO_ADVERT])
    again = _run_reread(conn, cfg, monkeypatch, workday=second, apply=True)

    assert again.thin == 1, "the row is STILL listing-only and still selected"
    assert again.full == 0, "it has not become invisible to this command"
    assert again.no_advert == 1
    assert second.asked == [WD_BASE + WD_PATH], "and it is asked about again"
    assert _dump(cfg.db_path) == before


def test_the_smartrecruiters_path_cannot_gain_a_place_from_its_detail(no_waiting):
    """Why the case above is Workday's alone - checked here, not assumed.

    `_detail` returns `(text, status)` and nothing else (`smartrecruiters.py:151-152`),
    so the location in that platform's text comes only from the listing entry. Its
    returned text can therefore differ from the stored listing join by an appended
    body and by nothing else, and it needs no equivalent of the guard above.

    The document below shouts a different place and carries no sections at all.
    """
    loud = _Detail(200, {"location": {"city": "Reykjavik"},
                         "jobAd": {"sections": {}}})
    posting, status = SmartRecruitersAdapter()._read_entry(
        _Tenant([loud]), "acme-smartrecruiters", SR_ENTRY, SR_ID)

    assert status == 200
    assert posting.location == "Dublin, ie", "the listing's place, not the document's"
    assert posting.text == reread_mod.listing_text("smartrecruiters", SR_ENTRY), (
        "a SmartRecruiters re-read that got no body returns the listing join "
        "unchanged, so no row of that platform can look rewritten without one")


# --- the review's required NOT_ASKED row ------------------------------------------

def test_a_path_less_row_is_filed_as_having_no_advert_to_read(tmp_path, monkeypatch,
                                                              no_waiting):
    """`NOT_ASKED` is not a retryable non-200, and it is not "not heard" either.

    A posting created from a listing entry with no `externalPath` carries a
    listing-only text, which is exactly what this command selects, so its `raw` is
    that entry and `_read_entry` reports NOT_ASKED on it (`workday.py:47-58`).

    The two assertions that matter are the ones about where it did NOT go. -1 is not
    429 and is not in `range(500, 600)`, so a chain that compared against a real
    status first would file it under "still no advert" - telling the operator the
    tenant answered and had nothing, about a row where nothing was ever sent. And
    `no_advert == 0` is the assertion that dies to that chain.
    """
    conn, cfg = _setup(tmp_path, monkeypatch,
                       workday=[_thin_workday(WD_PATHLESS)])
    before = _dump(cfg.db_path)
    tenant = _Tenant([ADVERT_200])

    report = _run_reread(conn, cfg, monkeypatch, workday=tenant, apply=True)

    assert report.thin == 1, "it is listing-only, so it is selected"
    assert report.never_asked == 1, "its own bucket: no advert, and never will be"
    assert report.no_advert == 0, (
        "NOT the bucket a chain comparing against a real status first would reach")
    assert report.not_heard == 0, "and not the bucket that means we were not answered"
    assert report.refused == 0
    assert report.rewritten == 0
    assert tenant.asked == [], "there is no advert to ask for, so nothing is asked"
    assert _dump(cfg.db_path) == before, "and the row is left byte-identical"


# --- an unreadable `raw` ----------------------------------------------------------

def test_a_raw_that_will_not_parse_is_counted_apart_and_asked_nothing(
        tmp_path, monkeypatch, no_waiting):
    """A `raw` cut at 200,000 characters is no longer JSON, and such a cell can only
    predate the patch that removed the cut from the run. This test forges that legacy
    shape deliberately, after the run, before it takes its snapshot.

    Such a row cannot be shown to be listing-only and cannot be shown not to be, so
    it gets a count of its own and no request: any bucket would claim something about
    the tenant that this row cannot support. It must also not crash the command -
    `json.loads(None)` raises `TypeError`, which `except ValueError` does not catch.
    """
    thin = _thin_workday()
    thin.raw = dict(WD_ENTRY, padding=PADDING)
    conn, cfg = _setup(tmp_path, monkeypatch, workday=[thin])
    conn.execute("UPDATE posting SET raw = substr(raw, 1, 200000)")
    conn.commit()
    stored_raw = conn.execute("SELECT raw FROM posting").fetchone()[0]
    try:
        json.loads(stored_raw)
    except ValueError:
        pass
    else:
        _precondition(False, "the forged raw is still readable")
    before = _dump(cfg.db_path)
    tenant = _Tenant([ADVERT_200])

    report = _run_reread(conn, cfg, monkeypatch, workday=tenant, apply=True)

    assert report.examined == 1
    assert report.unreadable == 1
    assert report.thin == 0, "it was never claimed to be listing-only"
    assert report.asked == 0, "and so it landed in no bucket at all"
    assert tenant.asked == []
    assert _dump(cfg.db_path) == before


def test_a_null_raw_is_counted_apart_and_asked_nothing(
        tmp_path, monkeypatch, no_waiting):
    """A posting whose `raw` is SQL NULL must not stop the command.

    The column allows NULL, and `json.loads(None)` raises `TypeError`, which the
    `except ValueError` in `_entry` does not catch; only the `if raw` guard in
    front of it keeps one such row from aborting the whole loop. The unit test
    pins `_entry` alone - this one pins the loop that calls it. Like a `raw` that
    will not parse, the row cannot be shown to be listing-only, so it is counted
    as unreadable, nothing is asked, and the row is left alone.
    """
    conn, cfg = _setup(tmp_path, monkeypatch, workday=[_thin_workday()])
    conn.execute("UPDATE posting SET raw = NULL")
    conn.commit()
    stored = conn.execute(
        "SELECT raw, typeof(raw) FROM posting").fetchall()
    _precondition(len(stored) == 1, "there is not exactly one posting")
    _precondition(stored[0][0] is None and stored[0][1] == "null",
                  "the forged raw is not SQL NULL")
    before = _dump(cfg.db_path)
    tenant = _Tenant([ADVERT_200])

    report = _run_reread(conn, cfg, monkeypatch, workday=tenant, apply=True)

    assert report.examined == 1
    assert report.unreadable == 1
    assert report.thin == 0, "it was never claimed to be listing-only"
    assert report.asked == 0
    assert tenant.asked == []
    assert _dump(cfg.db_path) == before


# --- selection: which rows are counted at all -------------------------------------

def test_a_dry_run_counts_the_listing_only_rows_and_nothing_else(
        tmp_path, monkeypatch, no_waiting):
    """A thin Workday row and a thin SmartRecruiters row; not the other three.

    The full Workday row is examined and left alone because its stored text holds
    more than its listing join. The Greenhouse row is not examined at all - that
    platform keeps the whole job in `raw` and is `backfill-text`'s business. The
    posting with no `posting_text` row is not examined either, and the test below
    proves it is not given one.
    """
    textless = _thin_workday(dict(WD_ENTRY, externalPath="/job/Galway/Third_R303",
                                  title="Third Engineer", bulletFields=["R303"]))
    conn, cfg = _setup(tmp_path, monkeypatch,
                       workday=[_thin_workday(), _full_workday(), textless],
                       smartrecruiters=[_thin_smartrecruiters()],
                       greenhouse=[_short_greenhouse()])
    deleted = conn.execute(
        "DELETE FROM posting_text WHERE posting_id IN "
        "(SELECT id FROM posting WHERE title='Third Engineer')").rowcount
    conn.commit()
    _precondition(deleted == 1, "the textless posting never had a text row")
    _precondition(conn.execute("SELECT count(*) FROM posting").fetchone()[0] == 5,
                  "five postings were not collected")

    report = _run_reread(conn, cfg, monkeypatch, workday=_Tenant([_Detail(404)]),
                         smartrecruiters=_Tenant([_Detail(404)]))

    assert report.thin == 2, "the thin Workday row and the thin SmartRecruiters row"
    assert report.full == 1, "the full Workday row: examined, left alone"
    assert report.examined == 3, (
        "the Greenhouse row and the row with no stored text are not examined")
    assert set(report.by_platform) == {"workday", "smartrecruiters"}, (
        "no Greenhouse row reached the platform breakdown")
    assert report.by_platform["workday"] == dict(
        {k: 0 for k in reread_mod.OUTCOMES}, full=1, no_advert=1)
    assert report.by_platform["smartrecruiters"] == dict(
        {k: 0 for k in reread_mod.OUTCOMES}, no_advert=1)
    assert report.examined == report.thin + report.full + report.unreadable
    assert report.unaccounted == [], (
        "nothing here was merged, so no posting is unaccounted for - the Greenhouse"
        " row has a title of its own and no sighting through these platforms")


def test_a_posting_whose_first_sighting_is_another_adapter_is_counted_and_named(
        tmp_path, monkeypatch, no_waiting):
    """Excluded, correctly - and said out loud, which is the part that was missing.

    Reconcile rule 2 merges the Greenhouse posting and the Workday one into ONE
    posting (same employer, same normalised title and location), and `posting_text`
    is written only when a posting is NEW (`run.py:509`), so the FIRST sighting owns
    both the stored `raw` and the stored text. Here that is the Greenhouse one, so
    there is no Workday listing row to compare and the posting cannot be examined.

    Without the counter it would appear in NO number at all, not even `examined`:
    an operator who counted this population by SIGHTING, as "postings on source 39",
    would read a smaller total here and find nothing in the output explaining the
    difference.
    """
    conn, cfg = _setup(tmp_path, monkeypatch, workday=[_thin_workday()],
                       greenhouse=[_short_greenhouse("Platform Engineer")])
    _precondition(conn.execute("SELECT count(*) FROM posting").fetchone()[0] == 1,
                  "the two entries did not reconcile into one posting")
    seen = [r[0] for r in conn.execute(
        "SELECT src.platform FROM sighting s JOIN source src ON src.id = s.source_id"
        " ORDER BY s.id")]
    _precondition(seen == ["greenhouse", "workday"],
                  f"the first sighting is not the Greenhouse one: {seen}")
    before = _dump(cfg.db_path)
    tenant = _Tenant([ADVERT_200])

    report = _run_reread(conn, cfg, monkeypatch, workday=tenant, apply=True)

    assert report.examined == 0, "it cannot be examined: the raw is Greenhouse's"
    assert report.thin == 0 and report.full == 0 and report.unreadable == 0
    assert len(report.unaccounted) == 1, "and yet it is accounted for"
    assert report.unaccounted[0]["posting_id"] == 1
    assert report.unaccounted[0]["first_platform"] == "greenhouse"
    assert report.unaccounted[0]["title"] == "Platform Engineer", "named, not counted"
    assert tenant.asked == []
    assert _dump(cfg.db_path) == before


def test_a_dry_run_writes_nothing(tmp_path, monkeypatch, no_waiting):
    """Compared whole. `report.written == 0` would read 0 either way."""
    conn, cfg = _setup(tmp_path, monkeypatch,
                       workday=[_thin_workday(), _full_workday()])
    before = _dump(cfg.db_path)

    report = _run_reread(conn, cfg, monkeypatch, workday=_Tenant([ADVERT_200]))

    _precondition(report.rewritten == 1,
                  "nothing would have been written anyway, so this proves nothing")
    assert report.written == 0
    assert _dump(cfg.db_path) == before


def test_a_posting_with_no_text_row_is_never_given_one(tmp_path, monkeypatch,
                                                       no_waiting):
    """Not even under --apply. This command rewrites; `backfill-text` inserts."""
    conn, cfg = _setup(tmp_path, monkeypatch, workday=[_thin_workday()])
    conn.execute("DELETE FROM posting_text")
    conn.commit()
    before = _dump(cfg.db_path)
    tenant = _Tenant([ADVERT_200])

    report = _run_reread(conn, cfg, monkeypatch, workday=tenant, apply=True)

    assert report.examined == 0, "there is no stored text to be listing-only"
    assert tenant.asked == []
    assert conn.execute("SELECT count(*) FROM posting_text").fetchone()[0] == 0
    assert _dump(cfg.db_path) == before


def test_a_posting_with_several_sightings_is_counted_and_asked_once(
        tmp_path, monkeypatch, no_waiting):
    """The `WITH first AS (...)` is collapsing, and this is what proves it.

    Two entries from one board with different `externalPath`s but the same title and
    location reconcile into ONE posting by rule 2 (`run.py:249-260`), which then
    carries two sightings from the same source in the same run. That is production's
    shape: 276 postings carry several sightings in their first run, one source under
    2 to 20 platform keys.

    A plain `JOIN sighting s ON s.posting_id = p.id` returns the posting once per
    sighting. Nothing would raise: every count in the report would simply be bigger
    than the truth, and one tenant would be asked for the same advert twice - the
    silent inflation `backfill.py:65-74` collapses the join to avoid.
    """
    twin = _thin_workday(dict(WD_ENTRY, externalPath="/job/Dublin/Same-Role_R777",
                              bulletFields=["R777"]))
    conn, cfg = _setup(tmp_path, monkeypatch, workday=[_thin_workday(), twin])
    _precondition(
        conn.execute("SELECT count(*) FROM posting").fetchone()[0] == 1,
        "the two entries did not reconcile into one posting")
    _precondition(
        conn.execute("SELECT count(*) FROM sighting").fetchone()[0] == 2,
        "the one posting does not carry two sightings")
    tenant = _Tenant([_Detail(404)])

    report = _run_reread(conn, cfg, monkeypatch, workday=tenant)

    assert report.examined == 1, "one posting, not one row per sighting"
    assert report.thin == 1
    assert report.no_advert == 1
    assert tenant.asked == [WD_BASE + WD_PATH], (
        "asked once, about the advert of the sighting that created the posting")


def test_a_source_with_no_endpoint_is_said_rather_than_crashed_on(
        tmp_path, monkeypatch, no_waiting):
    """A watchlist edit can leave a source without the route its postings came through.

    Workday's `fetch` raises AdapterError for this and costs one poll. Here it would
    be an uncaught AttributeError on `None.rsplit` part-way through a command that
    may already have read fifty adverts, so the rows are counted and reported instead.
    """
    conn, cfg = _setup(tmp_path, monkeypatch, workday=[_thin_workday()])
    conn.execute("UPDATE source SET endpoint=NULL WHERE platform='workday'")
    conn.commit()
    before = _dump(cfg.db_path)
    tenant = _Tenant([ADVERT_200])

    report = _run_reread(conn, cfg, monkeypatch, workday=tenant, apply=True)

    assert report.thin == 1, "it is still a listing-only row"
    assert report.no_route == 1, "but there is nothing to ask through"
    assert report.asked == 0, "so it is in none of the buckets about the tenant"
    assert tenant.asked == []
    assert _dump(cfg.db_path) == before


# --- writing ----------------------------------------------------------------------

def test_apply_rewrites_only_the_thin_row(tmp_path, monkeypatch, no_waiting):
    """One thin row and one full row on the same board, one tenant, one request."""
    conn, cfg = _setup(tmp_path, monkeypatch,
                       workday=[_thin_workday(), _full_workday()])
    full_before = _text_row(conn, "Staff Engineer")
    _precondition(full_before[1] == "first-sight", "the full row was not stored")
    tenant = _Tenant([ADVERT_200])

    report = _run_reread(conn, cfg, monkeypatch, workday=tenant, apply=True)

    assert report.rewritten == 1 and report.written == 1
    assert report.full == 1, "the full row was recognised as full"
    assert report.asked == 1, "and so it was never asked about"
    assert len(tenant.asked) == 1, "only the thin row was asked about"
    assert tenant.asked[0] == WD_BASE + WD_PATH
    thin_text, thin_origin = _text_row(conn, "Platform Engineer")
    assert ADVERT in thin_text
    assert thin_origin == reread_mod.ORIGIN
    assert _text_row(conn, "Staff Engineer") == full_before, (
        "the full row keeps its text and its origin")


def test_a_row_that_changed_since_it_was_read_is_not_overwritten(
        tmp_path, monkeypatch, no_waiting):
    """The old text is the UPDATE's guard, and the guard is not decoration.

    Something editing the row between the SELECT and the UPDATE is served here by
    meddling from inside `now_iso`, which `reread` calls once just before the write
    loop. Without `AND text=?` the edit is overwritten and nobody is told.
    """
    conn, cfg = _setup(tmp_path, monkeypatch, workday=[_thin_workday()])

    def _stamp_and_meddle():
        conn.execute("UPDATE posting_text SET text='edited by somebody else'")
        conn.commit()
        return "2026-11-29T00:00:00+00:00"

    monkeypatch.setattr(reread_mod, "now_iso", _stamp_and_meddle)
    report = _run_reread(conn, cfg, monkeypatch, workday=_Tenant([ADVERT_200]),
                         apply=True)

    assert report.rewritten == 1, "the advert was read and does hold more"
    assert report.written == 0, "and the guard refused the write"
    assert _text_row(conn, "Platform Engineer") == ("edited by somebody else",
                                                    "first-sight")


def test_the_limit_counts_rows_per_source(tmp_path, monkeypatch, no_waiting):
    """Rows, not requests: one row can cost three attempts."""
    second = _thin_workday(dict(WD_ENTRY, externalPath="/job/Cork/Second_R202",
                                title="Second Engineer", bulletFields=["R202"]))
    conn, cfg = _setup(tmp_path, monkeypatch, workday=[_thin_workday(), second])
    tenant = _Tenant([_Detail(503)])

    report = _run_reread(conn, cfg, monkeypatch, workday=tenant, limit=1)

    assert report.thin == 2, "both rows are listing-only"
    assert report.asked == 1, "but only one was asked about"
    assert report.past_limit == 1
    assert len(tenant.asked) == 3, (
        "and that one row cost three requests, which is why the limit counts rows")


# --- the flips it lists itself, changing no label ----------------------------------

def test_a_flip_is_listed_with_its_rule_and_no_label_changes(tmp_path, monkeypatch,
                                                             no_waiting):
    """The command rewrites text and tells the operator to relabel, so the flip a
    rewrite would cause has to be named here: `relabel` reports totals only, and a
    flipped verdict would otherwise appear in no digest at all.

    The advert trips `needs-clearance`, a body rule in `exclude_if`, so the posting
    goes from workable to excluded. Judged in memory: the `label` table and
    `posting.workable` must be exactly as they were.
    """
    conn, cfg = _setup(tmp_path, monkeypatch, workday=[_thin_workday()])
    before = _dump(cfg.db_path)
    _precondition(
        conn.execute("SELECT workable FROM posting").fetchone()[0] == 1,
        "the stored verdict is already excluded, so a flip could not show")

    report = _run_reread(conn, cfg, monkeypatch, workday=_Tenant([ADVERT_200]),
                         apply=True)

    assert report.rewritten == 1 and report.written == 1
    assert len(report.flips) == 1, report.flips
    flip = report.flips[0]
    assert flip["was_workable"] is True and flip["now_workable"] is False
    assert flip["gained"] == ["needs-clearance"], "the rule that decides, named"
    assert flip["lost"] == []
    assert flip["reasons"] == ["requires a security clearance"]
    assert flip["title"] == "Platform Engineer"

    # Everything except the one text row is byte-identical: no label was inserted or
    # deleted, `posting.workable` and `blocked_by` were not touched, and no sighting
    # was written. A count of the `label` table would not have shown a label
    # swapped for another.
    assert ([line for line in _dump(cfg.db_path) if "posting_text" not in line]
            == [line for line in before if "posting_text" not in line])


def test_no_flip_is_listed_when_the_verdict_does_not_move(tmp_path, monkeypatch,
                                                          no_waiting):
    """An advert that trips nothing in `exclude_if` is a rewrite and not a flip.

    Without this, "every row is a flip" - which is what dropping `label_posting`'s
    `profile.configured` guard produces - would look like a pass.
    """
    conn, cfg = _setup(tmp_path, monkeypatch, workday=[_thin_workday()])
    harmless = _Detail(200, {"jobPostingInfo": {
        "jobDescription": "<p>You will run Kubernetes clusters all day.</p>"}})

    report = _run_reread(conn, cfg, monkeypatch, workday=_Tenant([harmless]),
                         apply=True)

    assert report.rewritten == 1, "it was rewritten"
    assert report.flips == [], "and no verdict moved, so nothing is listed"


# --- through the CLI ---------------------------------------------------------------

@pytest.fixture()
def wired(tmp_path, monkeypatch, no_waiting):
    """A root and a config directory `cli.main` can be pointed at."""
    import yaml

    root, cfgdir = tmp_path / "root", tmp_path / "cfg"
    cfgdir.mkdir()
    (cfgdir / "rules.yaml").write_text(yaml.safe_dump(RULES), encoding="utf-8")
    (cfgdir / "profile.yaml").write_text(yaml.safe_dump(PROFILE), encoding="utf-8")
    conn, cfg = _setup(root, monkeypatch, workday=[_thin_workday()])
    conn.close()
    _offline(monkeypatch, "workday", WorkdayAdapter, _Tenant([_Detail(429)]))
    return {"db": cfg.db_path,
            "argv": ["--root", str(root), "--config-dir", str(cfgdir)]}


def test_the_cli_reports_and_writes_nothing_without_apply(wired, capsys):
    before = _dump(wired["db"])
    assert cli_mod.main(wired["argv"] + ["reread-text"]) == 0
    assert _dump(wired["db"]) == before
    out = capsys.readouterr().out
    assert "1 listing-only, which is what this command re-reads" in out
    assert "still refused   : 1" in out
    # The number the operator is actually choosing, said where they will read it.
    assert "ROWS, not requests" in out
    # Always printed, zero included, so the operator can look for it.
    assert ("0 seen through these platforms whose first sighting is another"
            " adapter's") in out
    assert "450 requests to one tenant" in out
    assert "Nothing written" in out
    # The whole sentence: the dry run's advice is not a substring of the --apply
    # branch's "Run relabel now, so ...", which is the trap test_relabel names.
    assert "relabel, so the postings are judged on them." in out


def test_the_cli_writes_and_tells_the_reader_to_relabel(wired, capsys, monkeypatch):
    _offline(monkeypatch, "workday", WorkdayAdapter, _Tenant([ADVERT_200]))
    assert cli_mod.main(wired["argv"] + ["reread-text", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "1 text(s) rewritten, origin 'late-read'." in out
    assert "Run relabel now, so the postings are judged on the new text." in out
    assert "whose verdict would change on the text just read" in out
    assert "+needs-clearance" in out
    connection = sqlite3.connect(str(wired["db"]))
    origins = [r[0] for r in connection.execute("SELECT origin FROM posting_text")]
    connection.close()
    assert origins == ["late-read"]


def test_the_cli_says_nothing_about_relabelling_when_it_wrote_nothing(wired, capsys):
    """The advice is guarded by whether anything was written, as backfill's is."""
    assert cli_mod.main(wired["argv"] + ["reread-text", "--apply"]) == 0
    out = capsys.readouterr().out
    assert "0 text(s) rewritten" in out
    assert "Run relabel now" not in out


# --- the fifth place a client is built (ADR-0019) ----------------------------------

@pytest.mark.parametrize("profile", [None, "vedetta", "browser-vedetta", "browser"])
def test_k_a_reread_asks_under_the_sources_profile_and_says_so(wired, capsys,
                                                               monkeypatch, profile):
    """(k) Re-read builds its client outside any `fetch`, so it chooses the profile
    itself, and it records no poll - so the report has to name a non-default one or
    nothing would. The REAL adapter and the real `client()` this time, with the
    transport replaced instead: a `client` stand-in would bypass what is tested."""
    from vedetta.adapters.base import IDENTITIES, USER_AGENT

    connection = sqlite3.connect(str(wired["db"]))
    connection.execute("UPDATE source SET params=? WHERE platform='workday'",
                       (json.dumps({"identify_as": profile}) if profile else None,))
    connection.commit()
    connection.close()
    monkeypatch.setitem(reread_mod.ADAPTERS, "workday", WorkdayAdapter)

    sent: list[httpx.Request] = []

    def tenant(request):
        sent.append(request)
        return httpx.Response(200, json=ADVERT_200.json())

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: real(
        *a, transport=httpx.MockTransport(tenant), **kw))

    assert cli_mod.main(wired["argv"] + ["reread-text"]) == 0
    out = capsys.readouterr().out

    expected = IDENTITIES[profile] if profile else USER_AGENT
    assert sent, "precondition: the advert was asked for"
    assert {r.headers["user-agent"] for r in sent} == {expected}
    if profile in (None, "vedetta"):
        assert "identify_as profile" not in out, "the default is not announced"
    else:
        line = next((l for l in out.splitlines() if "identify_as profile" in l), "")
        assert f"'{profile}'" in line and expected in line, out
        assert "workday" in line, "and it says which source"


def test_a_long_reread_refreshes_the_run_lock_from_its_requests(
        tmp_path, monkeypatch, no_waiting):
    """`reread-text --apply` holds the run lock for as long as it asks: each advert
    request is a sign of life (`reread.py`, `adapter.on_request`), so a reread that
    spends four minutes a request is never judged stale by a run that arrives."""
    from datetime import datetime, timedelta, timezone

    from vedetta import runlock

    entries = [dict(WD_ENTRY, title=f"Platform Engineer {n}",
                    externalPath=f"/job/Dublin/Platform-Engineer_R10{n}",
                    bulletFields=[f"R10{n}"]) for n in range(1, 10)]
    conn, cfg = _setup(tmp_path, monkeypatch,
                       workday=[_thin_workday(e) for e in entries])
    now = [datetime(2026, 12, 9, 5, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(runlock, "_now", lambda: now[0])
    lock = tmp_path / "run.lock"
    seen = []

    def tenant(request):
        now[0] += timedelta(minutes=4)
        seen.append(json.loads(lock.read_text(encoding="utf-8"))["refreshed_at"])
        return httpx.Response(200, json=ADVERT_200.json())
    cls = type("_workday_slow", (WorkdayAdapter,),
               {"transport": httpx.MockTransport(tenant)})
    monkeypatch.setitem(reread_mod.ADAPTERS, "workday", cls)

    with runlock.acquire(lock, owner="cli:reread-text"):
        report = reread_mod.reread(conn, cfg, apply=True)
        # thirty-six minutes in: a contender is told the reread is in progress
        with pytest.raises(runlock.RunInProgress):
            with runlock.acquire(lock, owner="cli:schedule"):
                pass
    _precondition(len(seen) == 9, f"one request per thin row: {len(seen)}")
    assert report.thin == 9
    # each request refreshed the lock before it was sent
    assert seen[-1] == "2026-12-09T05:32:00+00:00", seen
