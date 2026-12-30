"""Command line entry point.

    vedetta init          create the database and load the watchlist
    vedetta run           poll, reconcile, label, and send the digest
    vedetta run --stdout  the same, printing instead of sending
    vedetta run --record DIR  the same, also writing one capture per source to DIR
                          (never inside the project root; on a copy only)
    vedetta replay DIR    the current adapters on those captures: no network, no
                          database; per source identical, differs or not replayable
    vedetta replay DIR --guard  the same, plus whether the runner's guard would
                          refuse each replayed poll
    vedetta check         read-only integrity report
    vedetta dedupe        postings stored twice because a source answered twice
    vedetta relabel       re-apply rules and profile to stored postings
    vedetta backfill-text store the text of older postings, where raw still has it
    vedetta reread-text   re-read the advert of postings whose stored text is
                          only their listing row
    vedetta digest --run N  rebuild and queue a run's digest that never went out
    vedetta ai-review     the optional AI review: report, probe, show, queue, retry,
                          drain (everything of it is imported inside that one
                          function, so that a broken or missing review package cannot
                          stop a run)
    vedetta api v1 VERB   the agent interface's reads: one JSON answer on stdout
                          (docs/agent-interface.md)
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import backfill as backfill_mod
from . import boundary as boundary_mod
from . import config as config_mod
from . import db as db_mod
from . import dedupe as dedupe_mod
from . import facets
from . import reread as reread_mod
from . import run as run_mod
from .adapters import capture as capture_mod
from .api import core as api_core
from .api import reads as api_reads
from .digest import dispatch as dispatch_mod
from .digest import outbox, rebuild
from .digest import status as status_mod
from .runlock import LockLost, RunInProgress, acquire


def _load(args):
    cfg = config_mod.load(args.root, args.config_dir)
    return cfg


def cmd_init(args) -> int:
    cfg = _load(args)
    conn = db_mod.connect(cfg.db_path)
    counts = config_mod.sync_watchlist(conn, cfg.watchlist)
    print(f"database : {cfg.db_path}")
    print(f"config   : {', '.join(f'{k}={v}' for k, v in cfg.sources_used.items())}")
    print(f"employers: {counts['employers']}")
    print(f"sources  : {counts['sources']} "
          f"({counts['unverified']} without verified_on, which will NOT be polled)")
    if counts["unverified"]:
        print("           a source is only polled once a human has confirmed it by")
        print("           looking at real postings - see docs/brainstorm/S03-discovery.md")
    conn.close()
    return 0


def inside_root(root, directory) -> bool:
    """Whether `directory` is the project root or anywhere under it."""
    root = Path(root).resolve()
    directory = Path(directory).resolve()
    return directory == root or root in directory.parents


def cmd_run(args) -> int:
    recorder = None
    if args.record is not None:
        # Captures hold real employer data. This refusal is a convenience, NOT the
        # leak protection: under Docker the only root known here is the container's,
        # which says nothing about a host path. The protection is the `.gitignore`
        # rule for CAPTURE_SUFFIX, which every capture's name ends in.
        if inside_root(args.root, args.record):
            print(f"refused: --record {args.record} is inside the project root "
                  f"{Path(args.root).resolve()}. Captures hold real employer data; "
                  f"write them outside the repository", file=sys.stderr)
            return 2
        # Before anything is polled: a capture that fails to write comes after its
        # poll is committed, and would stop the run halfway through the sources.
        problem = capture_mod.prepare_directory(args.record)
        if problem is not None:
            print(f"refused: --record {problem}", file=sys.stderr)
            return 2
        recorder = capture_mod.Recorder(args.record)
    cfg = _load(args)
    conn = db_mod.connect(cfg.db_path)
    config_mod.sync_watchlist(conn, cfg.watchlist)

    lock_path = cfg.db_path.parent / "run.lock"
    try:
        with acquire(lock_path, owner=f"cli:{args.trigger}"):
            if recorder is None:
                report = run_mod.execute(conn, cfg, trigger=args.trigger,
                                         force_seed=args.seed)
            else:
                report = run_mod.execute(conn, cfg, trigger=args.trigger,
                                         force_seed=args.seed, recorder=recorder)
    except RunInProgress as exc:
        print(f"skipped: {exc}", file=sys.stderr)
        conn.close()
        return 3
    except LockLost as exc:
        # Not 3: this run did start, and stopped. The scheduled wrapper mails a
        # failure for any status but 0, and this is one the reader must hear of.
        print(f"stopped: {exc}", file=sys.stderr)
        run_id = getattr(exc, "run_id", None)
        if run_id is not None:
            print(f"run {run_id}'s new postings are in no email, and the next run will "
                  f"not call them new: queue them with  vedetta digest --run {run_id}",
                  file=sys.stderr)
        conn.close()
        return 4
    # One shared decision for every caller. The interface used to make this call
    # itself and made it wrong - it queued nothing - so there is now only one copy.
    if args.stdout:
        subject_line, body = dispatch_mod.compose(report, cfg)
        print(subject_line)
        print()
        print(body)
        conn.close()
        return 0

    outcome = dispatch_mod.dispatch(conn, cfg, report)
    if outcome.action == "skipped":
        print(outcome.subject)
        print()
        print(outcome.body)
        print()
        print(f"({outcome.detail})")
        conn.close()
        return 0
    if outcome.action == "unsendable":
        print(outcome.detail, file=sys.stderr)
        print(outcome.body)
        conn.close()
        return 2
    print(outcome.detail)
    conn.close()
    return 0


def cmd_digest(args) -> int:
    """Rebuild a past run's digest and queue it.

    The recovery path for a digest that never went out. It happened: runs started
    from the interface queued nothing for a while, so their postings were recorded -
    and therefore stopped being new - without anybody being told. `--list` shows
    which runs are in that state.
    """
    cfg = _load(args)
    conn = db_mod.connect(cfg.db_path)
    if args.list:
        rows = status_mod.finished_runs(conn)
        queued = status_mod.queued_runs(cfg.db_path)
        print(f"{'run':>4}  {'started':<20} {'trigger':<9} {'first seen':>10} "
              f"{'workable':>9}  digest")
        lost = []
        for row in rows:
            state = status_mod.classify(row, queued)
            if state == status_mod.NEVER_REPORTED:
                lost.append(row)
            print(f"{row['id']:>4}  {row['started_at'][:19]:<20} "
                  f"{row['trigger']:<9} {row['first_seen']:>10} "
                  f"{row['workable']:>9}  {state}")
        if lost:
            total = sum(r["workable"] for r in lost)
            print()
            print(f"{len(lost)} run(s) found postings and reported none of them: "
                  f"{total} workable in total.")
            print("Rebuild one with:  vedetta digest --run N")
        conn.close()
        return 0

    if not args.run:
        print("give --run N, or --list to see which runs need one", file=sys.stderr)
        conn.close()
        return 1

    if args.as_sent:
        status = _print_kept_text(conn, args)
        conn.close()
        return status

    try:
        report = rebuild.report_for(conn, cfg, args.run)
    except LookupError as exc:
        print(str(exc), file=sys.stderr)
        conn.close()
        return 1

    if args.stdout:
        subject_line, body = dispatch_mod.compose(report, cfg)
        print(subject_line)
        print()
        print(body)
        conn.close()
        return 0

    outcome = dispatch_mod.dispatch(conn, cfg, report)
    print(outcome.detail)
    conn.close()
    return 0


def _print_kept_text(conn, args) -> int:
    """`digest --run N --as-sent`: the kept text, read only. Nothing is rebuilt,
    queued or sent. Printed like `--stdout`; what it is goes to stderr."""
    if args.stdout:
        print("refused: --as-sent prints the text kept for the run, --stdout a "
              "rebuilt one; give one of the two", file=sys.stderr)
        return 2
    row = dispatch_mod.latest_kept(conn, args.run)
    if row is None:
        print(f"no digest text is kept for run {args.run}", file=sys.stderr)
        return 1
    count = dispatch_mod.count_kept(conn, args.run)
    print(row["subject"])
    print()
    print(row["body"])
    delivered = (f"delivered {row['sent_at']}" if row["sent_at"] is not None
                 else "no delivery recorded")
    print(f"kept text for run {args.run}: {row['action']}, composed "
          f"{row['composed_at']}, {delivered}; {count} text(s) kept for this run",
          file=sys.stderr)
    return 0


def cmd_dedupe(args) -> int:
    """Fold postings stored twice because one source answered in two languages.

    Reports by default and changes nothing without --apply, because which of two
    rows is the real one is a guess, and this one is made from the URL rather than
    from the advert.
    """
    cfg = _load(args)
    conn = db_mod.connect(cfg.db_path)
    pairs = dedupe_mod.find(conn)
    if not pairs:
        print("no postings differ only by the language of their URL")
        conn.close()
        return 0

    employers: dict[str, int] = {}
    for pair in pairs:
        employers[pair.employer] = employers.get(pair.employer, 0) + 1
    print(f"{len(pairs)} posting(s) stored twice, by employer:")
    for employer, count in sorted(employers.items(), key=lambda kv: -kv[1]):
        print(f"  {count:>5}  {employer}")
    print()
    for pair in pairs[:args.show]:
        print(f"  {pair.employer} - {pair.title}  ({pair.locales})")
        print(f"      keep  #{pair.keep_id}  {pair.keep_url}")
        print(f"      fold  #{pair.drop_id}  {pair.drop_url}")
    if len(pairs) > args.show:
        print(f"  ... and {len(pairs) - args.show} more "
              f"(--show N to list more)")

    if not args.apply:
        print()
        print("Nothing changed. Re-run with --apply to link each duplicate to its")
        print("original and close it. Nothing is deleted: labels, triage decisions")
        print("and history stay where they are.")
        conn.close()
        return 0

    latest = conn.execute("SELECT max(id) FROM run").fetchone()[0]
    if latest is None:
        print("no run recorded yet, so there is nothing to date a closure to",
              file=sys.stderr)
        conn.close()
        return 1
    count = dedupe_mod.apply(conn, pairs, latest)
    print()
    print(f"{count} posting(s) folded into their originals and closed against "
          f"run {latest}.")
    conn.close()
    return 0


def cmd_relabel(args) -> int:
    """Re-apply the current rules and profile to postings already stored.

    The labels are a cached judgement. Without this, editing rules.yaml or
    profile.yaml appears not to work: the postings you were looking at keep their old
    verdicts, and anything you just un-excluded stays hidden.
    """
    cfg = _load(args)
    conn = db_mod.connect(cfg.db_path)
    # The run's lock, as cmd_run takes it: a relabel rewrites every posting's labels
    # in one transaction, and a run writing at the same time would wait, then fail.
    lock_path = cfg.db_path.parent / "run.lock"
    try:
        with acquire(lock_path, owner="cli:relabel"):
            stats = run_mod.relabel(conn, cfg)
    except RunInProgress as exc:
        print(f"skipped: {exc}", file=sys.stderr)
        conn.close()
        return 3
    except LockLost as exc:
        # Stalled past the stale window and taken over: nothing of it is committed.
        print(f"stopped: {exc}", file=sys.stderr)
        conn.rollback()
        conn.close()
        return 4
    conn.close()
    print(f"re-evaluated {stats['postings']} postings against the current configuration")
    print(f"  workable : {stats['workable']}")
    print(f"  excluded : {stats['excluded']} (folded out of the default view, not deleted)")
    print(f"  moved    : {stats['to_excluded']} from workable to excluded, "
          f"{stats['to_workable']} from excluded to workable")
    print(f"  {stats['without_text']} without a stored text: the profile and the "
          f"`field: title` rules judged on the title; rules that read the body NOT "
          f"re-evaluated on these - their stored verdicts stay (labels and their "
          f"absence), and their skills are left as they were, with one exception: "
          f"a kept numeric label whose stored figure no longer passes its rule's "
          f"current `compare` is removed. No body-rule label is ever added to these")
    print(f"  numeric labels found stored on these: {stats['dropped_by_compare']} dropped "
          f"(the stored figure no longer passes the current limit), "
          f"{stats['kept_uncompared']} kept uncompared (no figure stored), "
          f"{stats['kept_above_ceiling']} kept above the ceiling (figure above the "
          f"rule's current `ignore_above`, kept and not compared)")
    print("  before putting a limit back: a drop is one-way. A dropped label takes "
          "its stored figure with it, so "
          "putting the limit back will NOT bring it back on a posting without a "
          "text - only a posting with a text gets it back, at the next relabel")
    return 0


def cmd_backfill_text(args) -> int:
    """Store the text of postings collected before posting_text existed, where it can
    be rebuilt from `raw` - Greenhouse only. Reports by default; writes with --apply.
    """
    cfg = _load(args)
    conn = db_mod.connect(cfg.db_path)
    if args.apply:
        lock_path = cfg.db_path.parent / "run.lock"
        try:
            with acquire(lock_path, owner="cli:backfill-text"):
                report = backfill_mod.backfill(conn, apply=True)
        except RunInProgress as exc:
            print(f"skipped: {exc}", file=sys.stderr)
            conn.close()
            return 3
        except LockLost as exc:
            print(f"stopped: {exc}", file=sys.stderr)
            conn.rollback()
            conn.close()
            return 4
    else:
        report = backfill_mod.backfill(conn, apply=False)
    conn.close()

    print(f"read {report.read} posting(s) with no stored text "
          f"({report.already_stored} already had one, left as they are)")
    print(f"  with text    : {report.with_text} (rebuilt from the Greenhouse job in raw)")
    print(f"  without text : {report.without_text} (no body in raw: relabel keeps "
          f"what their body said)")
    print(f"  unreadable   : {report.unreadable} (Greenhouse, but raw is not a "
          f"readable job, e.g. cut by an older run)")
    for platform, counts in sorted(report.by_platform.items()):
        print(f"    {platform:<16} " + ", ".join(f"{k.replace('_', ' ')} {v}"
                                                  for k, v in counts.items()))
    print()
    if args.apply:
        print(f"{report.with_text} text(s) stored.")
        if report.with_text:
            print("Run relabel now, so the postings are judged on them.")
    else:
        print("Nothing written. Re-run with --apply to store the rebuilt texts; then")
        print("relabel, so the postings are judged on them.")
    return 0


def cmd_reread_text(args) -> int:
    """Re-read the advert of postings whose stored text is only their listing row.

    Reports by default; writes with --apply - `backfill-text`'s shape, with one
    deliberate difference. BOTH paths take the run lock, where `backfill-text` takes
    it only to write: that command's dry run reads the database alone, while this
    one sends every request the write would send, to somebody else's server. The run
    lock is the only thing in this project that serialises our outbound polling, and
    a dry run beside a poll of the same tenant doubles what that tenant sees from us
    - which `adapters/base.py:20-33` is a promise not to do.
    """
    cfg = _load(args)
    conn = db_mod.connect(cfg.db_path)
    lock_path = cfg.db_path.parent / "run.lock"
    try:
        with acquire(lock_path, owner="cli:reread-text"):
            report = reread_mod.reread(conn, cfg, apply=args.apply,
                                       limit=args.limit)
    except RunInProgress as exc:
        print(f"skipped: {exc}", file=sys.stderr)
        conn.close()
        return 3
    except LockLost as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        conn.close()
        return 4
    conn.close()

    print(f"examined {report.examined} posting(s) on "
          f"{' and '.join(reread_mod.PLATFORMS)} with a stored text")
    print(f"  {report.full} hold more than their listing row, left untouched")
    print(f"  {report.unreadable} whose raw will not parse, so neither shown to be "
          f"listing-only nor shown not to be: asked nothing")
    print(f"  {report.thin} listing-only, which is what this command re-reads")
    print(f"    rewritten       : {report.rewritten} (the advert was read)")
    print(f"    still refused   : {report.refused} (a final 429: the tenant refused "
          f"the advert again)")
    print(f"    not heard       : {report.not_heard} (no answer at all - the "
          f"transport failed on every attempt, or a 5xx was the last one. NOT the "
          f"same as having no advert)")
    print(f"    still no advert : {report.no_advert} (they answered, and the answer "
          f"held no advert - a 404, or a 403 block page)")
    print(f"    no advert ever  : {report.never_asked} (the stored listing row has "
          f"no externalPath, so there was never an advert to ask for and no later "
          f"run will change that)")
    if report.past_limit:
        print(f"    left for later  : {report.past_limit} (past --limit)")
    if report.no_route:
        print(f"    no route        : {report.no_route} (the source no longer "
              f"carries the endpoint or identifier they were collected through)")
    # Named, not only counted. These are the rows the SELECT cannot reach,
    # and the operator needs them BEFORE an --apply: a total short of the
    # one they arrived with is explained here and nowhere else.
    if report.unaccounted:
        print(f"  {len(report.unaccounted)} seen through these platforms "
              f"but NOT examined - the FIRST sighting is another "
              f"adapter's, so the stored raw is that adapter's shape and "
              f"carries no listing row to compare. Reconcile rule 2 "
              f"merged them, and the first sighting is what stored both "
              f"the raw and the text:")
        for item in report.unaccounted:
            print(f"      posting {item['posting_id']} (first seen as "
                  f"{item['first_platform']}) {item['title']}")
    else:
        print("  0 seen through these platforms whose first sighting is "
              "another adapter's, so no posting is left unaccounted for")
    for platform, counts in sorted(report.by_platform.items()):
        print(f"      {platform:<16} " + ", ".join(
            f"{k.replace('_', ' ')} {v}" for k, v in counts.items() if v))
    print(f"  limit {report.limit} row(s) per source - ROWS, not requests: with "
          f"three attempts a row, {report.limit} rows can be about "
          f"{report.limit * 3} requests to one tenant")
    for item in report.identified:
        print(f"  source {item['source_id']} ({item['platform']} "
              f"{item['identifier']}): {item['note']}")
    print()

    # Printed per posting because `relabel` reports totals only: a verdict that
    # flipped on a re-read advert would otherwise appear in no digest at all.
    if report.flips:
        print(f"{len(report.flips)} posting(s) whose verdict would change on the "
              f"text just read. NO label was changed here - relabel applies them:")
        for flip in report.flips:
            was = "workable" if flip["was_workable"] else "excluded"
            now = "workable" if flip["now_workable"] else "excluded"
            rules = ", ".join([f"+{r}" for r in flip["gained"]]
                              + [f"-{r}" for r in flip["lost"]])
            print(f"  posting {flip['posting_id']} {was} -> {now} [{rules}] "
                  f"{flip['title']}")
            for reason in flip["reasons"]:
                print(f"      blocked by: {reason}")
    else:
        print("No verdict would change on the texts read.")
    print()

    if args.apply:
        print(f"{report.written} text(s) rewritten, origin '{reread_mod.ORIGIN}'.")
        refused_guard = report.rewritten - report.written
        if refused_guard:
            print(f"  {refused_guard} NOT written: the row had changed since it was "
                  f"read, so the guard refused the write. Re-run to read them again.")
        if report.written:
            print("Run relabel now, so the postings are judged on the new text.")
    else:
        print("Nothing written. Re-run with --apply to store the re-read texts; then")
        print("relabel, so the postings are judged on them.")
    return 0


def cmd_outbox(args) -> int:
    """List, print or retire queued digests.

    Exists so the queue is inspectable by a person and not only by the runner: a
    digest sitting undelivered is a fault, and a fault nobody can see is the kind
    this project is organised against.
    """
    cfg = _load(args)
    waiting = outbox.pending(cfg.db_path)
    if args.sent is not None:
        conn = db_mod.connect(cfg.db_path)
        run_mod.mark_digest_sent(conn, args.sent)
        conn.close()
        for item in waiting:
            if item.run_id == args.sent:
                outbox.clear(item.path)
        # The kept text's delivery time, after the delivery is recorded and the queue
        # cleared, never before: a failure here must not make this command fail, or
        # the runner would keep the digest queued and mail it again on its next run.
        try:
            kept = db_mod.connect(cfg.db_path)
            try:
                dispatch_mod.stamp_delivered(kept, args.sent)
            finally:
                kept.close()
        except Exception as exc:  # the delivery time only: the delivery stands
            print(f"the delivery time could not be kept: {exc}", file=sys.stderr)
        print(f"run {args.sent} recorded as delivered")
        return 0
    if args.show is not None:
        for item in waiting:
            if item.run_id == args.show:
                print(item.subject)
                print()
                print(item.body)
                return 0
        print(f"no queued digest for run {args.show}", file=sys.stderr)
        return 1
    if not waiting:
        print("outbox empty")
        return 0
    print(f"{len(waiting)} digest(s) waiting for delivery:")
    for item in waiting:
        print(f"  run {item.run_id}: {item.subject}")
    return 0


def cmd_replay(args) -> int:
    """Run the current adapters on recorded polls, and say whether they agree.

    Touches neither the network nor the database: each adapter's only transport is
    the recording, and no configuration or database is opened.
    """
    directory = Path(args.directory)
    if not directory.is_dir():
        print(f"no such directory: {directory}", file=sys.stderr)
        return 2
    # The guard is the runner's own function, handed to replay: capture.py lives in
    # adapters/ and may not import vedetta's side of the boundary.
    guard = boundary_mod.check if args.guard else None
    outcomes = capture_mod.replay(directory, guard=guard)
    if not outcomes:
        print(f"no capture (*{capture_mod.CAPTURE_SUFFIX}) in {directory}",
              file=sys.stderr)
        return 2
    for outcome in outcomes:
        print(f"{outcome.name}: {outcome.status}")
        for line in outcome.details:
            print(f"    {line}")
        if outcome.guard is not None:
            print(f"    guard: {outcome.guard}")
        for rule in outcome.guard_unevaluated:
            # Said, not counted: neither a refusal nor a mark, and no exit code.
            print(f"    guard: {rule} not evaluated - it reads this source's history, "
                  f"and a replay has no database")
    identical = sum(1 for o in outcomes if o.status == "identical")
    print()
    print(f"{identical} of {len(outcomes)} source(s) identical")
    if args.guard:
        trips = sum(1 for o in outcomes if o.guard_trips)
        marks = sum(1 for o in outcomes if o.guard_marks)
        print(f"{trips} of {len(outcomes)} source(s) would be refused by the guard")
        print(f"{marks} of {len(outcomes)} source(s) would be recorded partial by the "
              f"guard (key continuity)")
        # A mark is not a failure, and it exits 1 all the same. On the captures this
        # is run on - current data, before a switch-on - the expected count is zero,
        # and any source counted is a poll whose closures the guard would hold back:
        # something to read before it happens for real, not after.
        if trips or marks:
            return 1
    return 0 if identical == len(outcomes) else 1


def cmd_check(args) -> int:
    cfg = _load(args)
    status = db_mod.check(cfg.db_path)
    print(status)
    return 0 if status.get("ok") else 1


# ---- the optional AI review ------------------------------------------------------

# What `--probe` sends, fixed and public and held here rather than read from
# `review.yaml`. The probe answers one question - can this container reach that model,
# with that dialect - so it carries **nothing** of the reader's: not the brief, not a
# criterion, not an advert. Only the `provider` group of the file is used, because
# that group is the thing being tested. `prompt.build` refuses an empty list of
# criteria (a review with no question is a mistake), so the probe brings its own.
PROBE_BRIEF = ("This is a connection test from vedetta. No job advert is attached and "
               "nothing is being judged.")
PROBE_CRITERION = {
    "id": "probe",
    "ask": ("Nothing is attached to read, so answer this one with the mark "
            "'unstated', an empty quote, and 'connection test' as the reason."),
}
# The probe's advert block is empty - no title, no location, no text - and this limit
# is its own, so that not even `limits.max_advert_chars` from the file reaches the
# request. It only has to be a positive number large enough for an empty block.
PROBE_ADVERT_CHARS = 200


def cmd_ai_review(args) -> int:
    """The optional AI review from the command line: report, probe, show, queue,
    retry, drain.

        vedetta ai-review                      a report; no network, no writes
        vedetta ai-review --probe              one fixed request; the only form
                                               that sends without a queued row
        vedetta ai-review --show ID            the exact request for one posting
        vedetta ai-review --queue N [--apply]  queue the N newest unasked postings
        vedetta ai-review --unqueue [--apply]  cancel what has not started
        vedetta ai-review --retry ID [--apply] ask again for one retired posting
        vedetta ai-review --drain --limit N    work the queue in the foreground

    **Everything of the review is imported inside this function, and that is the whole
    point of the command.** The hard guarantee (ADR-0018 G1, and G10 carried to the
    command line) is that `vedetta run` completes in a process where `vedetta.review`
    cannot be imported at all and where `review.yaml` is invalid YAML. A single
    top-level import of `vedetta.review` here would break that guarantee while leaving
    the suite green, because every machine that runs the tests has a working review
    package - so there are two subprocess tests in `tests/test_review_cli.py` whose
    only job is to measure it, and the mutation that moves these imports to the top of
    the file must turn them red.

    **No form creates the database.** Every form but `--probe` opens it, through
    `store.connect`, which is `db.connect`: it makes the directory and the file and
    runs the schema. So a missing or empty database is refused before that one
    connection, with exit 1, as `vedetta check` reports one: an empty root must not
    come away with an empty database that every later check passes against.

    **`--show`, and `--queue`, `--unqueue` and `--retry` without `--apply`, send
    nothing and write nothing.** A preview that quietly sends, or quietly writes, is
    worse than no preview; the tests prove it by counting rows and by making
    `socket.socket` and `providers.send` raise.

    **Three functions of the review are reached through their private names** -
    `worker._now`, `worker._compose` and `worker._host` - and deliberately, because
    the alternative is worse. A second clock, a second assembly of the request, or a
    second way of taking the host out of a URL could each silently disagree with the
    worker's, and two implementations of one thing that can drift apart is the defect
    most often found in this feature. `--show` promises the request **exactly as it
    would be sent**, which is a promise only `_compose` can keep.

    The exit code, one rule for every form so that a cron can read it:

    * **1** when `settings.load` reports a problem with `review.yaml` (every problem is
      printed), when there is no database, when a `--show` cannot build a request,
      when `--probe` did not get an answer or had no `review.yaml` to test, when
      `--queue` or `--retry`, previews included, is asked while the review is off or
      its file has problems (ADR-0018, A7), and when `--retry` refuses (A8);
    * **3** when a drain was held back by `run.lock`, by a live run, or by another
      worker's lease, and when `--retry --apply` found the database locked for the
      whole busy timeout - somebody else is working, try later. The same code `run`,
      `relabel`, `backfill-text` and `reread-text` already use for "skipped";
    * **0** otherwise. A review that is switched off is not a fault, and neither is a
      day whose budget is spent: both say so in words and exit 0.
    """
    from .review import prompt as prompt_mod
    from .review import providers as providers_mod
    from .review import settings as review_settings
    from .review import store as review_store
    from .review import worker as review_worker

    cfg = _load(args)
    cdir = (Path(args.config_dir) if args.config_dir
            else Path(cfg.root) / config_mod.DEFAULT_CONFIG_DIR)
    loaded = review_settings.load(cdir)
    # 1 whenever the file cannot be used, whatever else happened: a cron that gets a 0
    # from a broken configuration learns nothing.
    broken = 1 if loaded.problems else 0

    # With no review.yaml the review is off, and the example beside it is never read
    # in its place (ADR-0018, A7): `settings.load` returns no path and an empty doc.
    where = (str(loaded.path) if loaded.path else
             f"none - there is no {cdir / 'review.yaml'}, so the review is off (the "
             f"example beside it is never read in its place)")
    print(f"file     : {where}")
    print(f"enabled  : {'yes' if loaded.enabled else 'no'}")
    if loaded.problems:
        print(f"problems : {len(loaded.problems)} - nothing is reviewed until they "
              f"are fixed")
        for problem in loaded.problems:
            print(f"  - {problem}")
    if (args.apply and args.queue is None and not args.unqueue
            and args.retry is None):
        # Said out loud rather than ignored: a flag that quietly means nothing is how
        # a reader comes away believing they applied something.
        print("note     : --apply means something only with --queue, --unqueue or "
              "--retry, so nothing is applied by this form.")

    if args.probe:
        if not loaded.exists:
            # Said, rather than sent as a request with no address: an empty `provider`
            # group would only come back as a "misconfigured" that names no cause.
            print(f"probe    : nothing sent. There is no {cdir / 'review.yaml'}, so "
                  f"there is no 'provider' group to test. Copy review.example.yaml "
                  f"beside it to review.yaml and fill in 'provider' first.")
            print("No row was written: a probe is not an attempt.")
            return 1
        # Built by hand, from the constants above. The `provider` group is passed
        # through as the file left it, because that is what is under test; a group
        # that is not a mapping is `providers.send`'s own "misconfigured".
        provider = (loaded.doc.get("provider") if isinstance(loaded.doc, dict)
                    else None)
        advert = prompt_mod.advert_block("", "", "", "", PROBE_ADVERT_CHARS)
        request = prompt_mod.build(advert, PROBE_BRIEF, [dict(PROBE_CRITERION)])
        host = review_worker._host(
            provider.get("url") if isinstance(provider, dict) else "")
        print(f"probe    : one request to {host or '(no host configured)'}, dialect "
              f"{(provider or {}).get('dialect')!r}, model "
              f"{(provider or {}).get('model')!r}")
        print("           it carries no advert, no brief of yours and no criterion of "
              "yours: only the 'provider' group of the file, which is what is being "
              "tested")
        result = providers_mod.send(provider, request,
                                    ids=(PROBE_CRITERION["id"],))
        if isinstance(result, providers_mod.Refusal):
            print(f"result   : {result.outcome} after {result.seconds:.2f}s")
            print(f"           {result.error}")
            print("No row was written: a probe is not an attempt.")
            return 1
        print(f"result   : answered {result.status} in {result.seconds:.2f}s")
        print(f"           the server named model "
              f"{result.model_reported or '(it did not say)'}")
        print(f"           tokens: prompt {result.prompt_tokens}, output "
              f"{result.output_tokens}")
        print(f"           stopped: {result.stopped or '(not said)'}; cut off by the "
              f"server: {bool(result.cut_off)}; cut by our own byte cap: "
              f"{bool(result.capped)}")
        print(f"           reply, first 200 characters: {result.text[:200]!r}")
        print("No row was written: a probe is not an attempt.")
        return broken

    if args.retry is not None or args.queue is not None:
        # Refused before any database is opened, as the page refuses before its first
        # connection (ADR-0018, A7 and A8): off means off, and a row written while
        # the file has problems would never be worked. The previews are refused too:
        # a list of what "would be queued" by a review that is off promises a row the
        # --apply would not write. `--unqueue` is not here, on purpose (see below).
        why = None
        if loaded.problems:
            why = (f"review.yaml has {len(loaded.problems)} problem(s), listed above, "
                   f"so no worker would take a row")
        elif not loaded.enabled:
            why = ("there is no review.yaml" if not loaded.exists else
                   "'enabled' is not true in review.yaml") + ", so the review is off"
        if why is not None:
            what = (f"posting {args.retry}" if args.retry is not None
                    else f"--queue {args.queue}")
            print(f"nothing done for {what}: {why}. Nothing was written.",
                  file=sys.stderr)
            return 1

    db_file = Path(cfg.db_path)
    if not db_file.exists() or db_file.stat().st_size == 0:
        # Before the one connection, which would create what it is about to read
        # (`vedetta check` says the same thing as "missing or empty").
        print(f"no database at {db_file} (missing or empty). Nothing was created "
              f"and nothing was written: this command reads and queues on an "
              f"existing database and never makes one. `vedetta init` makes it on a "
              f"new installation; otherwise the volume that holds it is probably not "
              f"mounted.", file=sys.stderr)
        return 1

    conn = review_store.connect(cfg.db_path)
    try:
        lock_path = Path(cfg.db_path).parent / review_worker.LOCK_NAME

        if args.show is not None:
            try:
                row, advert, request = review_worker._compose(conn, args.show, loaded)
            except ValueError as exc:
                print(f"no request could be built for posting {args.show}: {exc}",
                      file=sys.stderr)
                return 1
            print(f"posting  : {args.show}  {row['title']}")
            print(f"basis    : {advert.basis}; {advert.chars} character(s) stored, "
                  f"{advert.sent_chars} sent"
                  f"{' - CUT to limits.max_advert_chars' if advert.cut else ''}")
            print(f"reference: {request.reference} (the model must copy it back)")
            print(f"asked    : {request.asked_hash}  the brief and the questions as "
                  f"they are sent")
            print(f"input    : {request.input_hash}  the block AS SENT - the only "
                  f"bytes a quotation may be checked against")
            print(f"uncut    : {request.uncut_hash}  title, location and the WHOLE "
                  f"stored text - what staleness compares, and what does NOT move "
                  f"when limits.max_advert_chars moves")
            print()
            print("--- system: the first message, exactly as it would be sent ---")
            print(request.system)
            print("--- user: the second message, the advert block and nothing else ---")
            print(request.user)
            print("--- end. Nothing was sent and nothing was written. ---")
            return broken

        if args.retry is not None:
            # Who may be asked for again is `store.retry_refusal`'s rule, the one the
            # page's "Try again" asks too. The preview asks it and writes nothing; the
            # --apply asks it again inside `store.retry`'s one transaction, so that a
            # press of the page's button in between cannot make it two rows.
            why = review_store.retry_refusal(conn, args.retry)
            if why is not None:
                print(f"nothing done: {why} Nothing was written.", file=sys.stderr)
                return 1
            title = conn.execute("SELECT title FROM posting WHERE id = ?",
                                 (args.retry,)).fetchone()["title"]
            if not args.apply:
                print(f"retry    : posting {args.retry}  {title} is retired, and "
                      f"would get one requested row, trigger 'reader'")
                print("           at most one attempt, not charged to limits.daily; "
                      "a failure leaves it retired, a success clears its count")
                print("Nothing written at all - not a row, not a timestamp. Re-run "
                      "with --apply to ask for it.")
                return 0
            try:
                review_id, why = review_store.retry(conn, args.retry,
                                                    now=review_worker._now())
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc):
                    raise
                print(f"nothing done: the database stayed locked for "
                      f"{review_store.BUSY_TIMEOUT_MS // 1000}s - something else is "
                      f"writing to it. Nothing was written; try again later.",
                      file=sys.stderr)
                return 3
            if why is not None:
                print(f"nothing done: {why} Nothing was written.", file=sys.stderr)
                return 1
            print(f"retry    : posting {args.retry}  {title}")
            print(f"1 requested row written (ai_review {review_id}), trigger "
                  f"'reader': at most one attempt, not charged to limits.daily. "
                  f"**No model was called here**: the worker takes it on its next "
                  f"cycle, or `vedetta ai-review --drain --limit N` works the queue, "
                  f"oldest row first, in the foreground.")
            return 0

        if args.queue is not None:
            try:
                found = review_worker.queue(conn, limit=args.queue,
                                            trigger="backlog",
                                            now=review_worker._now, apply=args.apply)
            except review_worker.PartlyQueued as exc:
                # Each row is committed on its own precisely so that a partial queue
                # is a real queue. Saying nothing about it would invite the reader to
                # queue them all again.
                print(f"stopped after writing {len(exc.rows)} of "
                      f"{len(exc.postings)} requested row(s), which ARE queued: "
                      f"{exc}", file=sys.stderr)
                print(f"{len(exc.rows)} requested row(s) written, trigger 'backlog'. "
                      f"Re-run --queue to see what is left; nothing is queued twice.")
                return 1
            except ValueError as exc:
                print(f"nothing queued: {exc}", file=sys.stderr)
                return 1
            verb = "queued" if found["wrote"] else "would be queued"
            print(f"queue    : {len(found['postings'])} posting(s) {verb}, newest "
                  f"first (there is deliberately no 'all': N is explicit)")
            for posting_id in found["postings"]:
                title = conn.execute("SELECT title FROM posting WHERE id = ?",
                                     (posting_id,)).fetchone()
                print(f"  posting {posting_id}  {title['title'] if title else ''}")
            if not found["postings"]:
                print("  nothing: every open workable posting is already reviewed, "
                      "already in flight, or out of attempts")
            if found["wrote"]:
                print(f"{len(found['rows'])} requested row(s) written, trigger "
                      f"'backlog'. **No model was called here**: the worker takes one "
                      f"a cycle, or `vedetta ai-review --drain --limit N` works them "
                      f"in the foreground.")
            else:
                print("Nothing written at all - not a row, not a timestamp. Re-run "
                      "with --apply to queue them.")
            return broken

        if args.unqueue:
            # No `enabled` check, deliberately: while the review is off the page's
            # clear button answers a plain 404, so this is the one way left to clear
            # rows queued before it was switched off (ADR-0018, A7).
            #
            # **Read before the write, and that order is the whole of it.** `_queued`
            # is "the rows a worker could take" - the report's `queued` - and after
            # `unqueue(apply=True)` there are none of them left, so asking afterwards
            # answered 0 every time and labelled every row as stranded, two of three
            # of them falsely, on the production copy.
            takeable = {review_id for review_id, _posting_id, _trigger
                        in review_worker._queued(conn)}
            found = review_worker.unqueue(conn, now=review_worker._now,
                                          apply=args.apply)
            stranded = [review_id for review_id, _pid, _trig in found["rows"]
                        if review_id not in takeable]
            print(f"clearable: {len(found['rows'])} attempt(s) asked for and not "
                  f"started, which is what this form cancels")
            print(f"           {len(takeable)} of them a worker could take next, "
                  f"which is the report's 'queued'")
            if stranded:
                print(f"           the other {len(stranded)} have a posting that has "
                      f"been closed or made unworkable since it was queued: no worker "
                      f"will ever reach them, and only this form can clear them")
            for review_id, posting_id, trigger in found["rows"]:
                why = ("" if review_id in takeable else
                       "  - no worker will ever reach this one")
                print(f"  ai_review {review_id}  posting {posting_id}  trigger "
                      f"{trigger}{why}")
            print("A running attempt is never cancelled here: the call is in flight, "
                  "the minutes are already spent, and an answer may still arrive.")
            if found["wrote"]:
                print(f"{len(found['cancelled'])} cancelled. The rows are KEPT, with "
                      f"outcome 'cancelled': nothing is deleted, so the record shows "
                      f"what was asked for and withdrawn. It costs each posting none "
                      f"of its three attempts, and they are candidates again at once.")
                started = len(found["rows"]) - len(found["cancelled"])
                if started:
                    # The statement's own guard refused these, which is the only
                    # honest outcome: they were being made while this was clearing.
                    print(f"{started} left alone: a worker had started them between "
                          f"the moment this read the queue and the moment it wrote, "
                          f"so they are attempts in flight and not queued rows.")
            else:
                print("Nothing changed. Re-run with --apply to cancel them.")
            return broken

        if args.drain:
            if args.limit < 1:
                # Accepted silently, this reported "reviewed 0, stopped limit" and
                # exited 0: a cron with a typo would do nothing and call it success.
                print(f"--drain needs --limit N with N at least 1; it is "
                      f"{args.limit}, so nothing would be worked.", file=sys.stderr)
                return 1
            # `loaded` was read once, above, and the drain keeps it to the end: a
            # foreground drain is not the interface's thread, and switching the review
            # off does not stop one already running (ADR-0018, A7).
            report = review_worker.drain(
                conn, cfg=cfg, loaded=loaded, lock_path=lock_path, limit=args.limit,
                trigger="backlog", now=review_worker._now, send=None)
            print(f"reviewed : {report['reviewed']} posting(s) "
                  f"{report['ids'] or ''}")
            for outcome, count in sorted(report["outcomes"].items()):
                print(f"  {outcome:<14} {count}")
            if report["skipped"]:
                print(f"skipped  : {report['skipped']} queued row(s) cancelled while "
                      f"this drain was working them - somebody cleared the queue, "
                      f"which is a button and not a fault. Nothing was sent for them "
                      f"and nothing is recorded as an error.")
            print(f"stopped  : {report['stopped']}")
            print(f"left     : {report['left']} attempt(s) still pending")
            guard = report["blocked"]
            if guard is not None:
                print(f"blocked  : {guard.reason}")
                print(f"           {guard.detail}")
                if guard.reason in ("run-lock", "live-run", "lease"):
                    return 3
            return broken

        state = review_worker.status(conn, loaded=loaded, lock_path=lock_path,
                                     now=review_worker._now)
        guard = state["blocked"]
        print(f"day      : {state['day']} (UTC, which is what the cap counts)")
        print(f"baseline : {state['baseline']} - postings first seen in a later run "
              f"are the automatic trigger's work; everything at or below it is the "
              f"standing set, which only --queue reaches")
        print(f"cap.used : {state['cap']['used']} of {state['cap']['limit']} "
              f"({state['cap']['remaining']} left) - **charged**, not attempted: an "
              f"endpoint failure charges nothing")
        print(f"attempts : new {state['triggers']['new']}, backlog "
              f"{state['triggers']['backlog']}, reader {state['triggers']['reader']} "
              f"- attempts that reached a model today, failures of the endpoint "
              f"included. A queued or cancelled row is not an attempt and is not "
              f"here: those are the two figures below")
        print(f"queue    : {state['queue']} posting(s) the automatic trigger may take "
              f"next")
        print(f"queued   : {state['queued']} requested row(s) a worker could take "
              f"next (what --queue writes)")
        print(f"clearable: {state['clearable']} requested row(s) --unqueue would "
              f"cancel")
        stranded = state["clearable"] - state["queued"]
        if stranded:
            # Printed only when it is true, and never left as two bare numbers that
            # disagree: this is the one case where the button reaches rows the worker
            # cannot, and a reader who is not told why reads it as a miscount.
            print(f"           {stranded} more than queued, because their postings "
                  f"have been closed or made unworkable since they were queued: no "
                  f"worker will ever reach those rows, and only --unqueue can clear "
                  f"them")
        cover = state["coverage"]
        print(f"coverage : reviewed {cover['reviewed']}, stale {cover['stale']}, "
              f"failed {cover['failed']}, waiting {cover['waiting']} "
              f"(in flight {cover['in_flight']}, which is beside the four and not "
              f"one of them)")
        print(f"           coverage waiting ({cover['waiting']}) is NOT queue "
              f"({state['queue']}): waiting counts every open workable posting with "
              f"no review and nothing spent, the standing set included, while queue "
              f"is only what the automatic trigger may take next")
        print(f"backoff  : {state['backoff_until'] or 'none'}")
        print(f"cycle    : {state['cycle'] or 'the worker has never finished a cycle'}")
        print(f"error    : {state['error'] or 'none recorded'}")
        print(f"error_at : {state['error_at'] or '-'} (an error is never cleared by a "
              f"later good cycle: a stranding that happened once would otherwise be "
              f"invisible five seconds later)")
        if guard is not None:
            print(f"blocked  : {guard.reason}")
            print(f"           {guard.detail}")
        else:
            print("blocked  : nothing is holding a review back")
        print("Nothing was sent and nothing was written: this is a report.")
        return broken
    finally:
        conn.close()


# ------------------------------------------------------------------ vedetta api v1
#
# The agent interface's reads (docs/agent-interface.md, sections 3 to 7):
#
#     vedetta [--root R] [--config-dir C] api VERSION VERB [ARGUMENTS]
#
# Every call prints exactly one JSON envelope on stdout and exits with its code's
# status (`api.core.exit_status`), failures included: argparse never prints a usage
# and never exits on its own here. The tokens after `api` reach `cmd_api` untouched,
# unseen by the main parser (`_api_split`; `_Parser`, `verbatim`, for the lines left
# whole to argparse), the version and the verb are read by hand, and each verb's
# arguments go through a parser of its own whose failures raise `bad_request`
# (`_ApiArgs`). The four fields only the gate can know, `seq`, `caller`,
# `gate_version` and `image_id`, are null here: the gate fills them (operator,
# 2026-12-15).

API_VERSIONS = ("v1",)

# The verbs answered inside the image (section 6), in its order. The gate's own
# (`lock`, `health`, `ledger`) and every verb the gate keeps for itself are not
# here, so they answer `unknown_verb`.
API_VERBS = (
    "runs", "run", "sources", "source", "postings", "posting", "outbox",
    "outbox-show", "digest-preview", "config", "config-check", "dedupe-report",
    "backfill-report", "check",
)

# SQLite's largest integer: an id above it cannot even be asked for. It has 19 digits.
_API_MAX_ID = 2 ** 63 - 1
_API_MAX_DIGITS = len(str(_API_MAX_ID))


class _Parser(argparse.ArgumentParser):
    """argparse's own parser, unchanged unless built with `verbatim=True`: a
    subcommand so built takes every token after its name as they are, into
    `api_tokens`, and parses none of them. `nargs=REMAINDER` cannot do this: a first
    token that looks like an option (`vedetta api --limit 5`) is refused by argparse
    itself, with a usage on stderr and exit 2, before any envelope."""

    def __init__(self, *args, verbatim: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.verbatim = verbatim

    def parse_known_args(self, args=None, namespace=None):
        if not self.verbatim:
            return super().parse_known_args(args, namespace)
        namespace = argparse.Namespace() if namespace is None else namespace
        namespace.func = self.get_default("func")
        namespace.api_tokens = list(args or [])
        return namespace, []


class _ApiArgs(argparse.ArgumentParser):
    """One verb's arguments. A failure raises `bad_request` instead of printing a
    usage and exiting, so it reaches the caller as an envelope on stdout."""

    def __init__(self, verb: str):
        super().__init__(prog=f"vedetta api v1 {verb}", add_help=False,
                         allow_abbrev=False)

    def error(self, message):
        raise api_core.ApiError("bad_request", message)

    def exit(self, status=0, message=None):
        raise api_core.ApiError("bad_request", (message or "").strip()
                                or "the arguments were refused")


def _api_integer(value: str) -> int:
    """A whole number written in ASCII digits, as an id or a count. `int` alone would
    take `5_0`, ` 5` or non-ASCII digits; the range is the verb's to check.

    The length is checked before `int`: past 4300 digits `int` raises a ValueError,
    which argparse would answer naming this function and echoing the whole token. A
    number too large is not echoed either."""
    if not re.fullmatch(r"[0-9]+", value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a whole number")
    if len(value) > _API_MAX_DIGITS or int(value) > _API_MAX_ID:
        raise argparse.ArgumentTypeError(f"too large: at most {_API_MAX_ID}")
    return int(value)


def _api_arguments(verb: str) -> _ApiArgs:
    """The parser of one verb's arguments (section 6)."""
    parser = _ApiArgs(verb)
    if verb in ("run", "source", "posting"):
        parser.add_argument("id", metavar="ID", type=_api_integer)
    if verb in ("outbox-show", "digest-preview"):
        parser.add_argument("run", metavar="RUN", type=_api_integer)
    if verb in ("config", "config-check"):
        parser.add_argument("name", metavar="NAME")
    if verb in ("runs", "postings"):
        parser.add_argument("--limit", type=_api_integer, default=None)
        parser.add_argument("--before", type=_api_integer, default=None)
    if verb == "source":
        parser.add_argument("--polls", type=_api_integer, default=None)
    if verb == "posting":
        parser.add_argument("--text", action="store_true")
    if verb == "config":
        parser.add_argument("--example", action="store_true")
    if verb == "postings":
        # One option per selection field of the web interface, by its own name. A
        # field taking several values is repeated; `--unseen` takes none.
        for field in dataclasses.fields(facets.Selection):
            option = f"--{field.name}"
            dest = f"selection_{field.name}"
            if isinstance(field.default, bool):
                parser.add_argument(option, dest=dest, action="store_const",
                                    const=True, default=None)
            else:
                parser.add_argument(option, dest=dest, action="append", default=None)
    return parser


def _api_selection(parsed) -> dict:
    """The selection fields given, and only those: a field not given is not passed,
    so the web interface's default applies. A one-value field given twice is
    refused, not resolved by keeping either."""
    given = {}
    for field in dataclasses.fields(facets.Selection):
        value = getattr(parsed, f"selection_{field.name}")
        if value is None:
            continue
        if isinstance(value, list) and field.default_factory is not list:
            if len(value) != 1:
                raise api_core.ApiError(
                    "bad_request", f"--{field.name} takes one value")
            value = value[0]
        given[field.name] = value
    return given


def _api_stdin() -> str:
    """The candidate text of `config-check`, read whole from stdin as UTF-8."""
    stream = getattr(sys.stdin, "buffer", None)
    if stream is None:
        return sys.stdin.read()
    try:
        return stream.read().decode("utf-8")
    except UnicodeDecodeError:
        raise api_core.ApiError("bad_request",
                                "the candidate text on stdin is not UTF-8") from None


def _api_config_dir(args) -> Path:
    """The configuration directory, resolved as `config.load` resolves it, without
    reading any file: `config` answers even when another file does not parse."""
    if args.config_dir:
        return Path(args.config_dir)
    return Path(args.root).resolve() / config_mod.DEFAULT_CONFIG_DIR


def _api_db_path(args) -> Path:
    """The database's path, as every other command finds it (`_load`)."""
    return _load(args).db_path


def _api_verb(tokens: list[str]) -> str:
    """The verb of a call, once its version is one this command serves."""
    if not tokens or tokens[0] not in API_VERSIONS:
        raise api_core.ApiError(
            "unsupported_version",
            "the first token must be the version: " + ", ".join(API_VERSIONS))
    if len(tokens) < 2 or tokens[1] not in API_VERBS:
        raise api_core.ApiError("unknown_verb", "not a verb of v1 answered here")
    return tokens[1]


def _api_data(args, verb: str, rest: list[str]):
    """The verb's `data`: its arguments are parsed first, so a bad one is refused
    before the configuration or the database is read."""
    parsed = _api_arguments(verb).parse_args(rest)
    if verb == "config":
        return api_reads.config(_api_config_dir(args), parsed.name,
                                example=parsed.example)
    if verb == "config-check":
        text = _api_stdin()
        return api_reads.config_check(_api_db_path(args), _api_config_dir(args),
                                      parsed.name, text)
    db_path = _api_db_path(args)
    if verb == "runs":
        return api_reads.runs(db_path, limit=parsed.limit, before=parsed.before)
    if verb == "run":
        return api_reads.run(db_path, parsed.id)
    if verb == "sources":
        return api_reads.sources(db_path)
    if verb == "source":
        return api_reads.source(db_path, parsed.id, polls=parsed.polls)
    if verb == "postings":
        return api_reads.postings(db_path, selection=_api_selection(parsed),
                                  limit=parsed.limit, before=parsed.before)
    if verb == "posting":
        return api_reads.posting(db_path, parsed.id, text=parsed.text)
    if verb == "outbox":
        return api_reads.outbox(db_path)
    if verb == "outbox-show":
        return api_reads.outbox_show(db_path, parsed.run)
    if verb == "digest-preview":
        return api_reads.digest_preview(db_path, _api_config_dir(args), parsed.run)
    if verb == "dedupe-report":
        return api_reads.dedupe_report(db_path)
    if verb == "backfill-report":
        return api_reads.backfill_report(db_path)
    if verb == "check":
        return api_reads.check(db_path)
    raise api_core.ApiError("unknown_verb", "not a verb of v1 answered here")


def _api_internal(exc: BaseException) -> api_core.ApiError:
    """`internal` for anything unexpected. The exception's own text may hold a path
    or a value read from a file, so only its type is said."""
    return api_core.ApiError("internal", "an unexpected error inside the command",
                             detail=type(exc).__name__)


def cmd_api(args) -> int:
    """One call of the agent interface: one envelope on stdout, and its exit status.

    Never a traceback: an `ApiError` is answered as itself, anything else as
    `internal` (exit 1). So is an answer that cannot be built: a code whose exit
    status or `retry` the contract has not fixed (`api.core.NotFixed`), or a `data`
    that is not JSON."""
    started = time.monotonic()
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    verb = data = error = None
    try:
        verb = _api_verb(args.api_tokens)
        data = _api_data(args, verb, args.api_tokens[2:])
    except api_core.ApiError as exc:
        data, error = None, exc
    except Exception as exc:
        data, error = None, _api_internal(exc)

    def answer(data, error):
        return api_core.envelope(
            verb=verb, caller=None, target={"kind": "prod"}, seq=None,
            elapsed_ms=round((time.monotonic() - started) * 1000), at=at,
            gate_version=None, image_id=None, data=data, error=error)

    try:
        text = json.dumps(answer(data, error), allow_nan=False)
        status = api_core.exit_status(None if error is None else error.code)
    except Exception as exc:
        text = json.dumps(answer(None, _api_internal(exc)))
        status = api_core.exit_status("internal")
    sys.stdout.write(text + "\n")
    return status


# The main parser's own options (`main`), and whether each takes a value.
_GLOBAL_OPTIONS = {"--root": True, "--config-dir": True, "--help": False}


def _api_split(argv: list[str]) -> tuple[list[str], list[str] | None]:
    """The command line cut after an `api` command: (what the main parser reads,
    ending with `api`; the tokens after it). (argv, None) when the command is not
    `api`, or is not known for certain to be.

    The main parser must never see what follows `api`. argparse classifies every
    token of a line, a subcommand's included, before acting on any, and before
    Python 3.12.7 (gh-58573) that classification refuses some on the spot: `--=x`
    "could match --help, --root, --config-dir", a usage on stderr and exit 2, no
    envelope. Only what precedes the command is walked here: the options of
    `_GLOBAL_OPTIONS`, whole or abbreviated as argparse takes them, with `=VALUE` or
    with a value of their own that does not start with `-`, and `-h`. Anything else
    before the command - `--`, another option, a value starting with `-`, an
    ambiguous prefix - leaves the whole line to argparse, as before."""
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "api":
            return argv[:index + 1], argv[index + 1:]
        if token == "-h":
            index += 1
            continue
        if token == "--" or not token.startswith("--"):
            return argv, None
        name, equals, _ = token.partition("=")
        options = ([name] if name in _GLOBAL_OPTIONS else
                   [o for o in _GLOBAL_OPTIONS if o.startswith(name)])
        if len(options) != 1:
            return argv, None
        takes_value = _GLOBAL_OPTIONS[options[0]]
        if equals and not takes_value:
            return argv, None
        if equals or not takes_value:
            index += 1
            continue
        if index + 1 == len(argv) or argv[index + 1].startswith("-"):
            return argv, None
        index += 2
    return argv, None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="vedetta")
    parser.add_argument("--root", default=".", help="project root (default: .)")
    parser.add_argument("--config-dir", default=None)
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    sub.add_parser("init").set_defaults(func=cmd_init)

    run_parser = sub.add_parser("run")
    run_parser.add_argument("--stdout", action="store_true", help="print, do not send")
    run_parser.add_argument(
        "--seed", action="store_true",
        help="force a seeding run: everything is recorded as history; the digest "
             "still goes out if a source fails or records nothing")
    run_parser.add_argument("--trigger", default="manual")
    run_parser.add_argument(
        "--record", metavar="DIR", default=None,
        help="also write one capture per source to DIR, outside the project root "
             "(on a copy only: captures hold real employer data)")
    run_parser.set_defaults(func=cmd_run)

    sub.add_parser("relabel", help="re-apply rules and profile to stored postings"
                   ).set_defaults(func=cmd_relabel)

    outbox_parser = sub.add_parser("outbox", help="queued digests awaiting delivery")
    outbox_parser.add_argument("--show", type=int, metavar="RUN",
                               help="print the queued digest for a run")
    outbox_parser.add_argument("--sent", type=int, metavar="RUN",
                               help="record a run as delivered and remove it")
    outbox_parser.set_defaults(func=cmd_outbox)

    digest_parser = sub.add_parser(
        "digest", help="rebuild and queue the digest for a run that never sent one")
    digest_parser.add_argument("--run", type=int, metavar="N",
                               help="the run to rebuild")
    digest_parser.add_argument("--list", action="store_true",
                               help="which runs have postings but never reported")
    digest_parser.add_argument("--stdout", action="store_true",
                               help="print it instead of queueing it")
    digest_parser.add_argument("--as-sent", action="store_true",
                               help="print the text kept for the run when its digest "
                                    "was composed (rebuilds, queues and sends nothing)")
    digest_parser.set_defaults(func=cmd_digest)
    dedupe_parser = sub.add_parser(
        "dedupe", help="postings stored twice because a source answered in two "
                       "languages")
    dedupe_parser.add_argument("--apply", action="store_true",
                               help="make the change (reports only without it)")
    dedupe_parser.add_argument("--show", type=int, default=10, metavar="N",
                               help="how many pairs to list (default 10)")
    dedupe_parser.set_defaults(func=cmd_dedupe)

    backfill_parser = sub.add_parser(
        "backfill-text", help="store the text of postings collected before it was kept "
                              "(Greenhouse only)")
    backfill_parser.add_argument("--apply", action="store_true",
                                 help="make the change (reports only without it)")
    backfill_parser.set_defaults(func=cmd_backfill_text)

    reread_parser = sub.add_parser(
        "reread-text", help="re-read the advert of postings whose stored text is "
                            "only their listing row (Workday, SmartRecruiters)")
    reread_parser.add_argument("--apply", action="store_true",
                               help="make the change (reports only without it)")
    reread_parser.add_argument(
        "--limit", type=int, default=reread_mod.DEFAULT_LIMIT, metavar="N",
        help=f"rows per source, NOT requests: each row can cost three attempts, so "
             f"the default {reread_mod.DEFAULT_LIMIT} rows can be about "
             f"{reread_mod.DEFAULT_LIMIT * 3} requests to one tenant")
    reread_parser.set_defaults(func=cmd_reread_text)

    replay_parser = sub.add_parser(
        "replay", help="run the current adapters on captures from run --record, "
                       "with no network and no database")
    replay_parser.add_argument("directory", metavar="DIR")
    replay_parser.add_argument(
        "--guard", action="store_true",
        help="also say, per source, whether the runner's guard would refuse the "
             "replayed poll or record it partial (exit 1 if any would)")
    replay_parser.set_defaults(func=cmd_replay)

    sub.add_parser("check").set_defaults(func=cmd_check)

    ai_parser = sub.add_parser(
        "ai-review", help="the optional AI review: report, probe, show the exact "
                          "request, queue the backlog, retry one retired posting, "
                          "drain the queue")
    # Mutually exclusive, because two of these at once has no meaning: the report, the
    # probe, the preview, the two queue buttons, the retry and the drain are seven
    # forms of one command, not six flags that compose. Without a form it is the
    # report.
    ai_form = ai_parser.add_mutually_exclusive_group()
    ai_form.add_argument("--probe", action="store_true",
                         help="send ONE fixed request - no advert, no brief, no "
                              "criterion - to answer 'can this machine reach that "
                              "model'. Besides --drain, which works queued rows, the "
                              "only form that sends anything")
    ai_form.add_argument("--show", type=int, metavar="ID",
                         help="print the exact request for one posting, as it would "
                              "be sent; sends nothing")
    ai_form.add_argument("--queue", type=int, metavar="N",
                         help="queue the N newest unasked postings, the standing set "
                              "included (reports only without --apply; refused while "
                              "the review is off)")
    ai_form.add_argument("--unqueue", action="store_true",
                         help="cancel every queued attempt that has not started; a "
                              "running one is left alone (reports only without "
                              "--apply)")
    ai_form.add_argument("--retry", type=int, metavar="POSTING_ID",
                         help="ask again for one retired posting: one 'reader' row, "
                              "at most one attempt, not charged to limits.daily "
                              "(reports only without --apply)")
    ai_form.add_argument("--drain", action="store_true",
                         help="work the queue here, in the foreground, instead of "
                              "waiting for the interface's thread. It reads "
                              "review.yaml once, when it starts: switching the "
                              "review off does not stop a drain already running")
    ai_parser.add_argument("--apply", action="store_true",
                           help="make the change (--queue, --unqueue and --retry "
                                "report only without it)")
    ai_parser.add_argument("--limit", type=int, default=1, metavar="N",
                           help="postings for --drain to work, which is up to N model "
                                "calls of up to ten minutes each (default 1)")
    ai_parser.set_defaults(func=cmd_ai_review)

    sub.add_parser(
        "api", verbatim=True, add_help=False,
        help="the agent interface's reads: api v1 VERB, one JSON answer on stdout "
             "(docs/agent-interface.md)").set_defaults(func=cmd_api)

    head, api_tokens = _api_split(list(sys.argv[1:] if argv is None else argv))
    args = parser.parse_args(head)
    if api_tokens is not None:
        args.api_tokens = api_tokens
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
