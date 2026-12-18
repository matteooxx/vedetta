"""The sitemap adapter's fetch path, characterised as it behaves today.

C1-C15 and K7, K12, K14, K15; the mutants each one must kill are listed in
`tests/mutations/sitemap_fetch.toml`. Every test drives the real
`SitemapAdapter.fetch`, either directly (with a plain dict as the source) or through
`run.poll` / `run.execute_in` (with the source read back by `run.verified_sources`,
never a raw `sqlite3.Row`: `SitemapAdapter.fetch` calls `source.get`, and the
`AttributeError` a Row raises would be recorded as `error`).

The network is the fake site of `tests/fakesite.py`, below `Adapter.client()`. Its
world is closed: every URL today's code asks for is routed in every test. The URLs
that only a mutant would ask for are routed IN THE TEST THAT MUTANT NAMES, and only
there, so that the mutant dies on that test's own assertion rather than on a harness
violation. Elsewhere they are not routed, and a mutant run can show other tests
erroring at teardown on an unrouted URL (measured: one under M3, three under M6);
the kill criterion reads only the named nodes, and routing every mutant URL in every
test would fill the tests with dead routes. Each test is proven able to fail by the
mutants in `tests/mutations/sitemap_fetch.toml`, run by
`python tools/mutation-check.py`.

Request-log assertions are sets, exclusions and bounds, plus one ordering floor:
nothing precedes robots.txt. They pin the behaviour of today's code: a change to
the sitemap adapter that turns one red should name the test and say why it changed.
"""
from __future__ import annotations

import pytest

from sitemap_pages import fixture, job_page, sitemapindex, urlset
from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.adapters import sitemap as sitemap_mod
from vedetta.adapters.base import USER_AGENT, AdapterError
from vedetta.adapters.sitemap import SitemapAdapter

# Every test here drives an adapter, so every test gets the fake site, including one
# that forgets to name it: without the fixture a test would reach the real network,
# and with an `.invalid` host get exactly the "unreachable" an error-path test expects.
pytestmark = pytest.mark.usefixtures("site")

DOMAIN = "careers.example.invalid"
HOST = f"https://{DOMAIN}"
ROBOTS = f"{HOST}/robots.txt"
SITEMAP = f"{HOST}/sitemap.xml"
JOBS = r"/jobs/\d+$"

XML = {"content-type": "application/xml; charset=utf-8"}
TEXT = {"content-type": "text/plain; charset=utf-8"}
HTML = {"content-type": "text/html; charset=utf-8"}


# -- routing helpers (the page builders live in tests/sitemap_pages.py) -------------

def route_sitemap(site, url: str, body: str) -> None:
    site.route(url, 200, body, XML)


def route_page(site, url: str, body: str, status: int = 200) -> None:
    site.route(url, status, body, HTML)


def source(**overrides) -> dict:
    """An adapter-level source: a plain dict, as `fetch` receives one."""
    return {"identifier": DOMAIN, "endpoint": SITEMAP, "job_url_pattern": JOBS,
            **overrides}


def fetch(src: dict | None = None, **kwargs):
    adapter = SitemapAdapter()
    items = adapter.fetch(src if src is not None else source(), **kwargs)
    return adapter, items


def detail_urls(site) -> list[str]:
    """The requests that were neither robots.txt nor a sitemap."""
    return [u for u in site.urls() if u != ROBOTS and not u.endswith(".xml")]


# -- poll level -------------------------------------------------------------------

@pytest.fixture()
def world(tmp_path, offline_config):
    conn = db_mod.connect(tmp_path / "v.db")
    cfg = config_mod.load(tmp_path, offline_config)
    try:
        yield conn, cfg
    finally:
        conn.close()


def enrol(conn, **params) -> dict:
    """One verified sitemap source, written the way a watchlist sync writes it, and
    read back the way a run reads it."""
    entry = {"platform": "sitemap", "identifier": DOMAIN, "endpoint": SITEMAP,
             "job_url_pattern": JOBS, "verified_on": "2026-11-01", **params}
    config_mod.sync_watchlist(conn, {"employers": [
        {"key": "example", "display_name": "Example", "sources": [entry]}]})
    sources = run_mod.verified_sources(conn)
    assert len(sources) == 1, f"precondition: one verified source, got {sources}"
    assert isinstance(sources[0], dict), "precondition: a dict, never a raw Row"
    return sources[0]


def poll(conn, src: dict):
    run_id = run_mod.start_run(conn, "test", False)
    outcome, items, note = run_mod.poll(conn, run_id, src)
    row = conn.execute(
        "SELECT outcome, error, note FROM source_poll WHERE run_id=? AND source_id=?",
        (run_id, src["id"])).fetchone()
    return outcome, items, note, row


# -- C1: a job page becomes a posting -------------------------------------------

def test_c1_a_job_page_with_jobposting_markup_becomes_a_posting(site):
    job = f"{HOST}/jobs/1"
    about = f"{HOST}/about"
    excluded = f"{HOST}/jobs/2"
    route_sitemap(site, SITEMAP, urlset(about, job, excluded))
    route_page(site, job, fixture("job.html"))
    # Never requested today; routed so that a mutant asking for them fails on the
    # assertions below rather than on the closed world.
    route_page(site, about, fixture("no_markup.html"))
    route_page(site, excluded, job_page("Excluded Role"))

    _, items = fetch(source(job_url_exclude=r"/jobs/2$"))

    assert len(items) == 1, [i.platform_key for i in items]
    posting = items[0]
    assert posting.platform_key == job and posting.url == job
    assert posting.resighting is False
    assert posting.title == "Senior Data Engineer"
    assert posting.location == "Dublin, Ireland; Cork, Ireland"
    assert posting.published_at == "2026-11-02"
    assert "Build & run" in posting.text and "data pipelines" in posting.text
    assert '"core"' in posting.text
    assert "Dublin, Ireland; Cork, Ireland" in posting.text
    assert "<" not in posting.text and "&amp;" not in posting.text
    assert posting.raw.get("@type") == "JobPosting"
    assert "description" not in posting.raw
    assert set(detail_urls(site)) == {job}
    assert about not in site.urls() and excluded not in site.urls()


# -- C2: markup after a broken block, inside a list -----------------------------

def test_c2_markup_is_found_after_a_broken_block_and_inside_a_list(site):
    job = f"{HOST}/jobs/7"
    route_sitemap(site, SITEMAP, urlset(job))
    route_page(site, job, fixture("job_noise_then_list.html"))

    _, items = fetch()

    assert [i.title for i in items] == ["Platform Engineer"]
    assert items[0].location == "Galway, Ireland"
    assert items[0].published_at == "2026-11-03"


# -- C3: a known URL is re-sighted, not re-read ---------------------------------

def test_c3_a_known_url_is_resighted_without_being_requested(site):
    known = f"{HOST}/jobs/1"
    new = f"{HOST}/jobs/2"
    route_sitemap(site, SITEMAP, urlset(known, new))
    route_page(site, new, job_page("New Role"))
    route_page(site, known, job_page("Known Role"))  # for a mutant only

    _, items = fetch(known_keys={known})

    by_key = {i.platform_key: i for i in items}
    assert set(by_key) == {known, new}
    assert by_key[known].resighting is True
    assert by_key[known].title == "" and by_key[known].url == known
    assert by_key[new].resighting is False and by_key[new].title == "New Role"
    assert known not in site.urls()
    assert new in site.urls()


# -- C4: the detail budget caps only new pages ----------------------------------

@pytest.mark.parametrize("budget,read", [(2, 2), (None, 5)], ids=["budget-2", "no-budget"])
def test_c4_the_detail_budget_caps_only_new_pages(site, budget, read):
    known = [f"{HOST}/jobs/100", f"{HOST}/jobs/101"]
    new = [f"{HOST}/jobs/{n}" for n in range(1, 6)]
    # One known URL first, one last: both are emitted whatever the budget did.
    route_sitemap(site, SITEMAP, urlset(known[0], *new, known[1]))
    for n, url in enumerate(new, 1):
        route_page(site, url, job_page(f"Role {n}"))
    calls = []

    _, items = fetch(known_keys=set(known), detail_budget=budget,
                     progress=lambda *args: calls.append(args))

    assert len(detail_urls(site)) == read
    assert set(detail_urls(site)) <= set(new)
    assert {i.platform_key for i in items if i.resighting} == set(known)
    assert len([i for i in items if not i.resighting]) == read
    assert calls[0] == (0, None, "reading the sitemap")
    assert calls[-1] == (read, 5, "job pages read")


# -- C5: sitemaps declared in robots.txt are followed ---------------------------

def test_c5_sitemaps_declared_in_robots_are_followed_and_robots_comes_first(site):
    declared = f"{HOST}/jobs-sitemap.xml"
    site.route(ROBOTS, 200, f"User-agent: *\nDisallow:\n\nSitemap: {declared}\n", TEXT)
    route_sitemap(site, SITEMAP, urlset(f"{HOST}/jobs/1"))
    route_sitemap(site, declared, urlset(f"{HOST}/jobs/2"))
    route_page(site, f"{HOST}/jobs/1", job_page("Only In The Endpoint"))
    route_page(site, f"{HOST}/jobs/2", job_page("Only In Robots"))

    _, items = fetch()

    assert site.urls()[0] == ROBOTS
    assert {SITEMAP, declared} <= set(site.urls())
    assert {i.title for i in items} == {"Only In The Endpoint", "Only In Robots"}


# -- C6: a 404 robots.txt is not read as one ------------------------------------

def test_c6_a_robots_txt_that_answers_404_is_not_read(site):
    trap = f"{HOST}/trap.xml"
    job = f"{HOST}/jobs/1"
    # A 404 page whose body happens to carry a Sitemap line. Reading it would follow
    # the trap; the trap is routed so that doing so fails here, not in the harness.
    site.route(ROBOTS, 404, f"Not found\nSitemap: {trap}\n", TEXT)
    route_sitemap(site, trap, urlset())
    route_sitemap(site, SITEMAP, urlset(job))
    route_page(site, job, job_page("Real Role"))

    _, items = fetch()

    assert trap not in site.urls()
    assert ROBOTS in site.urls()
    assert [i.title for i in items] == ["Real Role"]


# -- C7: a sitemap index is walked into its children ----------------------------

def test_c7_a_sitemap_index_is_walked_into_its_children(site):
    child_a, child_b = f"{HOST}/sitemap-a.xml", f"{HOST}/sitemap-b.xml"
    route_sitemap(site, SITEMAP, sitemapindex(child_a, child_b))
    route_sitemap(site, child_a, urlset(f"{HOST}/jobs/1"))
    route_sitemap(site, child_b, urlset(f"{HOST}/jobs/2"))
    route_page(site, f"{HOST}/jobs/1", job_page("From Child A"))
    route_page(site, f"{HOST}/jobs/2", job_page("From Child B"))

    _, items = fetch()

    assert {i.title for i in items} == {"From Child A", "From Child B"}
    assert {child_a, child_b} <= set(site.urls())


# -- C8: translated sitemaps are collapsed before any request -------------------

@pytest.mark.parametrize("language", ["en", "fr"])
def test_c8_translated_sitemaps_are_collapsed_before_any_request(site, world, language):
    conn, _ = world
    french, english = f"{HOST}/ca/fr/careers.xml", f"{HOST}/global/en/careers.xml"
    chosen, dropped = (english, french) if language == "en" else (french, english)
    site.route(ROBOTS, 200, f"User-agent: *\nSitemap: {french}\nSitemap: {english}\n",
               TEXT)
    route_sitemap(site, SITEMAP, urlset())
    route_sitemap(site, french, urlset(f"{HOST}/ca/fr/jobs/1"))
    route_sitemap(site, english, urlset(f"{HOST}/global/en/jobs/1"))
    route_page(site, f"{HOST}/ca/fr/jobs/1", job_page("Ingenieur Donnees", "Montreal",
                                                      "Canada"))
    route_page(site, f"{HOST}/global/en/jobs/1", job_page("Data Engineer"))
    params = {} if language == "en" else {"language": "fr"}
    src = enrol(conn, **params)

    outcome, items, note, row = poll(conn, src)

    assert chosen in site.urls()
    assert dropped not in site.urls()
    assert not any(u.startswith(dropped.rsplit("/", 1)[0]) for u in site.urls())
    assert note and "skipping" in note and dropped in note
    assert outcome == "ok" and row["outcome"] == "ok", (outcome, note)
    assert len(items) == 1


# -- C9: every request goes through the adapter's own client --------------------

def test_c9_every_request_goes_out_through_the_adapters_own_client(site):
    route_sitemap(site, SITEMAP, urlset(f"{HOST}/jobs/1", f"{HOST}/jobs/2"))
    route_page(site, f"{HOST}/jobs/1", job_page("One"))
    route_page(site, f"{HOST}/jobs/2", job_page("Two"))

    fetch()

    assert len(site.requests) == 4, site.urls()
    assert {hit.headers.get("user-agent") for hit in site.requests} == {USER_AGENT}
    assert site.violations == []


# -- C10: job pages are spaced by POLITE_DELAY, in virtual time ----------------

def test_c10_job_pages_are_spaced_by_the_polite_delay(site):
    jobs = [f"{HOST}/jobs/{n}" for n in range(1, 4)]
    route_sitemap(site, SITEMAP, urlset(*jobs))
    for n, url in enumerate(jobs, 1):
        route_page(site, url, job_page(f"Role {n}"))

    fetch()

    times = [hit.t for hit in site.requests if hit.url in jobs]
    assert len(times) == 3
    gaps = [later - earlier for earlier, later in zip(times, times[1:])]
    # The detector of an escaped sleep: a real one leaves virtual time standing still.
    assert all(gap >= sitemap_mod.POLITE_DELAY - 1e-9 for gap in gaps), gaps


# -- C11: no job_url_pattern, no request ----------------------------------------

@pytest.mark.parametrize("pattern", ["absent", "empty"])
def test_c11_a_source_without_a_job_url_pattern_is_refused_before_any_request(
        site, pattern):
    route_sitemap(site, SITEMAP, urlset(f"{HOST}/jobs/1"))
    route_page(site, f"{HOST}/jobs/1", job_page("Role"))  # for a mutant only
    src = source()
    if pattern == "absent":
        del src["job_url_pattern"]
    else:
        src["job_url_pattern"] = ""

    with pytest.raises(AdapterError, match="needs job_url_pattern"):
        fetch(src)

    assert site.requests == []


# -- C12: a failing top-level sitemap is an error carrying its status ----------

@pytest.mark.parametrize("failure", [403, 404, 429, 500, 503, "unreachable"],
                         ids=str)
def test_c12_a_failing_top_level_sitemap_is_an_error_carrying_its_status(site, failure):
    if failure == "unreachable":
        site.fail_transport(SITEMAP)
    else:
        site.route(SITEMAP, failure, "<html>no</html>", HTML)

    with pytest.raises(AdapterError) as caught:
        fetch()

    message = str(caught.value)
    if failure == "unreachable":
        # Without this the mutant that swallows the transport error survives: fetch
        # still raises, with "none matched job_url_pattern".
        assert "unreachable" in message and "ConnectError" in message, message
        assert caught.value.http_status is None
    else:
        assert caught.value.http_status == failure
        assert message == f"sitemap returned HTTP {failure}"
    assert set(site.urls()) == {ROBOTS, SITEMAP}


# -- C13: a real sitemap with no job URL says the pattern is wrong -------------

def test_c13_a_real_sitemap_with_no_job_urls_still_says_the_pattern_is_wrong(site):
    route_sitemap(site, SITEMAP, urlset(f"{HOST}/about", f"{HOST}/blog/hiring-news"))

    with pytest.raises(AdapterError, match="none matched job_url_pattern") as caught:
        fetch()

    assert "returned 2 URLs" in str(caught.value)
    assert detail_urls(site) == []


# -- C14: a second run reads only the new page ---------------------------------

def test_c14_a_second_run_reads_only_the_new_page(site, world):
    conn, cfg = world
    first, second = f"{HOST}/jobs/1", f"{HOST}/jobs/2"
    route_sitemap(site, SITEMAP, urlset(first))
    route_page(site, first, job_page("First Role"))
    route_page(site, second, job_page("Second Role"))
    enrol(conn)

    seeded = run_mod.execute_in(conn, cfg, run_mod.start_run(conn, "test", True))
    assert [p["outcome"] for p in seeded["polls"]] == ["ok"], seeded["polls"]
    assert [p["title"] for p in seeded["seeded"]] == ["First Role"]
    assert first in site.urls()

    route_sitemap(site, SITEMAP, urlset(first, second))
    before = len(site.requests)
    report = run_mod.execute_in(conn, cfg, run_mod.start_run(conn, "test", False))
    asked = site.urls()[before:]

    assert first not in asked
    assert second in asked
    assert [p["outcome"] for p in report["polls"]] == ["ok"], report["polls"]
    assert [p["title"] for p in report["new"] + report["excluded"]] == ["Second Role"]
    assert report["closed"] == 0
    still_open = conn.execute(
        "SELECT count(*) FROM posting WHERE closed_run IS NULL").fetchone()[0]
    assert still_open == 2


# -- C15: a Disallow for another agent, or another path, does not stop the poll -

def test_c15_a_disallow_for_another_agent_or_path_does_not_stop_the_poll(site, world):
    conn, _ = world
    job = f"{HOST}/jobs/1"
    site.route(ROBOTS, 200,
               "User-agent: otherbot\nDisallow: /\n\n"
               "User-agent: *\nDisallow: /private/\n", TEXT)
    route_sitemap(site, SITEMAP, urlset(job))
    route_page(site, job, job_page("Allowed Role"))
    src = enrol(conn)

    outcome, items, _, row = poll(conn, src)

    assert outcome == "ok" and row["outcome"] == "ok", (outcome, row["error"])
    assert [i.title for i in items] == ["Allowed Role"]
    assert job in site.urls()


# -- K7: with no endpoint the sitemap is sought at the site root ---------------

@pytest.mark.parametrize("identifier", [DOMAIN, f"{HOST}/careers"],
                         ids=["bare-host", "careers-url"])
def test_k7_without_an_endpoint_the_sitemap_is_sought_at_the_site_root(site, identifier):
    job = f"{HOST}/jobs/1"
    route_sitemap(site, SITEMAP, urlset(job))
    route_page(site, job, job_page("Root Sitemap Role"))
    # What a mutant would ask for instead of /sitemap.xml.
    route_page(site, HOST, "<html>home</html>")
    route_page(site, f"{HOST}/careers", "<html>careers</html>")
    src = source(identifier=identifier)
    del src["endpoint"]

    _, items = fetch(src)

    assert [i.title for i in items] == ["Root Sitemap Role"]
    assert SITEMAP in site.urls()
    assert set(site.urls()) == {ROBOTS, SITEMAP, job}


# -- K12: the walk never costs more than its cap -------------------------------

def test_k12_the_sitemap_walk_never_costs_more_than_its_cap(site):
    cap = sitemap_mod.MAX_SITEMAP_FETCHES
    children = [f"{HOST}/sitemap-{n:02d}.xml" for n in range(1, cap + 4)]
    jobs = [f"{HOST}/jobs/{n}" for n in range(1, cap + 4)]
    route_sitemap(site, SITEMAP, sitemapindex(*children))
    for child, job in zip(children, jobs):
        route_sitemap(site, child, urlset(job))

    # Every job URL is known, so no detail page is read: only sitemaps cost here.
    fetch(known_keys=set(jobs))

    sitemaps = [u for u in site.urls() if u.endswith(".xml")]
    assert len(children) + 1 > cap, "precondition: more sitemaps than the cap"
    assert len(sitemaps) <= cap, len(sitemaps)
    assert sitemaps[0] == SITEMAP


# -- K14 / K15: a gone or markup-less page keeps the poll ok --------------------
#
# Such a page is never stored, so it recurs every run. Marking the listing
# incomplete over it would stop the source closing postings for good (the
# `incomplete` comment in `Adapter.__init__`; `run.poll` records such a poll as
# `partial`, and `run.close_missing` closes nothing on a `partial` poll). A change to
# either test should be named with a reason.

@pytest.mark.parametrize("status", [404, 410])
def test_k14_a_gone_job_page_keeps_the_poll_ok(site, world, status):
    conn, _ = world
    good, gone = f"{HOST}/jobs/1", f"{HOST}/jobs/2"
    route_sitemap(site, SITEMAP, urlset(good, gone))
    route_page(site, good, job_page("Live Role"))
    route_page(site, gone, "<html>gone</html>", status=status)
    src = enrol(conn)

    outcome, items, _, row = poll(conn, src)

    assert gone in site.urls(), "precondition: the gone page was asked for"
    assert outcome == "ok" and row["outcome"] == "ok", (outcome, row["error"])
    assert [i.title for i in items] == ["Live Role"]


@pytest.mark.parametrize("page", ["no_markup.html", "other_type.html"],
                         ids=["no-markup", "other-type"])
def test_k15_a_job_page_without_jobposting_markup_keeps_the_poll_ok(site, world, page):
    conn, _ = world
    good, bare = f"{HOST}/jobs/1", f"{HOST}/jobs/2"
    route_sitemap(site, SITEMAP, urlset(good, bare))
    route_page(site, good, job_page("Live Role"))
    route_page(site, bare, fixture(page))
    src = enrol(conn)

    outcome, items, _, row = poll(conn, src)

    assert bare in site.urls(), "precondition: the page was asked for"
    assert outcome == "ok" and row["outcome"] == "ok", (outcome, row["error"])
    assert [i.title for i in items] == ["Live Role"]
