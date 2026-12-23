"""A rebuilt digest files each posting as the run filed it: new, excluded or seeded.

Seeding is decided per source when a run starts (`run.is_seeding_source`): a source
with no sighting yet records what its board already holds as history, and those
postings are kept out of the digest. The run stores one flag, `run.seeding`, which is 1
only when every source was seeding. A run that polled the sources already watched plus
one just added stored 0, so a rebuild read from that flag alone (`vedetta digest --run
N`) put the new source's back catalogue under NEW AND WORKABLE, and `vedetta digest
--list` called the run NEVER REPORTED for postings it was never going to report.

The oracle here is the live run itself. Each scenario is run for real, with fake
boards, and the rebuilt report of a run must agree with the live report of the same
run on which postings are new, excluded and seeded, on each poll's seeding flag, and
on whether the run was a seeding run, whose digest is not sent:

* established sources plus one new source, every poll answering;
* established sources only;
* every source new (stored flag 1);
* a forced seeding run (`vedetta run --seed`) on established sources;
* established sources plus a new source whose poll fails;
* every source new and one poll failing: stored flag 1, but mailed live;
* one posting found on the same run by a new and an established source of one
  employer, in both polling orders, because the live rule depends on the order.

Every employer here is invented.
"""
from __future__ import annotations

import pytest

from vedetta import cli
from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import run as run_mod
from vedetta.adapters.base import AdapterError, RawPosting
from vedetta.api import reads
from vedetta.digest import outbox, rebuild, status

# A location the shipped example profile does not accept: such a posting is excluded.
ELSEWHERE = "Toronto, Canada"
HERE = "Dublin, Ireland"


class _Boards:
    """What each fake board lists, by the source's identifier; None is a failing
    board. The test changes it between runs."""

    def __init__(self):
        self.listings: dict[str, list | None] = {}

    def adapter(self):
        listings = self.listings

        class Board:
            def __init__(self):
                self.notes = []
                self.incomplete = False

            def fetch(self, source, known_keys=None, detail_budget=None,
                      progress=None):
                listing = listings[source["identifier"]]
                if listing is None:
                    raise AdapterError(f"HTTP 404: no board '{source['identifier']}'",
                                       http_status=404)
                return [RawPosting(platform_key=key, title=title, location=location)
                        for key, title, location in listing]

        return Board


@pytest.fixture()
def world(tmp_path, offline_config, monkeypatch):
    """Example Corp and Sample Ltd, watched from the start; Newcomer Inc, and a second
    source of Example Corp, verified only when a test adds them."""
    cfg = config_mod.load(tmp_path, offline_config)
    conn = db_mod.connect(cfg.db_path)
    for row in [(1, "example-corp", "Example Corp"), (2, "sample-ltd", "Sample Ltd"),
                (3, "newcomer-inc", "Newcomer Inc")]:
        conn.execute("INSERT INTO employer (id, key, display_name) VALUES (?,?,?)", row)
    for row in [(1, 1, "first", "examplecorp", "2026-12-22"),
                (2, 2, "second", "sampleltd", "2026-12-22"),
                (3, 3, "third", "newcomer", None)]:
        conn.execute("INSERT INTO source (id, employer_id, platform, identifier, "
                     "verified_on) VALUES (?,?,?,?,?)", row)
    conn.commit()
    boards = _Boards()
    for platform in ("first", "second", "third", "early", "later"):
        monkeypatch.setitem(run_mod.ADAPTERS, platform, boards.adapter())
    boards.listings.update({
        "examplecorp": [("ec-1", "Site Reliability Engineer", HERE)],
        "sampleltd": [("sl-1", "Platform Engineer", HERE)],
        "newcomer": [("nc-1", "Data Engineer", HERE),
                     ("nc-2", "Support Engineer", ELSEWHERE)],
    })
    world = type("World", (), {})()
    world.cfg, world.conn, world.boards, world.root = cfg, conn, boards, tmp_path
    world.config_dir = offline_config
    yield world
    conn.close()


def _verify(conn, source_id):
    conn.execute("UPDATE source SET verified_on='2026-12-22' WHERE id=?", (source_id,))
    conn.commit()


def _seeded_first(world):
    """The first run: Example Corp and Sample Ltd seed, nothing is sent."""
    report = run_mod.execute(world.conn, world.cfg, trigger="schedule")
    assert report["seeding"] is True
    return report


def _ids(report, bucket) -> list[int]:
    return sorted(p["posting_id"] for p in report[bucket])


def _titles(report, bucket) -> list[str]:
    return sorted(p["title"] for p in report[bucket])


def _flags(report) -> list[tuple]:
    return sorted((p["employer"], p["platform"], p["seeding"]) for p in report["polls"])


def _first_seen(conn, run_id) -> int:
    return conn.execute("SELECT COUNT(*) FROM posting WHERE first_seen_run=?",
                        (run_id,)).fetchone()[0]


def _agrees(world, live) -> dict:
    """The rebuilt report of the live run, checked against it."""
    rebuilt = rebuild.report_for(world.conn, world.cfg, live["run_id"])
    for bucket in ("new", "seeded", "excluded"):
        assert _ids(rebuilt, bucket) == _ids(live, bucket), bucket
    assert rebuilt["seeding"] is live["seeding"]
    assert _flags(rebuilt) == _flags(live)
    total = sum(len(rebuilt[b]) for b in ("new", "seeded", "excluded"))
    assert total == _first_seen(world.conn, live["run_id"])
    return rebuilt


def _stored(conn, run_id) -> int:
    return conn.execute("SELECT seeding FROM run WHERE id=?", (run_id,)).fetchone()[0]


def _state(conn, run_id) -> str:
    for row in status.finished_runs(conn):
        if row["id"] == run_id:
            return status.classify(row, set())
    raise AssertionError(f"run {run_id} is not finished")


def _mixed_run(world):
    """Example Corp and Sample Ltd established, each with one posting more; Newcomer
    Inc added, its back catalogue listed twice over (two keys for one posting)."""
    _seeded_first(world)
    _verify(world.conn, 3)
    world.boards.listings["examplecorp"].append(("ec-2", "Backend Developer", HERE))
    world.boards.listings["sampleltd"].append(("sl-2", "Mobile Developer", ELSEWHERE))
    world.boards.listings["newcomer"].append(("nc-1b", "Data Engineer", HERE))
    return run_mod.execute(world.conn, world.cfg, trigger="manual")


def test_a_new_source_beside_established_ones_is_rebuilt_as_seeded(world):
    """The defect: the run stores 0, and its new source's postings were seeded."""
    live = _mixed_run(world)

    assert _stored(world.conn, live["run_id"]) == 0
    assert live["seeding"] is False
    assert _titles(live, "new") == ["Backend Developer"]
    assert _titles(live, "excluded") == ["Mobile Developer"]
    assert _titles(live, "seeded") == ["Data Engineer", "Support Engineer"]
    rebuilt = _agrees(world, live)
    assert _titles(rebuilt, "seeded") == ["Data Engineer", "Support Engineer"]
    # A posting with several sightings on the run is counted once.
    data_engineer = [p["posting_id"] for p in rebuilt["seeded"]
                     if p["title"] == "Data Engineer"][0]
    assert world.conn.execute(
        "SELECT COUNT(*) FROM sighting WHERE posting_id=? AND run_id=?",
        (data_engineer, live["run_id"])).fetchone()[0] == 2
    assert len(rebuilt["new"]) + len(rebuilt["seeded"]) + len(rebuilt["excluded"]) \
        == _first_seen(world.conn, live["run_id"]) == 4


def test_digest_run_stdout_does_not_mail_the_new_sources_back_catalogue(world,
                                                                        capsys):
    live = _mixed_run(world)
    capsys.readouterr()
    code = cli.main(["--root", str(world.root), "--config-dir", world.config_dir,
                     "digest", "--run", str(live["run_id"]), "--stdout"])
    assert code == 0
    body = capsys.readouterr().out
    lines = [line.strip() for line in body.splitlines()]
    assert "NEW AND WORKABLE (1)" in lines
    assert "* Example Corp - Backend Developer" in lines
    assert "SEEDED 2 existing postings from 1 newly" in lines
    assert "watched source(s): Newcomer Inc." in lines
    assert "Data Engineer" not in body and "Support Engineer" not in body


def test_digest_list_counts_only_what_the_run_would_have_reported(world, capsys):
    """Not NEVER REPORTED for the seeded alone; NEVER REPORTED when it found news."""
    _seeded_first(world)
    _verify(world.conn, 3)
    quiet = run_mod.execute(world.conn, world.cfg, trigger="manual")
    assert _titles(quiet, "seeded") == ["Data Engineer", "Support Engineer"]
    assert quiet["new"] == [] and quiet["excluded"] == []
    world.boards.listings["examplecorp"].append(("ec-2", "Backend Developer", HERE))
    news = run_mod.execute(world.conn, world.cfg, trigger="manual")

    assert _state(world.conn, quiet["run_id"]) == status.NOTHING_TO_REPORT
    assert _state(world.conn, news["run_id"]) == status.NEVER_REPORTED
    rows = {row["id"]: row for row in status.finished_runs(world.conn)}
    assert (rows[quiet["run_id"]]["first_seen"], rows[quiet["run_id"]]["seeded"]) == (2, 2)
    assert (rows[news["run_id"]]["first_seen"], rows[news["run_id"]]["seeded"]) == (1, 0)
    capsys.readouterr()
    assert cli.main(["--root", str(world.root), "--config-dir", world.config_dir,
                     "digest", "--list"]) == 0
    out = capsys.readouterr().out
    listed = {int(line.split()[0]): line for line in out.splitlines()
              if line.strip() and line.split()[0].isdigit()}
    assert listed[quiet["run_id"]].endswith("nothing to report")
    assert listed[news["run_id"]].endswith("NEVER REPORTED")
    assert "1 run(s) found postings and reported none of them: " \
           "1 workable in total." in out
    # The interface's `runs` answers the same states.
    states = {r["id"]: r["digest"] for r in reads.runs(world.cfg.db_path)["runs"]}
    assert states[quiet["run_id"]] == "nothing_to_report"
    assert states[news["run_id"]] == "never_reported"


def test_established_sources_only(world):
    _seeded_first(world)
    world.boards.listings["examplecorp"].append(("ec-2", "Backend Developer", HERE))
    world.boards.listings["sampleltd"].append(("sl-2", "Mobile Developer", ELSEWHERE))
    live = run_mod.execute(world.conn, world.cfg, trigger="manual")

    assert _titles(live, "new") == ["Backend Developer"]
    assert _titles(live, "excluded") == ["Mobile Developer"]
    assert live["seeded"] == [] and live["seeding"] is False
    _agrees(world, live)
    assert _state(world.conn, live["run_id"]) == status.NEVER_REPORTED


def test_every_source_new(world):
    live = _seeded_first(world)

    assert _stored(world.conn, live["run_id"]) == 1
    assert _titles(live, "seeded") == ["Platform Engineer", "Site Reliability Engineer"]
    _agrees(world, live)
    assert _state(world.conn, live["run_id"]) == status.SEEDED


def test_a_forced_seeding_run_on_established_sources(world):
    _seeded_first(world)
    world.boards.listings["examplecorp"].append(("ec-2", "Backend Developer", HERE))
    world.boards.listings["sampleltd"].append(("sl-2", "Mobile Developer", ELSEWHERE))
    live = run_mod.execute(world.conn, world.cfg, trigger="manual", force_seed=True)

    assert _stored(world.conn, live["run_id"]) == 1
    assert live["seeding"] is True
    assert _titles(live, "seeded") == ["Backend Developer", "Mobile Developer"]
    assert live["new"] == [] and live["excluded"] == []
    _agrees(world, live)
    assert _state(world.conn, live["run_id"]) == status.SEEDED


def test_a_new_source_whose_poll_fails_beside_established_ones(world):
    _seeded_first(world)
    _verify(world.conn, 3)
    world.boards.listings["newcomer"] = None
    world.boards.listings["examplecorp"].append(("ec-2", "Backend Developer", HERE))
    live = run_mod.execute(world.conn, world.cfg, trigger="manual")

    assert _stored(world.conn, live["run_id"]) == 0
    assert live["seeding"] is False
    assert _titles(live, "new") == ["Backend Developer"] and live["seeded"] == []
    assert ("Newcomer Inc", "third", True) in _flags(live)
    _agrees(world, live)


def test_every_source_new_and_one_failing_is_rebuilt_to_be_mailed(world, capsys):
    """Stored as a seeding run, but mailed live because a poll failed: the rebuild
    is not a seeding run either, so `vedetta digest --run N` queues it."""
    world.boards.listings["sampleltd"] = None
    live = run_mod.execute(world.conn, world.cfg, trigger="manual")

    assert _stored(world.conn, live["run_id"]) == 1
    assert live["seeding"] is False
    assert _titles(live, "seeded") == ["Site Reliability Engineer"]
    _agrees(world, live)
    capsys.readouterr()
    assert cli.main(["--root", str(world.root), "--config-dir", world.config_dir,
                     "digest", "--run", str(live["run_id"])]) == 0
    assert "digest queued" in capsys.readouterr().out
    queued = [p for p in outbox.pending(world.cfg.db_path)
              if p.run_id == live["run_id"]]
    assert len(queued) == 1
    lines = [line.strip() for line in queued[0].body.splitlines()]
    assert "FAILED  Sample Ltd (second)" in lines
    assert "Site Reliability Engineer" not in queued[0].body


@pytest.mark.parametrize("platform, expected", [
    # Polled in the order of `run.verified_sources`: employer, then platform. "early"
    # comes before "first", so the new source creates the posting and the run files
    # it as seeded; "later" comes after, so the established source creates it and it
    # is new. The rebuild must follow either way.
    ("early", "seeded"),
    ("later", "new"),
])
def test_a_posting_found_by_a_new_and_an_established_source(world, platform,
                                                             expected):
    _seeded_first(world)
    world.conn.execute("INSERT INTO source (id, employer_id, platform, identifier, "
                       "verified_on) VALUES (4, 1, ?, 'examplecorp-two', "
                       "'2026-12-22')", (platform,))
    world.conn.commit()
    world.boards.listings["examplecorp"].append(("ec-2", "Backend Developer", HERE))
    world.boards.listings["examplecorp-two"] = [("two-9", "Backend Developer", HERE)]
    live = run_mod.execute(world.conn, world.cfg, trigger="manual")

    assert _titles(live, expected) == ["Backend Developer"]
    shared = live[expected][0]["posting_id"]
    assert world.conn.execute(
        "SELECT COUNT(DISTINCT source_id) FROM sighting WHERE posting_id=? "
        "AND run_id=?", (shared, live["run_id"])).fetchone()[0] == 2
    _agrees(world, live)
