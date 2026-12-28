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

The seeded postings that pass the rules are named once, under SEEDED AND WORKABLE, and
never in the NEW list; one that an established source also sighted on the same run
carries the same-run note, in the live and the rebuilt digest alike.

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
from vedetta.digest import dispatch, outbox, rebuild, render, status

# A location the shipped example profile does not accept: such a posting is excluded.
ELSEWHERE = "Toronto, Canada"
HERE = "Dublin, Ireland"
RULE = "-" * 62
NOTE = " [also seen this run by an established source: possibly new]"


def _section(lines: list[str], heading: str) -> list[str]:
    """The stripped lines under the heading that starts with `heading`, up to the next
    heading (a line over a rule). The NEW list's lower-ranked group is part of it.
    [] when the heading is absent."""
    starts = [i for i, line in enumerate(lines) if line.startswith(heading)]
    if not starts:
        return []
    out = []
    for i in range(starts[0] + 2, len(lines)):
        following = lines[i + 1] if i + 1 < len(lines) else None
        if following == RULE and lines[i] != "Lower ranked - shown, not hidden":
            break
        out.append(lines[i])
    while out and not out[-1]:
        out.pop()
    return out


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
    new = _section(lines, "NEW AND WORKABLE")
    assert "* Example Corp - Backend Developer" in new
    assert "SEEDED 2 existing postings from 1 newly" in lines
    assert "watched source(s): Newcomer Inc." in lines
    # The workable one of the back catalogue is named once, in its own block, and
    # never as news; the excluded one is not listed at all.
    assert "SEEDED AND WORKABLE (1)" in lines
    assert _section(lines, "SEEDED AND WORKABLE") == [
        "- Newcomer Inc - Data Engineer | Dublin, Ireland | published date not supplied"]
    assert not any("Data Engineer" in line for line in new)
    assert body.count("Data Engineer") == 1
    assert "Support Engineer" not in body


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
    assert "SEEDED AND WORKABLE (1)" in lines
    assert any("Site Reliability Engineer" in line
               for line in _section(lines, "SEEDED AND WORKABLE"))
    assert not any("Site Reliability Engineer" in line
                   for line in _section(lines, "NEW AND WORKABLE"))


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


# --------------------------------------------- the block and the same-run note

def _block(report) -> list[str]:
    """The SEEDED AND WORKABLE block of a report's digest, as rendered."""
    lines = [line.strip() for line in render.render_text(report).splitlines()]
    return _section(lines, "SEEDED AND WORKABLE")


def _flagged(report) -> dict[str, bool]:
    return {p["title"]: p["same_run_established"] for p in report["seeded"]}


def _second_source(world, platform, listing):
    """A second source of Example Corp, new on the next run."""
    world.conn.execute("INSERT INTO source (id, employer_id, platform, identifier, "
                       "verified_on) VALUES (4, 1, ?, 'examplecorp-two', "
                       "'2026-12-22')", (platform,))
    world.conn.commit()
    world.boards.listings["examplecorp-two"] = listing


def test_the_live_and_the_rebuilt_digest_print_the_same_block_and_notes(world):
    """Established sources plus new ones: Newcomer Inc, and a second Example Corp
    source polled before the first, which also lists the established source's new
    posting. Only the block is compared: the bodies differ by design (the time, the
    REBUILT banner, the closed count, the not-watched list)."""
    _seeded_first(world)
    _verify(world.conn, 3)
    _second_source(world, "early", [("two-9", "Backend Developer", HERE),
                                    ("two-8", "Platform Engineer II", HERE)])
    world.boards.listings["examplecorp"].append(("ec-2", "Backend Developer", HERE))
    live = run_mod.execute(world.conn, world.cfg, trigger="manual")
    rebuilt = _agrees(world, live)

    assert _flagged(live) == _flagged(rebuilt) == {
        "Backend Developer": True, "Platform Engineer II": False,
        "Data Engineer": False, "Support Engineer": False}
    block = _block(live)
    assert block == _block(rebuilt)
    assert len(block) == 3
    assert all(line.endswith(" | Dublin, Ireland | published date not supplied")
               for line in block)
    assert sum(NOTE in line for line in block) == 1
    assert any(line.startswith(f"- Example Corp - Backend Developer{NOTE} | ")
               for line in block)


@pytest.mark.parametrize("platform, bucket, note", [
    # As in the test above this section: "early" is polled before the established
    # source and creates the posting, which is seeded and carries the note; "later"
    # is polled after it, so the posting is new and nothing carries the note.
    ("early", "seeded", True),
    ("later", "new", False),
])
def test_the_note_follows_the_polling_order(world, platform, bucket, note):
    _seeded_first(world)
    _second_source(world, platform, [("two-9", "Backend Developer", HERE),
                                     ("two-8", "Platform Engineer II", HERE)])
    world.boards.listings["examplecorp"].append(("ec-2", "Backend Developer", HERE))
    live = run_mod.execute(world.conn, world.cfg, trigger="manual")
    rebuilt = _agrees(world, live)

    assert "Backend Developer" in _titles(live, bucket)
    expected = {"Platform Engineer II": False}     # the new source's alone
    if note:
        expected["Backend Developer"] = True
    assert _flagged(live) == _flagged(rebuilt) == expected
    for report in (live, rebuilt):
        assert render.render_text(report).count(NOTE) == (1 if note else 0)


def test_a_sighting_on_another_run_gives_no_note(world):
    """The established source lists the seeded posting only on the run after: the
    rebuild of the seeding run must not mark it."""
    _seeded_first(world)
    _second_source(world, "early", [("two-9", "Backend Developer", HERE)])
    seeding = run_mod.execute(world.conn, world.cfg, trigger="manual")
    assert _flagged(seeding) == {"Backend Developer": False}
    world.boards.listings["examplecorp"].append(("ec-2", "Backend Developer", HERE))
    run_mod.execute(world.conn, world.cfg, trigger="manual")
    posting = seeding["seeded"][0]["posting_id"]
    assert world.conn.execute(
        "SELECT COUNT(*) FROM sighting WHERE posting_id=? AND source_id=1",
        (posting,)).fetchone()[0] == 1

    rebuilt = rebuild.report_for(world.conn, world.cfg, seeding["run_id"])
    assert _flagged(rebuilt) == {"Backend Developer": False}
    assert NOTE not in render.render_text(rebuilt)


class _Notes:
    """A reporter that keeps its notes and ignores everything else it is told."""

    def __init__(self):
        self.notes: list[str] = []

    def note(self, text):
        self.notes.append(text)

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


def test_a_failing_note_query_drops_the_note_and_nothing_else(world, monkeypatch):
    def broken(conn, run_id, seeding):
        raise RuntimeError("note query broken on purpose")

    _seeded_first(world)
    _verify(world.conn, 3)
    _second_source(world, "early", [("two-9", "Backend Developer", HERE)])
    world.boards.listings["examplecorp"].append(("ec-2", "Backend Developer", HERE))
    monkeypatch.setattr(run_mod.rebuild_mod, "same_run_established", broken)
    reporter = _Notes()
    live = run_mod.execute(world.conn, world.cfg, trigger="manual", reporter=reporter)
    outcome = dispatch.dispatch(world.conn, world.cfg, live)

    assert outcome.action == "queued", outcome.detail
    assert _flagged(live) == {"Backend Developer": False, "Data Engineer": False,
                              "Support Engineer": False}
    assert ("same-run note not computed, no seeded posting marked: "
            "note query broken on purpose") in reporter.notes
    queued = [p for p in outbox.pending(world.cfg.db_path)
              if p.run_id == live["run_id"]]
    assert len(queued) == 1
    lines = [line.strip() for line in queued[0].body.splitlines()]
    assert "SEEDED AND WORKABLE (2)" in lines
    assert NOTE not in queued[0].body
