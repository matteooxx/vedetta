"""Tests for the sitemap adapter's parsing, with no network involved.

The location flattening is the part worth pinning down: schema.org nests the address,
sometimes as a list, and this adapter has to produce the same flat string the other
adapters give so that one location parser serves all of them.
"""
from __future__ import annotations

from vedetta.adapters.sitemap import _location_of, _plain
from vedetta.places import extract


def test_single_nested_address_is_flattened():
    item = {"jobLocation": {"address": {"addressLocality": "Dublin",
                                        "addressCountry": "Ireland"}}}
    assert _location_of(item) == "Dublin, Ireland"


def test_several_locations_are_joined_the_way_other_adapters_write_them():
    item = {"jobLocation": [
        {"address": {"addressLocality": "Dublin", "addressCountry": "Ireland"}},
        {"address": {"addressLocality": "Krakow", "addressCountry": "Poland"}},
    ]}
    assert _location_of(item) == "Dublin, Ireland; Krakow, Poland"


def test_country_given_as_an_object_is_read():
    item = {"jobLocation": {"address": {"addressLocality": "Paris",
                                        "addressCountry": {"name": "France"}}}}
    assert _location_of(item) == "Paris, France"


def test_telecommute_with_no_address_becomes_remote():
    assert _location_of({"jobLocationType": "TELECOMMUTE"}) == "Remote"


def test_telecommute_alongside_an_address_keeps_both():
    item = {"jobLocationType": "TELECOMMUTE",
            "jobLocation": {"address": {"addressCountry": "Germany"}}}
    assert _location_of(item) == "Germany; Remote"


def test_duplicate_locations_are_collapsed():
    item = {"jobLocation": [
        {"address": {"addressCountry": "Spain"}},
        {"address": {"addressCountry": "Spain"}},
    ]}
    assert _location_of(item) == "Spain"


def test_missing_location_is_none_rather_than_a_guess():
    assert _location_of({}) is None


def test_the_flattened_form_feeds_the_normal_place_parser():
    """One location parser, not two: whatever this produces must be readable by the
    places module that every other adapter's output goes through."""
    item = {"jobLocation": [
        {"address": {"addressLocality": "Dublin", "addressCountry": "Ireland"}},
        {"address": {"addressLocality": "Krakow", "addressCountry": "Poland"}},
    ]}
    places, remote, _ = extract(_location_of(item))
    assert places == ["Dublin", "Ireland", "Krakow", "Poland"]
    assert remote is False


def test_description_html_is_flattened_for_the_rule_engine():
    html = "<p>Fluent <b>French</b> is&nbsp;required.</p>"
    assert _plain(html) == "Fluent French is required."


# --- fetch, on a stand-in client ---------------------------------------------

class _Resp:
    def __init__(self, text="", status=200):
        self.text = text
        self.status_code = status


class _SitemapClient:
    def __init__(self):
        self.pages = []
        base = "https://jobs.example.com"
        self.listing = (
            "<urlset>"
            + "".join(f"<url><loc>{base}/jobs/{n}</loc></url>" for n in (1, 2, 3))
            + "</urlset>")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url):
        if url.endswith("/robots.txt"):
            return _Resp(status=404)
        if url.endswith("/sitemap.xml"):
            return _Resp(self.listing)
        self.pages.append(url)
        n = url.rsplit("/", 1)[1]
        doc = ('{"@type": "JobPosting", "title": "Role %s", "description": '
               '"<p>Advert %s</p>", "jobLocation": {"address": '
               '{"addressLocality": "Dublin", "addressCountry": "Ireland"}}}' % (n, n))
        return _Resp(f'<script type="application/ld+json">{doc}</script>')


def test_sitemap_past_the_detail_budget_a_posting_is_left_out_and_declared(monkeypatch):
    from vedetta.adapters import sitemap
    monkeypatch.setattr(sitemap, "POLITE_DELAY", 0)
    adapter = sitemap.SitemapAdapter()
    client = _SitemapClient()
    monkeypatch.setattr(adapter, "client", lambda: client)
    source = {"identifier": "jobs.example.com",
              "endpoint": "https://jobs.example.com/sitemap.xml",
              "job_url_pattern": r"/jobs/\d+$"}
    items = adapter.fetch(source, known_keys=set(), detail_budget=1)
    assert [i.platform_key for i in items] == ["https://jobs.example.com/jobs/1"]
    assert "Advert 1" in items[0].text
    assert client.pages == ["https://jobs.example.com/jobs/1"]
    assert len(adapter.notes) == 1, adapter.notes
    note = adapter.notes[0]
    assert note.startswith("2 adverts were not read and not recorded on this poll")
    assert "detail budget of 1" in note
    assert "https://jobs.example.com/jobs/2" in note
    assert "https://jobs.example.com/jobs/3" in note
    assert adapter.incomplete is True, "a deferral sets incomplete"


# --- matched pages that were read and gave no posting (plan step 5) ---------------
#
# They used to vanish without a word, on three paths: unreachable, a status other than
# 200, and a 200 with no schema.org JobPosting. Now: one counted note, never
# `incomplete`, and a raise when pages were read and nothing at all comes back.
# Invented host; every page's behaviour is chosen per test.

import httpx  # noqa: E402
import pytest  # noqa: E402

from vedetta.adapters import sitemap as sitemap_mod  # noqa: E402
from vedetta.adapters.base import AdapterError  # noqa: E402

HOST = "https://bottega.invalid"
SOURCE = {"identifier": "bottega.invalid", "endpoint": f"{HOST}/sitemap.xml",
          "job_url_pattern": r"/job/"}


def _page(n):
    return f"{HOST}/job/{n}"


def _posting_html(n):
    doc = ('{"@type": "JobPosting", "title": "Cellar Hand %s", "description": '
           '"<p>Keeps cask %s turning</p>", "jobLocation": {"address": '
           '{"addressLocality": "Nowhere", "addressCountry": "Zz"}}}' % (n, n))
    return f'<script type="application/ld+json">{doc}</script>'


class _Board:
    """A sitemap listing `pages`, each answering as told: "ok" (a JobPosting),
    "bare" (200, no JobPosting), "down" (the connection fails), or an int status."""

    def __init__(self, pages, listing=None):
        self.pages = pages
        # The order the sitemap lists them in, repeats allowed; by default each once.
        self.listing = list(listing) if listing is not None else list(pages)
        self.read: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url):
        if url.endswith("/robots.txt"):
            return _Resp(status=404)
        if url.endswith("/sitemap.xml"):
            return _Resp("<urlset>" + "".join(
                f"<url><loc>{_page(n)}</loc></url>" for n in self.listing)
                + "</urlset>")
        self.read.append(url)
        n = url.rsplit("/", 1)[1]
        how = self.pages[n]
        if how == "down":
            raise httpx.ConnectError("stand-in: connection refused")
        if how == "bare":
            return _Resp("<html><p>An advert with no structured data</p></html>")
        if how == "ok":
            return _Resp(_posting_html(n))
        return _Resp("gone", status=how)


def _fetch(monkeypatch, pages, known=(), budget=None, listing=None):
    monkeypatch.setattr(sitemap_mod, "POLITE_DELAY", 0)
    adapter = sitemap_mod.SitemapAdapter()
    board = _Board(pages, listing)
    monkeypatch.setattr(adapter, "client", lambda: board)
    items = adapter.fetch(dict(SOURCE), known_keys={_page(n) for n in known},
                          detail_budget=budget)
    return adapter, items, board


def test_a_page_without_a_jobposting_adds_one_counted_note_and_changes_no_item(
        monkeypatch):
    _, expected, _ = _fetch(monkeypatch, {"1": "ok", "3": "ok"})
    adapter, items, _ = _fetch(monkeypatch, {"1": "ok", "2": "bare", "3": "ok"})
    assert items == expected
    assert adapter.notes == [
        "1 job page matched job_url_pattern but was not recorded - 1 answered "
        "without a schema.org JobPosting, 0 with an error status, 0 could not be "
        f"reached - and is asked again next poll: {_page(2)}"], adapter.notes


def test_an_error_status_and_a_transport_error_are_counted_in_the_same_note(
        monkeypatch):
    adapter, items, _ = _fetch(monkeypatch, {"1": "ok", "2": 410, "3": "down",
                                             "4": "bare", "5": 503})
    assert [i.platform_key for i in items] == [_page(1)]
    assert adapter.notes == [
        "4 job pages matched job_url_pattern but were not recorded - 1 answered "
        "without a schema.org JobPosting, 2 with an error status, 1 could not be "
        f"reached - and are asked again next poll: {_page(2)}, {_page(3)} and 2 more"
    ], adapter.notes


def test_two_unread_pages_make_one_note_not_two(monkeypatch):
    adapter, _, _ = _fetch(monkeypatch, {"1": "ok", "2": 404, "3": "bare"})
    assert len(adapter.notes) == 1, adapter.notes
    assert adapter.notes[0].startswith("2 job pages matched job_url_pattern")


def test_unread_pages_never_make_the_listing_incomplete(monkeypatch):
    """A page that is gone is not a short listing: closures must keep working."""
    adapter, _, _ = _fetch(monkeypatch, {"1": "ok", "2": 410, "3": "down",
                                         "4": "bare"})
    assert adapter.notes, "precondition: pages were dropped"
    assert adapter.incomplete is False


def test_pages_read_and_nothing_returned_is_a_failure_not_an_empty_board(
        monkeypatch):
    with pytest.raises(AdapterError) as raised:
        _fetch(monkeypatch, {"1": 410, "2": "bare", "3": "down"})
    assert str(raised.value) == (
        "3 job pages matching job_url_pattern were read and not one gave a posting, "
        "and no posting already recorded was listed - 1 answered without a "
        "schema.org JobPosting, 1 with an error status, 1 could not be reached. A "
        "sitemap has no valid empty answer: this is the site no longer serving the "
        "pages this source reads, not an employer with no openings")


def test_unread_pages_beside_re_sightings_are_ok_with_the_note(monkeypatch):
    """Shape (c): nothing new read gave a posting, but the known postings are all
    listed. Not a failure - a note, and the re-sightings keep the poll `ok`."""
    adapter, items, board = _fetch(
        monkeypatch, {"1": "ok", "2": "ok", "3": "bare", "4": "bare"}, known=("1", "2"))
    assert [i.resighting for i in items] == [True, True]
    assert board.read == [_page(3), _page(4)], "known pages are not read"
    assert len(adapter.notes) == 1
    assert adapter.notes[0].startswith("2 job pages matched job_url_pattern but were "
                                       "not recorded - 2 answered without")
    assert adapter.incomplete is False


def test_pages_left_for_later_by_the_budget_are_not_counted_as_unread(monkeypatch):
    adapter, items, board = _fetch(
        monkeypatch, {"1": "ok", "2": 410, "3": "ok", "4": "ok"}, known=("1",),
        budget=1)
    assert board.read == [_page(2)]
    assert [i.platform_key for i in items] == [_page(1)]
    unread = [n for n in adapter.notes if "matched job_url_pattern" in n]
    assert unread == [
        "1 job page matched job_url_pattern but was not recorded - 0 answered "
        "without a schema.org JobPosting, 1 with an error status, 0 could not be "
        f"reached - and is asked again next poll: {_page(2)}"], adapter.notes
    deferred = [n for n in adapter.notes if "detail budget" in n]
    assert len(deferred) == 1 and deferred[0].startswith("2 adverts were not read")


def test_a_page_listed_twice_and_failing_twice_is_one_unread_page(monkeypatch):
    """The note counts distinct pages. The items are NOT deduplicated: a page listed
    twice that does give a posting still gives it twice, as it always has."""
    adapter, items, board = _fetch(monkeypatch, {"1": "ok", "2": 410},
                                   listing=["1", "2", "1", "2"])
    assert board.read == [_page(1), _page(2), _page(1), _page(2)]
    assert [i.platform_key for i in items] == [_page(1), _page(1)]
    assert adapter.notes == [
        "1 job page matched job_url_pattern but was not recorded - 0 answered "
        "without a schema.org JobPosting, 1 with an error status, 0 could not be "
        f"reached - and is asked again next poll: {_page(2)}"], adapter.notes


def test_a_page_listed_twice_counts_once_in_the_failure_too(monkeypatch):
    with pytest.raises(AdapterError) as raised:
        _fetch(monkeypatch, {"2": 410}, listing=["2", "2"])
    assert str(raised.value).startswith(
        "1 job page matching job_url_pattern was read and not one gave a posting, "
        "and no posting already recorded was listed - 0 answered without a "
        "schema.org JobPosting, 1 with an error status, 0 could not be reached."), (
        str(raised.value))


def test_every_page_deferred_and_nothing_known_is_short_not_a_failure(monkeypatch):
    """`and spent`: pages left for a later poll by the budget were not read, so
    nothing says they fail - no error, the deferral said, and `incomplete` set by
    it. (The runner reads `incomplete` before `empty`, so it would record `partial`;
    a budget of 0 is not one a run uses.)"""
    adapter, items, board = _fetch(monkeypatch, {"1": "ok", "2": 410}, budget=0)
    assert items == []
    assert board.read == []
    assert len(adapter.notes) == 1, adapter.notes
    assert adapter.notes[0].startswith("2 adverts were not read and not recorded")
    assert adapter.incomplete is True


def test_shape_b_fourteen_gone_and_one_bare_beside_new_and_known(monkeypatch):
    """Shape (b) of the measured captures, at its real counts: 3 new, 745 known,
    14 pages answering 410 and 1 answering 200 with no posting."""
    pages = {}
    pages.update({f"k{i}": "ok" for i in range(745)})
    pages.update({f"n{i}": "ok" for i in range(3)})
    pages.update({f"g{i}": 410 for i in range(14)})
    pages["bare"] = "bare"
    adapter, items, _ = _fetch(monkeypatch, pages,
                               known=tuple(f"k{i}" for i in range(745)))
    assert sum(i.resighting for i in items) == 745
    assert sum(not i.resighting for i in items) == 3
    assert adapter.notes == [
        "15 job pages matched job_url_pattern but were not recorded - 1 answered "
        "without a schema.org JobPosting, 14 with an error status, 0 could not be "
        f"reached - and are asked again next poll: {_page('g0')}, {_page('g1')} "
        "and 13 more"], adapter.notes
    assert adapter.incomplete is False


# --- through the runner and the digest ---------------------------------------------


def _runner_world(tmp_path, offline_config, monkeypatch, boards):
    """One verified sitemap source whose client answers from `boards`, one board
    per run, in order."""
    from vedetta import config as config_mod
    from vedetta import db as db_mod
    from vedetta import run as run_mod

    monkeypatch.setattr(sitemap_mod, "POLITE_DELAY", 0)
    queue = list(boards)
    standin = type("_SitemapOffline", (sitemap_mod.SitemapAdapter,),
                   {"client": lambda self: _Board(queue[0])})
    monkeypatch.setitem(run_mod.ADAPTERS, "sitemap", standin)
    conn = db_mod.connect(tmp_path / "s.db")
    conn.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                 "VALUES (1, 'bottega', 'Bottega', 'private', 1)")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, endpoint, "
                 "job_url_pattern, enabled, verified_on) VALUES (1, 1, 'sitemap', "
                 "'bottega.invalid', ?, '/job/', 1, '2026-01-01')",
                 (SOURCE["endpoint"],))
    conn.commit()
    cfg = config_mod.load(tmp_path, offline_config)

    def run():
        run_id = run_mod.start_run(conn, "test", False)
        report = run_mod.execute_in(conn, cfg, run_id)
        queue.pop(0)
        return report

    return conn, run


def test_through_the_digest_unread_pages_beside_known_ones_are_a_note(
        tmp_path, offline_config, monkeypatch):
    from vedetta.digest import render

    conn, run = _runner_world(tmp_path, offline_config, monkeypatch, [
        {"1": "ok"},
        {"1": "ok", "2": 410},
    ])
    run()
    report = run()
    [poll] = report["polls"]
    assert poll["outcome"] == "ok", poll
    body = render.render_text(report)
    lines = body.splitlines()
    at = lines.index("  NOTE    Bottega (sitemap)")
    assert lines[at + 1].strip().startswith(
        "1 job page matched job_url_pattern but was not recorded"), lines[at:at + 2]
    assert "FAILED" not in body and "EMPTY" not in body
    conn.close()


def test_through_the_digest_pages_read_and_nothing_returned_is_failed(
        tmp_path, offline_config, monkeypatch):
    from vedetta.digest import render

    conn, run = _runner_world(tmp_path, offline_config, monkeypatch, [
        {"1": 410, "2": "bare"},
    ])
    report = run()
    [poll] = report["polls"]
    assert poll["outcome"] == "error", (
        f"a sitemap whose read pages all failed was {poll['outcome']!r}")
    body = render.render_text(report)
    lines = body.splitlines()
    at = lines.index("  FAILED  Bottega (sitemap)")
    assert "were read and not one gave a posting" in lines[at + 1], lines[at:at + 3]
    assert "EMPTY" not in body
    conn.close()


# --- dead pages and the detail budget (D26, D27) -----------------------------------


def _gone(n):
    return {f"g{i}": 410 for i in range(n)}


def test_more_unrecordable_pages_than_the_budget_is_short_on_every_poll(
        tmp_path, offline_config, monkeypatch):
    """A dead page is never recorded, so it is read again every poll and spends the
    budget every poll. With more of them than the budget, the pages past it are
    deferred on every poll: the poll is `partial` every day, with the same count,
    and nothing of the employer closes - accepted by the operator on 2026-12-08 as
    the visible signal that job_url_pattern matches pages that are not postings."""
    from vedetta.digest import render

    seed = {"1": "ok", "2": "ok", **_gone(160)}
    later = {"1": "ok", **_gone(160)}                  # Cellar Hand 2 really closed
    conn, run = _runner_world(tmp_path, offline_config, monkeypatch,
                              [seed, later, later])
    first = run()
    assert first["polls"][0]["outcome"] == "ok", "seeding reads every page: no budget"
    for _ in range(2):
        report = run()
        [poll] = report["polls"]
        assert poll["outcome"] == "partial", poll
        assert "10 adverts were not read and not recorded on this poll" in poll["note"]
        assert "Nothing of this employer was closed on this poll" in poll["note"]
        assert "160 job pages matched job_url_pattern" not in poll["note"], (
            "150 read and 10 deferred, not 160 read")
        assert report["closed"] == 0
        assert "  SHORT   Bottega (sitemap)" in render.render_text(report).splitlines()
    assert conn.execute("SELECT count(*) FROM posting WHERE closed_run IS NOT NULL"
                        ).fetchone()[0] == 0
    conn.close()


def test_dead_pages_within_the_budget_are_a_note_and_closures_go_on(
        tmp_path, offline_config, monkeypatch):
    """The measured shape: a handful of dead pages (14 on the largest source). They
    are read, counted in the unread note, never deferred: the poll is `ok` and a
    posting no longer listed closes on that run."""
    conn, run = _runner_world(tmp_path, offline_config, monkeypatch, [
        {"1": "ok", "2": "ok"},
        {"1": "ok", **_gone(14)},
    ])
    run()
    report = run()
    [poll] = report["polls"]
    assert poll["outcome"] == "ok", poll
    assert poll["note"].startswith("14 job pages matched job_url_pattern"), poll["note"]
    assert "not read and not recorded on this poll" not in poll["note"]
    assert report["closed"] == 1
    conn.close()
