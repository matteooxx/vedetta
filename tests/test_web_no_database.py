"""No reader of the web interface creates the database, and no write is lost (D36).

`db.connect` makes the directory, creates the file, migrates and runs the schema, and
every route of the interface opened its connection through it, so every page view
created the database: an unmounted volume, with `/health` red and saying "missing or
empty", went green as soon as somebody opened a page to see why. Now a reader gets an
empty database in memory and a writer is refused before any connection exists.

The witness is the file system: after each request the database file **and its
directory** must still be absent. For the writing routes it is the write function
itself, replaced by a recorder that must not have been called.
"""
from __future__ import annotations

import importlib
import sqlite3
import time
from pathlib import Path

import pytest

import form_token

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import run as run_mod


# Paths of the databases that exist as an empty (0-byte) file in this test, as a
# half-mounted volume shows them. `_absent` reads it to know what "untouched" means.
_EMPTY_FILE_CASES: set = set()


@pytest.fixture(params=["absent", "empty-file"])
def no_database(request, tmp_path, monkeypatch, offline_config):
    """A client on a root where there is no usable database, in two shapes: the file
    absent (nothing was ever made), and present with 0 bytes (a half-mounted volume).

    Returns the client, the database path that must stay absent, and the app module
    (reloaded, so it reads the patched environment) for the tests that patch through
    it.
    """
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    from vedetta.web import app as app_module
    importlib.reload(app_module)

    database = Path(config_mod.load(tmp_path, offline_config).db_path)
    if request.param == "empty-file":
        database.parent.mkdir(parents=True)
        database.write_bytes(b"")
        _EMPTY_FILE_CASES.add(database)
        request.addfinalizer(lambda: _EMPTY_FILE_CASES.discard(database))
        assert database.stat().st_size == 0
    else:
        assert not database.exists() and not database.parent.exists(), (
            "this test is about there being no database")

    application = app_module.create_app()
    application.config.update(TESTING=True)
    return application.test_client(), database, app_module


def _make_the_database(database: Path, offline_config: str):
    """The control: the database an installation has after `vedetta init`."""
    cfg = config_mod.load(database.parent.parent, offline_config)
    conn = db_mod.connect(cfg.db_path)
    config_mod.sync_watchlist(conn, cfg.watchlist)
    return conn


def _absent(database: Path, what: str):
    """Nothing was created or changed. For the absent case: no file, no directory. For
    the empty-file case: the file is still there with 0 bytes and is the only thing in
    its directory (so no run.lock, no journal, no outbox)."""
    if database in _EMPTY_FILE_CASES:
        assert database.exists(), f"{what} removed the empty database file"
        assert database.stat().st_size == 0, f"{what} wrote into the empty database file"
        assert [p.name for p in database.parent.iterdir()] == [database.name], (
            f"{what} created something beside the empty database file: "
            f"{sorted(p.name for p in database.parent.iterdir())}")
        return
    assert not database.exists(), f"{what} created the database"
    assert not database.parent.exists(), f"{what} created the database's directory"


# Every GET page of the interface, and what it answers with nothing to read. `/runs/1`
# is a 404 because there is no run 1 - the same answer it gives on a database that
# exists - and `/health` is a 503 because the database really is missing: the alert
# this guard exists to keep lit.
GET_PAGES = {
    "/": 200,
    "/postings": 200,
    "/postings?scope=all&state=all": 200,
    "/sources": 200,
    "/insights": 200,
    "/insights?weeks=4": 200,
    "/runs/1": 404,
    "/config/profile": 200,
    "/config/rules": 200,
    "/config/watchlist": 200,
    "/config/settings": 200,
    "/config/profile/prompt.txt": 200,
    "/health": 503,
    # The optional AI review's page, a plain 404 while it is off - and it is off
    # here, with no review.yaml (ADR-0018, A7).
    "/ai-review": 404,
}


def test_no_page_of_the_interface_creates_the_database(no_database):
    """**A reader may never create what it reads.**

    The file assertion comes first in each iteration on purpose: the creation is the
    defect and the status code only its symptom. Then the sequence that decided it:
    the probe is red, a human opens every page to see why, and the probe stays red.
    """
    client, database, _ = no_database
    for path, expected in GET_PAGES.items():
        response = client.get(path)
        _absent(database, f"GET {path}")
        assert response.status_code == expected, (path, response.status_code)
        assert b"Traceback" not in response.data, path

    # The pages answer rather than error: each renders empty, with the notice that
    # says why, and the dashboard renders all its tiles from the empty database.
    from vedetta.web.app import NO_DATABASE_FLASH
    for path in ("/", "/postings", "/sources", "/insights"):
        body = client.get(path).data.decode("utf-8", "ignore")
        assert NO_DATABASE_FLASH in body, (path, body[:400])
    dashboard = client.get("/").data.decode("utf-8", "ignore")
    assert "open postings" in dashboard and "employers" in dashboard
    assert "not seen for" in dashboard
    postings = client.get("/postings").data.decode("utf-8", "ignore")
    assert 'id="posting-' not in postings, "a posting was listed out of nothing"

    import json
    payload = json.loads(client.get("/health").data)
    _absent(database, "opening every page")
    assert payload["ok"] is False, payload
    assert payload["reason"] == "missing or empty", payload


def test_every_get_route_of_the_app_is_in_get_pages(no_database):
    """**A new GET route must be put under the guard.**

    The routes are read from the app's `url_map`, and each GET rule (the static files
    aside) must be matched by at least one path of GET_PAGES, matched through the map
    itself so `/runs/<int:run_id>` is covered by `/runs/1`. A route added without a line
    in GET_PAGES fails here instead of silently creating the database one day.
    """
    _, _, app_module = no_database
    url_map = app_module.create_app().url_map
    adapter = url_map.bind("localhost")

    covered = set()
    for path in GET_PAGES:
        try:
            rule, _ = adapter.match(path.split("?")[0], method="GET", return_rule=True)
        except Exception:  # NotFound or MethodNotAllowed: a path of no route
            continue
        covered.add(rule.rule)

    get_rules = {rule.rule for rule in url_map.iter_rules()
                 if rule.endpoint != "static" and "GET" in (rule.methods or ())}
    assert get_rules, "no GET rule found: the test would pass on nothing"
    missing = sorted(get_rules - covered)
    assert not missing, f"GET routes with no path in GET_PAGES: {missing}"


def test_the_posts_that_write_nothing_stay_readers_and_create_nothing(
        no_database, offline_config):
    """Sample and Check are POSTs that write nothing, so they are readers: they answer
    as they would on an empty database, and they create nothing either."""
    client, database, _ = no_database
    # No source 1 in an empty database: the same 404 an unknown source gets.
    response = form_token.post(client, "/sources/1/sample")
    _absent(database, "POST /sources/1/sample")
    assert response.status_code == 404

    text = (Path(offline_config) / "profile.example.yaml").read_text(encoding="utf-8")
    response = form_token.post(client, "/config/profile", data={"action": "check", "text": text})
    _absent(database, "the Check button")
    assert response.status_code == 200
    assert b"What this would do" in response.data
    assert b"Your change was not saved" not in response.data


def test_the_running_banner_creates_nothing_and_still_shows_a_run(no_database,
                                                                   offline_config):
    """The banner runs on every rendered template, including the pages that open no
    connection of their own - the configuration editor is one - so it is measured on
    such a page, where nothing else could have created the file."""
    client, database, _ = no_database
    body = client.get("/config/profile").data.decode("utf-8", "ignore")
    _absent(database, "the running banner")
    assert "A run is in progress" not in body

    # The control: with a database and a run in progress, the banner is still there,
    # so the guard did not buy its silence by switching the banner off.
    conn = _make_the_database(database, offline_config)
    run_id = run_mod.start_run(conn, "manual", False)
    conn.close()
    body = client.get("/config/profile").data.decode("utf-8", "ignore")
    assert "A run is in progress" in body
    assert f"/runs/{run_id}" in body


# Every route that changes something in the database, with a form it would accept on
# a database that exists. `/run` is not here: it creates the database on purpose.
WRITING_POSTS = [
    ("/postings/1/triage", {"state": "interested"}),
    ("/postings/1/triage", {"state": "clear"}),
    ("/relabel", {}),
]


def test_a_write_is_refused_rather_than_lost_when_there_is_no_database(
        no_database, monkeypatch, offline_config):
    """**A decision that disappears is worse than a warning that disappears.**

    Into an empty database in memory a triage would be accepted, discarded with it,
    and reported as done. The witness is the write itself: each function a writing
    route would call is a recorder, and none may have been called. The message is
    checked after the recorder, because a refusal that reads well and wrote anyway
    would pass on the message alone.
    """
    client, database, app_module = no_database
    calls = []
    monkeypatch.setattr(app_module.triage_mod, "set_stage",
                        lambda *a, **k: calls.append("triage.set_stage"))
    monkeypatch.setattr(app_module.triage_mod, "clear",
                        lambda *a, **k: calls.append("triage.clear"))

    def relabel(*a, **k):
        calls.append("run.relabel")
        return {"postings": 0, "workable": 0, "excluded": 0, "without_text": 0,
                "to_excluded": 0, "to_workable": 0}
    monkeypatch.setattr(app_module.run_mod, "relabel", relabel)

    for path, form in WRITING_POSTS:
        response = form_token.post(client, path, data=form, follow_redirects=True)
        assert calls == [], f"POST {path} {form} went ahead with the write: {calls}"
        _absent(database, f"POST {path}")
        assert response.status_code == 200, (path, response.status_code)
        body = response.data.decode("utf-8", "ignore")
        assert "Your change was not saved" in body, (path, body[:400])
        assert "refused rather than accepted" in body, (path, body[:400])

    # The control: the same POSTs on a database that exists do write, so the refusal
    # above is the missing database and not a form these routes reject anyway.
    _make_the_database(database, offline_config).close()
    for path, form in WRITING_POSTS:
        response = form_token.post(client, path, data=form, follow_redirects=True)
        assert b"Your change was not saved" not in response.data, path
    assert calls == ["triage.set_stage", "triage.clear", "run.relabel"], calls


def test_a_run_still_creates_the_database_on_a_new_installation(no_database):
    """`POST /run` is the one route that creates the database, on purpose: a run
    initialises a new installation. Through the reading guard its watchlist would be
    synced into a throwaway and the run would find no sources; through the writing
    one it would be refused."""
    client, database, _ = no_database
    response = form_token.post(client, "/run")
    assert response.status_code == 302
    assert "/runs/" in response.headers["Location"], response.headers["Location"]
    assert database.exists(), "a first run did not create the database"

    run_id = int(response.headers["Location"].rstrip("/").split("/")[-1])
    conn = sqlite3.connect(str(database))
    try:
        deadline = time.time() + 30
        state = None
        while time.time() < deadline:
            state = conn.execute("SELECT state FROM run WHERE id=?",
                                 (run_id,)).fetchone()[0]
            if state != "running":
                break
            time.sleep(0.1)
        assert state == "finished", state
        employers = [r[0] for r in conn.execute("SELECT key FROM employer")]
    finally:
        conn.close()
    assert employers == ["example-corp"], (
        "the run's watchlist was not synced into the database it created")
