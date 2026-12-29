"""The optional AI review's page, its buttons, and the places it touches the rest of
the interface: the navigation link, the dashboard line, the Configuration tab and the
entry point's worker.

Four things are deliberate about how these tests are written.

* **No model is ever called and no socket is ever opened.** Every review in these
  fixtures is written by the real `worker.review_one` through its `send` seam, so the
  rows carry a real `asked` snapshot, real marks and a real `uncut_hash` - nothing
  here is a hand-forged row that the page could read in a way the worker never
  writes.
* **The guarantee tests assert their own control first.** The subprocess test asserts
  the blocker is in force before it asserts anything about the pages, and the
  in-process one asserts `import vedetta.review` really raises: a test of "it works
  with the review broken" passes perfectly when the review is not broken.
* **Membership is asserted by section, not by a string in the page.** Every group
  prints into `<section id="group-...">` and every posting into
  `<li class="card" id="posting-N">`, so "an unreviewed posting is never shown as not
  recommended" is asked of the not-recommended section rather than of the whole body,
  where it would be true by accident.
* **Off is measured, not read** (ADR-0018, A7). With no `review.yaml`, or a disabled
  one, every piece of the review is a plain 404 that opens nothing, writes nothing,
  creates nothing and - with no file - imports nothing, and the pages around it are
  the same bytes either way.
"""
from __future__ import annotations

import builtins
import contextlib
import hashlib
import html
import importlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import form_token

from vedetta.web import health as health_mod
from vedetta.web import review_page as page_mod

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import facets
from vedetta import triage as triage_mod
from vedetta.review import prompt, providers, store, worker

ROOT = Path(__file__).resolve().parent.parent

# In the past, like the worker's own tests: nothing here may depend on the time of
# day the suite runs.
NOW = "2026-06-15T10:00:00+00:00"
ORIGIN = "first-sight"

TEXT = ("This is a fully remote role on the platform team. We welcome people who are "
        "early in their career and want to learn.")
OTHER_TEXT = ("This role is on site five days a week and asks for fifteen years of "
              "experience in a language that is nineteen years old.")

# `remote` carries no `must` on purpose: the two tests that turn on the bar need a
# verified `not_met` that is **not** a must, because a must against is refused
# whatever the bar is and would hide the thing being measured.
CRITERIA = [
    {"id": "remote", "weight": 3, "ask": "Is the work remote?"},
    {"id": "level", "weight": 2, "must": True,
     "ask": "Is it open to someone with my experience?"},
]
BRIEF = "Platform work, remote, no on-call."

# Shaped like real titles rather than like a fixture's: `C++`, `C#`, an en dash and
# an ampersand are in real adverts, and all four are percent-encoded in every link
# the page builds. See `visible` and the percentage test.
TRICKY_TITLE = "Senior C++ / C# Engineer – platform & tooling"


def at(**delta) -> str:
    return (datetime.fromisoformat(NOW) + timedelta(**delta)).isoformat(
        timespec="seconds")


def review_doc(**over) -> dict:
    doc = {
        "enabled": True,
        "provider": {"dialect": "ollama", "url": "http://127.0.0.1:11434",
                     "model": "a-model", "hosted": False, "context_tokens": 8192,
                     "max_output_tokens": 900, "timeout_seconds": 600, "extra": {}},
        "limits": {"daily": 40, "max_advert_chars": 4000},
        "brief": BRIEF,
        "criteria": [dict(criterion) for criterion in CRITERIA],
        "recommend_at": 40,
    }
    doc.update(over)
    return doc


def answer(text, **over) -> providers.Answer:
    fields = {"text": text, "stopped": "stop", "cut_off": False, "capped": False,
              "status": 200, "seconds": 1.25, "model_reported": "a-model:tag",
              "prompt_tokens": 101, "output_tokens": 42}
    fields.update(over)
    return providers.Answer(**fields)


MET = {"remote": {"mark": "met", "quote": "fully remote role", "why": "it says so"},
       "level": {"mark": "met", "quote": "early in their career",
                 "why": "it welcomes people early in their career"}}

# A verified `not_met` on the criterion that is not a `must`: score 40, ceiling 40.
# Recommended at a bar of 40 and not recommended at 90, which is what the
# recomputed-from-the-snapshot test turns on.
AGAINST = {"remote": {"mark": "not_met", "quote": "on site five days a week",
                      "why": "it is on site"},
           "level": {"mark": "met", "quote": "fifteen years of experience",
                     "why": "it asks for more than I have, but it is stated"}}


# A verified `not_met` on the criterion that **is** a `must`: refused whatever the
# bar is, which is what "not recommended" has to mean for the two group tests.
REFUSED = {"remote": {"mark": "met", "quote": "on site five days a week",
                      "why": "it states where the work is"},
           "level": {"mark": "not_met", "quote": "fifteen years of experience",
                     "why": "it asks for more than I have"}}


# Two `met` marks whose quotations are **in neither** `TEXT` nor `OTHER_TEXT`, so the
# parser finds neither in the bytes the model was sent: both are valued as a silence,
# `verified` is false on both, and `verdict.recommended` is still true because it does
# not look at the score at all. The review this page has to make visible from a
# distance: a recommendation in which nothing was checked.
UNCHECKED = {"remote": {"mark": "met", "quote": "a sentence that is in no advert here",
                        "why": "I am sure it is remote"},
             "level": {"mark": "met", "quote": "another sentence that is nowhere",
                       "why": "it reads as open to anybody"}}


def sender(marks=None, text=None):
    """A `send` seam that answers with these marks, and records nothing it need not."""
    def send(provider, request, *, ids=()):
        if text is not None:
            return answer(text)
        return answer(json.dumps({"reference": request.reference,
                                  "marks": marks or MET}))
    return send


class Page:
    """A root, a configuration, a database, the review's connection and a client."""

    def __init__(self, root, config_dir, cfg, conn, review_conn, client, app_module):
        self.root = root
        self.config_dir = Path(config_dir)
        self.cfg = cfg
        self.conn = conn
        self.review_conn = review_conn
        self.client = client
        self.app_module = app_module
        self.loaded = None

    # --- the configuration ---
    def review_yaml(self, doc=None, *, raw=None, **over):
        path = self.config_dir / "review.yaml"
        if raw is not None:
            path.write_text(raw, encoding="utf-8")
        else:
            path.write_text(yaml.safe_dump(review_doc(**over) if doc is None
                                           else doc), encoding="utf-8")
        from vedetta.review import settings as settings_mod
        self.loaded = settings_mod.load(self.config_dir)
        return self.loaded

    def drop_review_yaml(self):
        (self.config_dir / "review.yaml").unlink()
        from vedetta.review import settings as settings_mod
        self.loaded = settings_mod.load(self.config_dir)
        return self.loaded

    # --- the postings ---
    def posting(self, pid, *, text=TEXT, first_seen_run=6, workable=1, closed=None,
                title=None, location="Dublin, Ireland"):
        title = title or f"Engineer {pid}"
        self.conn.execute(
            """INSERT INTO posting (id, employer_id, title, title_norm, location,
                    location_norm, first_seen_run, last_seen_run, workable,
                    closed_run, published_at)
               VALUES (?,1,?,?,?,?,?,?,?,?,?)""",
            (pid, title, title.lower(), location, location.lower(), first_seen_run,
             first_seen_run, workable, closed, at(days=-3)))
        if text is not None:
            self.conn.execute(
                "INSERT INTO posting_text (posting_id, text, origin, stored_at) "
                "VALUES (?,?,?,?)", (pid, text, ORIGIN, NOW))
        self.conn.commit()
        return pid

    def retext(self, pid, text):
        self.conn.execute("UPDATE posting_text SET text = ? WHERE posting_id = ?",
                          (text, pid))
        self.conn.commit()

    def close_posting(self, pid, run=6):
        self.conn.execute("UPDATE posting SET closed_run = ? WHERE id = ?",
                          (run, pid))
        self.conn.commit()

    def triage(self, pid, state):
        triage_mod.set_stage(self.conn, pid, state, None)
        self.conn.commit()

    # --- the reviews, written by the real worker through its send seam ---
    def review(self, pid, marks=None, *, text=None, trigger="reader", expect="ok"):
        outcome = worker.review_one(self.review_conn, pid, cfg=self.cfg,
                                    loaded=self.loaded, trigger=trigger,
                                    now=(lambda: NOW), send=sender(marks, text))
        assert outcome == expect, f"posting {pid}: expected {expect}, got {outcome}"
        return outcome

    def retire(self, pid):
        """Three failures of the posting since its latest `ok` row, written by the
        worker: the posting is retired (ADR-0018, A2)."""
        for _ in range(store.MAX_ATTEMPTS):
            self.review(pid, text="this is not a review at all", expect="unreadable")

    def rows(self):
        return [dict(row) for row in
                self.review_conn.execute("SELECT * FROM ai_review ORDER BY id")]

    def witness(self) -> dict:
        """One row count per table in the database, whatever the tables are.

        Enumerated from `sqlite_master` rather than listed here, so a table added by
        a later migration is watched without anybody remembering to add it: the
        guarantee is that **nothing** is written, not that four named tables are not.
        """
        names = [row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {name: self.conn.execute(f"SELECT count(*) FROM \"{name}\"").fetchone()[0]
                for name in names}

    def get(self, path="/ai-review"):
        response = self.client.get(path)
        assert response.status_code == 200, f"{path} -> {response.status_code}"
        return response.data.decode("utf-8", "ignore")

    def stored_ok_row(self, pid, *, asked, marks, text=TEXT,
                      location="Dublin, Ireland", title=None):
        """An `ok` row written through `store`'s own three writers, with the `asked`
        snapshot and the marks given as they are.

        The way to get a row whose arithmetic cannot be recomputed - a row an older
        build wrote, or one whose criteria moved under it - without forging anything:
        a finished row cannot be UPDATEd at all (the `ai_review_never_rewritten`
        trigger refuses it on every connection), so the only honest route is to write
        it as the worker does, with `request`, `start` and `finish`.

        `uncut_hash` is computed with `prompt`'s own public pair, the way
        `store._uncut_hash` does it, so the row really is a review of the words
        stored now and lands in the page's reviewed branch.
        """
        digest = prompt.block_hash(prompt.uncut_block(
            title or f"Engineer {pid}", location, text, ORIGIN))
        review_id = store.request(self.review_conn, pid, "reader", now=NOW)
        store.start(self.review_conn, review_id,
                    {"uncut_hash": digest, "model": "a-model",
                     "endpoint_host": "127.0.0.1", "prompt_version": 1,
                     "input_basis": "full-text", "text_chars": len(text),
                     "sent_chars": len(text)}, now=NOW)
        store.finish(self.review_conn, review_id, "ok",
                     {"asked": json.dumps(asked), "marks": json.dumps(marks)},
                     now=NOW)
        return review_id


@pytest.fixture()
def page(tmp_path, monkeypatch, offline_config):
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    from vedetta.web import app as app_module
    importlib.reload(app_module)

    cfg = config_mod.load(tmp_path, offline_config)
    conn = db_mod.connect(cfg.db_path)
    conn.execute("INSERT INTO employer (id, key, display_name) "
                 "VALUES (1,'alpha','Alpha')")
    for run_id in range(1, 7):
        conn.execute(
            "INSERT INTO run (id, started_at, finished_at, trigger, state) "
            "VALUES (?,?,?,'cron','finished')", (run_id, at(hours=-2), at(hours=-1)))
    conn.commit()
    review_conn = store.connect(cfg.db_path)
    store.state_set(review_conn, worker.BASELINE_KEY, 5, now=NOW)

    # No worker thread, unless a test says otherwise: the suite starts none, and the
    # page reads the one the entry point would have handed over.
    monkeypatch.setattr(page_mod, "_worker", None)

    application = app_module.create_app()
    application.config.update(TESTING=True)
    place = Page(tmp_path, offline_config, cfg, conn, review_conn,
                 application.test_client(), app_module)
    place.review_yaml()
    assert not place.loaded.problems, place.loaded.problems
    try:
        yield place
    finally:
        conn.close()
        review_conn.close()


# ---- reading the rendered page ---------------------------------------------------

def section(body, key) -> str:
    """One group's own HTML, from its `<section id="group-KEY">` to the next section.

    Membership is asked of this and never of the whole page: "an unreviewed posting is
    never shown as not recommended" is true of any page that happens not to mention
    it, which is not what the guarantee says.
    """
    start = body.index(f'<section id="group-{key}">')
    rest = body[start + 1:]
    end = rest.find('<section id="group-')
    return rest if end < 0 else rest[:end]


def card(body, posting_id) -> str:
    """One posting's own HTML, from its own `id="posting-N"` to the next one.

    Deliberately anchored on the id rather than on the `<li>`, so that a link to a
    card from the disagreement list above is sliced the same way and a test cannot
    read the next posting's score as this one's.
    """
    start = body.index(f'id="posting-{posting_id}"')
    rest = body[start + 1:]
    end = rest.find('id="posting-')
    return rest if end < 0 else rest[:end]


def listed(body) -> list[int]:
    return [int(found) for found in re.findall(r'<li class="card" id="posting-(\d+)"',
                                               body)]


def flashes(body) -> str:
    """Just the flashed messages, so that a failure prints them and not the stylesheet."""
    return " ".join(re.sub(r"<[^>]+>", " ", found) for found in
                    re.findall(r'<div class="flash [^"]*">(.*?)</div>', body,
                               re.S))


def nav(body) -> str:
    start = body.index('<nav aria-label="Sections">')
    return body[start:body.index("</nav>", start)]


def main(body) -> str:
    return body[body.index('<main id="main">'):body.index("</main>")]


def segmented(body) -> str:
    """The configuration page's tab strip, and nothing else on the page."""
    start = body.index('<div class="segmented"')
    return body[start:body.index("</div>", start)]


def flat(fragment) -> str:
    """One fragment's visible words on one line, entities resolved.

    Needed because the template wraps its sentences and Jinja escapes the quotes in
    an exception's message: `criterion 'level' has no mark` arrives as
    `criterion &#39;level&#39; has no mark` split across two lines, and an assertion
    on the raw HTML would be a test of where the line breaks fall.
    """
    return re.sub(r"\s+", " ",
                  html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def review_line(body) -> str:
    """The dashboard's one review line, as a reader sees it, and nothing else.

    Scoped to that paragraph on purpose: the dashboard's own tiles say "awaiting
    confirmation", so a "no counts" assertion over the whole page catches the word
    `waiting` in a tile that has nothing to do with the review.
    """
    for para in re.findall(r"<p\b[^>]*>(.*?)</p>", body, re.S):
        if 'href="/ai-review"' in para:
            return re.sub(r"\s+", " ",
                          html.unescape(re.sub(r"<[^>]+>", " ", para))).strip()
    return ""


def visible(body) -> str:
    """The words a reader actually sees inside `<main>`: no tags, no attributes, no
    script or style, entities resolved.

    **The percentage guard is asked of this and never of the HTML**, and that is a
    correction rather than a convenience. Rendered against a copy of the real
    database, the HTML inside `<main>` holds 69 `%` characters and not one of them is
    a percentage: they are URL-encoding in `href`s - `%2B` for the `+` in a C++
    title, `%E2%80%93` for an en dash, `%23` for a C#, `%26` for an ampersand. A test
    that forbids the character instead of the claim passes only while every advert is
    plain ASCII and fails on the first real one, which teaches whoever meets it to
    loosen the guard. Over the visible text, "no `%` at all" is a true statement and
    stays one.
    """
    inside = main(body)
    inside = re.sub(r"<(script|style)\b.*?</\1>", " ", inside, flags=re.S | re.I)
    inside = re.sub(r"<!--.*?-->", " ", inside, flags=re.S)
    inside = re.sub(r"<[^>]+>", " ", inside)
    return re.sub(r"\s+", " ", html.unescape(inside))


@contextlib.contextmanager
def review_unimportable(monkeypatch):
    """`vedetta.review` made unimportable in this process, the way a missing
    dependency or a half-deployed image would make it.

    The blocker is asserted to be in force by the caller before anything else is
    asserted: every one of these tests passes trivially against a working review
    package, so the control is the test.
    """
    class Block:
        def find_spec(self, name, path=None, target=None):
            if name == "vedetta.review" or name.startswith("vedetta.review."):
                raise ImportError("vedetta.review is deliberately unimportable")
            return None

    for name in [name for name in list(sys.modules)
                 if name == "vedetta.review" or name.startswith("vedetta.review.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [Block()] + list(sys.meta_path))
    with pytest.raises(ImportError):
        importlib.import_module("vedetta.review.settings")
    yield



# ---- it answers, and the accounting line balances -----------------------------

def test_the_page_answers_with_no_reviews_at_all_and_the_line_balances(page):
    """The page an operator sees the day they enable the feature: no reviews,
    nothing spent, and an accounting line that adds up to the postings page's own
    number."""
    for pid in (1, 2, 3):
        page.posting(pid)
    assert page.rows() == []
    before = page.witness()

    body = page.get()
    # Reading the page writes nothing at all - not a label, not a triage row, not an
    # `ai_review` row. The two buttons are the only writes this page has, and a
    # verdict written into `label` is the one mutation that would make the postings
    # list quietly depend on the model.
    assert page.witness() == before
    flat = re.sub(r"\s+", " ", body)
    assert "<strong>3</strong> open workable postings" in flat
    assert ("= 0 reviewed + 3 not reviewed yet + 0 tried and failed + 0 reviewed "
            "before the text changed." in flat)
    assert "do not add up" not in body
    assert facets.total(page.conn, facets.Selection()) == 3
    assert listed(body) == [3, 2, 1], "p.id DESC within the group"


# ---- every posting exactly once, and no cap -----------------------------------

def test_every_open_workable_posting_appears_exactly_once_and_nothing_is_capped(page):
    """251 is past `facets.page`'s cap of 200 on purpose: a `LIMIT 200` on
    this page would leave the suite green on any smaller fixture.

    A closed posting and an unworkable one are also there, because "exactly once"
    has to mean the population and not merely "no duplicates"."""
    for pid in range(1, 252):
        page.posting(pid)
    page.posting(900, workable=0)
    page.posting(901, closed=6)
    # Three of the groups are non-empty, so "exactly once" is counted across the
    # page and not down one list.
    page.review(1, MET)
    for _ in range(store.MAX_ATTEMPTS):
        page.review(3, text="this is not a review at all", expect="unreadable")

    body = page.get()
    found = listed(body)
    total = facets.total(page.conn, facets.Selection())
    assert total == 251 > 200, total
    assert len(found) == total, f"{len(found)} listed, {total} workable and open"
    assert len(set(found)) == len(found), "a posting is listed twice"
    assert set(found) == set(range(1, 252))
    assert 900 not in found and 901 not in found
    assert "do not add up" not in body


# ---- never shown as not recommended -------------------------------------------

def test_an_unreviewed_and_a_failed_posting_are_never_not_recommended(page):
    """Guarantee G5. The groups come from the population's own partition,
    so the absence of a score can never read as a judgement."""
    page.posting(1)                      # never asked
    page.posting(2, text=OTHER_TEXT)     # three failures: out of attempts
    page.posting(3, text=OTHER_TEXT)     # really not recommended
    for _ in range(store.MAX_ATTEMPTS):
        page.review(2, text="this is not a review at all", expect="unreadable")
    page.review(3, REFUSED)

    body = page.get()
    against = section(body, "not-recommended")
    assert listed(against) == [3], listed(against)
    assert listed(section(body, "waiting")) == [1]
    assert listed(section(body, "failed")) == [2]
    assert "carry no score and are not an opinion about the job" in \
        re.sub(r"\s+", " ", section(body, "failed"))


# ---- no score without its marks -----------------------------------------------

def test_a_score_is_never_rendered_without_its_marks(page):
    """Every card that shows a score shows the arithmetic behind it: each
    criterion, its weight, the model's mark and the advert's own words."""
    page.posting(1)
    page.posting(2, text=OTHER_TEXT)
    page.review(1, MET)
    page.review(2, REFUSED)
    before = page.witness()

    body = page.get()
    # Rendering two real verdicts writes nothing. The witness belongs here and not
    # only on the empty page: a verdict written into `label` - the one mutation that
    # would make the postings list quietly depend on the model - has no verdict to
    # write when there are no reviews, and the empty page's witness stayed green
    # against exactly that mutation.
    assert page.witness() == before
    scored = [pid for pid in listed(body)
              if 'class="tag info">score' in card(body, pid)]
    assert sorted(scored) == [1, 2], scored
    for pid in scored:
        one = card(body, pid)
        assert "The arithmetic, mark by mark" in one
        for criterion in CRITERIA:
            assert criterion["id"] in one, (criterion["id"], pid)
        assert "quote checked" in one
    assert "fully remote role" in card(body, 1)
    assert "on site five days a week" in card(body, 2)
    # The ceiling beside the score, with its own arithmetic, for both.
    assert 'class="tag info">ceiling' in card(body, 1)
    assert "score = 100 ×" in card(body, 1)
    assert "ceiling = 100 ×" in card(body, 1)


# ---- recomputed from the snapshot, not from the live file ---------------------

def test_the_score_is_recomputed_from_the_stored_snapshot_not_the_live_file(page):
    """The first of the two things that decide correctness.

    The review is stored with a bar of 40 and a verified `not_met` on the criterion
    that is not a `must`: score 40, ceiling 40, recommended. The live file is then
    edited to a bar of 90, which would turn exactly this review into "not
    recommended" if the page read the configuration instead of the row.
    """
    page.posting(1, text=OTHER_TEXT)
    page.review(1, AGAINST)
    stored = json.loads(page.rows()[0]["asked"])
    assert stored["recommend_at"] == 40

    page.review_yaml(recommend_at=90)
    assert page.loaded.doc["recommend_at"] == 90

    body = page.get()
    assert listed(section(body, "recommended")) == [1], "the stored verdict moved"
    assert listed(section(body, "not-recommended")) == []
    one = card(body, 1)
    assert "bar 40" in one
    assert "bar 90" not in body, "the live file's bar reached the page"
    assert "score 40" in one and "ceiling 40" in one


# ---- the stale tag ------------------------------------------------------------

def test_a_posting_whose_text_changed_shows_the_stale_tag_and_not_a_plain_review(page):
    """The second thing that decides correctness.

    `store.current` returns nothing for this posting, because the words it was
    reviewed on are not the words stored now. `store.latest_ok` returns the review -
    and it may only ever be shown with the reason it may no longer hold.
    """
    page.posting(1)
    page.review(1, MET)
    assert store.current(page.review_conn, 1) is not None
    page.retext(1, OTHER_TEXT)
    assert store.current(page.review_conn, 1) is None
    assert store.latest_ok(page.review_conn, 1) is not None

    body = page.get()
    assert listed(section(body, "stale")) == [1]
    assert listed(section(body, "recommended")) == []
    assert listed(section(body, "not-recommended")) == []
    assert "stale: the text changed since this review" in card(body, 1)


# ---- current is not latest_ok, measured where they differ --------------------

def test_the_card_shows_the_review_of_the_words_stored_now(page):
    """`store.current` against `store.latest_ok`, on the one shape that tells them
    apart: H0 reviewed, text changed to H1 and reviewed again, text put back to H0.

    `latest_ok` is then the review of H1 - words nobody can read any more - while
    `current` is the review of H0, which is what is on the screen. Every other test
    in this file has one `ok` row per posting, so the two functions agree and the
    distinction, one of the two things that decide correctness, is invisible. Here they disagree on purpose: the H0 review recommends and the H1
    review does not, so the group alone says which row the page read.
    """
    page.posting(1)
    page.review(1, MET)                       # H0, recommended
    page.retext(1, OTHER_TEXT)
    page.review(1, REFUSED)                   # H1, a must quoted against it
    page.retext(1, TEXT)                      # back to H0

    current = store.current(page.review_conn, 1)
    latest = store.latest_ok(page.review_conn, 1)
    assert current is not None and latest is not None
    assert current["id"] != latest["id"], "the fixture no longer tells them apart"

    body = page.get()
    assert listed(section(body, "recommended")) == [1], \
        "the page read latest_ok: that is the review of words that are gone"
    assert listed(section(body, "not-recommended")) == []
    assert listed(section(body, "stale")) == []
    one = card(body, 1)
    assert "score 100" in one, one
    assert "fully remote role" in one, "the H0 review's own quote is not shown"
    assert "fifteen years of experience" not in one, "the H1 review reached the card"
    # And no stale tag: these *are* the words stored now.
    assert "stale: the text changed" not in one


# ---- a stored review whose arithmetic cannot be recomputed --------------------

def test_a_review_that_cannot_be_added_up_is_never_filed_as_recommended(page):
    """A row that is `ok` and whose snapshot cannot be recomputed carries **no score
    and no recommendation**.

    `verdict.verdict` raises on exactly the cases where a figure would have to be
    invented - here a criterion in the snapshot with no mark, which is what an older
    build's row looks like. Filing it under Recommended would publish a judgement
    nobody made; filing it under Not recommended would be worse. It gets its own
    group, its reason, and no number.
    """
    page.posting(1)
    page.stored_ok_row(1, asked={
        "brief": BRIEF, "recommend_at": 40,
        "criteria": [dict(CRITERIA[0]), dict(CRITERIA[1])],
    }, marks={"remote": {"mark": "met", "quote": "fully remote role",
                         "why": "it says so", "verified": True}})
    assert [row["outcome"] for row in page.rows()] == ["ok"]

    body = page.get()
    assert listed(section(body, "unreadable")) == [1]
    for group in ("recommended", "not-recommended", "stale", "failed", "waiting"):
        assert listed(section(body, group)) == [], group
    one = card(body, 1)
    said = flat(one)
    assert "arithmetic could not be recomputed" in said, said
    assert "criterion 'level' has no mark" in said, said
    assert 'class="tag info">score' not in one, "a score was printed anyway"
    assert "Recommended" not in said and "Not recommended" not in said


# ---- no accuracy claim, and it says so ----------------------------------------

def test_the_page_carries_no_percentage_and_says_nothing_here_is_validated(page):
    """No rate of any kind, and the two sentences that replace one.

    **Asked of the visible text, against a title shaped like real ones.**
    `C++`, `C#`, an en dash and an ampersand are all in real advert titles today and
    all four are percent-encoded in every link this page builds, so the first version
    of this test - `"%" not in main(body)` - failed on the real database with 69
    matches, every one of them an `href` and none of them a percentage. See
    `visible`. Three assertions, each catching what the others cannot: the fixture
    really does produce the encoding; there is no percentage **figure** in the
    visible text; and there is no `%` in the visible text at all.
    """
    page.posting(1)
    page.posting(2)
    page.posting(3, title=TRICKY_TITLE)
    page.review(1, MET)
    page.triage(1, "applied")

    body = page.get()
    raw = main(body)
    seen = visible(body)

    # The fixture's own control. Without it an edit to the title could make the two
    # assertions below vacuous in silence, which is how the first version of this
    # test came to pass against data no operator has.
    assert "%2B%2B" in raw, "the C++ in the title no longer percent-encodes"
    assert "%E2%80%93" in raw, "the en dash in the title no longer percent-encodes"
    assert "%23" in raw, "the C# in the title no longer percent-encodes"
    assert raw.count("%") >= 3, raw.count("%")

    assert not re.search(r"\d+(\.\d+)?\s*%", seen), "a percentage figure is on the page"
    assert "%" not in seen, "a per-cent sign is in the page's visible text"
    assert TRICKY_TITLE in seen, "the title is not among the words a reader sees"
    assert not re.search(r"\b(accuracy|accurate|correct \d|right \d)\b", seen,
                         re.I), seen[:400]
    assert "Nothing here is validated." in seen
    assert "You have triaged 1 of the 3 postings" in seen
    assert "it is a count and not a rate" in seen


# ---- where you and it disagree -----------------------------------------------

def test_the_disagreement_list_names_both_directions_and_nothing_else(page):
    """Both directions listed, by name, and the four cases that are **not** a
    disagreement left out.

    * 1: recommended, and the reader dismissed it - a disagreement.
    * 2: not recommended, and the reader moved it forward - the other direction.
    * 3: recommended, and the **employer** rejected the reader. Terminal, and not the
      reader disagreeing with anything.
    * 4: recommended, no triage row at all - the reader has not said anything yet.
    * 5: reviewed, then the text changed, and the reader dismissed it. The review is
      stale, so there is no current recommendation to disagree with; listing it would
      be using `latest_ok` as though it still held.

    And no rate anywhere: the whole section is two lists, which is the point.
    """
    page.posting(1)
    page.posting(2, text=OTHER_TEXT)
    page.posting(3)
    page.posting(4)
    page.posting(5)
    page.review(1, MET)
    page.review(2, REFUSED)
    page.review(3, MET)
    page.review(5, MET)
    page.retext(5, OTHER_TEXT)
    page.triage(1, "dismissed")
    page.triage(2, "applied")
    page.triage(3, "rejected")
    page.triage(5, "dismissed")

    body = page.get()
    said = flat(body[body.index('<h2 id="disagree">'):body.index('<section id="group-')])
    assert "You dismissed Engineer 1 and it recommended it." in said, said
    assert "You moved Engineer 2 forward (Applied) and it did not recommend it." in \
        said, said
    for name in ("Engineer 3", "Engineer 4", "Engineer 5"):
        assert name not in said, (name, said)
    assert "%" not in said

    # And the stage's own tone on the card, not `positive` for every stage: "You: Not
    # for me" in green read as agreement with a posting the reader had thrown out.
    assert triage_mod.tone_of("dismissed") == "warning"
    assert '<span class="tag warning">You: Not for me</span>' in card(body, 1)
    assert '<span class="tag positive">You: Applied</span>' in card(body, 2)


# ---- recommended, and not one mark checked -----------------------------------

def test_a_recommendation_that_checked_nothing_is_a_group_of_its_own(page):
    """`verdict.recommended` does not look at the score, so a review that verified
    **nothing** prints as Recommended. Frozen G6 arithmetic, printed faithfully; what
    is at stake is how a reader sees it.

    A sub-list under Recommended was the other road and was refused: it would list a
    posting twice, and "no posting is hidden and none is duplicated" is a tested
    guarantee of this page. So it is a group, each posting still listed exactly once.

    The reachable arithmetic is pinned here as well, because it is not what a reader
    would guess: with no mark verified, every mark is valued as a silence, so the
    score is exactly **50 of a ceiling of 100** and never 0. A score of 0 needs every
    mark to be a *verified* `not_met`, which puts `against` non-empty - so "score 0
    and nothing verified" cannot happen, and 50 out of 100 is the figure a reader is
    most likely to read as a middling opinion about the job.
    """
    page.posting(1)                       # recommended, both quotations found
    page.posting(2)                       # recommended, neither found: nothing checked
    page.posting(3, text=OTHER_TEXT)      # not recommended
    page.review(1, MET)
    page.review(2, UNCHECKED)
    page.review(3, REFUSED)

    body = page.get()
    assert listed(section(body, "recommended")) == [1]
    assert listed(section(body, "recommended-unchecked")) == [2]
    assert listed(section(body, "not-recommended")) == [3]

    # The heading and the sentence say in words what the group means.
    said = flat(section(body, "recommended-unchecked"))
    assert "Recommended, and nothing was checked" in said, said
    assert "without checking a single one of its own claims against the advert" in \
        said, said

    # **The per-card tag is kept as well.** The group is how it is seen from a
    # distance; the tag is how it is seen on the card, and a reader who arrives by a
    # direct link to #posting-2 sees only the card.
    two = card(body, 2)
    assert "no checked mark" in flat(two), flat(two)
    assert "score 50" in two and "ceiling 100" in two, flat(two)
    assert 'class="tag positive">Recommended' in two, "the verdict is still printed"
    assert "no checked mark" not in flat(card(body, 1)), "the tag is on the wrong card"

    # A not-recommended verdict requires a verified `not_met` by construction, so it
    # can never belong here. The control for the branch's own comment.
    three = card(body, 3)
    assert "no checked mark" not in flat(three), flat(three)

    # And the groups still partition the population exactly once.
    found = listed(body)
    assert sorted(found) == [1, 2, 3], found
    assert len(found) == facets.total(page.conn, facets.Selection()) == 3
    assert "do not add up" not in body


def test_the_new_group_is_still_counted_as_reviewed_and_still_a_disagreement(page):
    """**The two couplings a new group breaks silently**, each asserted on its own.

    * The disagreement list reads the **verdict**, not the group. A posting here is
      still one the model recommended, so one the reader dismissed must still appear
      in "postings you dismissed that it recommended" - and that list getting
      quietly shorter is precisely what nobody would notice.
    * The accounting line reads `store.coverage`, which knows nothing of this group.
      The split is inside `reviewed`, so `reviewed` must not move.
    """
    page.posting(1)
    page.posting(2)
    page.review(1, UNCHECKED)
    page.review(2, MET)
    page.triage(1, "dismissed")
    page.triage(2, "dismissed")

    coverage = store.coverage(page.review_conn)
    assert coverage["reviewed"] == 2, coverage
    assert coverage["waiting"] == 0 and coverage["stale"] == 0, coverage

    body = page.get()
    assert listed(section(body, "recommended-unchecked")) == [1]
    said = flat(body[body.index('<h2 id="disagree">'):
                     body.index('<section id="group-')])
    assert "You dismissed Engineer 1 and it recommended it." in said, said
    assert "You dismissed Engineer 2 and it recommended it." in said, said

    # The accounting line, from `coverage` and not from the groups.
    flat_body = re.sub(r"\s+", " ", body)
    assert "= 2 reviewed + 0 not reviewed yet" in flat_body, flat_body[:200]
    assert "do not add up" not in body


# ---- no piece of the review may ever create the database --------------------------

def test_nothing_in_the_review_creates_a_missing_database(tmp_path, offline_config,
                                                          monkeypatch):
    """**With the review on and no database, the review opens nothing and says so.**

    `store.connect` is `db.connect`, which mkdirs, migrates and runs the schema
    script - so a piece of the review that called it on a missing file would
    **create** one, and `db.check`, which `/health` reports, would then answer
    `ok: true` about an empty database. A volume that had not been mounted would go
    green because somebody opened the review page to see why. So every route and the
    dashboard line ask `have_database` first, as the rest of the interface does.

    The file and its directory are asked after every request, first: the creation is
    the defect and the status code only its symptom.
    """
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    from vedetta.web import app as app_module
    importlib.reload(app_module)
    (Path(offline_config) / "review.yaml").write_text(
        yaml.safe_dump(review_doc()), encoding="utf-8")

    cfg = config_mod.load(tmp_path, offline_config)
    database = Path(cfg.db_path)

    def absent(what):
        assert not database.exists(), f"{what} created the database"
        assert not database.parent.exists(), f"{what} created its directory"

    absent("the fixture")
    application = app_module.create_app()
    application.config.update(TESTING=True)
    client = application.test_client()

    # A live worker thread, so that the dashboard line goes past "no worker" to the
    # point where it would connect.
    class Alive:
        def is_alive(self):
            return True
    monkeypatch.setattr(page_mod, "_worker", Alive())

    for probe in (1, 2):
        answer = client.get("/health")
        absent(f"probe {probe}")
        assert answer.status_code == 503, probe
        assert json.loads(answer.data)["reason"] == "missing or empty"

    # The page's one reader of its own, directly.
    line = page_mod.glance(cfg, offline_config, app_module.have_database)
    absent("glance")
    assert "has nothing to read" in line["line"], line

    # The buttons, which redirect rather than render, so nothing else in the
    # interface could create the file on their behalf.
    for route in ("/ai-review/queue", "/ai-review/clear", "/ai-review/retry/1"):
        answer = form_token.post(client, route)
        absent(route)
        assert answer.status_code == 302, route
        said = flashes(client.get("/").data.decode("utf-8", "ignore"))
        assert "there is no database yet" in said, (route, said)
        absent(f"the page after {route}")

    # And the sequence that matters: the probe is red, a human opens the interface
    # to see what is wrong, and that act must not make the alert go away.
    for path in ("/", "/ai-review"):
        answer = client.get(path)
        absent(f"GET {path}")
        assert answer.status_code == 200, (path, answer.status_code)
        assert b"Traceback" not in answer.data, path
    assert "there is no database yet" in \
        client.get("/ai-review").data.decode("utf-8", "ignore")
    dashboard = client.get("/").data.decode("utf-8", "ignore")
    assert "The AI review has nothing to read" in review_line(dashboard)

    after = client.get("/health")
    assert after.status_code == 503, "opening the interface turned the probe green"
    absent("the last probe")


def test_the_page_closes_the_plain_connection_when_the_review_s_own_fails(
        page, monkeypatch):
    """The second connection is opened inside a `try` that closes the first.

    A `store.connect` that raises after `db.connect` has succeeded leaks the plain
    connection on **every** request that hits it, and the shape where that happens -
    a database the migration or the authorizer cannot cope with - is exactly the one
    where a reader reloads the page again and again. The witness is the connection
    itself: a closed `sqlite3.Connection` raises `ProgrammingError` when it is used,
    so asking it to execute afterwards is how "it was closed" is measured rather
    than asserted.
    """
    from vedetta.web import review_page as page_mod
    opened = []
    real_connect = db_mod.connect

    def recording(path):
        conn = real_connect(path)
        opened.append(conn)
        return conn

    def refuse(path):
        raise sqlite3.OperationalError("the authorizer could not be installed")

    monkeypatch.setattr(page_mod.db_mod, "connect", recording)
    monkeypatch.setattr(store, "connect", refuse)

    # Loud, by decision: the review's own page may fail on its own unexpected fault
    # where a shared page may not, and under TESTING the client re-raises it.
    with pytest.raises(sqlite3.OperationalError):
        page.client.get("/ai-review")
    assert opened, "the plain connection was never opened, so nothing was measured"
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


# ---- the Configuration tab ------------------------------------------------------

def test_the_review_tab_and_its_editor_exist_only_while_the_review_is_offered(page):
    """`review.yaml`'s tab and editor are pieces of the review (ADR-0018, A7).

    With the file enabled, and with a file that has problems, the tab is on every
    configuration page - the strip is the same on all of them and a reader arrives at
    this file from the other four - and the editor answers. With no file and with a
    disabled one the editor is a plain 404 and no strip carries the tab: switching
    the review on is done on the host. The page itself also links to the file while
    it is offered, which is deliberate duplication: the page is where a reader will be
    when they want to change what is asked.
    """
    def strips():
        return {name: segmented(page.get(f"/config/{name}"))
                for name in ("profile", "rules", "watchlist", "settings")}

    marked = '<a href="/config/review" class="on" aria-current="page">'
    for state in ("enabled", "broken"):
        if state == "broken":
            page.review_yaml(raw="criteria: [[[\n")
            assert page.loaded.problems
        found = strips()
        found["review"] = segmented(page.get("/config/review"))
        for name, strip in found.items():
            assert 'href="/config/review"' in strip, (state, name)
            assert "review —" in strip, (state, name)
            # It marks itself when it is the file being edited, and says nothing when
            # it is not - the `aria-current=""` defect that file's own comment records.
            assert (marked in strip) == (name == "review"), (state, name)

    page.review_yaml()
    assert 'href="/config/review"' in page.get("/ai-review")

    for state in ("disabled", "absent"):
        if state == "disabled":
            page.review_yaml(enabled=False)
        else:
            page.drop_review_yaml()
        assert page.client.get("/config/review").status_code == 404, state
        for name, strip in strips().items():
            assert "/config/review" not in strip, (state, name)
            assert "review —" not in strip, (state, name)


def test_the_editor_never_shows_the_example_as_the_readers_file(page):
    """`configstore.read` falls back to `<name>.example.yaml` for a file that does not
    exist, and `review` is in `configstore.EDITABLE`. With no `review.yaml` that
    fallback would put the shipped example in the editor as though it were the
    reader's configuration; the 404 comes first, before any read or render.

    The example is copied beside the configuration, as an installation has it, so
    the fallback has something to show if the 404 ever stops coming first.
    """
    shutil.copy(ROOT / "config" / "review.example.yaml",
                page.config_dir / "review.example.yaml")
    example = (page.config_dir / "review.example.yaml").read_text(encoding="utf-8")
    page.drop_review_yaml()

    for method in ("get", "post"):
        answer = (page.client.get("/config/review") if method == "get"
                  else form_token.post(page.client, "/config/review"))
        assert answer.status_code == 404, method
        body = answer.data.decode("utf-8", "ignore")
        assert "review.example.yaml" not in body, method
        assert html.escape(example.splitlines()[0]) not in body, method
    assert not (page.config_dir / "review.yaml").exists()

    # With the file there, the editor shows that file and never the example.
    page.review_yaml()
    body = page.get("/config/review")
    assert "You are looking at" not in body
    live = (page.config_dir / "review.yaml").read_text(encoding="utf-8")
    assert html.escape(live.splitlines()[0]) in body


def test_saving_review_yaml_switched_off_leaves_the_editor_with_a_sentence(page):
    """Saved with `enabled: false`, the file switches the review off, and its editor
    becomes the plain 404 of every other piece. The save itself is not a piece: it
    happened while the review was on. So the reader is sent to the dashboard with a
    sentence saying what happened, rather than redirected onto a 404."""
    text = yaml.safe_dump(review_doc(enabled=False))
    answer = form_token.post(page.client, "/config/review", data={"text": text,
                                                       "action": "save"})
    assert answer.status_code == 302
    assert answer.headers["Location"].endswith("/"), answer.headers["Location"]
    said = flashes(page.get(answer.headers["Location"]))
    assert "Saved review.yaml" in said and "now switched off" in said, said
    assert yaml.safe_load((page.config_dir / "review.yaml").read_text(
        encoding="utf-8"))["enabled"] is False
    assert page.client.get("/config/review").status_code == 404


# ---- G10, in a subprocess -----------------------------------------------------

# The head of the driver: it puts **this** repository on the path itself, so that
# nothing about how the interpreter is invoked decides which copy of `vedetta` is
# measured: a test once measured the editable install instead.
DRIVER_HEAD = """
import sys
sys.path.insert(0, {root!r})
import importlib.abc
import os
import vedetta
print("VEDETTA", vedetta.__file__, flush=True)
os.environ["VEDETTA_ROOT"] = {root_dir!r}
os.environ["VEDETTA_CONFIG_DIR"] = {config_dir!r}
"""

# The blocker, installed **inside** the script. `python -I` ignores `PYTHONPATH` and
# loads no `sitecustomize`, so a shim passed that way never loads: the subprocess
# imports the editable install, nothing is blocked, and the test goes vacuous while
# appearing to run. That has happened, and is the reason this is here.
DRIVER_BLOCK = """
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "vedetta.review" or name.startswith("vedetta.review."):
            raise ImportError("vedetta.review is deliberately unimportable")
        return None


sys.meta_path.insert(0, Block())
try:
    import vedetta.review
except ImportError:
    print("BLOCKER_IN_FORCE True", flush=True)
else:
    print("BLOCKER_IN_FORCE False", flush=True)
"""

DRIVER_PAGES = """
from vedetta.web import app as app_module
print("AT_IMPORT_REVIEW %s" % ("vedetta.review" in sys.modules), flush=True)
application = app_module.create_app()
application.config.update(TESTING=True)
client = application.test_client()
for path in ("/postings", "/health", "/", "/ai-review"):
    answer = client.get(path)
    body = answer.data.decode("utf-8", "ignore")
    print("STATUS %s %d" % (path, answer.status_code), flush=True)
    print("NAVLINK %s %s" % (path, "/ai-review\\"" in body), flush=True)
    print("TRACE %s %s" % (path, "Traceback" in body), flush=True)
print("DONE", flush=True)
"""


def _run_driver(body, tmp_path, *, name="driver.py", timeout=60):
    """Run a generated script with `python -I`, and nothing it can ignore.

    `-B` as well: isolated mode ignores `PYTHONDONTWRITEBYTECODE`, and the script would
    otherwise leave `__pycache__` directories in the working tree it measures."""
    script = tmp_path / name
    script.write_text(body, encoding="utf-8")
    env = dict(os.environ)
    env.pop("PYTHONSTARTUP", None)
    done = subprocess.run([sys.executable, "-I", "-B", str(script)], capture_output=True,
                          text=True, cwd=str(tmp_path), env=env, timeout=timeout)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert f"VEDETTA {ROOT / 'vedetta' / '__init__.py'}" in done.stdout, done.stdout
    return done


@pytest.mark.parametrize("review_breaks", [True, False])
def test_the_interface_answers_with_the_review_unimportable(page, review_breaks):
    """Guarantee G10, in a subprocess.

    With the blocker, a top-level `from ..review import ...` in `web/app.py` or in
    `web/review_page.py` makes `from vedetta.web import app` raise and every page
    disappear. **Without** it the import would succeed - every machine that runs this
    suite has a working review package - and the only witness left is
    `vedetta.review` not being in `sys.modules` after `web.app` has been imported.
    Both halves are asserted: the mutation this test exists for is invisible to
    either one alone.
    """
    page.posting(1)
    head = DRIVER_HEAD.format(root=str(ROOT), root_dir=str(page.root),
                              config_dir=str(page.config_dir))
    done = _run_driver(head + (DRIVER_BLOCK if review_breaks else "")
                       + DRIVER_PAGES, page.root)

    if review_breaks:
        assert "BLOCKER_IN_FORCE True" in done.stdout, done.stdout
    assert "AT_IMPORT_REVIEW False" in done.stdout, \
        "importing vedetta.web.app must not import the review package"
    for path in ("/postings", "/", "/ai-review"):
        assert f"STATUS {path} 200" in done.stdout, (path, done.stdout, done.stderr)
        assert f"TRACE {path} False" in done.stdout, (path, done.stdout)
    assert ("STATUS /health 200" in done.stdout
            or "STATUS /health 503" in done.stdout), done.stdout
    if review_breaks:
        # Absent rather than a 500: there is nothing to link to when the package is
        # not there, and the dashboard's one line is what says so.
        assert "NAVLINK /postings False" in done.stdout, done.stdout
    assert "DONE" in done.stdout
    assert "Traceback" not in done.stderr, done.stderr


# ---- /health: nothing of the review --------------------------------------------

def _opens_on(monkeypatch, db):
    """Every SQLite connection, and every plain open of the database file or its
    `-wal`/`-shm`, made from here on - the watch `tests/test_health.py` keeps on
    `/health`, here kept on the review's routes too."""
    seen = []
    target = os.path.normcase(os.path.abspath(db))

    def watch(kind, real):
        def wrapper(file, *args, **kwargs):
            if isinstance(file, (str, os.PathLike)):
                name = os.path.normcase(os.path.abspath(os.fspath(file)))
                if name.startswith(target):
                    seen.append((kind, name))
            return real(file, *args, **kwargs)
        return wrapper

    real_connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **k: (seen.append(("sqlite3.connect", a[:1])),
                                         real_connect(*a, **k))[1])
    monkeypatch.setattr(builtins, "open", watch("open", builtins.open))
    monkeypatch.setattr(io, "open", watch("io.open", io.open))
    monkeypatch.setattr(os, "open", watch("os.open", os.open))
    return seen


def test_health_opens_nothing_and_answers_the_same_with_the_review_on(page,
                                                                     monkeypatch):
    """`/health` says nothing of the review and opens nothing for it (ADR-0018, A7).

    A version that put the review's state in `/health` opened the database on every
    probe, before it asked whether the review was switched on at all. So: with an
    enabled `review.yaml` and a live worker, a probe inside the integrity check's
    reuse window opens nothing on the database file, and its body is the body with
    no `review.yaml`.
    """
    class Alive:
        def is_alive(self):
            return True
    monkeypatch.setattr(page_mod, "_worker", Alive())
    monkeypatch.setattr(health_mod, "_clock", lambda: 1_000_000.0)
    monkeypatch.setattr(health_mod, "_start", lambda work: None)
    monkeypatch.setattr(health_mod, "_entries", {})
    page.posting(1)
    first = page.client.get("/health")       # the first probe checks, and may open
    assert first.status_code == 200, first.data

    seen = _opens_on(monkeypatch, page.cfg.db_path)
    with_review = page.client.get("/health")
    page.drop_review_yaml()
    without = page.client.get("/health")
    assert seen == [], f"the request path opened {seen}"
    assert with_review.status_code == without.status_code == 200
    assert with_review.data == without.data
    assert "review" not in json.loads(with_review.data)


# ---- the recorded error, and the two questions it was answering at once ------

def test_a_recorded_error_is_shown_as_the_state_now_only_until_a_cycle_finishes(page):
    """`ERROR_KEY` is never cleared - the worker's rule, so that a stranding is not
    invisible five seconds later - so "an error is recorded" and "the review is
    failing now" are two questions. The page's red banner answers the second: it
    stays only while no cycle has finished since the error, and the error itself is
    still shown afterwards, as a past event.
    """
    page.posting(1)
    store.state_set(page.review_conn, worker.ERROR_KEY,
                    "ValueError: an attempt could not be closed", now=NOW)
    store.state_set(page.review_conn, worker.ERROR_AT_KEY, at(minutes=1), now=NOW)
    said = flat(page.get())
    assert "The worker's last cycle failed" in said, "the page must say it is now"
    assert "could not be closed" in said

    # A cycle finishes. The worker writes CYCLE_KEY at the end of one that worked.
    store.state_set(page.review_conn, worker.CYCLE_KEY, at(minutes=2), now=NOW)
    said = flat(page.get())
    assert "A past error is still on the record" in said
    assert "could not be closed" in said, "the error was cleared"
    assert "The worker's last cycle failed" not in said


# ---- the nav link ------------------------------------------------------------

def test_the_nav_link_appears_when_enabled_is_absent_when_off_and_appears_when_broken(
        page):
    """The third case is the one worth having: a review that cannot say
    whether it is on must not become invisible, because the file with the mistake in
    it is what the reader needs to reach."""
    assert "/ai-review" in nav(page.get("/"))

    page.review_yaml(enabled=False)
    assert "/ai-review" not in nav(page.get("/"))

    page.drop_review_yaml()
    assert "/ai-review" not in nav(page.get("/")), \
        "no review.yaml at all is not the same as one that cannot be read"

    page.review_yaml(raw="criteria: [[[\n")
    assert page.loaded.problems
    assert "/ai-review" in nav(page.get("/")), \
        "an unreadable review.yaml must not make the review invisible"


# ---- the dashboard -----------------------------------------------------------

def test_the_dashboard_line_says_only_the_state_and_survives_the_review_unimportable(
        page, monkeypatch):
    """One line of state, and the dashboard is still the dashboard without it.

    **The line carries no counts, and that is asserted rather than assumed.** Printing
    the four coverage buckets here walks the whole open workable population and hashes
    every stored advert: measured at 6,000 postings it took the dashboard from 0.065 s
    to 0.840 s, for information the reader did not ask for and can get one click away.
    So the witness is both halves - the state is said, and no count is.

    With the review switched off there is no line at all (ADR-0018, A7), and with the
    package unimportable while a `review.yaml` exists the line says so.
    """
    class Alive:
        def is_alive(self):
            return True
    monkeypatch.setattr(page_mod, "_worker", Alive())
    page.posting(1)
    page.posting(2)
    page.review(1, MET)
    enabled = page.get("/")
    line = review_line(enabled)
    assert "The AI review is on." in line, line
    assert "/ai-review" in nav(enabled)
    for count in ("reviewed", "waiting", "failed", "text changed", "0", "1", "2"):
        assert count not in line, (
            f"the dashboard line is counting again ({count!r}): the walk a count "
            f"needs is why this line is state-only")

    page.review_yaml(enabled=False)
    assert review_line(page.get("/")) == "", "a line for a review that is off"

    page.review_yaml()
    with review_unimportable(monkeypatch):
        body = page.get("/")
    assert "Dashboard" in body and "Run Now" in body
    assert "could not be imported" in review_line(body), \
        "a review.yaml exists, so the dashboard must say the package is missing"
    assert "/ai-review" not in nav(body)


def test_enabled_with_no_live_worker_is_said_on_the_page_and_the_dashboard(
        page, monkeypatch):
    """The worker starts only when the interface starts (ADR-0018, A7), so a review
    switched on, or repaired, while the interface runs has no thread until the next
    restart - and a thread that found the review off has stopped for good. Until a
    live thread exists, the page and the dashboard line say "enabled, but no worker
    is running in this interface"; with one, neither says it.
    """
    sentence = "enabled, but no worker is running in this interface"
    page.posting(1)

    assert sentence in flat(page.get()), "the page"
    assert sentence in review_line(page.get("/")), "the dashboard line"

    class Thread:
        alive = False

        def is_alive(self):
            return self.alive
    thread = Thread()
    monkeypatch.setattr(page_mod, "_worker", thread)
    assert sentence in flat(page.get()), "a thread that has stopped is no worker"

    thread.alive = True
    assert sentence not in flat(page.get())
    line = review_line(page.get("/"))
    assert sentence not in line and "The AI review is on." in line, line


# ---- the two buttons, and the triage write -----------------------------------

def test_the_queue_buttons_are_the_only_writes_and_triage_still_works(page):
    """The buttons write through `worker.queue` and `worker.unqueue` and
    through nothing else, and only `ai_review` moves.

    **What the connection half of this test does and does not prove.** The page has
    no triage write of its own - triage belongs to the postings page - so "a triage write
    on the page's own connection in the same request cycle" cannot be measured as one
    request. What is measured instead is the pair that makes the two connections
    load-bearing: a triage POST through `/postings/<id>/triage` succeeds **after** the
    review's authorized connection has been used in the same client, and the same
    write attempted **on** that authorized connection raises `not authorized`. So the
    separation is shown to be necessary rather than assumed, which is what the
    mutation "the page's connection used for the triage write" needs in order to be
    red.

    The clear button's message is also the witness for reading `_queued` **before**
    `unqueue`: posting 2 is closed after being queued, so one row of the two is one no
    worker could ever take. Read the queue afterwards and that number is 2.
    """
    page.posting(1)
    page.posting(2)
    page.posting(3)
    before = page.witness()

    assert form_token.post(page.client, "/ai-review/queue").status_code == 302
    rows = page.rows()
    assert len(rows) == 3, rows
    assert {row["outcome"] for row in rows} == {"requested"}
    assert {row["trigger"] for row in rows} == {"backlog"}
    assert all(row["input_hash"] is None for row in rows), "something was sent"
    # `ai_review` is the only table that moved: no label, no triage, no posting, and
    # nothing in `ai_input` because nothing was sent.
    assert page.witness() == {**before, "ai_review": 3}

    # A triage write, through the interface, in the same cycle as the review's own
    # connection has been used - which is what two connections are for.
    assert form_token.post(page.client, "/postings/1/triage",
                            data={"state": "applied"}).status_code == 302
    assert page.conn.execute("SELECT state FROM triage WHERE posting_id = 1"
                             ).fetchone()[0] == "applied"
    # And the same write through the review's connection is refused, which is why it
    # may never be the one the page writes triage with.
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        triage_mod.set_stage(page.review_conn, 1, "applied", None)

    page.close_posting(2)
    response = form_token.post(page.client, "/ai-review/clear", follow_redirects=True)
    assert response.status_code == 200
    body = response.data.decode("utf-8", "ignore")
    said = re.sub(r"\s+", " ", flashes(body))
    assert "Cleared 3 of 3 queued attempt(s)" in said, said
    assert "1 of them had a posting that has been closed" in said, said
    assert "left alone" not in said, said
    assert {row["outcome"] for row in page.rows()} == {store.CANCELLED}
    # Cancelling costs the postings nothing: they are candidates again at once.
    assert store.coverage(page.review_conn)["waiting"] == 2


# ---- queued and clearable --------------------------------------------------

def test_queued_and_clearable_are_both_shown(page):
    """Two different questions - what a worker could take next, and what there is
    to clear - printed together or not at all: with only one of them beside the
    button that clears the queue, a report once said none were waiting and the clear
    then cancelled one."""
    page.posting(1)
    page.posting(2)
    form_token.post(page.client, "/ai-review/queue")
    page.close_posting(2)

    state = worker.status(page.review_conn, loaded=page.loaded,
                          lock_path=Path(page.cfg.db_path).parent / worker.LOCK_NAME,
                          now=(lambda: NOW))
    assert (state["queued"], state["clearable"]) == (1, 2)

    flat = re.sub(r"\s+", " ", page.get())
    assert "<strong>queued</strong> is 1" in flat, flat[:800]
    assert "<strong>clearable</strong> is 2" in flat, flat[:800]
    assert "The 1 extra have a posting that has been closed" in flat


# ---- off means off: every piece of the review, measured ---------------------------

# Every URL of the review, with what a request to it would carry. `POST /config/review`
# twice: Save would write `review.yaml`, Check would open the database.
REVIEW_REQUESTS = (
    ("GET", "/ai-review", None),
    ("POST", "/ai-review/queue", {}),
    ("POST", "/ai-review/clear", {}),
    ("POST", "/ai-review/retry/1", {}),
    ("GET", "/config/review", None),
    ("POST", "/config/review", {"action": "save",
                                "text": yaml.safe_dump(review_doc())}),
    ("POST", "/config/review", {"action": "check",
                                "text": yaml.safe_dump(review_doc())}),
)

# The pages of an installation without the review, compared byte for byte with no
# `review.yaml` and with a disabled one.
MAIN_PAGES = ("/", "/postings", "/sources", "/insights", "/config/profile",
              "/config/rules", "/config/watchlist", "/config/settings", "/runs/1")

# `sqlite3.connect` calls per page with no `review.yaml`, counted with
# `connects_per_route` below. The same helper counted the same numbers on the main
# line before the review joined it; with no `review.yaml` the review adds none.
MAIN_CONNECTS = {"/": 2, "/postings": 2, "/sources": 2, "/insights": 2,
                 "/config/settings": 1}


def connects_per_route(client, paths) -> dict:
    """The number of `sqlite3.connect` calls each GET makes, by path.

    Self-contained on purpose - it needs a Flask test client and nothing of the
    review - so that the same function can count the same pages on a checkout where
    the review does not exist.
    """
    counts = {}
    real = sqlite3.connect
    for path in paths:
        seen = []
        sqlite3.connect = lambda *a, **k: (seen.append(a[:1]), real(*a, **k))[1]
        try:
            answer = client.get(path)
        finally:
            sqlite3.connect = real
        assert answer.status_code == 200, (path, answer.status_code)
        counts[path] = len(seen)
    return counts


class Off:
    """A root whose review is off - no `review.yaml`, or a disabled one - with or
    without a database, and a client of it."""

    def __init__(self, root, config_dir, database, client, app_module):
        self.root = Path(root)
        self.config_dir = Path(config_dir)
        self.database = Path(database)
        self.client = client
        self.app_module = app_module

    def files(self) -> dict:
        """Every file under the root, with a digest of its bytes: what "nothing
        created and nothing written" is measured against."""
        return {str(path.relative_to(self.root)):
                hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(self.root.rglob("*")) if path.is_file()}

    def plain_404(self) -> bytes:
        """The body Flask's own `abort(404)` gives, for a URL nothing serves."""
        answer = self.client.get("/no-such-page")
        assert answer.status_code == 404
        return answer.data


def _off(tmp_path, offline_config, monkeypatch, *, review, database) -> Off:
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    monkeypatch.setattr(page_mod, "_worker", None)
    from vedetta.web import app as app_module
    importlib.reload(app_module)
    cfg = config_mod.load(tmp_path, offline_config)
    if database:
        conn = db_mod.connect(cfg.db_path)
        config_mod.sync_watchlist(conn, cfg.watchlist)
        conn.execute("INSERT INTO run (id, started_at, finished_at, trigger, state) "
                     "VALUES (1, ?, ?, 'cron', 'finished')",
                     ("2026-06-15T09:59:58.500000+00:00", NOW))
        conn.execute("INSERT INTO posting (id, employer_id, title, title_norm, "
                     "first_seen_run, last_seen_run, workable) "
                     "VALUES (1, 1, 'Engineer 1', 'engineer 1', 1, 1, 1)")
        conn.commit()
        conn.close()
    if review == "disabled":
        (Path(offline_config) / "review.yaml").write_text(
            yaml.safe_dump(review_doc(enabled=False)), encoding="utf-8")
    application = app_module.create_app()
    application.config.update(TESTING=True)
    return Off(tmp_path, offline_config, cfg.db_path, application.test_client(),
               app_module)


@contextlib.contextmanager
def _imports_of_the_review(monkeypatch):
    """Every import of `vedetta.review` attempted from here on, recorded and refused.

    The review's modules are taken out of `sys.modules` first (and put back by
    `monkeypatch`), so an import anywhere - `from ..review import settings` inside a
    function included - reaches the finder below instead of the cache.
    """
    attempts = []

    class Recorder:
        def find_spec(self, name, path=None, target=None):
            if name == "vedetta.review" or name.startswith("vedetta.review."):
                attempts.append(name)
                raise ImportError(f"{name} imported while the review is off")
            return None

    for name in [name for name in list(sys.modules)
                 if name == "vedetta.review" or name.startswith("vedetta.review.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [Recorder()] + list(sys.meta_path))
    yield attempts


@pytest.mark.parametrize("database", [True, False], ids=["database", "no-database"])
@pytest.mark.parametrize("review", ["absent", "disabled"])
def test_off_every_piece_of_the_review_is_a_plain_404_that_touches_nothing(
        tmp_path, offline_config, monkeypatch, review, database):
    """ADR-0018, A7, for each URL of the review, with no `review.yaml` and with a
    disabled one, with a database and without: Flask's plain 404, the bytes of a URL
    nothing serves; no `sqlite3.connect` and no plain open of the database file; no
    file created and no byte written anywhere under the root; and - with no
    `review.yaml` - no import of `vedetta.review` attempted at all. A file that exists
    has to be loaded to say that it is off, so for a disabled file the import is
    expected and the rest is not.
    """
    off = _off(tmp_path, offline_config, monkeypatch, review=review,
               database=database)
    plain = off.plain_404()
    before = off.files()
    assert (str(off.database.relative_to(off.root)) in before) is database

    guard = (_imports_of_the_review(monkeypatch) if review == "absent"
             else contextlib.nullcontext([]))
    with guard as attempts:
        seen = _opens_on(monkeypatch, off.database)
        for method, url, form in REVIEW_REQUESTS:
            answer = (off.client.get(url) if method == "GET"
                      else form_token.post(off.client, url, data=form))
            assert answer.status_code == 404, (method, url, answer.status_code)
            assert answer.data == plain, (method, url)
            assert seen == [], (method, url, seen)
            assert attempts == [], (method, url, attempts)
            # Read after the request's own assertions: reading every file opens the
            # database file too, which is this test's doing and not the request's.
            assert off.files() == before, (method, url)
            seen.clear()


def test_off_the_pages_around_the_review_are_the_same_bytes(tmp_path, offline_config,
                                                           monkeypatch):
    """No `review.yaml` and a disabled one give every page the same bytes: no
    navigation link, no dashboard line, no Configuration tab (ADR-0018, A7). That
    they are also the main line's bytes is measured outside the suite, against a
    checkout of it."""
    off = _off(tmp_path, offline_config, monkeypatch, review="absent", database=True)

    def bodies():
        out = {}
        for path in MAIN_PAGES:
            answer = off.client.get(path)
            out[path] = (answer.status_code, answer.data)
        return out

    without = bodies()
    assert {status for status, _body in without.values()} == {200}
    (off.config_dir / "review.yaml").write_text(
        yaml.safe_dump(review_doc(enabled=False)), encoding="utf-8")
    disabled = bodies()
    for path in MAIN_PAGES:
        assert disabled[path] == without[path], path
    # The control: the same pages do change once the review is on.
    (off.config_dir / "review.yaml").write_text(yaml.safe_dump(review_doc()),
                                                encoding="utf-8")
    on = off.client.get("/config/profile").data
    assert on != without["/config/profile"][1]
    assert b'href="/config/review"' in on and b'href="/ai-review"' in on


def test_off_the_main_pages_open_what_they_opened_before_the_review(
        tmp_path, offline_config, monkeypatch):
    """With no `review.yaml` the review adds no connection to any page: the counts
    are the constants measured on the main line with the same helper."""
    off = _off(tmp_path, offline_config, monkeypatch, review="absent", database=True)
    assert connects_per_route(off.client, MAIN_CONNECTS) == MAIN_CONNECTS


def test_no_review_request_opens_the_database_file_as_a_plain_file(page, monkeypatch):
    """With the review on, its routes and the dashboard line reach the database only
    through SQLite: no `open` of the file or its `-wal`/`-shm` (closing a plain
    descriptor drops the process's locks on the file), and the existence check is a
    `stat`."""
    class Alive:
        def is_alive(self):
            return True
    monkeypatch.setattr(page_mod, "_worker", Alive())
    page.posting(1)
    page.retire(1)
    seen = _opens_on(monkeypatch, page.cfg.db_path)
    for method, url in (("GET", "/ai-review"), ("GET", "/"), ("POST", "/ai-review/queue"),
                        ("POST", "/ai-review/clear"), ("POST", "/ai-review/retry/1"),
                        ("GET", "/config/review")):
        answer = (page.client.get(url) if method == "GET" else form_token.post(page.client, url))
        assert answer.status_code in (200, 302), (url, answer.status_code)
    plain = [entry for entry in seen if entry[0] != "sqlite3.connect"]
    assert plain == [], plain
    assert any(entry[0] == "sqlite3.connect" for entry in seen), \
        "the control: these requests do reach the database, through SQLite"


# ---- "Try again" ---------------------------------------------------------------

def _retry_buttons(body) -> list[int]:
    return [int(found) for found in re.findall(r'action="/ai-review/retry/(\d+)"', body)]


def test_try_again_is_shown_beside_exactly_the_retired_postings_it_would_write_for(
        page):
    """ADR-0018, A8: beside every retired posting whose current text has no `ok`
    review and that has nothing requested or running - "Tried and failed" when it
    was never reviewed, "Reviewed, then the text changed" when its failures followed
    a review of other words - and nowhere else.

    * 1: never asked. Waiting; Queue reaches it.
    * 2: retired, never reviewed. Tried and failed, with the button.
    * 3: reviewed, its text changed, then retired. Stale, with the button, and its
      card says it is retired.
    * 4: as 3, then its text changed back to the reviewed words: shown with that
      review, as any reviewed posting is, and no button and no "retired".
    * 5: retired, with a row already requested. No button: it will be worked.
    * 6: reviewed, current. No button.
    * 7: one failure. Not retired, no button.
    """
    for pid in range(1, 8):
        page.posting(pid)
    page.retire(2)
    for pid in (3, 4):
        page.review(pid, MET)
        page.retext(pid, OTHER_TEXT)
        page.retire(pid)
    page.retext(4, TEXT)
    page.retire(5)
    store.request(page.review_conn, 5, "reader", now=NOW)
    page.review(6, MET)
    page.review(7, text="this is not a review at all", expect="unreadable")

    body = page.get()
    assert _retry_buttons(body) == [3, 2], _retry_buttons(body)
    assert listed(section(body, "failed")) == [5, 2]
    assert listed(section(body, "stale")) == [3]
    assert listed(section(body, "recommended")) == [6, 4]

    retired = "retired after three failed attempts"
    for pid in (2, 3, 5):
        assert retired in flat(card(body, pid)), pid
    for pid in (1, 4, 6, 7):
        assert retired not in flat(card(body, pid)), pid
    # The stale card shows the old review under its tag, and says it is retired.
    three = flat(card(body, 3))
    assert "stale: the text changed since this review" in three
    # Back to the reviewed words: that review, plainly.
    assert "stale" not in flat(card(body, 4))
    assert "fully remote role" in card(body, 4)
    # The button names its posting for a screen reader, beginning with what it says.
    assert 'aria-label="Try again — Engineer 2">Try again</button>' in card(body, 2)
    # And the sentence that was false is gone.
    assert "Press Queue to ask again" not in body


def test_try_again_writes_one_reader_row_through_store_retry(page, monkeypatch):
    """A press writes exactly one `requested` row with the trigger `reader`, through
    `store.retry` - the check and the write in one transaction - and nothing else
    moves. A second press is refused as in flight, and writes nothing."""
    page.posting(1)
    page.posting(2)
    page.retire(2)
    calls = []
    real = store.retry

    def recording(conn, posting_id, *, now):
        calls.append(posting_id)
        return real(conn, posting_id, now=now)
    monkeypatch.setattr(store, "retry", recording)
    rows_before = len(page.rows())
    before = page.witness()

    answer = form_token.post(page.client, "/ai-review/retry/2")
    assert answer.status_code == 302
    assert answer.headers["Location"].endswith("/ai-review")
    assert calls == [2]
    new = page.rows()[rows_before:]
    assert [(row["posting_id"], row["trigger"], row["outcome"]) for row in new] == [
        (2, "reader", "requested")], new
    assert all(row["input_hash"] is None for row in new), "something was sent"
    assert page.witness() == {**before, "ai_review": before["ai_review"] + 1}
    said = flat(flashes(page.get()))
    assert "Asked again for posting 2" in said, said

    again = form_token.post(page.client, "/ai-review/retry/2", follow_redirects=True)
    said = flat(flashes(again.data.decode("utf-8", "ignore")))
    assert "already has a requested or running attempt" in said, said
    assert len(page.rows()) == rows_before + 1, "a second press wrote a second row"


def test_every_refusal_of_try_again_is_said_and_writes_nothing(page, monkeypatch):
    """Each case ADR-0018 A8 refuses, pressed through the page: the reason is on the
    page that follows, and not one row of any table moves."""
    page.posting(1)                      # waiting: not retired
    page.posting(2)                      # reviewed, current
    page.review(2, MET)
    page.posting(3)                      # retired, then closed
    page.retire(3)
    page.close_posting(3)
    page.posting(4)                      # retired, and already asked for
    page.retire(4)
    store.request(page.review_conn, 4, "reader", now=NOW)
    page.posting(5)                      # retired: the one a press would write for
    page.retire(5)

    cases = {
        1: "posting 1 is not retired",
        2: "posting 2's current text already has an ok review",
        3: "posting 3 is no longer open and workable",
        4: "posting 4 already has a requested or running attempt",
        999: "there is no posting 999",
    }
    for pid, reason in cases.items():
        before = page.witness()
        answer = form_token.post(page.client, f"/ai-review/retry/{pid}", follow_redirects=True)
        assert answer.status_code == 200, pid
        said = flat(flashes(answer.data.decode("utf-8", "ignore")))
        assert "Nothing was asked for" in said and reason in said, (pid, said)
        assert "Nothing was written" in said, (pid, said)
        assert page.witness() == before, pid

    # A database that stays locked: said, and nothing written.
    monkeypatch.setattr(store, "BUSY_TIMEOUT_MS", 50)
    holder = sqlite3.connect(page.cfg.db_path)
    holder.execute("BEGIN IMMEDIATE")
    try:
        answer = form_token.post(page.client, "/ai-review/retry/5")
    finally:
        holder.rollback()
        holder.close()
    assert answer.status_code == 302
    said = flat(flashes(page.get()))
    assert "stayed locked" in said and "Nothing was written" in said, said

    # A review.yaml with problems: refused before any connection, as Queue is.
    page.review_yaml(raw="criteria: [[[\n")
    assert page.loaded.problems
    before = page.witness()
    seen = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **k: (seen.append(a[:1]), real(*a, **k))[1])
    answer = form_token.post(page.client, "/ai-review/retry/5")
    monkeypatch.setattr(sqlite3, "connect", real)
    assert answer.status_code == 302 and seen == [], seen
    said = flat(flashes(page.get()))
    assert "review.yaml cannot be used" in said, said
    assert page.witness() == before

    # The control: with the file usable again, the same press writes its row.
    page.review_yaml()
    form_token.post(page.client, "/ai-review/retry/5")
    assert page.witness()["ai_review"] == before["ai_review"] + 1
