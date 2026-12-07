"""D19: an open posting nobody has seen for many runs says so, and stays counted.

On 7 December 2026 the dashboard announced 8,668 open postings, and 733 of them no
run had returned for 24 or 38 runs. They are still open - nothing proves they closed
(ADR-0012) - so they stay in every total. What changes is that they are told apart:
a second figure beside the open count, a filter that isolates them, and a tag on each
one carrying the number of runs.

What these tests hold down:

* the edge of the threshold from both sides, and the direction of the subtraction;
* that the threshold is `run.SILENT_AFTER` itself, read where it lives, and not a
  copy of its value - checked by moving the constant and watching the rule follow;
* that a bare `Selection()` counts exactly what it counted before, unseen included;
* that the dashboard's open count still includes them, and that its second figure
  and the filter it links to agree;
* the number on each tag, compared as a whole element: "run 1" is inside "run 11",
  and a substring check of that shape has let a wrong number through before.

Every employer and title here is invented.
"""
from __future__ import annotations

import importlib
import re

import pytest

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import facets
from vedetta import run as run_mod

N = run_mod.SILENT_AFTER
CURRENT = 30          # the latest run on record in the fixture

# id, employer key, title, runs since last seen, workable, closed_run
POSTINGS = [
    (1, "alpha", "Fresh Engineer", 0, 1, None),
    (2, "alpha", "Edge Minus One", N - 1, 1, None),
    (3, "alpha", "Edge Exactly", N, 1, None),
    (4, "beta", "Long Quiet", N + 14, 1, None),
    (5, "beta", "Quiet Excluded", N + 1, 0, None),
    (6, "beta", "Closed Long Ago", N + 15, 1, CURRENT - N - 14),
]
OPEN = {1, 2, 3, 4, 5}
UNSEEN = {3, 4, 5}


def _precondition(condition: bool, message: str) -> None:
    """Not an assert, so a broken setup is never mistaken for a result."""
    if not condition:
        pytest.fail(f"precondition: {message}")


def _fill(connection) -> None:
    for run_id in range(1, CURRENT + 1):
        connection.execute(
            "INSERT INTO run (id, started_at, trigger) VALUES (?, 'now', 'test')",
            (run_id,))
    for key, name in (("alpha", "Alpha Labs"), ("beta", "Beta Works")):
        connection.execute(
            "INSERT OR IGNORE INTO employer (key, display_name) VALUES (?,?)", (key, name))
    for pid, key, title, ago, workable, closed in POSTINGS:
        emp = connection.execute(
            "SELECT id FROM employer WHERE key=?", (key,)).fetchone()[0]
        connection.execute(
            """INSERT INTO posting (id, employer_id, title, title_norm, location,
                    location_norm, first_seen_run, last_seen_run, closed_run, workable)
               VALUES (?,?,?,?,'Nowhere','nowhere',1,?,?,?)""",
            (pid, emp, title, title.lower(), CURRENT - ago, closed, workable))
    connection.commit()
    _precondition(N >= 2, "the edge cases need a threshold of at least 2")
    _precondition(
        CURRENT - (N + 15) >= 1, "every last_seen_run is a run that exists")


@pytest.fixture()
def conn(tmp_path):
    connection = db_mod.connect(tmp_path / "u.db")
    _fill(connection)
    yield connection
    connection.close()


def _unseen_ids(connection, **kwargs) -> set[int]:
    selection = facets.Selection(**{"scope": "all", "unseen": True, **kwargs})
    return {row["id"] for row in facets.page(connection, selection)}


# --- the rule ------------------------------------------------------------------------

def test_the_edge_of_the_threshold_from_both_sides(conn):
    """N runs is unseen, N-1 is not; a closed posting is never unseen, however old."""
    assert _unseen_ids(conn) == UNSEEN


def test_the_count_of_runs_is_the_latest_run_minus_the_last_sighting(conn):
    rows = {r["id"]: r for r in facets.page(conn, facets.Selection(scope="all",
                                                                   state="all"))}
    assert {pid: rows[pid]["runs_unseen"] for pid in rows} == {
        pid: ago for pid, _, _, ago, _, _ in POSTINGS}
    assert {pid for pid in rows if rows[pid]["unseen"]} == UNSEEN


@pytest.mark.parametrize("threshold,expected", [(3, {2, 3, 4, 5}), (N + 2, {4})])
def test_the_threshold_is_the_shared_constant_not_a_copy_of_it(conn, monkeypatch,
                                                                threshold, expected):
    """Move run.SILENT_AFTER and the rule must move with it, in both directions.

    A rule holding its own 10, or one that copied the value at import, would give
    the same answer at the shipped threshold and a different one here.
    """
    monkeypatch.setattr(run_mod, "SILENT_AFTER", threshold)
    assert _unseen_ids(conn) == expected


def test_a_run_that_failed_still_counts_as_a_run_nobody_saw_it_in(conn):
    """The clock is the latest run on record, whatever its state.

    Counting only finished runs would stop the clock through a stretch of crashed
    runs, and the postings nobody saw in them would never be told apart.
    """
    conn.execute("INSERT INTO run (id, started_at, trigger, state) "
                 "VALUES (?, 'now', 'test', 'failed')", (CURRENT + 1,))
    conn.commit()
    assert _unseen_ids(conn) == UNSEEN | {2}


def test_the_filter_narrows_with_the_other_facets(conn):
    assert _unseen_ids(conn, employer=["beta"]) == {4, 5}
    assert _unseen_ids(conn, scope="workable") == {3, 4}
    assert _unseen_ids(conn, state="closed") == set()


def test_the_option_is_counted_against_the_other_filters(conn):
    assert facets.options(conn, facets.Selection(scope="all"))["unseen"] == len(UNSEEN)
    assert facets.options(conn, facets.Selection(scope="all",
                                                 employer=["alpha"]))["unseen"] == 1


# --- nothing leaves a count ----------------------------------------------------------

def test_a_bare_selection_counts_exactly_as_before(conn):
    """The default view still counts every open posting, unseen or not."""
    by_hand = conn.execute(
        "SELECT sum(workable=1), sum(workable=0), count(*) FROM posting "
        "WHERE closed_run IS NULL").fetchone()
    _precondition(tuple(by_hand) == (4, 1, 5), "the fixture is what it says")
    assert facets.scope_counts(conn, facets.Selection()) == {
        "workable": 4, "excluded": 1, "all": 5}
    assert facets.total(conn, facets.Selection()) == 4
    assert facets.total(conn, facets.Selection(scope="all")) == len(OPEN)
    assert facets.Selection().unseen is False
    assert facets.Selection().active_count == 0
    assert "unseen" not in facets.Selection().as_params()


def test_the_filter_is_in_the_link_and_counted_as_active():
    sel = facets.Selection(unseen=True)
    assert sel.as_params()["unseen"] == "1"
    assert sel.active_count == 1

    class Args(dict):
        def getlist(self, key):
            return []

    assert facets.Selection.from_request(Args(unseen="1")).unseen is True
    assert facets.Selection.from_request(Args()).unseen is False
    assert facets.Selection.from_request(Args(unseen="0")).unseen is False


# --- the web pages -------------------------------------------------------------------

@pytest.fixture()
def client(tmp_path, monkeypatch, offline_config):
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    from vedetta.web import app as app_module
    importlib.reload(app_module)

    cfg = config_mod.load(tmp_path, offline_config)
    connection = db_mod.connect(cfg.db_path)
    _fill(connection)
    connection.close()

    application = app_module.create_app()
    application.config.update(TESTING=True)
    return application.test_client()


def _cards(body: str) -> dict[str, str]:
    """Each card's HTML, by its title."""
    cards = {}
    for chunk in body.split('<li class="card')[1:]:
        title = re.search(r'<h2 class="card-title">\s*(.*?)\s*</h2>', chunk, re.S)
        _precondition(title is not None, "every card has a title")
        cards[re.sub(r"<[^>]+>", "", title.group(1)).strip()] = chunk
    return cards


def _unseen_tags(card: str) -> list[str]:
    return re.findall(r'<span class="tag warning"[^>]*>Not seen[^<]*</span>', card)


def test_the_dashboard_keeps_the_total_and_adds_a_second_figure(client):
    body = client.get("/").data.decode("utf-8", "ignore")
    # The open count is every open posting, the unseen ones included.
    assert f'<div class="n">{len(OPEN)}</div><div class="k">open postings</div>' in body
    figure = re.findall(r'<a class="warning" href="([^"]+)">([^<]*)</a>', body)
    assert [text for _, text in figure] == [
        f"{len(UNSEEN)} not seen for {N} runs or more"]

    # The figure and the filter it links to count the same postings.
    listing = client.get(figure[0][0].replace("&amp;", "&")).data.decode("utf-8")
    assert f"Showing {len(UNSEEN)} of {len(UNSEEN)}, newest first." in listing
    assert set(_cards(listing)) == {"Edge Exactly", "Long Quiet", "Quiet Excluded"}


def test_each_unseen_posting_carries_its_own_number_of_runs(client):
    body = client.get("/postings?scope=all&state=all").data.decode("utf-8")
    tags = {title: _unseen_tags(card) for title, card in _cards(body).items()}
    hint = "A count of runs, not a diagnosis."

    def tag(ago):
        return (f'<span class="tag warning" title="Last seen in run {CURRENT - ago}. '
                f'{hint}">Not seen for {ago} runs</span>')

    assert tags == {
        "Fresh Engineer": [],
        "Edge Minus One": [],
        "Edge Exactly": [tag(N)],
        "Long Quiet": [tag(N + 14)],
        "Quiet Excluded": [tag(N + 1)],
        "Closed Long Ago": [],
    }


def _toggle_href(body: str) -> str:
    """The href of the "Last seen" option itself, not of any other link on the page.

    Sliced out of that one `<details>` block first. Matching on the option's label
    instead looks safer and is not: every facet option carries `class="opt"`, so a
    lazy `.*?` reaching forward to the label happily starts at an employer's link
    three facets earlier. It did, while this test was being written - it returned
    `...&unseen=1&employer=beta`. A page full of near-identical links is read by
    cutting it down first, never by a pattern that may slide.
    """
    start = body.index("<summary>Last seen</summary>")
    block = body[start:body.index("</details>", start)]
    found = re.findall(r'<a href="([^"]*)"', block)
    assert len(found) == 1, f"expected one link in the Last seen facet, got {found}"
    return found[0]


def test_the_search_box_keeps_the_filter(client):
    body = client.get("/postings?scope=all&unseen=1").data.decode("utf-8")
    assert '<input type="hidden" name="unseen" value="1">' in body
    assert f"Showing {len(UNSEEN)} of {len(UNSEEN)}, newest first." in body
    # And a bare list shows everything open, the unseen ones with their tag.
    bare = client.get("/postings?scope=all").data.decode("utf-8")
    assert f"Showing {len(OPEN)} of {len(OPEN)}, newest first." in bare
    assert '<input type="hidden" name="unseen"' not in bare

    # The option is a toggle, so it must be able to turn itself OFF. Without this
    # the only way back out is "Clear all", which drops every other facet too - and
    # a reader who cannot leave a narrowing is a reader who loses postings. Found by
    # a mutation that stayed green: no test read this link.
    assert "unseen=1" not in _toggle_href(body), "chosen, it must switch off"
    assert "unseen=1" in _toggle_href(bare), "unchosen, it must switch on"
