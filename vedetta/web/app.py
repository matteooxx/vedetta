"""The web interface.

A long-running service, which is why it is a Custom App and the daily run is not
(ADR-0016). It is an editor for the configuration files and a reader of the
database; it is not a second source of truth for anything.

Deliberately server-rendered with no build step and no client framework: the whole
point of this page is to be readable and editable years from now.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path

import yaml
from flask import (Flask, abort, flash, redirect, render_template, request,
                   session, url_for)
from markupsafe import Markup

from .. import config as config_mod
from .. import configstore
from .. import predict as predict_mod
from .. import prompts as prompts_mod
from .. import facets
from .. import insights as insights_mod
from .. import noroute
from .. import progress as progress_mod
from ..digest import dispatch as dispatch_mod
from ..digest import outbox
from ..digest.outbox import STALE_AFTER_HOURS, outbox_state
from .. import triage as triage_mod
from .. import db as db_mod
from .. import run as run_mod
from . import health as health_mod
# The optional AI review's page and its hooks. Importing it imports **nothing** of
# `vedetta.review`: neither it nor this file imports that package at module level,
# because `app = create_app()` runs at import and one such import would make
# /postings and /health stop answering on an installation where the review package
# is broken or absent (guarantee G10 of ADR-0018).
from . import review_page
from ..runlock import LockLost, RunInProgress, acquire

ROOT = Path(os.environ.get("VEDETTA_ROOT", "."))
CONFIG_DIR = Path(os.environ.get("VEDETTA_CONFIG_DIR", ROOT / "config"))


MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def humanise(value) -> str:
    """Turn a platform timestamp into something a person reads at a glance.

    The platforms return half a dozen shapes - "2026-09-23T11:37:50-04:00",
    "2026-10-6", a bare date. Showing those raw was the single most unfriendly thing
    in the first interface: a column of ISO strings is data, not information.
    """
    if not value:
        return "Date not supplied"
    text = str(value).strip()
    try:
        head = text.replace("Z", "+00:00")
        stamp = datetime.fromisoformat(head)
    except ValueError:
        try:
            parts = [int(x) for x in text.split("T")[0].split("-")]
            stamp = datetime(parts[0], parts[1], parts[2])
        except Exception:
            return text[:24]
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    days = (now - stamp).days
    pretty = f"{stamp.day} {MONTHS[stamp.month - 1]} {stamp.year}"
    if days < 0:
        return pretty
    if days == 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    if days < 14:
        return f"{days} days ago"
    if days < 60:
        return f"{pretty} · {days // 7} weeks ago"
    return pretty


# What a page says when there is no database to read. One sentence, in one place:
# `open_db` flashes it for every reading route, so two wordings of one fact cannot
# drift into what reads as two different faults.
NO_DATABASE_FLASH = (
    "There is no database, or it is empty. Nothing was created: a reader that "
    "creates what it reads would make /health pass against an empty file, and an "
    "unmounted volume would look healthy as soon as somebody opened this page. "
    "Mount the volume, or run `vedetta init` on a genuinely new installation.")


# And what a route that would have **changed** something says. A separate sentence on
# purpose: the one above answers "why is this page empty", which is not the question
# somebody asks after pressing a button. Theirs is "what happened to my change", and
# an answer about the database would read as an answer to something else.
NO_DATABASE_WRITE = (
    "Your change was not saved. There is no database to save it to, and nothing was "
    "created: this was refused rather than accepted, because a write into a database "
    "that this page had just invented would have been a decision of yours that "
    "disappeared. Nothing else was touched. Mount the volume and do it again.")


# The cross-site request guard (ADR-0023). Every form this interface POSTs carries the
# session's token in a hidden field; a POST without it, or with another value, is
# refused before its route runs. The switch is `interface.cross_site_guard` in
# settings.yaml, read on every request so that `off` needs no deployment.
FORM_TOKEN_FIELD = "form_token"
FORM_TOKEN_SESSION_KEY = "_form_token"

GUARD_REPORT_FLASH = (
    "Cross-site guard, report mode: this request carried no valid form token and "
    "would have been refused.")

# The dashboard's one line while the guard is not enforcing, or while its setting
# cannot be used. Nothing is said while it enforces as configured.
GUARD_LINES = {
    "report": ("The cross-site request guard is in report mode: a request without the "
               "form token passes and is only reported (settings.yaml, "
               "interface.cross_site_guard)."),
    "off": ("The cross-site request guard is switched off (settings.yaml, "
            "interface.cross_site_guard)."),
}
GUARD_UNUSABLE_LINE = (
    "The cross-site request guard setting could not be read or holds an unknown "
    "value: the guard is enforcing.")


def cross_site_guard_setting(config_dir) -> tuple[str, bool]:
    """The guard's mode, and whether the setting could be used as written.

    Never raises: the dashboard asks this on GET, and no page may fail over it. What
    cannot be used - a file that cannot be read or parsed, a document or an
    `interface` entry that is not a mapping, a value outside the three - answers
    `enforce`, so a broken file never opens the interface to a forged POST. A
    request with a valid token still passes, so the file can be corrected from the
    editor. An absent file, entry or key is the default, `enforce`, and usable.

    YAML 1.1, which `yaml.safe_load` speaks, reads a bare `off` as false; false is
    therefore `off`, or the line the refusal page tells the operator to write would
    not do what it says.
    """
    try:
        path, _ = configstore.resolve(Path(config_dir), "settings")
        if not path.exists():
            return "enforce", True
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:
        return "enforce", False
    if doc is None:
        return "enforce", True
    if not isinstance(doc, dict):
        return "enforce", False
    section = doc.get("interface")
    if section is None:
        return "enforce", True
    if not isinstance(section, dict):
        return "enforce", False
    value = section.get("cross_site_guard")
    if value is None:
        return "enforce", True
    if value is False:
        value = "off"
    if isinstance(value, str) and value in configstore.CROSS_SITE_GUARD_MODES:
        return value, True
    return "enforce", False


def form_token() -> str:
    """This session's form token, made on first need and kept in the session."""
    token = session.get(FORM_TOKEN_SESSION_KEY)
    if not isinstance(token, str) or not token:
        token = secrets.token_urlsafe(32)
        session[FORM_TOKEN_SESSION_KEY] = token
    return token


def form_token_field() -> Markup:
    """The hidden field every POST form carries; never put it in a GET form, where the
    token would travel in the address."""
    return Markup('<input type="hidden" name="{}" value="{}">').format(
        FORM_TOKEN_FIELD, form_token())


def form_token_valid() -> bool:
    """Whether the POSTed body carries this session's token.

    Read from the form body only, never from the query string, a header or a cookie.
    False when the session holds no token, so an empty field cannot match an empty
    session.
    """
    expected = session.get(FORM_TOKEN_SESSION_KEY)
    sent = request.form.get(FORM_TOKEN_FIELD)
    if not isinstance(expected, str) or not expected or not sent:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), sent.encode("utf-8"))


class NoDatabase(Exception):
    """A route that writes asked for a connection, and there is no database.

    Raised by `open_db` before any connection exists and answered by the one handler
    `create_app` registers, so a writing route needs nothing but `writing=True`.
    """


def have_database(cfg) -> bool:
    """Whether there is a database to read: the file exists and is not empty.

    The same test `db.check` makes - and `/health` reports - before it opens the file
    read-only, so the interface and the probe cannot disagree about whether there is
    one. An empty file counts as none, because that is what a half-created one looks
    like. `pathlib` and nothing else: asking this never creates anything.
    """
    try:
        path = Path(cfg.db_path)
        return path.exists() and path.stat().st_size > 0
    except OSError:
        # Unreadable is not "absent", but it is certainly nothing to create over, and
        # the caller's answer is the same either way.
        return False


def create_app() -> Flask:
    app = Flask(__name__)
    app.secret_key = os.environ.get("VEDETTA_SECRET_KEY") or os.urandom(32)
    app.jinja_env.filters["when"] = humanise
    app.jinja_env.globals["form_token_field"] = form_token_field

    def load_config():
        return config_mod.load(ROOT, str(CONFIG_DIR))

    def open_db(cfg, *, writing: bool = False):
        """The connection every route of this interface opens. **It never creates the
        database**: with none there it answers a reader and refuses a writer.

        `db_mod.connect` `mkdir`s the directory, migrates and runs the whole `SCHEMA`
        script, so against a path with no database it *creates* one - and `db.check`,
        which `/health` reports, opens the file read-only precisely so that it cannot
        pass against nothing. Before this guard every page view created the file: an
        unmounted volume, with `/health` red and saying "missing or empty", went green
        as soon as somebody opened a page to see why.

        The guard is here, where the connection is made, and not in the routes, so a
        route added later cannot create the database even if whoever writes it never
        reads this.

        **A reader** gets an **empty database in memory**: the schema and not one row,
        and a notice saying why the page is empty. Every template here already renders
        an empty list, because a search that matches nothing produces one, so no
        template needs to know. `:memory:` touches no disk: SQLite handles the name
        itself, and `Path(":memory:").parent` is `.`, which `mkdir` leaves alone.

        **A writer gets no connection at all.** A write into that throwaway would be
        accepted, discarded and reported as done: the volume is unmounted, somebody has
        the postings page open from before, they triage a row, and their decision goes
        nowhere. So `writing=True` raises `NoDatabase` before the connection exists:
        the route's write is unreachable, not merely unsaved, and no refusal can arrive
        after a half-done write. The handler below tells the reader that their change
        was not saved.

        **The rule for routes: if your route changes something in the database, pass
        `writing=True`.** A route that writes nothing is a reader, whatever its
        method: `_check_config` (the Check button, which writes nothing by design) and
        `sample` (one SELECT, then a fetch from the platform) are readers. `/run` does
        not come through here at all: it is the one route that creates the database on
        purpose, and its own comment says why. `running_banner` asks `have_database`
        itself, because it runs on every rendered page and must not flash.
        """
        if not have_database(cfg):
            if writing:
                raise NoDatabase(NO_DATABASE_WRITE)
            flash(NO_DATABASE_FLASH, "error")
            return db_mod.connect(":memory:")
        return db_mod.connect(cfg.db_path)

    @app.errorhandler(NoDatabase)
    def no_database_to_write_to(exc):
        """A write asked for with no database: refused, and said as a refusal.

        One handler rather than a `try` in each writing route, so a writing route is
        refused whether or not its author remembered this could happen. The redirect
        is the one the writing routes already use for their other answers.
        """
        flash(str(exc), "error")
        return redirect(request.referrer or url_for("postings"))

    @app.context_processor
    def running_banner():
        """A run in progress, surfaced on every page.

        Somebody who starts a run and navigates away should not have to remember
        where they left it.

        It runs on **every rendered template**, including pages that open no
        connection of their own, so it would create the database on any of them as
        `open_db` would. With no database it asks an empty one in memory - which
        has no run in progress, the true answer - and flashes nothing: the page's own
        route says what it needs to.
        """
        try:
            cfg = config_mod.load(ROOT, str(CONFIG_DIR))
            conn = db_mod.connect(cfg.db_path if have_database(cfg) else ":memory:")
            active = progress_mod.latest_running(conn)
            conn.close()
        except Exception:
            active = None
        return {"active_run": active}

    @app.context_processor
    def review_nav():
        """Whether the navigation, and the Configuration page's tabs, offer the
        optional AI review.

        Only when `review_page.offered` says so: `review.yaml` exists **and** enables
        the review or has problems to report (ADR-0018, A7). Its first step is a
        `stat`, so with no `review.yaml` - the installation that never switched the
        review on - nothing of the review is imported, nothing is opened, and the
        templates render exactly what they rendered before the review existed. With
        the package unimportable there is nothing to link to and no link; the
        dashboard line says so.
        """
        try:
            offer = review_page.offered(CONFIG_DIR) is not None
        except Exception:
            offer = False
        return {"review_link": offer}

    # ------------------------------------------------------------------ dashboard
    @app.route("/")
    def dashboard():
        cfg = load_config()
        conn = open_db(cfg)
        last = conn.execute(
            "SELECT * FROM run ORDER BY id DESC LIMIT 1").fetchone()
        polls = []
        if last:
            polls = conn.execute(
                """SELECT p.outcome, p.item_count, p.error, p.note, s.platform,
                          e.display_name AS employer
                   FROM source_poll p
                   JOIN source s ON s.id = p.source_id
                   JOIN employer e ON e.id = s.employer_id
                   WHERE p.run_id = ?
                   ORDER BY (p.outcome='error') DESC,
                            (p.outcome='partial') DESC, e.display_name""",
                (last["id"],),
            ).fetchall()
        counts = {
            "postings": conn.execute(
                "SELECT count(*) FROM posting WHERE closed_run IS NULL").fetchone()[0],
            "employers": conn.execute(
                "SELECT count(*) FROM employer WHERE enabled=1").fetchone()[0],
            "polled": conn.execute(
                """SELECT count(*) FROM source
                   WHERE enabled=1 AND verified_on IS NOT NULL""").fetchone()[0],
            "awaiting": conn.execute(
                """SELECT count(*) FROM source
                   WHERE enabled=1 AND verified_on IS NULL""").fetchone()[0],
        }
        # A second figure beside the open count, never taken out of it (D19): the
        # postings no run has seen lately are still open. Counted through the very
        # selection the figure links to, so the number and the list cannot disagree.
        unseen_view = facets.Selection(scope="all", unseen=True)
        counts["unseen"] = facets.total(conn, unseen_view)
        # Given the watchlist, as the run's own calls are: the page and the digest
        # name the same employers and sources the same way.
        unwatched = run_mod.unwatched(conn, cfg.watchlist)
        unlisted = run_mod.unlisted(conn, cfg.watchlist)
        # The postings the no-route rule is waiting to end, and what it ended (ADR-0022).
        no_route = noroute.status(conn)
        # A settings value the rule cannot read stops the rule's run at its restore
        # step; here it is said on the page, not answered with an error (ADR-0022).
        try:
            no_route_on, no_route_error = noroute.switched_on(cfg), None
        except ValueError as exc:
            no_route_on, no_route_error = False, str(exc)
        silent = run_mod.silent_sources(conn)
        # The column of unseen postings beside each silent source. Supplementary, so a
        # failure here costs that column and says so on the page, never the dashboard.
        try:
            silent = run_mod.silent_stakes(conn, silent)
            silent_counted = True
        except Exception:
            silent_counted = False
        # Which platforms this build can actually speak to, and which configured
        # sources it cannot. A stale container is otherwise invisible: its Run Now
        # writes errors that read like failures at the employer's end.
        configured = [r[0] for r in conn.execute(
            """SELECT DISTINCT platform FROM source
               WHERE enabled=1 AND verified_on IS NOT NULL""")]
        guard_mode, guard_usable = cross_site_guard_setting(CONFIG_DIR)
        guard_line = (GUARD_LINES.get(guard_mode) if guard_usable
                      else GUARD_UNUSABLE_LINE)
        build = {
            "adapters": sorted(run_mod.ADAPTERS),
            "missing": sorted(p for p in configured if p not in run_mod.ADAPTERS),
            "version": __import__("vedetta").__version__,
        }
        conn.close()
        # The optional AI review's one line. `glance` asks `review.yaml` with a `stat`
        # first and never raises; this catches anything anyway, because a dashboard
        # that fails over an optional feature is the defect the review's package
        # boundary exists to prevent.
        try:
            review = review_page.glance(cfg, CONFIG_DIR, have_database)
        except Exception:
            review = None
        return render_template("dashboard.html", last=last, polls=polls,
                               counts=counts, unwatched=unwatched, cfg=cfg,
                               unlisted=unlisted,
                               watchlist_file=cfg.sources_used.get("watchlist"),
                               build=build, silent=silent,
                               silent_counted=silent_counted,
                               silent_after=run_mod.SILENT_AFTER,
                               unseen_view=unseen_view.as_params(), review=review,
                               no_route=no_route, no_route_on=no_route_on,
                               no_route_error=no_route_error,
                               no_route_batches_shown=noroute.BATCHES_SHOWN,
                               guard_line=guard_line)

    # ------------------------------------------------------------------- postings
    @app.route("/postings")
    def postings():
        cfg = load_config()
        conn = open_db(cfg)
        selection = facets.Selection.from_request(request.args)
        rows = facets.page(conn, selection)
        view = {
            "scopes": facets.scope_counts(conn, selection),
            "options": facets.options(conn, selection),
            "total": facets.total(conn, selection),
        }
        conn.close()
        return render_template("postings.html", postings=rows, sel=selection,
                               view=view, profile_on=cfg.profile.configured,
                               saved_views=cfg.saved_views,
                               stages=triage_mod.STAGES, quick=triage_mod.QUICK,
                               current_query=request.query_string.decode("utf-8"),
                               silent_after=run_mod.SILENT_AFTER)

    @app.post("/postings/<int:posting_id>/triage")
    def triage(posting_id: int):
        cfg = load_config()
        # A writer: with no database it is refused before the connection exists, so
        # the triage decision below is unreachable rather than written into a
        # throwaway and lost.
        conn = open_db(cfg, writing=True)
        state = request.form.get("state")
        note = (request.form.get("note") or "").strip() or None
        if state == "clear":
            triage_mod.clear(conn, posting_id)
        elif triage_mod.is_valid(state):
            triage_mod.set_stage(conn, posting_id, state, note)
        else:
            conn.close()
            abort(400)
        conn.close()
        return redirect(request.referrer or url_for("postings"))

    # -------------------------------------------------------------------- sources
    @app.route("/sources")
    def sources():
        cfg = load_config()
        conn = open_db(cfg)
        rows = [db_mod.source_dict(r) for r in conn.execute(
            """SELECT s.*, e.display_name AS employer, e.careers_url
               FROM source s JOIN employer e ON e.id = s.employer_id
               ORDER BY (s.verified_on IS NULL) DESC, e.display_name""").fetchall()]
        # Polled, but no longer named by the file: tagged, never switched off.
        unlisted = {r["source_id"] for r in run_mod.unlisted(conn, cfg.watchlist)}
        conn.close()
        return render_template("sources.html", sources=rows, unlisted=unlisted)

    @app.post("/sources/<int:source_id>/sample")
    def sample(source_id: int):
        """Fetch a few live postings so a human can confirm before enrolling.

        This is the enrolment rule given a home. Two independent automated methods
        each returned a different company than the one asked for during design - one
        of them a road-paving contractor - and both were caught only by someone
        reading actual titles. So the UI shows titles, never a row count.
        """
        cfg = load_config()
        # A reader, despite the POST: it writes nothing. With no database the SELECT
        # finds no source and the 404 below is the true answer.
        conn = open_db(cfg)
        row = conn.execute(
            """SELECT s.*, e.display_name AS employer FROM source s
               JOIN employer e ON e.id = s.employer_id WHERE s.id=?""",
            (source_id,)).fetchone()
        conn.close()
        if row is None:
            abort(404)
        source = db_mod.source_dict(row)
        adapter_cls = run_mod.ADAPTERS.get(source["platform"])
        if adapter_cls is None:
            flash(f"No adapter for '{source['platform']}' yet, so this source cannot "
                  f"be sampled or polled. It is listed as unwatched on purpose.", "warn")
            return redirect(url_for("sources"))
        try:
            items = adapter_cls().fetch(source)
        except Exception as exc:
            flash(f"{source['employer']}: fetch failed - {exc}", "error")
            return redirect(url_for("sources"))
        preview = [{"title": i.title, "location": i.location, "url": i.url,
                    "published_at": i.published_at} for i in items[:8]]
        return render_template("sample.html", source=source, preview=preview,
                               total=len(items))



    def _review_offered() -> bool:
        """Whether the optional AI review's pieces are offered (`review_page.offered`);
        False also when its package cannot be imported, since nothing of it can work
        then."""
        try:
            return review_page.offered(CONFIG_DIR) is not None
        except Exception:
            return False

    def _prompt_context(name: str) -> dict:
        """The generator prompt for this file, or nothing for a file that has none."""
        if name not in prompts_mod.GENERATED:
            return {"prompt": None, "prompt_update": None}
        schema = configstore.read(CONFIG_DIR, name, prefer_example=True).text
        current = configstore.read(CONFIG_DIR, name)
        return {
            "prompt": prompts_mod.build(name, schema),
            # Offered separately, and only when a real file exists, because this one
            # carries the reader's own configuration into whatever assistant they
            # paste it into. Their data, their call - but it should be a choice they
            # make rather than one made for them.
            "prompt_update": (None if current.is_example
                              else prompts_mod.build(name, schema, current.text)),
        }

    def _check_config(name: str, text: str) -> dict:
        """Validate, then say what it would do. Raises ConfigError if it would not save."""
        candidate = configstore.validate(name, text)
        cfg = load_config()
        # A reader, despite the POST: Check writes nothing by design, so there is no
        # change here to lose, and refusing it would throw away the reader's text.
        conn = open_db(cfg)
        try:
            if name == "profile":
                from ..profile import Profile
                return predict_mod.profile_effect(
                    conn, cfg.profile, Profile.from_dict(candidate))
            if name == "rules":
                return predict_mod.rules_effect(conn, cfg.rules, candidate)
            if name == "settings":
                return predict_mod.settings_effect(cfg.settings, candidate)
            return {"kind": name}
        finally:
            conn.close()

    # --------------------------------------------------------------------- config
    @app.route("/config/<name>", methods=["GET", "POST"])
    def config_edit(name: str):
        if name not in configstore.EDITABLE:
            abort(404)
        # `review.yaml`'s editor is one of the optional AI review's pieces, so while
        # the review is off it is not reachable (ADR-0018, A7): the same plain 404 as
        # a name this interface does not edit, before any render, and with no
        # `review.yaml` before any import of the review. It also means the editor
        # never shows `review.example.yaml` as though it were the reader's file -
        # `configstore.read` falls back to the example for a file that does not
        # exist. Switching the review on is done on the host.
        if name == "review" and not _review_offered():
            abort(404)
        if request.method == "POST":
            text = request.form.get("text", "")
            expected = request.form.get("digest") or None

            # Check and Save are two buttons on one form, so the box the reader is
            # looking at is the box that gets checked. Check writes nothing.
            if request.form.get("action") == "check":
                try:
                    report = _check_config(name, text)
                except configstore.ConfigError as exc:
                    flash(f"This would not save: {exc}", "error")
                    report = None
                else:
                    flash("Valid, and nothing was written. What it would do is "
                          "below.", "ok")
                return render_template("config.html", name=name, text=text,
                                       digest=expected, conflict=None, path=None,
                                       is_example=False, check=report,
                                       **_prompt_context(name))

            try:
                saved = configstore.save(CONFIG_DIR, name, text, expected)
            except configstore.ConflictError as exc:
                flash("Not saved: the file changed on disk since you opened it. "
                      "Your version is below; the version now on disk is shown "
                      "beside it. Nothing was overwritten.", "error")
                return render_template("config.html", name=name, text=text,
                                       digest=exc.current_hash,
                                       conflict=exc.current_text, path=None,
                                       is_example=False)
            except configstore.ConfigError as exc:
                flash(f"Not saved: {exc}", "error")
                return render_template("config.html", name=name, text=text,
                                       digest=expected, conflict=None, path=None,
                                       is_example=False)
            if name == "review" and not _review_offered():
                # Saved with the review switched off: its editor is now a 404, so the
                # reader is not sent to it.
                flash(f"Saved {saved.path.name}. A timestamped backup was kept beside "
                      f"it. The AI review is now switched off, so its page and this "
                      f"editor are no longer offered; to switch it on again, set "
                      f"'enabled: true' in config/review.yaml on the host and restart "
                      f"the interface.", "ok")
                return redirect(url_for("dashboard"))
            flash(f"Saved {saved.path.name}. A timestamped backup was kept beside it.",
                  "ok")
            return redirect(url_for("config_edit", name=name))

        return _editor_page(name)

    def _editor_page(name: str, refused: bool = False, sent_text: str = "") -> str:
        """The editor as it opens: the file as it is on disk, with that file's digest.

        The page a GET shows, and the page a refused POST shows (`refused_post`), so
        the two cannot drift apart. Text and digest come from the file and from
        nothing else: a refused request's text is passed as `sent_text`, which the
        template shows read-only outside every form, and never reaches the editor's
        form, which carries this session's token (ADR-0023).
        """
        current = configstore.read(CONFIG_DIR, name)
        return render_template("config.html", name=name, text=current.text,
                               digest=current.digest, conflict=None,
                               path=current.path, is_example=current.is_example,
                               check=None, refused=refused, sent_text=sent_text,
                               **_prompt_context(name))

    @app.route("/config/<name>/prompt.txt")
    def config_prompt(name: str):
        """The prompt as plain text, so it can be selected whole or fetched.

        A copy button would need script, and this interface has none. A page of
        text answers the same need: open it, select all, paste.
        """
        context = _prompt_context(name)
        which = request.args.get("with") or "schema"
        body = context.get("prompt_update" if which == "mine" else "prompt")
        if not body:
            abort(404)
        return app.response_class(body, mimetype="text/plain; charset=utf-8")

    # ------------------------------------------------------------------- run now
    @app.post("/run")
    def run_now():
        """Start a run in the background and send the reader to watch it.

        A run takes anything from a second to an hour, so blocking the request on it
        was never going to work: the browser sat on a white page with no way to tell a
        slow run from a dead one. It now returns immediately and the progress page
        answers "how is it going" from the database.
        """
        cfg = load_config()
        # `db_mod.connect` and **not** `open_db`, in either of its modes. This is the
        # one route that may **create** the database: a run initialises a new
        # installation, which `triage` and `relabel` never do. Through the reading
        # mode the watchlist would be synced into a throwaway in memory and the run
        # below would find no sources; through `writing=True` a first run would be
        # refused on the one installation where it is the right thing to do. Both
        # would be silent regressions, so this route owns its connection.
        conn = db_mod.connect(cfg.db_path)
        config_mod.sync_watchlist(conn, cfg.watchlist)
        conn.close()

        lock_path = Path(cfg.db_path).parent / "run.lock"
        started: dict = {}
        ready = threading.Event()

        def work():
            # Its own connection: SQLite objects do not cross threads, and the
            # progress reader needs to get in while this is working.
            inner = db_mod.connect(cfg.db_path)
            try:
                with acquire(lock_path, owner="web-ui"):
                    run_id = run_mod.start_run(inner, "manual", False)
                    started["run_id"] = run_id
                    ready.set()
                    reporter = progress_mod.Reporter(cfg.db_path, run_id)
                    try:
                        report = run_mod.execute_in(inner, cfg, run_id,
                                                    reporter=reporter,
                                                    finish=False)
                        # The digest, through the same function the scheduled run
                        # uses. Without this the run spent the novelty and reported
                        # none of it: the postings were recorded, so the next run
                        # found nothing new and nobody was ever told. The defect
                        # this whole project exists to prevent, arriving by the one
                        # route that had no second opinion watching it.
                        outcome = dispatch_mod.dispatch(inner, cfg, report)
                        reporter.note(outcome.detail)
                        run_mod.finish_run(inner, run_id, "finished")
                    except LockLost as exc:
                        # Taken over after a stall; `execute_in` marked it failed.
                        reporter.error(str(exc))
                    except Exception as exc:
                        # Recorded on the run, not only in a log: a run that died has
                        # to say so on the page the reader is already watching.
                        reporter.error(f"{type(exc).__name__}: {exc}")
                        run_mod.finish_run(inner, run_id, "failed",
                                           f"{type(exc).__name__}: {exc}")
            except RunInProgress as exc:
                started["busy"] = str(exc)
                ready.set()
            finally:
                inner.close()
                ready.set()

        threading.Thread(target=work, daemon=True, name="vedetta-run").start()
        # Waited on briefly so the redirect can name the run. If the lock is held the
        # thread says so and this returns just as fast.
        ready.wait(timeout=10)

        if started.get("busy"):
            flash(started["busy"], "warn")
            return redirect(url_for("dashboard"))
        run_id = started.get("run_id")
        if run_id is None:
            flash("The run was started but has not reported in yet. The progress page "
                  "will show it once it does.", "warn")
            return redirect(url_for("dashboard"))
        return redirect(url_for("run_progress", run_id=run_id))

    @app.route("/runs/<int:run_id>")
    def run_progress(run_id: int):
        cfg = load_config()
        conn = open_db(cfg)
        snap = progress_mod.snapshot(conn, run_id)
        # The digest text kept for this run, the one `vedetta digest --as-sent` prints.
        kept = dispatch_mod.latest_kept(conn, run_id) if snap is not None else None
        kept_count = dispatch_mod.count_kept(conn, run_id) if kept is not None else 0
        conn.close()
        if snap is None:
            abort(404)
        # Whether this run's digest is still waiting to go out. A run started from
        # here queues the digest; the scheduled run delivers it, because the mail
        # transport belongs to the host and not to this container. Worth saying on
        # the page rather than leaving the reader to wonder where the email went.
        queued = any(item.run_id == run_id
                     for item in outbox.pending(cfg.db_path))
        return render_template("run.html", snap=snap, queued=queued, kept=kept,
                               kept_count=kept_count)

    @app.post("/relabel")
    def relabel_now():
        """Re-apply the current rules and profile to every stored posting.

        Without this the interface lies after a configuration edit: the postings on
        screen keep their old verdicts, so a filter you just widened appears to have
        done nothing.
        """
        cfg = load_config()
        # A writer: it rewrites every stored posting's verdict, labels and skills.
        # Refused before the connection, which is also before `acquire` writes a lock
        # file into a runtime directory that does not exist either.
        conn = open_db(cfg, writing=True)
        lock_path = Path(cfg.db_path).parent / "run.lock"
        try:
            with acquire(lock_path, owner="web-ui:relabel"):
                stats = run_mod.relabel(conn, cfg)
        except RunInProgress as exc:
            conn.close()
            flash(str(exc), "warn")
            return redirect(request.referrer or url_for("dashboard"))
        except LockLost as exc:
            # Stalled past the stale window and taken over: nothing of it is kept.
            conn.rollback()
            conn.close()
            flash(f"stopped: {exc}", "error")
            return redirect(request.referrer or url_for("dashboard"))
        conn.close()
        flash(f"Re-evaluated {stats['postings']} postings: {stats['workable']} workable, "
              f"{stats['excluded']} excluded and still listed. "
              f"Changed side: {stats['to_excluded']} from workable to excluded, "
              f"{stats['to_workable']} from excluded to workable. "
              f"{stats['without_text']} without a stored text: on these only the "
              f"profile and the title rules were re-evaluated; rules that read the "
              f"body were not re-evaluated, so their stored verdicts, labels and "
              f"skills are left as they were, with one exception: a kept numeric "
              f"label whose stored figure no longer passes its rule's current "
              f"compare is removed, and it does not come back.", "ok")
        return redirect(request.referrer or url_for("postings"))

    @app.post("/views")
    def save_view():
        """Append a named view to settings.yaml.

        Written into the same file a person edits, through the same validate-and-back-up
        path as the editor: saved views are configuration, not a second store
        (ADR-0016). A structured write keeps the file's comments, which is the only
        reason editing it by hand stays pleasant.
        """
        name = (request.form.get("name") or "").strip()
        query = (request.form.get("query") or "").strip()
        if not name:
            flash("A view needs a name.", "error")
            return redirect(request.referrer or url_for("postings"))

        def mutate(doc):
            views = doc.setdefault("saved_views", [])
            for existing in views:
                if str(existing.get("name", "")).strip().lower() == name.lower():
                    existing["query"] = query
                    return
            views.append({"name": name, "query": query})

        try:
            configstore.patch(CONFIG_DIR, "settings", mutate, None)
        except (configstore.ConfigError, configstore.ConflictError) as exc:
            flash(f"Not saved: {exc}", "error")
            return redirect(request.referrer or url_for("postings"))
        flash(f"Saved the view “{name}”. It is in settings.yaml, so you can edit or "
              f"reorder it there too.", "ok")
        return redirect(url_for("postings", **request.args.to_dict(flat=False)))

    @app.post("/views/delete")
    def delete_view():
        name = (request.form.get("name") or "").strip()

        def mutate(doc):
            views = doc.get("saved_views") or []
            doc["saved_views"] = [
                v for v in views
                if str(v.get("name", "")).strip().lower() != name.lower()]

        try:
            configstore.patch(CONFIG_DIR, "settings", mutate, None)
        except (configstore.ConfigError, configstore.ConflictError) as exc:
            flash(f"Not removed: {exc}", "error")
            return redirect(request.referrer or url_for("postings"))
        flash(f"Removed the view “{name}”.", "ok")
        return redirect(url_for("postings"))

    @app.route("/insights")
    def insights():
        """Signals the posting list cannot show.

        Everything here is a query over data already collected - no source is
        contacted - and nothing here hides or re-scores a posting. It is context for
        a human, which is the posture of the whole project.
        """
        cfg = load_config()
        conn = open_db(cfg)
        weeks = max(1, min(int(request.args.get("weeks", 8) or 8), 52))
        data = insights_mod.summary(conn, weeks=weeks)
        data["pipeline"] = triage_mod.pipeline(conn)
        data["in_flight"] = triage_mod.in_flight(conn)
        conn.close()
        return render_template("insights.html", data=data, weeks=weeks)

    @app.route("/health")
    def health():
        """Whether this installation is working - including whether the mail got out.

        The database check alone answered "the file is readable", which is not the
        whole question. The host's probe asserts that this endpoint reports `ok` as
        true rather than merely answering 2xx, so reporting the outbox here is what
        turns a digest stuck in the queue into an email, instead of a line in a log
        file nobody reads on a day when nothing appears to be wrong.
        """
        cfg = load_config()
        # The integrity check is reused for a bounded time, its age in the answer:
        # run whole on every request, it took seconds per probe (`health.py`).
        status = health_mod.status(cfg.db_path)
        status["outbox"] = state = outbox_state(cfg.db_path)
        if state.get("stale"):
            status["ok"] = False
            status["reason"] = (
                state.get("error") or
                f"{state['queued']} digest(s) queued and undelivered, oldest for "
                f"{state['oldest_queued_hours']}h - a digest waits for the next "
                f"scheduled run, so past {STALE_AFTER_HOURS}h a delivery has failed")
        return (json.dumps(status), 200 if status.get("ok") else 503,
                {"Content-Type": "application/json"})

    def refused_post():
        """The answer to a POST the guard refuses: 403, and nothing of the route runs.

        A refused POST to the configuration editor gets the editor exactly as a GET
        opens it - the file as it is on disk, that file's digest - with a notice that
        nothing was saved. The text the request carried is shown once, read-only and
        outside every form, so an edit typed into a tab left open across a restart can
        be copied back by hand. It is never put into a form: that form carries this
        session's token, and a page on another site could otherwise choose what one
        press of Save writes. If the file cannot be read for that page, the refusal
        page answers instead; a refusal never becomes a 500. Every other route, a name
        the editor does not serve and `review` while the review is off get the
        refusal page.
        """
        name = (request.view_args or {}).get("name")
        if (request.endpoint == "config_edit" and name in configstore.EDITABLE
                and (name != "review" or _review_offered())):
            try:
                return _editor_page(name, refused=True,
                                    sent_text=request.form.get("text", "")), 403
            except Exception:
                pass
        return render_template("refused.html"), 403

    @app.before_request
    def cross_site_guard():
        """Refuse a POST that does not carry this session's form token (ADR-0023).

        One hook for the whole application, the review blueprint's routes included,
        so a POST route added later is guarded without anybody remembering to. GET is
        never refused. No `Origin` or `Host` value is read.
        """
        if request.method != "POST":
            return None
        mode, _ = cross_site_guard_setting(CONFIG_DIR)
        if mode == "off":
            return None
        if form_token_valid():
            return None
        if mode == "report":
            flash(GUARD_REPORT_FLASH, "warn")
            return None
        return refused_post()

    # The optional AI review's page, in a module of its own. Registered whatever the
    # configuration says, so that `url_for('review_page.page')` always resolves; each
    # of its routes answers a plain 404 while the review is off. Nothing of the review
    # is in `health()` above (ADR-0018, A7).
    app.register_blueprint(review_page.blueprint(load_config, CONFIG_DIR,
                                                 have_database))

    return app


app = create_app()
