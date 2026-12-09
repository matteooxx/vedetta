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
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import backfill as backfill_mod
from . import boundary as boundary_mod
from . import config as config_mod
from . import db as db_mod
from . import dedupe as dedupe_mod
from . import reread as reread_mod
from . import run as run_mod
from .adapters import capture as capture_mod
from .digest import dispatch as dispatch_mod
from .digest import outbox, rebuild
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
        rows = conn.execute(
            "SELECT r.id, r.started_at, r.trigger, r.digest_sent, r.seeding, "
            "       (SELECT COUNT(*) FROM posting p WHERE p.first_seen_run = r.id) "
            "         AS first_seen, "
            "       (SELECT COUNT(*) FROM posting p WHERE p.first_seen_run = r.id "
            "          AND p.workable = 1) AS workable "
            "FROM run r WHERE r.state = 'finished' ORDER BY r.id").fetchall()
        queued = {p.run_id for p in outbox.pending(cfg.db_path)}
        print(f"{'run':>4}  {'started':<20} {'trigger':<9} {'first seen':>10} "
              f"{'workable':>9}  digest")
        lost = []
        for row in rows:
            if row["digest_sent"]:
                state = "sent"
            elif row["id"] in queued:
                state = "queued"
            elif row["seeding"]:
                # A seeding run reports nothing by design: it is somebody's back
                # catalogue. Calling that a loss would bury the real ones.
                state = "seeded, by design"
            elif row["first_seen"]:
                state = "NEVER REPORTED"
                lost.append(row)
            else:
                state = "nothing to report"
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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="vedetta")
    parser.add_argument("--root", default=".", help="project root (default: .)")
    parser.add_argument("--config-dir", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init").set_defaults(func=cmd_init)

    run_parser = sub.add_parser("run")
    run_parser.add_argument("--stdout", action="store_true", help="print, do not send")
    run_parser.add_argument("--seed", action="store_true", help="force a silent seeding run")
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

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
