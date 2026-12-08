"""How vedetta identifies itself, per source (ADR-0019).

A source may name a profile in `identify_as`; the default is the honest `vedetta`
string and stays so for every source that names none. What these tests hold the code
to:

* a profile changes the User-Agent and nothing else;
* an unknown name is refused, never read as the default;
* `client()` refuses to build anything before `identify(source)`;
* every poll that sent requests under a non-default profile says so, naming the
  profile and the exact string, in the record the digest and the rebuilt digest
  print - on success and on refusal alike;
* one source's profile never leaks into the next source's requests, and no profile
  changes how many requests are sent.

What reaches the wire is observed by patching `httpx.Client` to carry a MockTransport,
never by replacing `client`: the note is written inside `client()`, and a stand-in
there would bypass the very thing being tested.

Every employer, host and board below is invented.
"""
from __future__ import annotations

import json

import httpx
import pytest

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.adapters import sitemap as sitemap_mod
from vedetta.adapters import smartrecruiters as sr_mod
from vedetta.adapters import workday as workday_mod
from vedetta.adapters.base import (BROWSER_USER_AGENT, DEFAULT_IDENTITY, IDENTITIES,
                                   USER_AGENT, Adapter, AdapterError)
from vedetta.digest import rebuild, render

NON_DEFAULT = sorted(name for name in IDENTITIES if name != DEFAULT_IDENTITY)


def _built(adapter: Adapter) -> httpx.Request:
    """The Workday listing POST as `client()` would send it, built and not sent."""
    with adapter.client() as client:
        return client.build_request(
            "POST", "https://example.invalid/wday/cxs/x/y/jobs",
            json={"limit": 20, "offset": 0, "searchText": "", "appliedFacets": {}},
            headers={"Content-Type": "application/json"})


@pytest.fixture()
def wire(monkeypatch):
    """Every request any adapter sends, answered by `wire.answer` (default: 404)."""

    class Wire:
        sent: list[httpx.Request] = []
        answer = staticmethod(lambda request: httpx.Response(404))

    Wire.sent = []
    real = httpx.Client

    def respond(request):
        Wire.sent.append(request)
        return Wire.answer(request)

    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: real(
        *a, transport=httpx.MockTransport(respond), **kw))
    # The adapters pause between requests; nothing here is anybody's server.
    for module in (workday_mod, sr_mod, sitemap_mod):
        monkeypatch.setattr(module, "POLITE_DELAY", 0)
    return Wire


# --- (a)-(e): the profiles and the client ----------------------------------------

@pytest.mark.parametrize("source", [{}, {"identify_as": None},
                                    {"identify_as": "vedetta"}])
def test_a_no_profile_or_the_default_sends_the_project_string_and_notes_nothing(source):
    """(a)"""
    adapter = Adapter()
    adapter.identify(source)
    request = _built(adapter)
    assert request.headers["user-agent"] == USER_AGENT
    assert adapter.notes == []
    assert adapter.identity_note is None


@pytest.mark.parametrize("profile", NON_DEFAULT)
def test_a_browser_profile_changes_the_user_agent_and_nothing_else(profile):
    """(b) Both browser profiles. The note names the profile and the exact string,
    once, however many clients the adapter builds - and claims nothing else: for
    `browser-vedetta` a "not as vedetta" would be false."""
    adapter = Adapter()
    adapter.identify({"identify_as": profile})
    first = _built(adapter)
    second = _built(adapter)
    for request in (first, second):
        assert request.headers["user-agent"] == IDENTITIES[profile]
        assert request.headers["accept"] == "application/json", "Accept is unchanged"
        assert request.headers["content-type"] == "application/json", (
            "a per-request header still survives the merge")
    assert len(adapter.notes) == 1, adapter.notes
    note = adapter.notes[0]
    assert f"'{profile}'" in note
    assert note.endswith(IDENTITIES[profile]), "the exact string sent, whole"
    assert "not as vedetta" not in note
    assert adapter.identity_note == note


@pytest.mark.parametrize("name", ["chrome", "", "Browser", 7, ["browser"]])
def test_c_an_unknown_profile_is_refused_naming_the_three(name):
    """(c) Never read as the default: a configured identity silently not applied is
    its own kind of quiet change. Null is not here - it means "not set"."""
    adapter = Adapter()
    with pytest.raises(AdapterError) as info:
        adapter.identify({"identify_as": name})
    message = str(info.value)
    for valid in ("vedetta", "browser-vedetta", "browser"):
        assert valid in message
    assert repr(name) in message
    assert adapter.identity is None


def test_d_client_before_identify_is_refused():
    """(d) A forgotten `identify` fails the poll; it does not send as anybody."""
    with pytest.raises(AdapterError, match="before identify"):
        Adapter().client()


def test_e_the_two_browser_forms():
    """(e) Both look like a current Chrome; only one keeps vedetta's token."""
    token = USER_AGENT.split()[0]
    assert token.startswith("vedetta/")
    for name in ("browser-vedetta", "browser"):
        assert IDENTITIES[name].startswith("Mozilla/5.0")
        assert "Chrome/" in IDENTITIES[name]
    assert token in IDENTITIES["browser-vedetta"]
    assert token not in IDENTITIES["browser"]
    assert "vedetta" not in IDENTITIES["browser"].lower()
    assert IDENTITIES["browser"] == BROWSER_USER_AGENT


def test_the_set_is_closed_and_the_default_is_the_project_string():
    """Three names, and the default unchanged. A fourth profile is a decision and a
    release, so adding one should have to change this line."""
    assert set(IDENTITIES) == {"vedetta", "browser-vedetta", "browser"}
    assert DEFAULT_IDENTITY == "vedetta"
    assert IDENTITIES[DEFAULT_IDENTITY] == USER_AGENT


# --- (h)-(j): through the run, the digest and the rebuilt digest -----------------

GH_ENDPOINT = "https://boards.example.invalid/v1/boards/{key}/jobs"
WD_ENDPOINT = "https://{key}.example.invalid/wday/cxs/{key}/site/jobs"


def _world(tmp_path, offline_config, sources):
    """A database holding these verified sources, one employer each, in this order.

    `sources` is a list of (display name, platform, endpoint, profile or None).
    """
    conn = db_mod.connect(tmp_path / "t.db")
    for index, (name, platform, endpoint, profile) in enumerate(sources, 1):
        conn.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                     "VALUES (?, ?, ?, 'private', 1)", (index, name.lower(), name))
        params = json.dumps({"identify_as": profile}) if profile else None
        conn.execute("INSERT INTO source (id, employer_id, platform, identifier, "
                     "endpoint, enabled, verified_on, params) "
                     "VALUES (?, ?, ?, ?, ?, 1, '2026-01-01', ?)",
                     (index, index, platform, name.lower(), endpoint, params))
    conn.commit()
    cfg = config_mod.load(tmp_path, offline_config)
    return conn, cfg


def _run(conn, cfg):
    run_id = run_mod.start_run(conn, trigger="test", seeding=False)
    return run_id, run_mod.execute_in(conn, cfg, run_id)


@pytest.mark.parametrize("profile", NON_DEFAULT)
def test_h_j_a_poll_that_answered_says_how_it_asked(tmp_path, offline_config, wire,
                                                    profile):
    """(h) An empty board read under a browser profile: the note is in the row, in
    the report and under NOTE in the digest, and the wire agrees with it.
    (j) The digest rebuilt from the database prints it too."""
    wire.answer = staticmethod(lambda request: httpx.Response(200, json={"jobs": []}))
    conn, cfg = _world(tmp_path, offline_config, [
        ("Acme", "greenhouse", GH_ENDPOINT.format(key="acme"), profile)])

    run_id, report = _run(conn, cfg)

    assert wire.sent, "precondition: the adapter sent something"
    assert {r.headers["user-agent"] for r in wire.sent} == {IDENTITIES[profile]}
    poll = report["polls"][0]
    assert poll["outcome"] == "empty"
    stored = conn.execute("SELECT note FROM source_poll WHERE run_id=?",
                          (run_id,)).fetchone()[0]
    for where, text in (("source_poll.note", stored), ("the report", poll["note"])):
        assert text and f"'{profile}'" in text and IDENTITIES[profile] in text, where
    body = render.render_text(report)
    assert "NOTE    Acme (greenhouse)" in body
    assert IDENTITIES[profile] in body

    rebuilt = render.render_text(rebuild.report_for(conn, cfg, run_id))
    assert "NOTE    Acme (greenhouse)" in rebuilt
    assert IDENTITIES[profile] in rebuilt, "(j) the rebuilt digest says it too"


@pytest.mark.parametrize("profile", NON_DEFAULT)
def test_i_a_refused_poll_carries_the_refusal_and_the_identity(tmp_path,
                                                               offline_config, wire,
                                                               profile):
    """(i) On Workday, the platform actually refused: a 429 with no `Retry-After` is
    asked once and noted by `refused()`. Greenhouse raises without a note, so it could
    not show the two side by side. The FAILED line carries both, live and rebuilt."""
    wire.answer = staticmethod(lambda request: httpx.Response(429, text="blocked"))
    conn, cfg = _world(tmp_path, offline_config, [
        ("Acme", "workday", WD_ENDPOINT.format(key="acme"), profile)])

    run_id, report = _run(conn, cfg)

    assert len(wire.sent) == 1, "a 429 with no Retry-After is asked once"
    assert wire.sent[0].headers["user-agent"] == IDENTITIES[profile]
    poll = report["polls"][0]
    assert poll["outcome"] == "error"
    for body in (render.render_text(report),
                 render.render_text(rebuild.report_for(conn, cfg, run_id))):
        assert "FAILED  Acme (workday)" in body
        assert "HTTP 429" in body
        assert "refused with 429 and no Retry-After" in body
        assert IDENTITIES[profile] in body and f"'{profile}'" in body


def test_a_profile_does_not_leak_into_the_next_source(tmp_path, offline_config, wire):
    """Taken from plan A: the one real hazard of keeping the identity on the instance.

    Three sources in one run, in this order: a browser profile, none, the other
    browser profile. The middle one must go out as vedetta and leave no note; the
    third must carry its OWN profile and its own note - a note written "once" per
    process rather than per adapter would leave it silent."""
    wire.answer = staticmethod(lambda request: httpx.Response(200, json={"jobs": []}))
    conn, cfg = _world(tmp_path, offline_config, [
        ("Alpha", "greenhouse", GH_ENDPOINT.format(key="alpha"), "browser"),
        ("Beta", "greenhouse", GH_ENDPOINT.format(key="beta"), None),
        ("Gamma", "greenhouse", GH_ENDPOINT.format(key="gamma"), "browser-vedetta"),
    ])

    _run_id, report = _run(conn, cfg)

    def agents(key):
        return {r.headers["user-agent"] for r in wire.sent if f"/{key}/" in r.url.path}

    notes = {p["employer"]: p["note"] for p in report["polls"]}
    assert agents("alpha") == {IDENTITIES["browser"]}, "precondition: Alpha used it"
    assert agents("beta") == {USER_AGENT}
    assert notes["Beta"] is None, f"Beta was sent as vedetta and says nothing: {notes}"
    assert agents("gamma") == {IDENTITIES["browser-vedetta"]}
    assert notes["Gamma"] and "'browser-vedetta'" in notes["Gamma"]
    assert "'browser'" in notes["Alpha"]


# --- no profile changes how much is asked -----------------------------------------

SITEMAP = ("<urlset><url><loc>https://jobs.example.invalid/job/1</loc></url>"
           "<url><loc>https://jobs.example.invalid/job/2</loc></url></urlset>")


def _board(request: httpx.Request) -> httpx.Response:
    """One small board per platform: two postings each where the platform has a
    second request per posting, and every advert answering 404 - except the
    sitemap's two job pages, which carry a JobPosting: a sitemap whose every read
    page fails raises (plan step 5), and this test counts requests, not failures."""
    path = request.url.path
    if request.url.host == "jobs.example.invalid" and path.startswith("/job/"):
        return httpx.Response(200, text=(
            '<script type="application/ld+json">{"@type": "JobPosting", '
            '"title": "Cellar Hand"}</script>'))
    if request.method == "POST":
        return httpx.Response(200, json={"total": 2, "jobPostings": [
            {"title": "A", "externalPath": "/job/A"},
            {"title": "B", "externalPath": "/job/B"}]})
    if path.endswith("/robots.txt"):
        return httpx.Response(404)
    if path.endswith("/sitemap.xml"):
        return httpx.Response(200, text=SITEMAP)
    if path.endswith("/companies/acme/postings"):
        return httpx.Response(200, json={"totalFound": 2, "content": [
            {"id": "1", "name": "A"}, {"id": "2", "name": "B"}]})
    if path == "/api/pcsx/search":
        return httpx.Response(200, json={"status": 200, "data": {"count": 2,
                              "positions": [{"id": 1, "name": "A"},
                                            {"id": 2, "name": "B"}]}})
    if request.url.host == "boards.example.invalid":
        return httpx.Response(200, json={"jobs": []})
    return httpx.Response(404)


COUNTED = {
    # platform: (source, how many requests that board costs)
    "greenhouse": ({"identifier": "acme",
                    "endpoint": GH_ENDPOINT.format(key="acme")}, 1),
    # One request returns the whole board, as on Greenhouse.
    "ashby": ({"identifier": "acme",
               "endpoint": "https://boards.example.invalid/posting-api/job-board/acme"},
              1),
    # One listing page of two positions, then one detail each.
    "eightfold": ({"identifier": "acme", "domain": "acme.invalid"}, 3),
    "smartrecruiters": ({"identifier": "acme"}, 3),
    "workday": ({"identifier": "acme",
                 "endpoint": WD_ENDPOINT.format(key="acme")}, 3),
    "sitemap": ({"identifier": "jobs.example.invalid",
                 "endpoint": "https://jobs.example.invalid/sitemap.xml",
                 "job_url_pattern": "/job/"}, 4),
}


@pytest.mark.parametrize("platform", sorted(COUNTED))
def test_every_profile_sends_the_same_number_of_requests(platform, wire):
    """Taken from plan A. For the same answers, every profile costs the board the
    same requests: a profile that changed how much is fetched would change the
    cadence the operator agreed to, which no profile is allowed to do."""
    assert set(COUNTED) == set(run_mod.ADAPTERS), "a new adapter belongs here"
    wire.answer = staticmethod(_board)
    source, expected = COUNTED[platform]
    counts = {}
    for profile in sorted(IDENTITIES):
        before = len(wire.sent)
        run_mod.ADAPTERS[platform]().fetch({**source, "identify_as": profile},
                                           known_keys=set(), detail_budget=150)
        counts[profile] = len(wire.sent) - before
    assert counts == {profile: expected for profile in IDENTITIES}, counts


# --- (l): the sources page --------------------------------------------------------

WATCHLIST = """employers:
  - key: alpha
    display_name: Alpha Widgets
    sources:
      - platform: workday
        identifier: alpha
        endpoint: https://alpha.example.invalid/wday/cxs/alpha/site/jobs
        identify_as: browser
  - key: beta
    display_name: Beta Gadgets
    sources:
      - platform: greenhouse
        identifier: beta
"""


def test_l_the_sources_page_names_the_profile(tmp_path, monkeypatch, offline_config):
    """(l) The name only, flagged; the default shown plainly."""
    import importlib
    from pathlib import Path

    (Path(offline_config) / "watchlist.yaml").write_text(WATCHLIST, encoding="utf-8")
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    from vedetta.web import app as app_module
    importlib.reload(app_module)
    cfg = config_mod.load(tmp_path, offline_config)
    conn = db_mod.connect(cfg.db_path)
    config_mod.sync_watchlist(conn, cfg.watchlist)
    conn.close()
    application = app_module.create_app()
    application.config.update(TESTING=True)

    body = application.test_client().get("/sources").data.decode("utf-8")
    rows = {name: next(r for r in body.split("<tr>") if name in r)
            for name in ("Alpha Widgets", "Beta Gadgets")}
    assert "Identifies as" in body
    assert '<span class="tag warning">browser</span>' in rows["Alpha Widgets"]
    assert "vedetta" in rows["Beta Gadgets"]
    assert ">browser<" not in rows["Beta Gadgets"]
