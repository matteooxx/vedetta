"""Composing the digest.

Two rules govern the layout and neither is cosmetic:

* **Nothing is hidden.** Labels decide order and prominence, never visibility. A
  posting the ranking dislikes is still present, further down, with the reason shown
  so it can be disagreed with.
* **Silence is impossible.** The health section reports failed sources and employers
  with no working route. A quiet day still sends mail, so a missing email always
  means a fault rather than a quiet market.
"""
from __future__ import annotations

import textwrap
from datetime import datetime, timezone

from ..adapters.base import split_trace

SEVERITY_MARK = {
    "blocking": "[blocks]", "warning": "[warn]", "positive": "[fits]", "info": "[note]",
}


def _mailed(poll: dict) -> str | None:
    """A poll's note as mailed: without the adapter's trace, which is kept in
    `source_poll.note` for whoever looks there and is not news (`base.split_trace`)."""
    return split_trace(poll.get("note"))[0]


def _labels_line(labels: list[dict]) -> str:
    if not labels:
        return "no labels matched - shown unranked rather than dropped"
    parts = []
    for label in labels:
        mark = SEVERITY_MARK.get(label["severity"], "[note]")
        value = f" {label['value']}" if label.get("value") else ""
        parts.append(f"{mark} {label['explain']}{value}")
    return " | ".join(parts)


def _blocking_labels(posting: dict) -> list[dict]:
    """The labels of an excluded posting that exclude it: those whose `explain` is
    one of the posting's `blocked_by` reasons, which the run writes from the labels
    `profile.blocked_by` returns."""
    reasons = posting.get("blocked_by") or []
    return [label for label in posting["labels"] if label["explain"] in reasons]


def _excluded_only_by_a_figure(posting: dict) -> bool:
    """Whether every label that excludes the posting is a rule's, with a value (the
    figure a rule read), and there is at least one. Without "at least one", a
    posting none of whose labels match its reasons would qualify, since `all` of
    nothing is true. The value test is `_labels_line`'s, so whatever qualifies prints
    a figure. Every reason in `blocked_by` must also be carried by one of its labels:
    a reason left behind by a relabel, or split from a longer one in a rebuilt row,
    may be what excluded it, and then a figure alone did not."""
    reasons = posting.get("blocked_by") or []
    blocking = _blocking_labels(posting)
    carried = {label["explain"] for label in blocking}
    return (bool(blocking) and all(reason in carried for reason in reasons)
            and all(label.get("produced_by") == "rules" and label.get("value") for label in blocking))


def subject(report: dict, prefix: str = "Vedetta") -> str:
    count = len(report["new"])
    seeded = len(report.get("seeded") or [])
    excluded = len(report.get("excluded") or [])
    # The same split the body makes, because the subject is the half that gets read.
    # Without it the two halves of one mail disagree - the defect recorded further
    # down this file, where a subject said "1 source failing" over a body saying every
    # source had answered - and here it would disagree every day for as long as the
    # silence lasts: three sources had been silent for 24 runs while every one of
    # those 24 subjects called them failing.
    quiet_ids = {s["source_id"] for s in report.get("silent") or []}
    failing = [p for p in report["polls"] if p["outcome"] == "error"]
    broken = sum(1 for p in failing if p.get("source_id") not in quiet_ids)
    quiet = sum(1 for p in failing if p.get("source_id") in quiet_ids)
    bits = [f"{count} new" if count else "nothing new"]
    if excluded:
        bits.append(f"{excluded} excluded")
    if seeded:
        # How many of them the block names, "(0 workable)" included: without it a
        # day that added a source reads as history only, whatever it carried.
        workable = sum(1 for p in report["seeded"] if p["workable"])
        bits.append(f"{seeded} seeded ({workable} workable)")
    if broken:
        bits.append(f"{broken} source{'s' if broken > 1 else ''} failing")
    # One per source, as the block lists them: an employer deleted with two sources
    # is two sources still polled.
    unlisted = len(report.get("unlisted") or [])
    if unlisted:
        bits.append(f"{unlisted} polled, not in watchlist file")
    if quiet:
        bits.append(f"{quiet} source{'s' if quiet > 1 else ''} silent")
    # The no-route rule (ADR-0022): what it ended or restored, a run it held back, the
    # day-one total of postings without a route, and a run in which it failed. Read
    # through `get`, so a report from before the rule renders as it always did.
    rule = report.get("no_route") or {}
    ended = sum(row["count"] for row in rule.get("ended") or [])
    if ended:
        bits.append(f"{ended} ended (no route)")
    restored = sum(row["restored"] for row in rule.get("restored") or [])
    if restored:
        bits.append(f"{restored} restored")
    if rule.get("state") == "held":
        bits.append("no-route limit: nothing ended")
    without = rule.get("without_route")
    if without is not None and without > rule["limit"]:
        bits.append(f"{without} postings without a route")
    if rule.get("state") == "failed":
        bits.append("no-route rule failed")
    # Visible in the inbox list, before anything is opened: a rebuilt digest is
    # about a run that already happened, and reading it as today's news wastes an
    # afternoon on postings that have since closed.
    late = " [rebuilt]" if report.get("rebuilt") else ""
    return f"{prefix}{late}: " + ", ".join(bits)


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}{'s' if n > 1 else ''}"


def _date(value: str | None) -> str:
    """A date of the no-route blocks; an employer none of whose sources was ever
    polled has no last poll."""
    return value or "never"


def _unwatched_detail(row: dict) -> str:
    """One short line under a not-watched employer: what is still counted, and why.

    Rows from older reports carry only the name and the careers page; they get the
    gap alone.
    """
    gap = row.get("gap")
    n = row.get("open_postings")
    if n is None:
        return gap or ""
    if not n:
        return f"no open postings - {gap}" if gap else "no open postings"
    seen = f", last seen {row['last_seen']}" if row.get("last_seen") else ""
    noun = "posting" if n == 1 else "postings"
    tail = f" - {gap}" if gap else ""
    return f"{n} open {noun} still counted{seen}{tail}"


def _silent_stakes_lines(entry: dict, no_route_off: bool) -> list[str]:
    """The lines under one SILENT entry that say what is at stake behind it.

    Only for an entry `run.silent_stakes` completed: without its keys (the stakes
    failed in the run, or an older report) the entry prints as it always did. The
    count line is left out when no open posting of the employer is unseen; the lines
    on switching the source off are always there, worded for the entry's case.
    `no_route_off` is whether the report says the no-route rule is switched off.
    The counts are the employer's, so two silent sources of one employer show the
    same: each entry prints its employer's counts, not its own source's. Both
    thresholds are read from their modules at each call, never copied.
    """
    if "open_unseen" not in entry or "other_source" not in entry:
        return []
    from .. import noroute
    from .. import run as run_mod
    indent = " " * 10
    lines = []
    unseen = entry["open_unseen"]
    if unseen:
        lines.append(f"{indent}{_plural(unseen, 'open posting')} of this employer"
                     f" unseen for {run_mod.SILENT_AFTER} runs or more,"
                     f" {entry['workable_unseen']} workable")
    lines.append(f"{indent}to stop watching it, set enabled: false on this source in the"
                 " watchlist file;")
    if entry["other_source"]:
        lines.append(f"{indent}the employer keeps another source and is not listed under"
                     " TO BE ENDED, but")
        lines.append(f"{indent}postings its remaining sources do not list can then be"
                     " closed")
    elif no_route_off:
        lines.append(f"{indent}until then its postings stay open and counted. With it off"
                     " the employer has no")
        lines.append(f"{indent}route to poll and, with the no-route rule switched off,"
                     " they stay open")
    else:
        lines.append(f"{indent}until then its postings stay open and counted. With it off"
                     " the employer has no")
        lines.append(f"{indent}route to poll: they are listed under TO BE ENDED and ended"
                     f" after {noroute.WAIT_DAYS} run days")
    return lines


def render_text(report: dict, config=None) -> str:
    lines: list[str] = []
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines.append(f"Vedetta - run {report['run_id']} - {stamp}")
    lines.append("=" * 62)
    lines.append("")

    if report.get("rebuilt"):
        # Said at the top, not in a footnote. A digest rebuilt days later looks
        # exactly like a live one, and acting on it as though it were current means
        # applying to postings that may already have closed.
        lines.append("REBUILT AFTER THE FACT. This run's digest was never delivered,")
        lines.append("so it has been reassembled from the database. The postings were")
        lines.append("first seen on the date of the run above, NOT today: check each")
        lines.append("one is still open before spending time on it.")
        lines.append("The NOT WATCHED list is not rebuilt: it describes today, not that run.")
        lines.append("The closed count is not rebuilt either: it is reported as zero.")
        lines.append("A rebuilt digest carries no list of sources still polled but")
        lines.append("absent from the watchlist file.")
        lines.append("")

    seeded = report.get("seeded") or []
    # The seeded postings that pass the rules, named once in a block of their own: no
    # later run reports them, because they are not new any more. Best first with the
    # key the NEW list is sorted by, so a live and a rebuilt digest of one run list
    # them in one order even on a tie (a live run keeps them in the order the polls
    # found them, a rebuild in the order of its query).
    seeded_workable = sorted((p for p in seeded if p["workable"]),
                             key=lambda p: (-p["score"], p["employer"], p["title"]))
    if seeded:
        fresh = sorted({p["employer"] for p in seeded})
        lines.append(f"SEEDED {len(seeded)} existing postings from {len(fresh)} newly")
        lines.append(f"watched source(s): {', '.join(fresh)}.")
        lines.append("They are recorded as history, not reported as news. Anything these")
        lines.append("sources publish from now on appears below like everything else.")
        if seeded_workable:
            lines.append(f"{len(seeded_workable)} of them pass your rules: listed once below.")
        else:
            lines.append("None of them pass your rules.")
        lines.append("")

    new = report["new"]
    threshold = 0
    strong = [p for p in new if p["score"] >= threshold]
    rest = [p for p in new if p["score"] < threshold]

    lines.append(f"NEW AND WORKABLE ({len(new)})")
    lines.append("-" * 62)
    if not new:
        if report.get("excluded"):
            lines.append("None that your profile says you could take on. The ones that")
            lines.append("were excluded are listed further down with the reason.")
        else:
            # "Every watched source answered" has to be TRUE to be worth printing, and
            # it was printed unconditionally. On 19 November 2026 a lab run produced a
            # digest whose subject said "nothing new, 1 source failing" over a body
            # saying every source had answered: the two halves of the same mail
            # disagreeing.
            #
            # It matters more than a wording slip. When a source fails, "nothing new"
            # may be nothing new *because of the failure* - and a reader who takes the
            # sentence at face value reads the gap as quiet. That is the silent drop
            # this project exists to prevent, arriving as a reassurance.
            unanswered = [p for p in (report.get("polls") or [])
                          if p.get("outcome") in ("error", "empty", "partial")]
            if unanswered:
                # Wrapped to the width of the rules above and below it. The prose in
                # this file is hand-wrapped at 62 and nothing here wraps on its own, so
                # a sentence built from a count has to do it itself or it arrives as
                # one 181-character line in a plain-text mail.
                lines.extend(textwrap.wrap(
                    f"None from the sources that answered, and {len(unanswered)} of "
                    f"{len(report.get('polls') or [])} did not answer in full - so "
                    f"this may be short by whatever those would have carried. The "
                    f"reasons are under SOURCE HEALTH.", width=62))
            else:
                lines.append("None. Every watched source answered and had nothing new.")
    for group, heading in ((strong, None), (rest, "Lower ranked - shown, not hidden")):
        if heading and group:
            lines.append("")
            lines.append(heading)
            lines.append("-" * 62)
        for posting in group:
            flag = " [pipeline, not an opening]" if any(
                l["kind"] == "pipeline" for l in posting["labels"]) else ""
            lines.append(f"* {posting['employer']} - {posting['title']}{flag}")
            where = posting.get("location") or "location not stated"
            when = posting.get("published_at") or "date not supplied"
            lines.append(f"    {where} | published {when} | score {posting['score']:+d}")
            lines.append(f"    {_labels_line(posting['labels'])}")
            if posting.get("skills"):
                lines.append(f"    {posting['skills']}")
            if posting.get("url"):
                lines.append(f"    {posting['url']}")
            lines.append("")

    # After the whole NEW list, both of its groups, and before EXCLUDED. The note
    # marks a seeded posting that a source already watched also sighted on this run
    # (`same_run_established`, computed by `rebuild.same_run_established` for the
    # live run and the rebuild alike): it may have been filed as seeded only because
    # the new source was polled first, and may be news (D46).
    if seeded_workable:
        lines.append(f"SEEDED AND WORKABLE ({len(seeded_workable)})")
        lines.append("-" * 62)
        for posting in seeded_workable[:40]:
            note = (" [also seen this run by an established source: possibly new]"
                    if posting.get("same_run_established") else "")
            place = posting.get("location") or "location not stated"
            day = posting.get("published_at") or "date not supplied"
            lines.append(f"  - {posting['employer']} - {posting['title']}{note}"
                         f" | {place} | published {day}")
        if len(seeded_workable) > 40:
            # Not "all of them": the run's page links to every posting the run saw
            # first, the seeded ones that do not pass the rules included.
            lines.append(f"  ... and {len(seeded_workable) - 40} more. The run's page"
                         " in the interface links to")
            lines.append("  the postings this run saw first.")
        lines.append("")

    excluded = report.get("excluded") or []
    if excluded:
        lines.append(f"EXCLUDED BY YOUR PROFILE ({len(excluded)})")
        lines.append("-" * 62)
        for reason, count in (report.get("excluded_reasons") or {}).items():
            lines.append(f"  {count:4d}  {reason}")
        lines.append("")
        lines.append("  Listed in full below, not dropped. If any of these should have")
        lines.append("  reached you, the fix is one line in profile.yaml.")
        lines.append("")
        # The postings a figure read from the advert excluded and nothing else did,
        # named first with the figure and the link: otherwise a posting a misread
        # figure excluded is one line of the plain list, with no reason, figure or
        # link. Not repeated in the list after them.
        by_figure = [p for p in excluded if _excluded_only_by_a_figure(p)]
        by_figure_named = by_figure[:40]
        if by_figure:
            lines.append(f"  Excluded only by a figure read from the advert"
                         f" ({len(by_figure)}). A misread")
            lines.append("  figure hides a posting: check each against its advert.")
            for posting in by_figure_named:
                where = posting.get("location") or "location not stated"
                lines.append(f"  - {posting['employer']} - {posting['title']} | {where}")
                lines.append(f"    {_labels_line(_blocking_labels(posting))}")
                if posting.get("url"):
                    lines.append(f"    {posting['url']}")
            if len(by_figure) > 40:
                lines.append(f"  ... and {len(by_figure) - 40} more of these, all visible"
                             " in the interface")
            lines.append("")
        others = [p for p in excluded if not any(p is q for q in by_figure_named)]
        for posting in others[:40]:
            where = posting.get("location") or "location not stated"
            lines.append(f"  - {posting['employer']} - {posting['title']} | {where}")
        if len(others) > 40:
            lines.append(f"  ... and {len(others) - 40} more, all visible in the interface")
        if others:
            lines.append("")

    if report.get("closed"):
        lines.append(f"CLOSED SINCE LAST RUN: {report['closed']}")
        lines.append("")

    # The no-route rule (ADR-0022). Its endings are not closures: the employer did not
    # withdraw these postings, so they are counted here and never in the line above.
    rule = report.get("no_route") or {}
    if rule.get("state") == "failed":
        lines.append(f"NO-ROUTE RULE FAILED in this run, at the {rule['failed_step']}"
                     f" step: {rule['error']}")
        if rule["failed_step"] == "restore":
            lines.append("  The rule ended nothing and restored nothing in this run.")
        elif rule["restored"]:
            lines.append("  The rule ended nothing in this run. The restore before the")
            lines.append("  polls had completed and stays (RESTORED below).")
        else:
            lines.append("  The rule ended nothing in this run.")
        lines.append("  Every source was polled as usual. The next run tries again.")
        lines.append("")
    ended = rule.get("ended") or []
    if ended:
        total = sum(row["count"] for row in ended)
        lines.append(f"ENDED, NOT CLOSED: {_plural(total, 'posting')} of"
                     f" {_plural(len(ended), 'employer')} with no route to poll")
        lines.append("-" * 62)
        for row in ended:
            lines.append(f"  {row['display_name']}: {row['count']} ended - last seen "
                         f"{_date(row['last_seen'])}, last polled "
                         f"{_date(row['last_polled'])} - {row['why']}")
            for item in row["triaged"]:
                lines.append(f"      triaged: {item['title']} ({item['state']})")
        lines.append("  Not in CLOSED SINCE LAST RUN: the employer did not withdraw these;"
                     " they were")
        lines.append(f"  listed in TO BE ENDED on {rule['wait_days']} run days since the"
                     " last poll.")
        lines.append("  To bring them back: give the employer an enabled, verified source,"
                     " or set")
        lines.append("  no_route.enabled: false. The next run restores them.")
        lines.append("")
    restored = rule.get("restored") or []
    if restored:
        total = sum(row["restored"] for row in restored)
        lines.append(f"RESTORED: {_plural(total, 'posting')} of"
                     f" {_plural(len(restored), 'employer')}, no longer ended by the"
                     " no-route rule")
        for row in restored:
            # Unknown in a run whose end step failed: nothing was queried after it.
            again = ("" if row["closed_again"] is None else
                     f"; {row['closed_again']} closed again by this run's poll")
            lines.append(f"  {row['display_name']}: {row['restored']} restored -"
                         f" {row['why']}{again}")
        lines.append("")
    if rule.get("state") == "held":
        lines.append(f"HELD: {_plural(rule['held_total'], 'posting')} due to be ended, more"
                     f" than the limit of {rule['limit']} - nothing ended")
        for row in rule["pending"]:
            if row["due"]:
                lines.append(f"  {row['display_name']}: {row['open_count']} due")
        lines.append("  The limit is a constant (vedetta/noroute.py). A watchlist that"
                     " lost its")
        lines.append("  verified_on values looks exactly like this.")
        lines.append("")

    lines.append("SOURCE HEALTH")
    lines.append("-" * 62)
    ok = [p for p in report["polls"] if p["outcome"] == "ok"]
    empty = [p for p in report["polls"] if p["outcome"] == "empty"]
    # A failure today and a source that has not answered for many runs are different
    # news - one may clear tomorrow, the other has already not cleared - and both used
    # to print as the same FAILED line, every run, for weeks. The long ones leave `bad`
    # for a section of their own. Matched on the source id: a rebuilt report carries
    # neither ids nor `silent`, so there every failure stays FAILED, which is the loud
    # side to be wrong on.
    silent_by_id = {s["source_id"]: s for s in report.get("silent") or []}
    failed = [p for p in report["polls"] if p["outcome"] == "error"]
    bad = [p for p in failed if p.get("source_id") not in silent_by_id]
    quiet = [p for p in failed if p.get("source_id") in silent_by_id]
    short = [p for p in report["polls"] if p["outcome"] == "partial"]
    counts = [f"{len(ok)} ok", f"{len(empty)} returned nothing"]
    if short:
        counts.append(f"{len(short)} short")
    counts.append(f"{len(bad)} failed")
    if quiet:
        counts.append(f"{len(quiet)} silent")
    lines.append(", ".join(counts) + f", {report['sources']} configured")
    # The reason goes UNDER the name, exactly as it does for SHORT and NOTE below.
    # It did not, and failure was the only outcome whose explanation was never
    # printed - which is backwards, because it is the one the reader can do nothing
    # about without knowing why. For two days in November 2026 this section said
    # "4 failed" over four names while the record knew each had answered 429 with no
    # Retry-After, which is a refusal and not an outage, and means something entirely
    # different about what to do next.
    for poll in bad:
        lines.append(f"  FAILED  {poll['employer']} ({poll['platform']})")
        reason = poll.get("error")
        if reason:
            lines.append(f"          {reason}")
        if _mailed(poll):
            lines.append(f"          {_mailed(poll)}")
    # The word is SILENT and never one that names a cause. run.silent_sources counts
    # runs without an `ok` or a `partial` (SHORT): an answer, even short, is not
    # silence (D27). It cannot tell a refusal from a board that moved or was switched
    # off, so this says for how long and prints the last reason; the reader diagnoses.
    for poll in quiet:
        entry = silent_by_id[poll["source_id"]]
        since = (f"last in run {entry['last_ok_run']}"
                 if entry.get("last_ok_run") is not None else "none on record")
        lines.append(f"  SILENT  {poll['employer']} ({poll['platform']})")
        lines.append(f"          no ok or short poll for {entry['runs']} runs in a row,"
                     f" {since}")
        reason = poll.get("error") or entry.get("error")
        if reason:
            lines.append(f"          last reason: {reason}")
        if _mailed(poll):
            lines.append(f"          {_mailed(poll)}")
        lines.extend(_silent_stakes_lines(
            entry, (report.get("no_route") or {}).get("state") == "off"))
    if quiet:
        # Indented like the NOT WATCHED note below and not like a reason above, because
        # it belongs to the section and not to whichever source happens to be last.
        # At a reason's indent it read as a remark about that one employer.
        lines.append("  (a count of runs, not a diagnosis: a silent source is still")
        lines.append("  polled every run, which is how its return would be noticed)")
    # Its own word, not FAILED. A listing that came back short answered, and its
    # postings are in this digest; what it cannot do is prove a posting has gone, so
    # nothing was closed for that employer. Reported here and not in the subject
    # line: a large board loses a posting mid-walk often enough that putting it in
    # the subject would teach the reader to ignore the subject.
    for poll in short:
        lines.append(f"  SHORT   {poll['employer']} ({poll['platform']})")
        if _mailed(poll):
            lines.append(f"          {_mailed(poll)}")
    for poll in empty:
        lines.append(f"  EMPTY   {poll['employer']} ({poll['platform']}) - "
                     "a board with no postings, or a wrong identifier")
    # A note on a poll that otherwise went well: something survivable worth saying,
    # such as a posting served without a title that could not be recorded. Printed
    # only here, never in the subject - it is not a failure.
    for poll in ok + empty:
        if _mailed(poll):
            lines.append(f"  NOTE    {poll['employer']} ({poll['platform']})")
            lines.append(f"          {_mailed(poll)}")
    if report.get("unwatched"):
        lines.append("")
        lines.append("NOT WATCHED - no confirmed route exists for these employers:")
        for row in report["unwatched"]:
            url = f" - {row['careers_url']}" if row.get("careers_url") else ""
            lines.append(f"  {row['display_name']}{url}")
            detail = _unwatched_detail(row)
            if detail:
                lines.append(f"      {detail}")
        lines.append("  (listed so the gap is visible; absence here would look like silence)")
    # Deleting an entry from the file does not stop its polls (the sync only inserts
    # and updates), so a deleted row is named here every day until the file names it
    # again. Nothing is switched off for it.
    if report.get("unlisted"):
        lines.append("")
        lines.append("STILL POLLED, NOT IN THE WATCHLIST FILE"
                     f" (read: {report.get('watchlist_file')})")
        for row in report["unlisted"]:
            why = ("the employer is not in the file" if row["missing"] == "employer"
                   else "this source is not in the file, the employer is")
            lines.append(f"  {row['employer_name']} ({row['platform']}"
                         f" {row['identifier']}): {why}")
        lines.append("  (deleting an entry switches nothing off; to stop one, put it back with")
        lines.append("  enabled: false; nothing was changed)")
    # Listed before anything is ended: an employer is ended only after this block has
    # named it on `wait_days` run days, so an ending is never the first word of it.
    if rule.get("pending"):
        lines.append("")
        lines.append(f"TO BE ENDED - no route to poll; ended after {rule['wait_days']} run"
                     " days of notice:")
        for row in rule["pending"]:
            lines.append(f"  {row['display_name']}:"
                         f" {_plural(row['open_count'], 'open posting')}, last polled"
                         f" {_date(row['last_polled'])} - listed on"
                         f" {_plural(row['d'], 'run day')} of {rule['wait_days']}")

    lines.append("")
    lines.append("-" * 62)
    lines.append("Ranking is a transparent sum over the labels above. Nothing was")
    lines.append("dropped: anything your profile excluded is listed, with the reason.")
    lines.append("Disagree by editing rules.yaml or profile.yaml.")
    return "\n".join(lines)
