"""D4: `posting.raw` is stored whole - readable JSON, or `{}` when the adapter had nothing.

`run.py` used to cut `json.dumps(item.raw)` at 200,000 characters, after serialising,
so a long payload was stored as bounded text that is not JSON. D4 removes the bound.

How this file is built: every run goes through `run.execute_in` with the real
Greenhouse adapter over a fake HTTP client (or a fake adapter for the `{}` case).
Each test module here builds its own harness; this one is a copy of the part of
`test_relabel.py` it needs. Preconditions use `pytest.fail`, never `assert`, so a
setup that no longer builds the situation is not read as a result.
"""
from __future__ import annotations

import copy
import json

import pytest

from vedetta import db as db_mod
from vedetta import reread
from vedetta import run as run_mod
from vedetta.adapters.base import RawPosting
from vedetta.adapters.greenhouse import GreenhouseAdapter
from vedetta.backfill import greenhouse_text
from vedetta.config import Config

TITLE = "Platform Engineer"
LOCATION = "Dublin, Ireland"
BODY = "You will run Kubernetes clusters for our customers and write Python every day."
# 224,000 characters.
PADDING = "Lorem ipsum dolor sit amet. " * 8000
BOUND = 200_000


# --- the database and the configuration --------------------------------------------

@pytest.fixture()
def conn(tmp_path):
    connection = db_mod.connect(tmp_path / "v.db")
    connection.execute(
        "INSERT INTO employer (id, key, display_name) VALUES (1, 'acme', 'Acme')")
    connection.commit()
    yield connection
    connection.close()


def _config(tmp_path) -> Config:
    return Config(root=tmp_path, settings={},
                  rules=copy.deepcopy({"profile": {}, "rules": []}),
                  profile_doc={})


def _watch(conn, platform: str) -> int:
    cur = conn.execute(
        "INSERT INTO source (employer_id, platform, identifier, verified_on) "
        "VALUES (1, ?, ?, '2026-10-08')", (platform, f"acme-{platform}"))
    conn.commit()
    return cur.lastrowid


def _run(conn, cfg) -> dict:
    return run_mod.execute_in(conn, cfg, run_mod.start_run(conn, "manual", False))


class _Listing:
    platform = "stub"
    items: list = []

    def __init__(self):
        self.notes = []
        self.incomplete = False

    def fetch(self, source, known_keys=None, detail_budget=None, progress=None):
        return list(self.items)


def _serve(monkeypatch, platform: str, items: list) -> None:
    cls = type(f"_Fake_{platform}", (_Listing,), {"platform": platform, "items": items})
    monkeypatch.setitem(run_mod.ADAPTERS, platform, cls)


class _Response:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _Board:
    """A Greenhouse board API answering one GET with a fixed list of jobs."""

    def __init__(self, jobs):
        self.jobs = jobs

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url):
        return _Response({"jobs": self.jobs})


def _serve_greenhouse(monkeypatch, jobs: list) -> None:
    """The real GreenhouseAdapter.fetch, with only the network replaced."""
    cls = type("_GreenhouseOffline", (GreenhouseAdapter,),
               {"client": lambda self: _Board(jobs)})
    monkeypatch.setitem(run_mod.ADAPTERS, "greenhouse", cls)


def _gh_job(job_id: int, title: str, content_text: str) -> dict:
    """A job as the board API returns it with content=true: escaped HTML."""
    return {"id": job_id, "title": title, "location": {"name": LOCATION},
            "absolute_url": f"https://boards.greenhouse.io/acme/jobs/{job_id}",
            "updated_at": "2026-11-01T09:00:00Z",
            "content": f"&lt;p&gt;{content_text}&lt;/p&gt;"}


def _precondition(condition: bool, message: str) -> None:
    """Not an assert, so a broken setup is never mistaken for a result."""
    if not condition:
        pytest.fail(f"precondition: {message}")


def _only_cell(conn, title: str):
    rows = conn.execute("SELECT id, raw FROM posting WHERE title=?", (title,)).fetchall()
    _precondition(len(rows) == 1, f"exactly one posting titled {title!r}, got {len(rows)}")
    return rows[0][0], rows[0][1]


# --- T1 ----------------------------------------------------------------------------

def test_d4_an_oversized_payload_is_stored_whole(conn, tmp_path, monkeypatch):
    """A job whose serialised form is over 400,000 characters comes back whole.

    Over 400,000 and not merely over 200,000: a bound raised to 400,000 instead of
    removed must also be caught. The content is non-ASCII on purpose."""
    _watch(conn, "greenhouse")
    job = _gh_job(1, TITLE, "Città è bella. " + BODY + PADDING + PADDING)
    # A copy taken before the run: the adapter stores `job` itself as `raw`, and an
    # in-place change to it must not move the expected value together with the stored one.
    expected = copy.deepcopy(job)
    _serve_greenhouse(monkeypatch, [job])
    _run(conn, _config(tmp_path))

    raw = expected
    serialised = json.dumps(raw, ensure_ascii=False)
    _precondition(len(serialised) > 400_000,
                  f"serialised payload over 400000, got {len(serialised)}")
    _precondition(any(ord(c) > 127 for c in serialised), "the payload has non-ASCII text")

    pid, cell = _only_cell(conn, TITLE)
    _precondition(cell is not None, "a raw cell was stored")
    assert json.loads(cell) == raw
    # Measured against json.dumps(raw, ensure_ascii=False), named here on purpose.
    assert len(cell) == len(json.dumps(raw, ensure_ascii=False))

    text, origin = conn.execute(
        "SELECT text, origin FROM posting_text WHERE posting_id=?", (pid,)).fetchone()
    assert text, "the item's text is not empty"
    assert text == greenhouse_text(cell, TITLE)
    assert origin == "first-sight"


# --- T2 ----------------------------------------------------------------------------

def test_d4_escaping_can_push_the_serialised_text_past_the_old_bound(
        conn, tmp_path, monkeypatch):
    """Content with a quote, a backslash, a newline and an e-grave: it is under 200,000
    characters, its serialised text is over. The assertion is on the exact bytes - a
    round trip would also hold under `ensure_ascii=True`."""
    unit = 'a"b\\c\nè'          # 7 characters, 10 once serialised
    content = unit * 25_000          # 175,000 characters, about 250,000 serialised
    _watch(conn, "greenhouse")
    job = _gh_job(2, TITLE, content)
    # A copy taken before the run: the adapter stores `job` itself as `raw`, and an
    # in-place change to it must not move the expected value together with the stored one.
    expected = copy.deepcopy(job)
    _serve_greenhouse(monkeypatch, [job])
    _run(conn, _config(tmp_path))

    raw = expected
    serialised = json.dumps(raw, ensure_ascii=False)
    _precondition(len(raw["content"]) <= BOUND < len(serialised),
                  f"len(content)={len(raw['content'])} <= {BOUND} < "
                  f"len(serialised)={len(serialised)}")
    _precondition(serialised != json.dumps(raw, ensure_ascii=True),
                  "ensure_ascii changes the serialisation of this payload")

    _, cell = _only_cell(conn, TITLE)
    assert cell == json.dumps(raw, ensure_ascii=False)


# --- T3 ----------------------------------------------------------------------------

def test_d4_a_posting_with_no_raw_is_stored_as_the_text_braces(
        conn, tmp_path, monkeypatch):
    """`RawPosting.raw` defaults to `{}`; the cell holds the text `{}`: never NULL,
    never the empty string. A guard on the contract "readable JSON or absent"."""
    _watch(conn, "workday")
    item = RawPosting(platform_key="k1", title=TITLE, location=LOCATION,
                      url="https://example.invalid/k1", text=BODY)
    _precondition(item.raw == {}, "the item was left with its default raw")
    _serve(monkeypatch, "workday", [item])
    _run(conn, _config(tmp_path))

    _, cell = _only_cell(conn, TITLE)
    assert cell is not None, "raw is never NULL"
    assert cell != "", "raw is never the empty string"
    assert cell == "{}"


# --- T5 ----------------------------------------------------------------------------

def test_d4_greenhouse_text_of_none_is_none_and_raises_nothing():
    """The guard is the `if raw` in `json.loads(raw) if raw else None`
    (in `greenhouse_text`, `vedetta/backfill.py`). `json.loads(None)` raises
    TypeError, which the `except ValueError` below it does not catch, so without
    the guard the whole command would stop on the first posting with no raw."""
    assert greenhouse_text(None, "T") is None


def test_d4_reread_entry_of_none_is_none_and_raises_nothing():
    """`reread._entry` must answer None for a posting whose raw is NULL.

    What holds that is the `if raw` in front of `json.loads`. Without it,
    `json.loads(None)` raises TypeError, and the `except ValueError` beneath it
    does not catch a TypeError, so a single row with a NULL raw would escape the
    function and stop the whole reread command. The guard looks like tidiness and
    is not; this is the test that fails when someone tidies it away.
    """
    assert reread._entry(None) is None
