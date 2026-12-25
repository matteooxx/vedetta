"""The guarantees of ADR-0018, tested as promises rather than as code paths.

A reader who wants to know what the AI review promises should be able to open this
one file and find out. Nine of the ten are here, G9 measured inside G8's test.
G2 - the review's connection writes its own three tables and nothing else - is a
property of the store's authorizer and is tested where that is, in
`tests/test_review_store.py`.

Each test's docstring says **the promise in a reader's own words**, then how this
test checks it, then **what it would miss** - because a guarantee tested by a test
that cannot fail is not guaranteed at all.

Three rules govern everything below.

* **Outside-in.** Every test reads the database, the files the program writes and
  the pages it renders, and calls public entry points. Where a private name is
  unavoidable it is named in the docstring with the reason. One is used:
  `prompt.INSTRUCTIONS` (a module-level constant, read so that this file need not
  carry a copy of the fixed instructions - see G7 for why that is safe) and nothing
  else.
* **No model is ever called and no socket is ever opened.** `send` is the seam
  `worker.review_one` takes, and every review here goes through a stub. The one
  subprocess pair runs a Flask test client, which listens on nothing.
* **Every "nothing happened" test states its own control first.** A test that
  asserts a sentinel did not leak passes perfectly when nothing was sent at all, so
  each one first asserts that a request really was built and that the permitted
  parts of it are there.

**Why G7 comes first, measured.** A mutation that adds a constant `Link:` line to
`prompt.uncut_block` - a program-derived string in every advert sent to the model -
leaves the rest of the suite green: 97 prompt tests, every page test, everything but
one CLI probe test, and that one only because the probe's advert is empty. Every
prompt test asserted containment and order and none of them asserted the block's
exact contents, so a URL added for a real posting passed the entire suite. G7's test
below asserts an **equality** against a block this file assembles itself, which is
the only shape of assertion that can kill that mutation.
"""
from __future__ import annotations

import ast
import importlib
import json
import os
import re
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path

import pytest
import yaml

from vedetta import config as config_mod
from vedetta import db as db_mod
from vedetta import facets
from vedetta import run as run_mod
from vedetta import triage as triage_mod
from vedetta.digest import dispatch as dispatch_mod
from vedetta.digest import outbox as outbox_mod
from vedetta.digest import rebuild as rebuild_mod
from vedetta.review import prompt, providers, store, verdict as verdict_mod
from vedetta.review import settings as settings_mod
from vedetta.review import worker

ROOT = Path(__file__).resolve().parent.parent

# In the past on purpose, like the worker's and the page's own tests: nothing here
# may depend on the time of day the suite runs.
NOW = "2026-06-15T10:00:00+00:00"
ORIGIN = "first-sight"

TITLE = "Platform Engineer"
LOCATION = "Dublin, Ireland"
TEXT = ("This is a fully remote role on the platform team. We welcome people who are "
        "early in their career and want to learn.")

BRIEF = "Platform work, remote, no on-call."
CRITERIA = [
    {"id": "remote", "weight": 3, "ask": "Is the work remote?"},
    {"id": "level", "weight": 2, "must": True,
     "ask": "Is it open to someone with my experience?"},
]

# Two marks whose quotations are really in TEXT, so both verify.
MET = {"remote": {"mark": "met", "quote": "fully remote role", "why": "it says so"},
       "level": {"mark": "met", "quote": "early in their career",
                 "why": "it welcomes people early in their career"}}
# A verified `not_met` on the criterion that **is** a `must`: not recommended
# whatever the bar is, which is what "not recommended" has to mean below.
REFUSED = {"remote": {"mark": "met", "quote": "fully remote role",
                      "why": "it states where the work is"},
           "level": {"mark": "not_met", "quote": "early in their career",
                     "why": "it is addressed to people earlier than me"}}


def at(**delta) -> str:
    return (datetime.fromisoformat(NOW) + timedelta(**delta)).isoformat(
        timespec="seconds")


def review_doc(**over) -> dict:
    doc = {
        "enabled": True,
        # Loopback, and never reached: `send` is stubbed in every test here.
        "provider": {"dialect": "ollama", "url": "http://127.0.0.1:11434",
                     "model": "a-model", "hosted": False, "context_tokens": 8192,
                     "max_output_tokens": 900, "timeout_seconds": 600, "extra": {}},
        "limits": {"daily": 40, "max_advert_chars": 4000},
        "brief": BRIEF,
        "criteria": [dict(criterion) for criterion in CRITERIA],
        "recommend_at": 60,
    }
    doc.update(over)
    return doc


def answer(text, **over) -> providers.Answer:
    fields = {"text": text, "stopped": "stop", "cut_off": False, "capped": False,
              "status": 200, "seconds": 1.25, "model_reported": "a-model:tag",
              "prompt_tokens": 101, "output_tokens": 42}
    fields.update(over)
    return providers.Answer(**fields)


class Sender:
    """The `send` seam, recording every request it was given.

    This is the boundary every G7 assertion is made at. What `providers.send` adds
    after it - the dialect's envelope, the configured model name, the criterion ids
    in the JSON schema - is `tests/test_review_providers.py`'s business and is **not**
    measured here; see G7's docstring for what that leaves uncovered.
    """

    def __init__(self, marks=None, text=None):
        self.calls = []
        self.marks = marks
        self.text = text

    def __call__(self, provider, request, *, ids=()):
        self.calls.append({"provider": provider, "request": request,
                           "ids": tuple(ids)})
        if self.text is not None:
            return answer(self.text)
        return answer(json.dumps({"reference": request.reference,
                                  "marks": self.marks or MET}))

    @property
    def request(self):
        assert len(self.calls) == 1, f"{len(self.calls)} requests, expected one"
        return self.calls[0]["request"]


# ---- the sentinels -----------------------------------------------------------------
#
# One distinct, obviously synthetic string per place the program could leak from.
# They share a prefix so that a single scan catches a sentinel somebody adds later
# without remembering to list it here, and each one is also asserted by name so that
# a failure says which door was left open.
LEAK = "VEDETTA-LEAK-SENTINEL"
SENTINELS = {
    "profile.yaml": f"{LEAK}-PROFILE-a1",
    "rules.yaml": f"{LEAK}-RULES-b2",
    "watchlist.yaml": f"{LEAK}-WATCHLIST-c3",
    "settings.yaml": f"{LEAK}-SETTINGS-d4",
    "a label": f"{LEAK}-LABEL-e5",
    "a triage note": f"{LEAK}-TRIAGE-f6",
    "the posting url": f"{LEAK}-URL-g7",
    "the posting raw payload": f"{LEAK}-RAW-h8",
    "a posting_skill row": f"{LEAK}-SKILL-i9",
    "the employer display name": f"{LEAK}-EMPLOYER-NAME-j10",
    "the employer key": f"{LEAK}-employer-key-k11",
}
# The posting's id. Not a string the program stores, so it cannot carry a prefix:
# six digits nothing else in the fixture uses, asserted on its own.
LEAK_ID = 909091


# ---- the world ---------------------------------------------------------------------

class World:
    """A root, a configuration directory, a database, the review's own connection and
    an interface client - all of it under `tmp_path`."""

    def __init__(self, root, config_dir, cfg, conn, review_conn, client):
        self.root = Path(root)
        self.config_dir = Path(config_dir)
        self.cfg = cfg
        self.conn = conn                  # the plain connection
        self.review_conn = review_conn    # the review's authorized one
        self.client = client
        self.lock_path = Path(cfg.db_path).parent / worker.LOCK_NAME
        self.loaded = None

    # --- the configuration ---
    def review_yaml(self, **over):
        path = self.config_dir / "review.yaml"
        path.write_text(yaml.safe_dump(review_doc(**over)), encoding="utf-8")
        self.loaded = settings_mod.load(self.config_dir)
        assert not self.loaded.problems, self.loaded.problems
        return self.loaded

    # --- the postings ---
    def posting(self, pid, *, title=None, location=LOCATION, text=TEXT,
                origin=ORIGIN, url=None, raw=None, first_seen_run=6, workable=1,
                closed=None):
        self.conn.execute(
            """INSERT INTO posting (id, employer_id, title, title_norm, location,
                    location_norm, url, raw, first_seen_run, last_seen_run,
                    workable, closed_run, published_at)
               VALUES (?,1,?,?,?,?,?,?,?,?,?,?,?)""",
            (pid, title or f"{TITLE} {pid}", (title or f"{TITLE} {pid}").lower(),
             location, (location or "").lower(), url, raw, first_seen_run,
             first_seen_run, workable, closed, at(days=-3)))
        if text is not None:
            self.conn.execute(
                "INSERT INTO posting_text (posting_id, text, origin, stored_at) "
                "VALUES (?,?,?,?)", (pid, text, origin, NOW))
        self.conn.commit()
        return pid

    def label(self, pid, rule_id, explain, *, severity="info", value=None):
        self.conn.execute(
            """INSERT INTO label (posting_id, rule_id, kind, severity, value,
                    explain, produced_by, confidence, created_at)
               VALUES (?,?,'gate',?,?,?,'rules',1.0,?)""",
            (pid, rule_id, severity, value, explain, NOW))
        self.conn.commit()

    def skill(self, pid, term, have=1):
        self.conn.execute(
            "INSERT INTO posting_skill (posting_id, term, have) VALUES (?,?,?)",
            (pid, term, have))
        self.conn.commit()

    def triage(self, pid, state, note=None):
        triage_mod.set_stage(self.conn, pid, state, note)
        self.conn.commit()

    # --- the reviews, written by the real worker through its send seam ---
    # `backlog` by default: a person's queued row, which any posting not yet retired
    # can have. `reader` is only ever opened by "Try again" on a retired posting
    # (`store.retry`), so a test that wants one asks for it that way - see `retried`.
    def review(self, pid, marks=None, *, text=None, trigger="backlog", expect="ok",
               send=None):
        sender = send or Sender(marks, text)
        outcome = worker.review_one(self.review_conn, pid, cfg=self.cfg,
                                    loaded=self.loaded, trigger=trigger,
                                    now=(lambda: NOW), send=sender)
        assert outcome == expect, f"posting {pid}: expected {expect}, got {outcome}"
        return sender

    def retired(self, pid):
        """Fail a posting's review `store.MAX_ATTEMPTS` times, which retires it."""
        for _ in range(store.MAX_ATTEMPTS):
            self.review(pid, text="this is not a review at all", expect="unreadable")

    def retried(self, pid):
        """Retire a posting, then press "Try again" for it: one `reader` row, in
        flight. Through `store.retry`, the function the button and `--retry` call,
        so the row is one the program can really be in."""
        self.retired(pid)
        review_id, refused = store.retry(self.review_conn, pid, now=NOW)
        assert refused is None and review_id is not None, refused
        return review_id

    def rows(self, posting_id=None):
        sql = "SELECT * FROM ai_review"
        params = ()
        if posting_id is not None:
            sql, params = sql + " WHERE posting_id = ?", (posting_id,)
        return [dict(row) for row in
                self.review_conn.execute(sql + " ORDER BY id", params)]

    # --- the pages ---
    def get(self, path):
        response = self.client.get(path)
        assert response.status_code == 200, f"{path} -> {response.status_code}"
        return response.data


def _sentinel_config(config_dir):
    """Put one sentinel in each configuration file the program reads.

    Each goes in a key that is really read: `identity.languages` in the profile, a
    rule's own `explain` in the rules, an employer's `careers_url` in the watchlist,
    the digest's `subject_prefix` in the settings. A sentinel in a key nothing reads
    would be a weaker test, because a leak needs a value the program actually
    carries around.
    """
    config_dir = Path(config_dir)

    def edit(name, mutate):
        source = config_dir / f"{name}.yaml"
        if not source.exists():
            source = config_dir / f"{name}.example.yaml"
        doc = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
        mutate(doc)
        (config_dir / f"{name}.yaml").write_text(yaml.safe_dump(doc),
                                                 encoding="utf-8")

    def profile(doc):
        doc.setdefault("identity", {})["languages"] = [
            "english", SENTINELS["profile.yaml"]]

    def rules(doc):
        assert doc.get("rules"), "the example rules file has no rules in it"
        doc["rules"][0]["explain"] = SENTINELS["rules.yaml"]

    def settings(doc):
        doc.setdefault("digest", {})["subject_prefix"] = SENTINELS["settings.yaml"]

    def watchlist(doc):
        assert doc.get("employers"), "the fixture watchlist has no employers in it"
        doc["employers"][0]["careers_url"] = SENTINELS["watchlist.yaml"]

    edit("profile", profile)
    edit("rules", rules)
    edit("settings", settings)
    edit("watchlist", watchlist)


def _open_world(root, config_dir, *, employer_name="Alpha", employer_key="alpha",
                runs=6):
    """A database with one employer, `runs` finished runs, and the baseline armed."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    cfg = config_mod.load(root, config_dir)
    conn = db_mod.connect(cfg.db_path)
    conn.execute("INSERT INTO employer (id, key, display_name) VALUES (1,?,?)",
                 (employer_key, employer_name))
    for run_id in range(1, runs + 1):
        conn.execute(
            "INSERT INTO run (id, started_at, finished_at, trigger, state) "
            "VALUES (?,?,?,'cron','finished')", (run_id, at(hours=-2), at(hours=-1)))
    conn.commit()
    review_conn = store.connect(cfg.db_path)
    store.state_set(review_conn, worker.BASELINE_KEY, runs - 1, now=NOW)
    return cfg, conn, review_conn


def _client(monkeypatch, root, config_dir):
    monkeypatch.setenv("VEDETTA_ROOT", str(root))
    monkeypatch.setenv("VEDETTA_CONFIG_DIR", str(config_dir))
    from vedetta.web import app as app_module
    importlib.reload(app_module)
    application = app_module.create_app()
    application.config.update(TESTING=True)
    return application.test_client()


@pytest.fixture()
def world(tmp_path, monkeypatch, offline_config):
    """The plain world: no sentinels, the review enabled, six finished runs."""
    cfg, conn, review_conn = _open_world(tmp_path, offline_config)
    client = _client(monkeypatch, tmp_path, offline_config)
    place = World(tmp_path, offline_config, cfg, conn, review_conn, client)
    place.review_yaml()
    try:
        yield place
    finally:
        conn.close()
        review_conn.close()


@pytest.fixture()
def leaky(tmp_path, monkeypatch, offline_config):
    """The same world with a sentinel in every file and every row G7 names.

    The configuration files are written **before** `config.load`, so the program
    reads the sentinels rather than the examples.
    """
    _sentinel_config(offline_config)
    cfg, conn, review_conn = _open_world(
        tmp_path, offline_config,
        employer_name=SENTINELS["the employer display name"],
        employer_key=SENTINELS["the employer key"])
    client = _client(monkeypatch, tmp_path, offline_config)
    place = World(tmp_path, offline_config, cfg, conn, review_conn, client)
    place.review_yaml()
    assert place.cfg.digest.get("subject_prefix") == SENTINELS["settings.yaml"], \
        "the sentinel settings.yaml was not the file the program read"
    assert SENTINELS["profile.yaml"] in json.dumps(place.cfg.profile_doc), \
        "the sentinel profile.yaml was not the file the program read"
    try:
        yield place
    finally:
        conn.close()
        review_conn.close()


# ======================================================================== G7 =======
#
# "Nothing but the instructions, my brief and criteria, and the advert's title,
#  location and stored text ever leaves this machine."

# The block, assembled **here** rather than by calling `prompt.uncut_block`.
#
# This duplication is the entire point of the test and must not be refactored away.
# The mutation described at the top of this file adds a constant line to
# `prompt.uncut_block`; a test that builds its expected value by calling that same
# function compares the mutant with itself and stays green. An independent
# assembly, written out in the test, is the only thing that can fail.
def expected_block(title, location, text, *, basis):
    lines = [f"Title: {title}"]
    if location:
        lines.append(f"Location: {location}")
    block = "\n".join(lines)
    if basis == prompt.BASIS_FULL_TEXT:
        block = f"{block}\n\n{text}"
    return block


def expected_system(reference, brief, criteria):
    """The system message, assembled here out of the framing and the arguments.

    `prompt.INSTRUCTIONS` is read from the program instead of copied: it is a
    module-level constant interpolating only `verdict.MARKS`, so it cannot carry
    anything of the reader's, of the posting's or of the configuration's - there is
    nothing of either in scope where it is built. Everything that *is* per-request -
    the reference line, the brief's framing, the questions header and one line per
    criterion - is written out here, so a line of framing added to `prompt._body` or
    to `prompt.FRAMING` fails this.
    """
    asks = "".join(f"- {c['id']}: {c['ask']}\n" for c in criteria)
    return (f"Reference: {reference}\n"
            + prompt.INSTRUCTIONS
            + f"\nWhat the reader is looking for, in their own words:\n\n{brief}\n\n"
            + "Questions:\n" + asks)


def _load_leaky_posting(place, *, text, origin, max_advert_chars=4000):
    """One posting carrying every sentinel G7 names, and the review of it."""
    place.review_yaml(limits={"daily": 40, "max_advert_chars": max_advert_chars})
    place.posting(LEAK_ID, title=TITLE, location=LOCATION, text=text, origin=origin,
                  url=f"https://example.invalid/{SENTINELS['the posting url']}",
                  raw=json.dumps({"description": SENTINELS["the posting raw payload"]}))
    place.label(LEAK_ID, "a-rule", SENTINELS["a label"])
    place.skill(LEAK_ID, SENTINELS["a posting_skill row"])
    place.triage(LEAK_ID, "interested", SENTINELS["a triage note"])
    return place.review(LEAK_ID)


@pytest.mark.parametrize("text,origin,basis", [
    (TEXT, ORIGIN, prompt.BASIS_FULL_TEXT),
    # A title-fallback row's stored text IS the title again (run.py), so the block
    # is the title and location only.
    (TITLE, "title-fallback", prompt.BASIS_TITLE_FALLBACK),
    # No `posting_text` row at all.
    (None, None, prompt.BASIS_TITLE_ONLY),
], ids=["full-text", "title-fallback", "title-only"])
def test_g7_the_request_is_the_advert_block_exactly_and_nothing_of_the_readers(
        leaky, text, origin, basis):
    """**G7.** Nothing leaves the machine but the fixed instructions, my brief and
    criteria, and the advert's title, location and stored text.

    Every place the program could leak from carries a distinct synthetic sentinel:
    `profile.yaml`, `rules.yaml`, `watchlist.yaml`, `settings.yaml`, a label, a
    triage note, the posting's `url`, its `raw` payload, a `posting_skill` row, the
    employer's display name and key, and the posting's id. A real review runs
    through `worker.review_one` with the `send` seam capturing the request, and then

    * **no sentinel** appears anywhere in `system + user`, by name and by prefix;
    * the `user` message **equals** the block this file assembles from the title,
      the location and the stored text - an equality, not a containment, because
      containment is exactly what lets the `Link:` mutation described at the top of
      this file through;
    * the `system` message **equals** the reference line, the instructions, the
      brief's framing and one line per criterion - nothing else.

    Everything else `send` is handed is checked too, because the message pair is not
    the whole of what crosses the seam: the criterion `ids`, which `providers`
    turns into the answer's JSON schema, must be the reader's own ids and nothing
    else, and the `provider` mapping must carry no sentinel either - that is the
    door a leak into `provider.extra`, which is merged into the body verbatim,
    would come through.

    Repeated for all three input bases, because each one assembles the block
    differently.

    **What it would miss.** It measures the request at the `send` seam, so what
    `providers.send` builds after it - the dialect's envelope, the host, the headers
    and the credential - is out of scope here and is
    `tests/test_review_providers.py`'s. It cannot see a leak
    into a header or into the URL. And it says nothing about
    `prompt.INSTRUCTIONS` itself, which it reads from the program rather than
    restating.
    """
    sender = _load_leaky_posting(leaky, text=text, origin=origin)
    request = sender.request

    # The control, first: a request really was built, with the permitted parts in it.
    assert request.advert.basis == basis, request.advert.basis
    assert TITLE in request.user and BRIEF in request.system
    assert re.fullmatch(r"[0-9a-f]{6}", request.reference), request.reference

    wire = request.system + request.user
    for where, sentinel in SENTINELS.items():
        assert sentinel not in wire, f"{where} reached the model"
    assert LEAK not in wire, "some sentinel reached the model"
    assert str(LEAK_ID) not in wire, "the posting's id reached the model"
    # The other two things that cross the seam with the messages.
    assert sender.calls[0]["ids"] == ("remote", "level"), sender.calls[0]["ids"]
    envelope = json.dumps(sender.calls[0]["provider"], default=str)
    assert LEAK not in envelope, f"a sentinel reached the provider: {envelope}"

    wanted = expected_block(TITLE, LOCATION, text, basis=basis)
    assert request.user == wanted, (
        "the user message is not the advert block and nothing else:\n"
        f"  sent:     {request.user!r}\n  expected: {wanted!r}")
    assert request.system == expected_system(request.reference, BRIEF, CRITERIA), (
        "the system message carries something that is neither the instructions, the "
        "brief nor a criterion:\n"
        f"  sent:     {request.system!r}")
    # And the row records what was sent, so a reader checking a quotation a year
    # later is checking these same bytes.
    row = leaky.rows(LEAK_ID)[0]
    assert store.input_text(leaky.review_conn, row["input_hash"]) == wanted


def test_g7_holds_for_a_cut_advert_too(leaky):
    """**G7**, on the cut path, which is a second assembly of the same block.

    `advert_block` cuts the block to `limits.max_advert_chars`, so what is sent is a
    prefix of it; the same equality is asserted against that prefix. A line added to
    the block would push the stored text out of the cut rather than appear after it,
    so an assertion about the *end* of the request would not catch it and this one
    does.

    **What it would miss.** Nothing about the cut's position in characters versus
    tokens: that is layer 1 of the truncation defence, in `review/settings.py`.
    """
    limit = 70
    request = _load_leaky_posting(leaky, text=TEXT, origin=ORIGIN,
                                  max_advert_chars=limit).request
    whole = expected_block(TITLE, LOCATION, TEXT, basis=prompt.BASIS_FULL_TEXT)

    assert request.advert.cut is True, "the advert was not cut, so this proves nothing"
    assert len(request.user) == limit
    assert request.user == whole[:limit], (
        f"  sent:     {request.user!r}\n  expected: {whole[:limit]!r}")
    assert LEAK not in request.system + request.user
    # The staleness hash covers the **whole** block and is never sent; the hash of
    # what was sent covers the cut one. Two different values, and here is the proof.
    assert request.uncut_hash != request.input_hash


# ======================================================================== G1 =======
#
# "The daily run, the digest, the postings list, the agent interface and their code
#  do not know this feature exists."

# G1's sweep covers this list and no wider. `boundary.py` is on it because `run.poll`
# calls `boundary.check` on every poll: it is the run's code. `api` is on it because
# the agent interface never exposes the review, enabled or not (`CONFIG_NAMES` in
# `vedetta/api/reads.py`; docs/agent-interface.md, section 6).
G1_MODULES = ("run.py", "facets.py", "insights.py", "triage.py", "boundary.py",
              "noroute.py")
G1_PACKAGES = ("digest", "labels", "adapters", "api")
G1_TEMPLATES = ("web/templates/postings.html",)

# What `vedetta/` contained when this list was written. The sweep above is a list
# somebody has to maintain, so this is the tripwire that makes them: a module added
# to the package fails this test, and whoever added it decides whether it belongs on
# G1's list or merely on this one.
VEDETTA_INVENTORY = frozenset({
    "__init__.py", "adapters", "api", "backfill.py", "boundary.py", "cli.py",
    "config.py", "configstore.py", "db.py", "dedupe.py", "digest", "facets.py",
    "insights.py", "labels", "noroute.py", "places.py", "placetree.py", "predict.py",
    "profile.py", "progress.py", "prompts.py", "regions.py", "reread.py", "review",
    "run.py", "runlock.py", "skills.py", "triage.py", "web",
})

# `ai_worker` is ADR-0014's optional external worker, read from `settings.yaml`, and
# has nothing to do with this feature's three tables. Everything else matching `ai_`
# in these files is a leak of the review's storage into the run's code.
AI_ALLOWED = frozenset({"ai_worker"})
AI_NAME = re.compile(r"\bai_[a-z_]+\b")


def _g1_sources():
    """Every file G1's sweep covers, as (label, text) pairs."""
    out = []
    for name in G1_MODULES:
        out.append((f"vedetta/{name}", (ROOT / "vedetta" / name).read_text("utf-8")))
    for package in G1_PACKAGES:
        directory = ROOT / "vedetta" / package
        assert directory.is_dir(), f"vedetta/{package} is not a directory any more"
        found = sorted(directory.rglob("*.py"))
        assert found, f"vedetta/{package} has no Python in it"
        for path in found:
            out.append((f"vedetta/{package}/{path.name}", path.read_text("utf-8")))
    for name in G1_TEMPLATES:
        out.append((f"vedetta/{name}", (ROOT / "vedetta" / name).read_text("utf-8")))
    return out


def _imports_the_review(source: str) -> list[str]:
    """Every import statement in `source` that reaches `vedetta.review`.

    Parsed rather than grepped, so a sentence in a docstring that *mentions*
    `vedetta.review` - several of these files have one, and they are the
    documentation of this very guarantee - is not a failure, while
    `from ..review import worker`, `from .. import review` and
    `from vedetta import review` are.
    """
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "vedetta.review" or \
                        alias.name.startswith("vedetta.review."):
                    found.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 0:
                if module == "vedetta.review" or module.startswith("vedetta.review.") \
                        or (module == "vedetta"
                            and any(alias.name == "review" for alias in node.names)):
                    found.append(f"from {module} import ...")
            elif module.split(".")[0] == "review" or \
                    any(alias.name == "review" for alias in node.names):
                found.append(f"from {'.' * node.level}{module} import "
                             + ", ".join(alias.name for alias in node.names))
    return found


def test_g1_no_file_the_run_uses_names_the_reviews_tables_or_imports_it():
    """**G1.** The daily run, the digest, the postings list, the labeller and the
    agent interface do not know this feature exists.

    The source sweep, over G1's list and no wider: `run.py`, `facets.py`,
    `insights.py`, `triage.py`, `boundary.py`, everything in `digest/`, `labels/`,
    `adapters/` and `api/`, and `templates/postings.html`. No `ai_` name may appear
    in them (`ai_worker`,
    ADR-0014's unrelated external worker, is allowed by name) and no import may
    reach `vedetta.review`. Imports are read from the parse tree, not grepped, so
    the sentences in those files that document this guarantee do not fail it.

    **What it would miss.** A module not on the list may import the review, and four
    legitimately do, each from inside a function: `cli.py`, `configstore.py`,
    `web/review_page.py` and `web/__main__.py`. The sweep reads each file on the
    list and does not follow its imports, so a file on the list reaching the review
    *through* one of those four is not seen here: `api/reads.py` imports
    `configstore`, whose validation of `review.yaml` imports the review's settings,
    and the agent interface's refusal to name that file at all is what keeps the
    call from happening (`tests/test_api_reads.py`). That is what
    `test_g1_the_package_has_not_grown_a_module_nobody_decided_about`, the import
    probe below and G10 are for. It would also miss a reach made at run time
    through `importlib.import_module` with a computed name, which no file here
    does.
    """
    for label, source in _g1_sources():
        names = {found for found in AI_NAME.findall(source)} - AI_ALLOWED
        assert not names, f"{label} names the review's storage: {sorted(names)}"
        if label.endswith(".py"):
            reaches = _imports_the_review(source)
            assert not reaches, f"{label} imports the review: {reaches}"
        else:
            assert "vedetta.review" not in source, f"{label} names vedetta.review"


def test_g1_the_package_has_not_grown_a_module_nobody_decided_about():
    """**G1's list is a list, so this is the thing that makes somebody maintain it.**

    G1's list fixes which files may never touch the review. A new module in
    `vedetta/` is not covered by it until somebody adds it, and nothing else in the
    suite would ever say so. This fails when `vedetta/` gains or loses a top-level
    entry, and the fix is a decision: add it to `G1_MODULES` (or, for a package,
    `G1_PACKAGES`) if the run, the digest, the list or the agent interface uses it,
    and to `VEDETTA_INVENTORY` either way.

    **What it would miss.** A new file *inside* `digest/`, `labels/`, `adapters/`
    or `api/`, which is swept wholesale by the test above and needs no decision -
    and a new file inside `web/` or `review/`, which are deliberately not on G1's
    list. It
    looks at modules and packages only: a `.pyc` cache, an editor's backup or a
    copy left beside a file by somebody running a mutation is not a module and is
    none of G1's business.
    """
    found = {entry.name for entry in (ROOT / "vedetta").iterdir()
             if (entry.is_dir() or entry.name.endswith(".py"))
             and entry.name != "__pycache__"}
    assert found == VEDETTA_INVENTORY, (
        f"vedetta/ has changed: added {sorted(found - VEDETTA_INVENTORY)}, "
        f"removed {sorted(VEDETTA_INVENTORY - found)}. Decide whether the new "
        f"module belongs on G1's list (G1_MODULES) and then record it in "
        f"VEDETTA_INVENTORY.")


# The import probe. **The repository is put on the path by the script itself**, so
# nothing about how the interpreter is invoked decides which copy of `vedetta` is
# measured: a test that left this to the interpreter once measured the editable
# install instead of the working tree. `python -I` ignores `PYTHONPATH` and loads no
# `sitecustomize`, so a path or a shim handed over that way would never arrive and
# the test would go vacuous while appearing to run.
G1_PROBE = """
import sys
sys.path.insert(0, {root!r})
import vedetta
print("VEDETTA", vedetta.__file__, flush=True)
import vedetta.run
import vedetta.facets
import vedetta.insights
import vedetta.triage
import vedetta.boundary
import vedetta.digest
import vedetta.digest.dispatch
import vedetta.digest.rebuild
import vedetta.digest.render
import vedetta.labels.engine
import vedetta.adapters
import vedetta.api
import vedetta.api.core
import vedetta.api.reads
loaded =sorted(name for name in sys.modules if name.startswith("vedetta.review"))
print("REVIEW_LOADED %s" % (loaded,), flush=True)
import vedetta.review.worker
print("IMPORTABLE %s" % ("vedetta.review" in sys.modules), flush=True)
print("DONE", flush=True)
"""


def _run_script(body, where, *, name="probe.py", timeout=120):
    """Run a generated script with `python -I -B`, and nothing it can ignore.

    `-B` because `-I` also ignores `PYTHONDONTWRITEBYTECODE`: without it the
    subprocess writes `__pycache__` directories into the repository's `vedetta/`
    every time this file runs.
    """
    script = Path(where) / name
    script.write_text(body, encoding="utf-8")
    env = dict(os.environ)
    env.pop("PYTHONSTARTUP", None)
    done = subprocess.run([sys.executable, "-I", "-B", str(script)],
                          capture_output=True, text=True, cwd=str(where), env=env,
                          timeout=timeout)
    assert done.returncode == 0, (done.stdout, done.stderr)
    assert f"VEDETTA {ROOT / 'vedetta' / '__init__.py'}" in done.stdout, (
        "the subprocess measured some other copy of vedetta: " + done.stdout)
    return done


def test_g1_importing_the_run_and_the_digest_leaves_the_review_unloaded(tmp_path):
    """**G1**, measured rather than read: importing the run's own modules does not
    load the review.

    In a subprocess, because this process has already imported `vedetta.review` at
    the top of this file and so cannot answer the question at all. The script
    imports `run`, `facets`, `insights`, `triage`, `boundary`, the `digest` package
    with its `dispatch`, `rebuild` and `render`, `labels.engine`, `adapters`, and
    `api` with its `core` and `reads`, and reports every `vedetta.review*` name in
    `sys.modules`: it must be empty. Then it imports `vedetta.review.worker` and
    reports that it is now loaded - the control, because "not in sys.modules" is
    also what a missing package looks like.

    **What it would miss.** A deferred import inside a function, which would never
    run during an import and is precisely how `web/review_page.py` legitimately
    reaches the review. The source sweep above is what covers that for G1's list.
    """
    done = _run_script(G1_PROBE.format(root=str(ROOT)), tmp_path)

    assert "REVIEW_LOADED []" in done.stdout, (
        "importing the run or the digest loaded part of the review: " + done.stdout)
    assert "IMPORTABLE True" in done.stdout, (
        "the review was not importable in the probe, so the assertion above was "
        "vacuous: " + done.stdout)
    assert "DONE" in done.stdout
    assert "Traceback" not in done.stderr, done.stderr


# ======================================================================== G3 =======
#
# "My digest is exactly what it was before I turned this on - with no reviews, with
#  reviews that recommend everything, and with reviews that recommend nothing."

_STAMP = re.compile(
    r"^Vedetta - run (\d+) - \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC$", re.M)


def _fixed(body: str) -> str:
    """The digest with its one non-derived byte-range replaced.

    `render_text` puts `datetime.now(timezone.utc)` on the first line. It is to the
    minute, so two compositions a millisecond apart almost always agree - and
    "almost always" is a flake that would eventually be explained away rather than
    read. It is replaced here, and the replacement **asserts that it matched**, so a
    line that stopped being the stamp fails rather than being quietly normalised.
    Everything else in the digest is derived from the database and is compared
    byte for byte.
    """
    normalised, count = _STAMP.subn(r"Vedetta - run \1 - COMPOSED-AT", body)
    assert count == 1, (
        f"the digest's composition stamp was not found exactly once ({count}); "
        f"the first line is {body.splitlines()[:1]}")
    return normalised


def _digest_of(world, run_id):
    report = rebuild_mod.report_for(world.conn, world.cfg, run_id)
    subject, body = dispatch_mod.compose(report, world.cfg)
    return subject, _fixed(body)


def test_g3_the_digest_is_identical_with_no_reviews_all_good_and_all_bad(world):
    """**G3.** My digest is byte-for-byte the same whether or not the review has run,
    and whatever it decided.

    Six postings, three of them excluded by the profile, with labels, skills and a
    triage state, all first seen on run 6, composed through `dispatch.compose` -
    the same function the live path uses - over `rebuild.report_for`. Then three
    comparisons, not one: no reviews at all, every posting reviewed and recommended,
    every posting reviewed and not recommended, and all three bodies and subjects
    equal.

    The review is **enabled** in all three arms, so ADR-0018's "the navigation link
    excepted" does not even arise here: the only difference between the arms is the
    rows in `ai_review`, which is what the guarantee is about.

    **What it would miss.** The live `run.execute` path, whose report is built by
    the run rather than rebuilt from the database - that is G8's test, which needs
    two databases because two live runs in one have different run ids. And a
    difference that the digest renders identically while storing something new,
    which `test_g5...`'s witness over every table covers for the page.
    """
    for pid in (1, 2, 3):
        world.posting(pid)
        world.label(pid, "remote-ok", "mentions remote work", severity="positive")
        world.skill(pid, "python", have=1)
        world.skill(pid, "kubernetes", have=0)
    world.triage(2, "applied", "sent on Tuesday")
    for pid in (4, 5, 6):
        world.posting(pid, workable=0)
        world.conn.execute("UPDATE posting SET blocked_by = ? WHERE id = ?",
                           ("asks for too many years", pid))
    world.conn.commit()

    before = _digest_of(world, 6)
    assert "mentions remote work" in before[1], \
        "the digest under test has no postings in it, so it proves nothing"

    for pid in (1, 2, 3):
        world.review(pid, MET)
    recommended = _digest_of(world, 6)

    for pid in (1, 2, 3):
        world.review(pid, REFUSED)
    refused = _digest_of(world, 6)

    # The control: the reviews really happened, and they really disagree.
    rows = world.rows()
    assert [row["outcome"] for row in rows] == ["ok"] * 6, rows
    assert [_recommended(row) for row in rows] == [True] * 3 + [False] * 3

    assert before == recommended, "a recommending review changed the digest"
    assert before == refused, "a refusing review changed the digest"
    assert recommended == refused, "the digest can tell the two verdicts apart"


def _recommended(row) -> bool:
    """Whether a stored `ok` row recommends, recomputed the way every reader does."""
    asked = json.loads(row["asked"])
    found = verdict_mod.verdict(asked["criteria"], json.loads(row["marks"]),
                                asked["recommend_at"])
    return found.recommended


# ================================================================ G3, G4, G5 =======
#
# "The postings page is untouched, every open workable posting is on the review page
#  exactly once whatever its score, and nothing unreviewed is called bad."

SCOPES = [(scope, state) for scope in ("workable", "excluded", "all")
          for state in ("open", "closed", "all")]


def _postings_ids(body: bytes) -> list[int]:
    """The postings `/postings` listed, from the one element it prints per card."""
    found = [int(value) for value in
             re.findall(r'<select id="stage-(\d+)"', body.decode("utf-8"))]
    assert len(found) == len(set(found)), f"a posting is listed twice: {found}"
    return found


def test_g3_every_scope_of_the_postings_page_renders_identically(world):
    """**G3**, the postings page's half. The postings list I already use does not
    change because of this.

    Every combination of `scope` and `state` the page offers - nine of them -
    rendered before any review exists and again with every posting reviewed, half
    recommending and half not, and compared **as raw bytes**. Nothing is stripped:
    the page carries no nonce, no CSRF token and no per-request id, and the two
    renders of each scope are milliseconds apart, so the only thing that could
    differ is the data behind them.

    The review is enabled in both arms, so the navigation link - ADR-0018's one
    stated exception to G3 - is present in both and is compared like everything
    else.

    **What it would miss.** A change visible only under a facet selection other
    than scope and state (an employer or a place filter), and a change to a page
    this test does not fetch. It also cannot see a write: that is the witness in
    `test_g5...` below.
    """
    for pid in (1, 2, 3):
        world.posting(pid)
    world.posting(4, workable=0)
    world.posting(5, closed=6)

    before = {key: world.get(f"/postings?scope={key[0]}&state={key[1]}")
              for key in SCOPES}
    assert _postings_ids(before[("workable", "open")]) == [3, 2, 1]
    assert b"/ai-review" in before[("workable", "open")], \
        "the review is not enabled in this fixture, so the link is untested"

    world.review(1, MET)
    world.review(2, REFUSED)
    world.review(3, MET)

    for key in SCOPES:
        after = world.get(f"/postings?scope={key[0]}&state={key[1]}")
        assert after == before[key], (
            f"/postings?scope={key[0]}&state={key[1]} changed because of the review")


def test_g4_every_open_workable_posting_is_on_the_review_page_exactly_once(world):
    """**G4.** Every open workable posting is on the review page exactly once,
    whatever its score - and the two pages cannot drift apart.

    Twelve postings spread over the page's groups: recommended, not recommended,
    failed, waiting, in flight, and a retired posting somebody pressed "Try again"
    for - in flight again with its `reader` row, and still listed once. The page's
    list is compared with
    **both** `facets.total` - the number the postings page prints - **and**
    `/postings`' own list of ids, so a cap, a filter or a join that crept into
    either query shows up as a disagreement rather than as two pages quietly
    disagreeing. A closed posting and an unworkable one are there too, because
    "exactly once" means the population and not merely "no duplicates".

    **What it would miss.** A cap larger than this fixture. `facets.page` caps at
    200 and the review page must not cap at all, so this test deliberately stays
    under that cap in order to compare the two lists; the 251-posting test in
    `tests/test_review_page.py` is what measures the absence of a cap.
    """
    for pid in range(1, 13):
        world.posting(pid)
    world.posting(900, workable=0)
    world.posting(901, closed=6)
    world.review(1, MET)
    world.review(2, REFUSED)
    world.retired(3)
    store.request(world.review_conn, 4, "backlog", now=NOW)     # in flight
    world.retried(5)                                            # Try again

    body = world.get("/ai-review").decode("utf-8")
    listed = [int(value) for value in
              re.findall(r'<li class="card" id="posting-(\d+)"', body)]
    total = facets.total(world.conn, facets.Selection())
    from_postings = _postings_ids(world.get("/postings"))

    assert len(listed) == len(set(listed)), f"a posting is listed twice: {listed}"
    assert total == 12, total
    assert total < 200, "the fixture must stay under facets.page's cap to compare"
    assert sorted(listed) == sorted(from_postings) == list(range(1, 13)), (
        f"review page {sorted(listed)}, postings page {sorted(from_postings)}")
    assert 900 not in listed and 901 not in listed


def test_g5_an_unreviewed_or_failed_posting_is_never_shown_as_not_recommended(world):
    """**G5.** A posting nobody has reviewed, or whose review failed, is never shown
    as not recommended.

    Five postings: one never asked about, one asked for and in flight, one that
    failed its three attempts, one really reviewed and really refused, and one that
    failed its three attempts and was then asked for again with "Try again", whose
    `reader` row is in flight. The not-recommended section must hold exactly the
    refused one, and the retried one stays where a failed posting is. Asserted of
    that section - `<section id="group-not-recommended">` - and not of the whole
    page, where "is not shown as not recommended" would be true of any page that
    happened not to mention the posting at all.

    Rendering the page is also asserted to write **nothing**: a row count per table
    taken from `sqlite_master`, before and after, so a verdict written into `label`
    - which ADR-0012 forbids - fails here whatever the page prints.

    **What it would miss.** A posting shown as not recommended on some other page.
    The review's verdict appears on `/ai-review` only; `/health` carries nothing of
    the review at all (ADR-0018, A7).
    """
    world.posting(1)                                   # never asked
    world.posting(2)                                   # in flight
    world.posting(3)                                   # out of attempts
    world.posting(4)                                   # really refused
    world.posting(5)                                   # retired, then Try again
    store.request(world.review_conn, 2, "backlog", now=NOW)
    world.retired(3)
    world.review(4, REFUSED)
    world.retried(5)
    before = _witness(world.conn)

    body = world.get("/ai-review").decode("utf-8")
    groups = {key: _group_ids(body, key)
              for key in ("recommended", "not-recommended", "failed", "waiting")}

    assert groups["not-recommended"] == [4], groups
    assert groups["failed"] == [5, 3], groups
    assert sorted(groups["waiting"]) == [1, 2], groups
    assert groups["recommended"] == [], groups
    assert _witness(world.conn) == before, "rendering the page wrote something"


def _witness(conn) -> dict:
    """One row count per table, enumerated from `sqlite_master` rather than listed.

    So that a table added by a later migration is watched without anybody
    remembering: the promise is that **nothing** is written, not that four named
    tables are not.
    """
    names = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {name: conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
            for name in names}


def _group_ids(body: str, key: str) -> list[int]:
    """The postings printed inside one `<section id="group-KEY">`."""
    start = body.index(f'<section id="group-{key}">')
    rest = body[start + 1:]
    end = rest.find('<section id="group-')
    chunk = rest if end < 0 else rest[:end]
    return [int(value) for value in
            re.findall(r'<li class="card" id="posting-(\d+)"', chunk)]


# ======================================================================== G6 =======
#
# "The score and the recommendation are arithmetic I can check by hand, over the
#  marks and the criteria the review was actually asked with."

# A silence and an unsupported mark are both worth a half and a ceiling of one, so
# these two cases must come out with the same numbers and different states.
UNSUPPORTED = {"remote": {"mark": "met", "quote": "words that are not in this advert",
                          "why": "it felt remote"},
               "level": {"mark": "met", "quote": "early in their career",
                         "why": "stated"}}
UNSTATED = {"remote": {"mark": "unstated", "quote": "", "why": "it does not say"},
            "level": {"mark": "met", "quote": "early in their career",
                      "why": "stated"}}

# The boundary ADR-0018 names: the ceiling is compared with the bar **before
# rounding**. Weights 5 and 3 with a verified `not_met` on the 5 give an exact
# ceiling of 37.5 against a bar of 38 - below it, so not recommended - while
# `round(37.5)` is 38 in Python's half-to-even and is **not** below 38. The two
# rules disagree here and nowhere a whole number could reach.
BOUNDARY_TEXT = ("This is a fully remote role. The salary is not disclosed and we "
                 "do not publish bands.")
BOUNDARY_CRITERIA = [
    {"id": "pay", "weight": 5, "ask": "Is the pay stated?"},
    {"id": "remote", "weight": 3, "ask": "Is the work remote?"},
]
BOUNDARY_MARKS = {
    "pay": {"mark": "not_met", "quote": "we do not publish bands",
            "why": "it says it does not publish them"},
    "remote": {"mark": "met", "quote": "fully remote role", "why": "it says so"},
}


def test_g6_the_score_rule_over_rows_the_worker_really_wrote(world):
    """**G6.** The score and the recommendation are arithmetic over the marks and the
    criteria the review was asked with, and I can check them by hand.

    Four rows, every one of them written by `worker.review_one` through its `send`
    seam - no row here is hand-forged - and every expected figure written out as a
    literal, computed by hand from ADR-0018's rule. That is what makes this a test
    of the rule and not a restatement of `verdict.verdict`:

    * `must` - a verified `not_met` on a criterion declared `must`: refused whatever
      the ceiling is, and here the ceiling equals the bar exactly;
    * `unsupported` - the model quoted words that are not in the advert as sent, so
      the mark is valued as a silence and the ceiling counts it as one;
    * `unstated` - the same two figures as `unsupported` and a different state, which
      is why both are here;
    * `boundary` - an exact ceiling of 37.5 against a bar of 38. Not recommended,
      because the ADR compares the ceiling **before rounding**; comparing
      `round(37.5)` instead recommends it.

    The quotations are checked against `ai_input` - the block as sent, which is the
    only thing a quotation is evidence against - so the unsupported mark is shown to
    be unsupported because its words are genuinely not in those bytes.

    **What it would miss.** Any arithmetic over weights that are not whole numbers,
    and the refusals `verdict()` raises for a snapshot that cannot be added up: both
    are `tests/test_review_verdict.py`'s, over hundreds of cases. This file asserts
    the rule holds over rows the program really wrote.
    """
    world.posting(1)
    world.posting(2)
    world.posting(3)
    world.review(1, REFUSED)
    world.review(2, UNSUPPORTED)
    world.review(3, UNSTATED)

    world.review_yaml(criteria=[dict(c) for c in BOUNDARY_CRITERIA],
                      recommend_at=38)
    world.posting(4, text=BOUNDARY_TEXT)
    world.review(4, BOUNDARY_MARKS)

    rows = {row["posting_id"]: row for row in world.rows()}
    assert sorted(rows) == [1, 2, 3, 4]

    # (a) the must. score 100*(3*1 + 2*0)/5 = 60; ceiling 100*(3*1 + 2*0)/5 = 60.
    must = _verdict_of(rows[1])
    assert (must.score, must.ceiling) == (60, 60)
    assert must.exact_ceiling == Fraction(60)
    assert must.recommend_at == Fraction(60)
    assert must.ceiling_below_bar is False, "the ceiling is the bar, not below it"
    assert must.must_against == ("level",) and must.against == ("level",)
    assert must.recommended is False, "a verified not_met on a must must refuse"

    # (b) the unsupported quote. remote is valued as a silence: 3*(1/2) + 2*1 of 5,
    # so 70; its ceiling counts the silence as a whole one, so 100.
    unsupported = _verdict_of(rows[2])
    assert (unsupported.score, unsupported.ceiling) == (70, 100)
    assert [(mark.id, mark.state, mark.verified) for mark in unsupported.marks] == \
        [("remote", "unsupported", False), ("level", "met", True)]
    assert unsupported.against == () and unsupported.recommended is True

    # (c) the unstated mark: the same two figures, a different state.
    unstated = _verdict_of(rows[3])
    assert (unstated.score, unstated.ceiling) == (70, 100)
    assert [(mark.id, mark.state, mark.verified) for mark in unstated.marks] == \
        [("remote", "unstated", False), ("level", "met", True)]
    assert unstated.recommended is True

    # (d) the boundary, compared before rounding.
    boundary = _verdict_of(rows[4])
    assert boundary.exact_ceiling == Fraction(75, 2), boundary.exact_ceiling
    assert boundary.ceiling == 38 and boundary.score == 38
    assert boundary.recommend_at == Fraction(38)
    assert round(boundary.exact_ceiling) == 38, \
        "this case is only a boundary while the rounded ceiling reaches the bar"
    assert boundary.ceiling_below_bar is True, \
        "37.5 is below 38; a ceiling compared after rounding is not"
    assert boundary.against == ("pay",) and boundary.must_against == ()
    assert boundary.recommended is False, \
        "the ceiling must be compared with the bar before rounding"

    # The evidence, read from the block as sent and from nothing else.
    sent = store.input_text(world.review_conn, rows[2]["input_hash"])
    assert "words that are not in this advert" not in sent
    assert "early in their career" in sent
    assert sent == expected_block(f"{TITLE} 2", LOCATION, TEXT,
                                  basis=prompt.BASIS_FULL_TEXT)


def _verdict_of(row):
    """The arithmetic of one stored row, from its own snapshot and marks.

    The snapshot and never the live file: an edit to `review.yaml` must not change
    what a stored review says. Posting 4 below is reviewed after the file has been
    rewritten, and the first three rows still add up with the criteria they were
    asked with - which is the whole reason `asked` is a column.
    """
    asked = json.loads(row["asked"])
    return verdict_mod.verdict(asked["criteria"], json.loads(row["marks"]),
                               asked["recommend_at"])


# ======================================================================== G8 =======
#
# "A review in flight cannot change, delay or break tonight's run or its digest."

def test_g8_a_run_and_its_dispatch_are_unchanged_while_a_review_is_in_flight(
        tmp_path, offline_config):
    """**G8** and **G9.** The scheduled run needs neither the network nor the
    credential the review uses, and no transaction is open while a model call is in
    flight - so a call in flight cannot change, delay or break the scheduled run or
    the digest it sends.

    Two identical installations under one `tmp_path`, each with its own database and
    its own outbox. In the first, a review is **held inside the `send` seam** on a
    worker thread - the row is `running`, the call has not returned - and while it
    hangs there the main thread does a full `run.execute` and `dispatch.dispatch`.
    In the second the same run happens with no review at all. Then the queued
    digests are compared byte for byte, and so is the rebuilt digest of the earlier
    run that holds the postings.

    The control is asserted before the run: the thread really is inside `send`, and
    the database really does carry a `running` row at that moment.

    This also measures G9 in passing, which is the reason the run cannot be delayed:
    no transaction is open across a model call, so the run's own writes are not
    waiting on anything. Were one open, `run.execute` would raise "database is
    locked" here instead of returning.

    **What it would miss.** A review that holds the lock for less time than the run
    needs to notice, and anything about the network: both installations are offline
    by construction - the fixture's only source has no `verified_on`, so nothing is
    polled - which is also what makes the digest a quiet one. Nor does it measure
    the credential half of G8 directly: the review here is a loopback provider with
    no credential, and what keeps the run from ever reading one is G1's sweep.
    """
    held, release, finished = (threading.Event(), threading.Event(), [])
    first = _prepared(tmp_path / "with-a-review", offline_config)
    second = _prepared(tmp_path / "with-no-review", offline_config)
    try:
        def hold(provider, request, *, ids=()):
            held.set()
            assert release.wait(60), "the review was never released"
            return answer(json.dumps({"reference": request.reference,
                                      "marks": MET}))

        def review():
            # The connection is opened **in this thread**: sqlite3 refuses a
            # connection used from a thread other than the one that made it.
            conn = store.connect(first.cfg.db_path)
            try:
                finished.append(worker.review_one(
                    conn, 1, cfg=first.cfg, loaded=first.loaded, trigger="backlog",
                    now=(lambda: NOW), send=hold))
            finally:
                conn.close()

        thread = threading.Thread(target=review, name="held-review", daemon=True)
        thread.start()
        assert held.wait(60), "the stub was never reached, so nothing was in flight"
        in_flight = first.conn.execute(
            "SELECT outcome FROM ai_review ORDER BY id").fetchall()
        assert [row[0] for row in in_flight] == ["running"], in_flight

        during = _run_and_dispatch(first)
        release.set()
        thread.join(60)
        assert not thread.is_alive(), "the held review never finished"
        assert finished == ["ok"], finished

        without = _run_and_dispatch(second)

        assert during["action"] == without["action"] == "queued"
        assert during["state"] == without["state"] == "finished"
        assert during["subject"] == without["subject"]
        assert during["body"] == without["body"], \
            "the digest of a run made while a review was in flight is different"
        assert during["queued"] == without["queued"], \
            "the digest written to the outbox is different"
        assert during["rebuilt"] == without["rebuilt"], \
            "the rebuilt digest of the reviewed run is different"
        # And the review really did complete, so the run did not simply outlast it.
        assert [row["outcome"] for row in first.rows()] == ["ok"]
        assert second.rows() == []
    finally:
        for place in (first, second):
            place.conn.close()
            place.review_conn.close()


def _prepared(root, config_dir) -> World:
    """One installation with a posting on run 6 and the review enabled."""
    cfg, conn, review_conn = _open_world(root, config_dir)
    place = World(root, config_dir, cfg, conn, review_conn, None)
    place.review_yaml()
    place.posting(1)
    place.label(1, "remote-ok", "mentions remote work", severity="positive")
    place.skill(1, "python", have=1)
    return place


def _run_and_dispatch(place) -> dict:
    """A whole run and its dispatch, and everything a reader would see of it."""
    report = run_mod.execute(place.conn, place.cfg, trigger="cron")
    outcome = dispatch_mod.dispatch(place.conn, place.cfg, report)
    waiting = outbox_mod.pending(place.cfg.db_path)
    state = place.conn.execute("SELECT state FROM run WHERE id = ?",
                               (report["run_id"],)).fetchone()[0]
    assert report["run_id"] == 7, report["run_id"]
    return {"action": outcome.action, "state": state, "subject": outcome.subject,
            "body": _fixed(outcome.body),
            "queued": [(item.run_id, _fixed(item.body)) for item in waiting],
            "rebuilt": _digest_of(place, 6)}


# ======================================================================= G10 =======
#
# "The pages I depend on answer even when the review package is broken or missing."

# The blocker is installed **inside** the script, for the reason the import probe's
# comment gives: `python -I` ignores `PYTHONPATH` and loads no `sitecustomize`, so a
# blocker handed over either way never loads, the subprocess imports a working
# review package, and the test asserts nothing while appearing to pass.
G10_DRIVER = """
import sys
sys.path.insert(0, {root!r})
import importlib.abc
import json
import os
import vedetta
print("VEDETTA", vedetta.__file__, flush=True)
os.environ["VEDETTA_ROOT"] = {root_dir!r}
os.environ["VEDETTA_CONFIG_DIR"] = {config_dir!r}


class Block(importlib.abc.MetaPathFinder):
    blocked = 0

    def find_spec(self, name, path=None, target=None):
        if name == "vedetta.review" or name.startswith("vedetta.review."):
            Block.blocked += 1
            raise ImportError("vedetta.review is deliberately unimportable")
        return None


sys.meta_path.insert(0, Block())
try:
    import vedetta.review
except ImportError:
    print("BLOCKER_IN_FORCE True", flush=True)
else:
    print("BLOCKER_IN_FORCE False", flush=True)

from vedetta.web import app as app_module
print("AT_IMPORT_REVIEW %s" % ("vedetta.review" in sys.modules), flush=True)
application = app_module.create_app()
application.config.update(TESTING=True)
client = application.test_client()
for path in ("/postings", "/health"):
    before = Block.blocked
    reply = client.get(path)
    body = reply.data.decode("utf-8", "ignore")
    print("STATUS %s %d" % (path, reply.status_code), flush=True)
    print("BLOCKED %s %d" % (path, Block.blocked - before), flush=True)
    print("TRACE %s %s" % (path, "Traceback" in body), flush=True)
    if path == "/postings":
        print("POSTINGS_LISTED %d" % body.count('<select id="stage-'), flush=True)
    else:
        print("HEALTH %s" % json.dumps(json.loads(body)), flush=True)
print("DONE", flush=True)
"""


@pytest.mark.parametrize("unwell", [False, True],
                         ids=["a-healthy-installation", "an-undelivered-digest"])
def test_g10_the_pages_i_depend_on_answer_with_the_review_unimportable(world, unwell):
    """**G10.** `/postings` and `/health` answer with the review package missing or
    broken.

    In a subprocess whose `sys.meta_path` refuses every `vedetta.review` import -
    which is what a half-deployed image looks like - and the blocker is asserted to
    be in force before anything else, because this test passes perfectly on a
    machine where nothing is blocked. `review.yaml` exists and enables the review,
    so the navigation hook really does try to import the review's settings to render
    `/postings`: that is the half of G10 that is not trivial, and the blocker counts
    the imports it stops so that the try is asserted rather than assumed.
    `/postings` answers 200 with the posting on it and no traceback. `/health`
    answers 200 on a healthy
    installation, and carries nothing of the review: ADR-0018 (A7) took the review
    out of `/health` altogether, so for `/health` G10 holds trivially and this
    asserts that it still does.

    **And a 503 is a different thing, so the second run makes one happen.** A digest
    left undelivered for forty hours is a genuine fault of the watch, and the
    endpoint must still report *that* - with its own reason, naming the digest -
    while the review is unimportable. So the 503 branch is measured rather than
    merely allowed for: the reason is asserted to name the digest and **not** the
    review.

    This is also asserted in `tests/test_review_page.py`; it belongs here as well,
    because this file is what somebody reads to find out what is promised.

    **What it would miss.** A review package that imports but misbehaves - a slow
    `settings.load`, a connection it does not close - which the navigation hook's
    own `try/except` and `tests/test_review_page.py` cover. The interface's entry
    point, which starts the review's worker only when `review.yaml` exists and
    imports the review only then (`web/__main__.py`), is measured in
    `tests/test_review_worker.py`. And it measures the two endpoints the host's
    probe reads, not every page.
    """
    world.posting(1)
    if unwell:
        queued = outbox_mod.write(world.cfg.db_path, 6, "a subject", "a body")
        long_ago = (datetime.now(timezone.utc)
                    - timedelta(hours=40)).timestamp()
        os.utime(queued, (long_ago, long_ago))
    body = G10_DRIVER.format(root=str(ROOT), root_dir=str(world.root),
                             config_dir=str(world.config_dir))
    done = _run_script(body, world.root, name="g10.py")

    assert "BLOCKER_IN_FORCE True" in done.stdout, (
        "the review was importable, so this test asserted nothing: " + done.stdout)
    assert "AT_IMPORT_REVIEW False" in done.stdout, (
        "importing vedetta.web.app imported the review package")
    assert "STATUS /postings 200" in done.stdout, done.stdout
    blocked = re.search(r"^BLOCKED /postings (\d+)$", done.stdout, re.M)
    assert blocked and int(blocked.group(1)) >= 1, (
        "rendering /postings never tried to import the review, so the blocker was "
        "never in its way and the 200 proves nothing about G10: " + done.stdout)
    assert "TRACE /postings False" in done.stdout, done.stdout
    assert re.search(r"^POSTINGS_LISTED 1$", done.stdout, re.M), (
        "/postings did not list the one posting: " + done.stdout)
    assert "DONE" in done.stdout
    assert "Traceback" not in done.stderr, done.stderr

    health = json.loads(re.search(r"^HEALTH (.*)$", done.stdout, re.M).group(1))
    assert not [key for key in health if "review" in key], (
        f"/health carries something of the review: {sorted(health)}")
    if not unwell:
        assert "STATUS /health 200" in done.stdout, done.stdout
        assert health["ok"] is True, health
        assert "reason" not in health, health
        return
    # The 503, and what it is about: the digest, never the review.
    assert "STATUS /health 503" in done.stdout, done.stdout
    assert health["ok"] is False, health
    reason = health["reason"]
    assert re.search(r"database|digest|outbox|quick_check", reason), (
        f"/health answered 503 for something other than the database or the "
        f"outbox: {reason!r}")
    assert "review" not in reason.lower(), (
        f"the review made /health answer 503: {reason!r}")
    assert health["outbox"]["queued"] == 1, health["outbox"]
