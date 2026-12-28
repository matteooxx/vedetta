"""`first_run`: the postings a given run saw first, as a permanent filter.

`posting.first_seen_run` is the run that first returned a posting. Until now the only
way to a run's new postings was the digest of that day; this selection makes them
reachable at any time from the postings page (`/postings?first_run=N`), from the run
page (`/runs/N`) and from the read API (`postings --first_run N`), under the same
scope, state and facets as every other selection.

What these tests hold down:

* the selection is exactly the postings first seen in that run: the run before and
  the run after are not in it, closed ones appear only where `state` allows, and a
  closed run number is not mistaken for a first-seen one;
* the value survives every link built from `as_params` and the search form, and
  counts as one active filter (run 0 included: it exists as a value, it just matches
  nothing);
* the API takes a JSON integer or digits only, refuses a boolean, a negative number
  and any other text, and always echoes an integer, or null when unset;
* the web page ignores a value that is not made only of ASCII digits and never
  answers 500;
* the run page links to the selection, the postings page names it, and the cap of 200
  is said when it is reached.

Every employer and title here is invented.
"""
from __future__ import annotations

import importlib
import re

import pytest

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import facets
from vedetta.api import core, reads

RUNS = range(1, 7)

# id, employer key, title, first_seen_run, workable, closed_run
POSTINGS = [
    (1, "alpha", "Lantern Keeper", 2, 1, None),
    (2, "alpha", "Harbour Pilot", 3, 1, None),
    (3, "beta", "Salt Miller", 3, 0, None),
    (4, "beta", "Tide Reader", 3, 1, 5),
    (5, "alpha", "Kite Mender", 4, 1, None),
    (6, "beta", "Rope Maker", 2, 1, None),
]
BULK_RUN = 6          # the run that saw more than the page cap, in the big fixture
BULK = 205


def _precondition(condition: bool, message: str) -> None:
    """Not an assert, so a broken setup is never mistaken for a result."""
    if not condition:
        pytest.fail(f"precondition: {message}")


def _fill(connection, bulk: int = 0) -> None:
    for run_id in RUNS:
        connection.execute(
            "INSERT INTO run (id, started_at, trigger) VALUES (?, 'now', 'test')",
            (run_id,))
    for key, name in (("alpha", "Alpha Labs"), ("beta", "Beta Works")):
        connection.execute(
            "INSERT OR IGNORE INTO employer (key, display_name) VALUES (?,?)", (key, name))
    rows = list(POSTINGS)
    rows += [(100 + n, "alpha", f"Bulk Posting Number {n:03d}", BULK_RUN, 1, None)
             for n in range(bulk)]
    for pid, key, title, first, workable, closed in rows:
        emp = connection.execute(
            "SELECT id FROM employer WHERE key=?", (key,)).fetchone()[0]
        connection.execute(
            """INSERT INTO posting (id, employer_id, title, title_norm, location,
                    location_norm, first_seen_run, last_seen_run, closed_run, workable)
               VALUES (?,?,?,?,'Nowhere','nowhere',?,?,?,?)""",
            (pid, emp, title, title.lower(), first, first, closed, workable))
    connection.commit()
    _precondition(any(c is not None and c != f for _, _, _, f, _, c in POSTINGS),
                  "one posting is closed in a run other than the one that saw it first")
    # The run before and the run after the one under test both hold postings.
    _precondition({2, 3, 4} <= {f for _, _, _, f, _, _ in POSTINGS},
                  "runs 2, 3 and 4 each saw a posting first")


@pytest.fixture()
def conn(tmp_path):
    connection = db_mod.connect(tmp_path / "f.db")
    _fill(connection)
    yield connection
    connection.close()


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "api.db"
    connection = db_mod.connect(path)
    _fill(connection)
    connection.close()
    return path


def _ids(connection, **kwargs) -> set[int]:
    return {row["id"] for row in facets.page(connection, facets.Selection(**kwargs))}


class Args(dict):
    """The little of werkzeug's `MultiDict` that `from_request` reads."""

    def getlist(self, key):
        return [self[key]] if key in self else []


# --- 1. the selection ----------------------------------------------------------------

def test_the_selection_is_exactly_the_postings_first_seen_in_that_run(conn):
    assert _ids(conn, scope="all", state="all", first_run=3) == {2, 3, 4}
    assert _ids(conn, scope="all", state="all", first_run=2) == {1, 6}
    assert _ids(conn, scope="all", state="all", first_run=4) == {5}
    assert _ids(conn, scope="all", state="all", first_run=1) == set()


def test_scope_and_state_still_apply_inside_the_selection(conn):
    assert _ids(conn, scope="all", state="open", first_run=3) == {2, 3}
    assert _ids(conn, scope="all", state="closed", first_run=3) == {4}
    assert _ids(conn, scope="workable", state="open", first_run=3) == {2}
    assert _ids(conn, scope="excluded", state="all", first_run=3) == {3}
    assert _ids(conn, scope="all", state="all", first_run=3, employer=["beta"]) == {3, 4}


def test_a_run_that_closed_a_posting_is_not_the_run_that_saw_it_first(conn):
    """Posting 4 was closed in run 5 and first seen in run 3: only run 3 selects it."""
    assert _ids(conn, scope="all", state="all", first_run=5) == set()


def test_the_count_beside_the_list_follows_the_selection(conn):
    selection = facets.Selection(scope="all", state="all", first_run=3)
    assert facets.total(conn, selection) == 3
    assert facets.scope_counts(conn, selection)["all"] == 3


def test_the_filter_combines_with_unseen(conn):
    """A late run makes every open posting unseen for 10 runs or more (the threshold),
    so the two filters meet on the open postings first seen in run 3."""
    conn.execute("INSERT INTO run (id, started_at, trigger) VALUES (20, 'now', 'test')")
    conn.commit()
    both = _ids(conn, scope="all", state="all", first_run=3, unseen=True)
    only_run = _ids(conn, scope="all", state="all", first_run=3)
    only_unseen = _ids(conn, scope="all", state="all", unseen=True)
    assert both == only_run & only_unseen == {2, 3}
    assert facets.total(conn, facets.Selection(
        scope="all", state="all", first_run=3, unseen=True)) == len(both)


def test_run_zero_is_a_choice_that_matches_nothing(conn):
    assert _ids(conn, scope="all", state="all", first_run=0) == set()


# --- 2 and 3. the parameter, the links, the count -------------------------------------

def test_from_request_reads_the_parameter_and_as_params_keeps_it():
    selection = facets.Selection.from_request(Args(first_run="3"))
    assert selection.first_run == 3
    assert facets.Selection.from_request(Args()).first_run is None
    assert selection.as_params()["first_run"] == "3"
    assert selection.toggled("employer", "alpha")["first_run"] == "3"
    assert "first_run" not in facets.Selection().as_params()
    assert facets.Selection(first_run=0).as_params()["first_run"] == "0"
    other = facets.Selection(first_run=3, employer=["alpha"])
    assert other.as_params()["first_run"] == "3"
    assert other.toggled("place", "nowhere")["first_run"] == "3"


def test_the_filter_counts_as_one_active_filter():
    assert facets.Selection().active_count == 0
    assert facets.Selection(first_run=3).active_count == 1
    assert facets.Selection(first_run=0).active_count == 1
    assert facets.Selection(first_run=3, q="x", unseen=True).active_count == 3


@pytest.mark.parametrize("text", ["x", "1x", "x1", "", " 3", "3 ", "-1", "+3", "1.5",
                                  pytest.param("\u0663", id="arabic-indic-three"), pytest.param("\u00b2", id="superscript-two"), "9" * 19, "9" * 40])
def test_a_value_that_is_not_only_ascii_digits_is_no_selection(text):
    assert facets.Selection.from_request(Args(first_run=text)).first_run is None


# --- 4. the API -----------------------------------------------------------------------

def _api(db_path, **selection):
    return reads.postings(db_path, selection={"scope": "all", "state": "all",
                                              **selection})


@pytest.mark.parametrize("given", [3, "3", "03"], ids=repr)
def test_the_api_takes_an_integer_and_the_digits_the_command_line_passes(db_path, given):
    answer = _api(db_path, first_run=given)
    assert answer["selection"]["first_run"] == 3
    assert type(answer["selection"]["first_run"]) is int
    assert {p["id"] for p in answer["postings"]} == {2, 3, 4}
    assert answer["total"] == 3


@pytest.mark.parametrize("given", [0, "0"], ids=repr)
def test_the_api_takes_run_zero_and_selects_nothing(db_path, given):
    answer = _api(db_path, first_run=given)
    assert answer["selection"]["first_run"] == 0
    assert answer["postings"] == [] and answer["total"] == 0


def test_the_api_echoes_null_when_the_field_is_not_given(db_path):
    assert _api(db_path)["selection"]["first_run"] is None
    assert reads.postings(db_path)["selection"]["first_run"] is None


@pytest.mark.parametrize("given", [True, False, -1, "-1", "x", "1x", 1.5, "1.5", "",
                                   " 3", pytest.param("\u0663", id="arabic-indic-three"), pytest.param("\u00b2", id="superscript-two"), None, [3], {"n": 3},
                                   10 ** 18, "9" * 40], ids=repr)
def test_the_api_refuses_anything_else(db_path, given):
    with pytest.raises(core.ApiError) as raised:
        _api(db_path, first_run=given)
    assert raised.value.code == "bad_request"
    assert "first_run" in str(raised.value)


# --- 5. the golden echo ----------------------------------------------------------------

def test_the_selection_fields_end_with_first_run():
    assert reads.SELECTION_FIELDS[-1] == "first_run"


# --- 6 and 7. the web pages -------------------------------------------------------------

def _make_client(tmp_path, monkeypatch, offline_config, bulk: int):
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    from vedetta.web import app as app_module
    importlib.reload(app_module)

    cfg = config_mod.load(tmp_path, offline_config)
    connection = db_mod.connect(cfg.db_path)
    _fill(connection, bulk)
    connection.close()

    application = app_module.create_app()
    # An error answers 500 instead of propagating into the test.
    application.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
    return application.test_client()


@pytest.fixture()
def client(tmp_path, monkeypatch, offline_config):
    return _make_client(tmp_path, monkeypatch, offline_config, 0)


@pytest.fixture()
def big_client(tmp_path, monkeypatch, offline_config):
    return _make_client(tmp_path, monkeypatch, offline_config, BULK)


def _body(client, url: str) -> str:
    response = client.get(url)
    assert response.status_code == 200, url
    return response.data.decode("utf-8")


def _titles(body: str) -> set[str]:
    found = set()
    for chunk in body.split('<li class="card')[1:]:
        title = re.search(r'<h2 class="card-title">\s*(.*?)\s*</h2>', chunk, re.S)
        _precondition(title is not None, "every card has a title")
        found.add(re.sub(r"<[^>]+>", "", title.group(1)).strip())
    return found


def test_the_page_lists_the_selection_and_names_it(client):
    body = _body(client, "/postings?scope=all&state=all&first_run=3")
    assert _titles(body) == {"Harbour Pilot", "Salt Miller", "Tide Reader"}
    assert "First seen in run 3" in body
    assert "First seen in run 4" not in body
    other = _body(client, "/postings?scope=all&state=all&first_run=4")
    assert _titles(other) == {"Kite Mender"}
    assert "First seen in run 4" in other
    assert "First seen in run 3" not in other
    plain = _body(client, "/postings?scope=all&state=all")
    assert "First seen in run" not in plain
    assert len(_titles(plain)) == len(POSTINGS)


def test_the_facet_link_takes_the_filter_away(client):
    body = _body(client, "/postings?scope=all&state=all&first_run=3")
    link = re.search(r'<a href="([^"]*)"\s+class="opt on">\s*<span class="box"[^>]*>'
                     r'[^<]*</span>\s*<span class="opt-label">First seen in run 3',
                     body)
    assert link, "the facet is a link"
    assert "first_run" not in link.group(1)
    assert len(_titles(_body(client, link.group(1).replace("&amp;", "&")))) == 6


def test_every_facet_link_and_the_search_form_keep_the_filter(client):
    body = _body(client, "/postings?scope=all&state=all&first_run=3")
    employer_links = re.findall(r'href="([^"]*employer=[^"]*)"', body)
    _precondition(len(employer_links) >= 2, "the page offers employer facet links")
    assert all("first_run=3" in link for link in employer_links), employer_links
    form = re.search(r'<form method="get" class="field">(.*?)</form>', body, re.S)
    assert form is not None
    assert re.search(r'<input type="hidden" name="first_run" value="3">', form.group(1))
    assert "first_run" not in _body(client, "/postings?scope=all")


def test_the_filter_survives_when_another_facet_is_already_set(client):
    body = _body(client, "/postings?scope=all&state=all&employer=alpha&first_run=3")
    employer_links = re.findall(r'href="([^"]*employer=[^"]*)"', body)
    _precondition(len(employer_links) >= 1, "the page offers employer facet links")
    # Only the link that takes the filter away may lack it.
    lacking = [link for link in employer_links if "first_run=3" not in link]
    assert len(lacking) == 1, lacking
    form = re.search(r'<form method="get" class="field">(.*?)</form>', body, re.S)
    assert form is not None
    assert re.search(r'<input type="hidden" name="first_run" value="3">', form.group(1))
    assert "First seen in run 3" in body


def test_run_zero_on_the_page_is_a_choice_that_lists_nothing(client):
    body = _body(client, "/postings?scope=all&state=all&first_run=0")
    assert _titles(body) == set()
    assert "First seen in run 0" in body
    form = re.search(r'<form method="get" class="field">(.*?)</form>', body, re.S)
    assert form is not None
    assert '<input type="hidden" name="first_run" value="0">' in form.group(1)


def test_the_run_page_links_to_the_postings_that_run_saw_first(client):
    body = _body(client, "/runs/3")
    link = re.search(r'<a href="([^"]*first_run=3[^"]*)">Postings this run saw first</a>',
                     body)
    assert link, "the run page has the link"
    assert "all of them" not in body.lower()
    listed = _titles(_body(client, link.group(1).replace("&amp;", "&")))
    assert listed == {"Harbour Pilot", "Salt Miller", "Tide Reader"}


def test_the_cap_of_200_is_said_when_it_is_reached(big_client):
    body = _body(big_client, f"/postings?scope=all&state=all&first_run={BULK_RUN}")
    assert len(_titles(body)) == 200
    assert f"Showing 200 of {BULK}, newest first (capped at 200)." in body
    few = _body(big_client, "/postings?scope=all&state=all&first_run=3")
    assert "Showing 3 of 3, newest first." in few
    assert "(capped at 200)" not in few


@pytest.mark.parametrize("value", ["x", "1x", "", "-1", "1.5", "%CC%A3", "%C2%B2",
                                   "%D9%A3", "9" * 19, "9" * 40])
def test_a_value_that_is_not_digits_is_ignored_and_never_a_500(client, value):
    body = _body(client, f"/postings?scope=all&state=all&first_run={value}")
    assert "First seen in run" not in body
    assert len(_titles(body)) == len(POSTINGS)


def test_the_run_number_check_is_strict_about_what_a_digit_is(client):
    """Arabic-indic three is a digit to `str.isdigit()` and to `int()`; it is not one
    of 0-9, so the page treats it as no selection rather than as run 3."""
    body = _body(client, "/postings?scope=all&state=all&first_run=%D9%A3")
    assert "First seen in run" not in body
    assert len(_titles(body)) == len(POSTINGS)
