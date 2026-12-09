"""Past its detail budget a poll leaves a new posting out - proven through `execute_in`.

`tests/test_detail_budget.py` proves the Workday adapter on its own. This file drives
the path a real run takes: `run.execute_in` -> `run.poll` (which passes the production
budget of 150 once a source is no longer seeding) -> `reconcile` -> `posting_text` and
the labels -> the report the digest is rendered from. A deferral that the adapter
declared but the run lost, or a posting recorded from its listing alone, shows up here
and not in an adapter test.

The board is the real `WorkdayAdapter.fetch` over an offline stand-in client, so the
text formula is the adapter's own (`workday.py`, `" \\n".join(p for p in parts if p)`).

Three runs:

1. a first pass over 151 postings: seeding, no budget, every advert read;
2. the same 151 plus 160 new, budget 150: 150 created whole, 10 left out and declared
   in one note, the poll `partial` (SHORT), and not one row whose text is the
   listing-only join;
3. the 10 arrive as new, carrying their advert - and a body-scoped rule matching a
   word only the advert contains labels them, which a listing-only text never could.
"""
from __future__ import annotations

import yaml

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.adapters import workday
from vedetta.adapters.workday import WorkdayAdapter
from vedetta.digest import render

ENDPOINT = "https://bottega.wd3.myworkdayjobs.com/wday/cxs/bottega/Careers/jobs"
EMPLOYER = "Bottega"
DEFERRAL = "not read and not recorded on this poll"

# Only the advert says it: not a title, not a location, not a word in the example
# rules' patterns. A body-scoped rule matching it can fire only on a text that holds
# the advert.
ADVERT_WORD = "zymurgy"
ADVERT_RULE = {
    "id": "advert-only-word", "kind": "note", "severity": "info", "field": "body",
    "when": rf"(?i)\b{ADVERT_WORD}\b",
    "explain": "the advert mentions zymurgy",
}


class _Response:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class _Client:
    """The Workday CXS API for one board: POST pages the listing, GET is the advert."""

    def __init__(self, entries):
        self.entries = entries

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, headers=None):
        offset, limit = json["offset"], json["limit"]
        return _Response({"jobPostings": self.entries[offset: offset + limit],
                          "total": len(self.entries)})

    def get(self, url):
        n = url.rsplit("-", 1)[-1]
        return _Response({"jobPostingInfo": {
            "jobDescription": f"<p>Advert {n}: brewing and {ADVERT_WORD} team.</p>",
            "location": "Dublin, Ireland"}})


def _entry(i):
    # "2 Locations" is what the listing really says for a multi-site posting; the
    # detail replaces it. A listing-only row would keep it.
    return {"title": f"Role {i}", "externalPath": f"/job/Dublin/Role-{i}",
            "locationsText": "2 Locations", "postedOn": "Posted Today"}


def _listing_only(title, location):
    """The adapter's own text for a posting whose advert it did not read."""
    return " \n".join(p for p in [title, location] if p)


def _setup(tmp_path, offline_config, monkeypatch, board):
    monkeypatch.setattr(workday, "POLITE_DELAY", 0)
    cls = type("_WorkdayOffline", (WorkdayAdapter,),
               {"client": lambda self: _Client(list(board))})
    monkeypatch.setitem(run_mod.ADAPTERS, "workday", cls)

    # The offline config, plus one body-scoped rule. `config._pick` prefers the real
    # file over the shipped example, so a rules.yaml beside the example is what loads.
    with open(f"{offline_config}/rules.example.yaml", encoding="utf-8") as fh:
        rules = yaml.safe_load(fh)
    rules["rules"].append(dict(ADVERT_RULE))
    with open(f"{offline_config}/rules.yaml", "w", encoding="utf-8") as fh:
        yaml.safe_dump(rules, fh, allow_unicode=True, sort_keys=False)
    cfg = config_mod.load(tmp_path, offline_config)
    assert cfg.sources_used["rules"] == "rules.yaml", cfg.sources_used
    assert any(r.get("id") == ADVERT_RULE["id"] for r in cfg.rules["rules"])

    conn = db_mod.connect(tmp_path / "t.db")
    conn.execute("INSERT INTO employer (id, key, display_name, channel, enabled) "
                 f"VALUES (70, 'bottega', '{EMPLOYER}', 'private', 1)")
    conn.execute("INSERT INTO source (id, employer_id, platform, identifier, endpoint, "
                 "enabled, verified_on) VALUES (70, 70, 'workday', 'bottega', ?, 1, "
                 "'2026-01-01')", (ENDPOINT,))
    conn.commit()
    return conn, cfg


def _run(conn, cfg):
    run_id = run_mod.start_run(conn, trigger="test", seeding=False)
    return run_id, run_mod.execute_in(conn, cfg, run_id)


def _created(conn, run_id):
    return conn.execute(
        "SELECT p.id, p.title, p.location, t.text FROM posting p "
        "LEFT JOIN posting_text t ON t.posting_id = p.id "
        "WHERE p.first_seen_run=? ORDER BY p.id", (run_id,)).fetchall()


def _poll_note(conn, run_id):
    return conn.execute("SELECT outcome, note FROM source_poll WHERE run_id=? "
                        "AND source_id=70", (run_id,)).fetchone()


def _report_poll(report):
    return next(p for p in report["polls"] if p["employer"] == EMPLOYER)


def test_past_the_budget_a_run_leaves_new_postings_out_and_reads_them_later(
        tmp_path, offline_config, monkeypatch):
    board = [_entry(i) for i in range(151)]
    conn, cfg = _setup(tmp_path, offline_config, monkeypatch, board)

    # ---- Run 1: the first pass. Seeding, so no budget: every advert is read.
    run1, report1 = _run(conn, cfg)
    rows = _created(conn, run1)
    assert len(rows) == 151, f"run 1 created {len(rows)}, expected 151"
    assert len(report1["seeded"]) == 151
    assert all(text and ADVERT_WORD in text for _, _, _, text in rows), (
        "every posting of the first pass carries its advert")
    outcome, note = _poll_note(conn, run1)
    assert outcome == "ok" and note is None, (outcome, note)
    assert _report_poll(report1)["note"] is None

    # ---- Run 2: 160 new on a board the run already knows, budget 150.
    board.extend(_entry(i) for i in range(151, 311))
    run2, report2 = _run(conn, cfg)
    rows = _created(conn, run2)
    assert len(rows) == 150, (
        f"run 2 created {len(rows)} postings; past the budget of 150 a new posting "
        f"must be left out, not recorded from its listing")
    thin = [(pid, title) for pid, title, location, text in rows
            if text == _listing_only(title, location)]
    assert thin == [], (
        f"{len(thin)} postings were recorded with the listing-only text, their advert "
        f"never read: {thin[:3]}")
    all_thin = conn.execute(
        "SELECT COUNT(*) FROM posting p JOIN posting_text t ON t.posting_id=p.id "
        "WHERE t.text = p.title || ' \n' || p.location").fetchone()[0]
    assert all_thin == 0, f"{all_thin} listing-only rows in the whole table"
    assert all(ADVERT_WORD in text for _, _, _, text in rows)
    assert len(report2["new"]) + len(report2["excluded"]) == 150

    outcome, note = _poll_note(conn, run2)
    assert outcome == "partial", (
        f"a deferral leaves adverts unread, so the poll is short: it was {outcome}")
    assert note is not None and DEFERRAL in note, note
    assert note.startswith("10 adverts were not read and not recorded on this poll: "
                           "the detail budget of 150 was spent."), note
    assert "and 8 more" in note, note
    poll2 = _report_poll(report2)
    assert poll2["outcome"] == "partial"
    assert poll2["note"] == note, "the report the digest is built from carries it"
    body = render.render_text(report2)
    assert f"SHORT   {EMPLOYER} (workday)" in body
    assert DEFERRAL in body

    read2 = {title for _, title, _, _ in rows}
    deferred = [f"Role {i}" for i in range(151, 311) if f"Role {i}" not in read2]
    assert len(deferred) == 10, deferred

    # ---- Run 3: the ten left out arrive as new, whole, and are judged on the advert.
    run3, report3 = _run(conn, cfg)
    rows = _created(conn, run3)
    assert sorted(title for _, title, _, _ in rows) == sorted(deferred), (
        f"run 3 created {len(rows)} postings; the 10 deferred on run 2 should arrive "
        f"as new now")
    for pid, title, location, text in rows:
        n = title.rsplit(" ", 1)[-1]
        assert text and f"Advert {n}" in text and ADVERT_WORD in text, (title, text)
        assert location == "Dublin, Ireland", (title, location)
        labelled = conn.execute(
            "SELECT 1 FROM label WHERE posting_id=? AND rule_id=?",
            (pid, ADVERT_RULE["id"])).fetchone()
        assert labelled, f"{title}: the body-scoped rule did not fire on its advert"
    assert len(report3["new"]) + len(report3["excluded"]) == 10
    outcome, note = _poll_note(conn, run3)
    assert outcome == "ok" and note is None, (outcome, note)
    assert _report_poll(report3)["note"] is None
