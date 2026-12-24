"""The not-watched report says what the gap leaves behind (backlog D15).

`run.unwatched` lists the same employers as ever; each row now also carries the
open postings still counted, when they were last seen, when a source was last
polled, and which kind of gap it is. No count changes.
"""
from __future__ import annotations

import importlib

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.digest import render


def _fill(conn):
    x = conn.execute
    for eid, key, name, enabled in [
        (1, "switched-off-co", "Switched Off Co", 1),
        (2, "never-confirmed-co", "Never Confirmed Co", 1),
        (3, "watched-co", "Watched Co", 1),
        (4, "empty-co", "Empty Co", 1),
        (5, "disabled-employer-co", "Disabled Employer Co", 0),
    ]:
        x("INSERT INTO employer (id, key, display_name, careers_url, enabled) "
          "VALUES (?,?,?,?,?)", (eid, key, name, f"https://{key}.invalid/jobs", enabled))
    for sid, eid, platform, verified, enabled in [
        (1, 1, "greenhouse", "2026-11-01", 0),   # verified, switched off
        (2, 1, "ashby", None, 1),                # enabled, never verified
        (3, 2, "ashby", None, 1),                # never verified
        (4, 3, "greenhouse", "2026-11-01", 1),   # watched
        (5, 4, "greenhouse", None, 1),
    ]:
        x("INSERT INTO source (id, employer_id, platform, identifier, verified_on, "
          "enabled) VALUES (?,?,?,?,?,?)",
          (sid, eid, platform, f"id{sid}", verified, enabled))
    for rid in (1, 2, 3, 4):
        x("INSERT INTO run (id, started_at, finished_at, trigger, state) "
          "VALUES (?,?,?,?,?)",
          (rid, f"2026-12-0{rid}T06:00:00+00:00", f"2026-12-0{rid}T06:10:00+00:00",
           "cron", "finished"))
    # Employer 1 polled (source 1) in runs 1 and 2: the latest is run 2.
    for rid, sid in [(1, 1), (2, 1), (3, 4)]:
        x("INSERT INTO source_poll (run_id, source_id, outcome) VALUES (?,?,'ok')",
          (rid, sid))
    for pid, eid, first, last, closed in [
        (1, 1, 1, 2, None), (2, 1, 1, 3, None),   # open, newest seen by run 3
        (3, 1, 1, 4, 4), (4, 1, 1, 1, 2),         # closed: not counted, run 4 ignored
        (5, 2, 1, 1, None),
        (6, 3, 1, 3, None),                       # watched employer
        (7, 4, 1, 1, 2),                          # only closed
    ]:
        x("INSERT INTO posting (id, employer_id, title, title_norm, first_seen_run, "
          "last_seen_run, closed_run) VALUES (?,?,?,?,?,?,?)",
          (pid, eid, f"Role {pid}", f"role {pid}", first, last, closed))
    conn.commit()


def _conn(tmp_path):
    conn = db_mod.connect(tmp_path / "v.db")
    _fill(conn)
    return conn


def test_unwatched_rows_carry_the_new_fields(tmp_path):
    rows = {r["display_name"]: r for r in run_mod.unwatched(_conn(tmp_path))}
    # Watched, disabled, and enabled-but-unverified-only employers: only the right ones.
    assert set(rows) == {"Switched Off Co", "Never Confirmed Co", "Empty Co"}
    off = rows["Switched Off Co"]
    assert (off["open_postings"], off["last_seen"], off["last_polled"], off["gap"]) == (
        2, "2026-12-03", "2026-12-02", "route switched off")
    assert off["key"] == "switched-off-co"
    never = rows["Never Confirmed Co"]
    assert (never["open_postings"], never["last_seen"], never["last_polled"],
            never["gap"]) == (1, "2026-12-01", None, "never confirmed")
    empty = rows["Empty Co"]
    assert (empty["open_postings"], empty["last_seen"], empty["last_polled"],
            empty["gap"]) == (0, None, None, "never confirmed")


def _report(rows):
    return {"run_id": 9, "seeding": False, "polls": [], "new": [], "seeded": [],
            "excluded": [], "excluded_reasons": {}, "closed": 0, "sources": 1,
            "unwatched": rows}


def test_the_digest_text_says_count_date_and_gap(tmp_path):
    body = render.render_text(_report(run_mod.unwatched(_conn(tmp_path))))
    lines = body.splitlines()
    head = "NOT WATCHED - no confirmed route exists for these employers:"
    i = lines.index(head)
    block = lines[i:i + 10]
    assert ("  Switched Off Co - https://switched-off-co.invalid/jobs") in block
    assert ("      2 open postings still counted, last seen 2026-12-03 - "
            "route switched off") in block
    assert ("      1 open posting still counted, last seen 2026-12-01 - "
            "never confirmed") in block
    assert "      no open postings - never confirmed" in block
    assert ("  (listed so the gap is visible; absence here would look like silence)"
            in block)


def test_the_digest_still_renders_a_row_without_the_new_fields():
    body = render.render_text(_report([{"display_name": "Old Row",
                                        "careers_url": None}]))
    lines = body.splitlines()
    assert "  Old Row" in lines
    # No empty detail line under it: the footer follows the name directly.
    assert lines[lines.index("  Old Row") + 1].startswith("  (listed so the gap is visible")


def test_the_dashboard_table_shows_the_fields_and_links_the_count(
        tmp_path, monkeypatch, offline_config):
    monkeypatch.setenv("VEDETTA_ROOT", str(tmp_path))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", offline_config)
    from vedetta.web import app as app_module
    importlib.reload(app_module)
    cfg = config_mod.load(tmp_path, offline_config)
    conn = db_mod.connect(cfg.db_path)
    _fill(conn)
    conn.close()
    application = app_module.create_app()
    application.config.update(TESTING=True)
    page = application.test_client().get("/").data.decode("utf-8")
    block = page[page.index("<h2>Not watched</h2>"):]
    block = block[:block.index("</table>")]
    for header in ("Open postings", "Last seen", "Last polled", "Gap"):
        assert f"<th>{header}</th>" in block
    assert ">2</a>" in block and "employer=switched-off-co" in block
    assert "2026-12-03" in block and "2026-12-02" in block
    assert "route switched off" in block and "never confirmed" in block
