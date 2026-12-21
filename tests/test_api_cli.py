"""`vedetta api v1 ...` on the command line (`vedetta/cli.py`, `cmd_api`;
docs/agent-interface.md, sections 2 to 6).

Every call goes through `cli.main`, as the container's entry point does, and every
answer is read back from stdout: it must be exactly one JSON document, with the keys
of section 3 in their order, and nothing on stderr. Each verb's `data` is compared
with what `vedetta/api/reads.py` answers for the same arguments, on the read verbs'
own fixture (`tests/test_api_reads.py`), so this file tests the wiring and not the
reads again."""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import pytest
import yaml

from vedetta import cli as cli_mod
from vedetta.api import core, reads

# The read verbs' fixture, reused, not copied: `env` lays out `root/runtime/vedetta.db`
# and `root/config` as the command line expects them, and `clock` freezes the time
# the answers depend on. Imported fixtures are fixtures of this module too.
from test_api_reads import _candidates, _config_dir, clock, env  # noqa: F401

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTRACT = os.path.join(ROOT, "docs", "agent-interface.md")
PACKAGE = os.path.join(ROOT, "vedetta")


def _argv(root, config, *tokens):
    return ["--root", str(root), "--config-dir", str(config), "api", *tokens]


def _answer(capsys, argv):
    """Run one call; its exit status, its one envelope, and its stderr."""
    status = cli_mod.main(argv)
    out, err = capsys.readouterr()
    assert "Traceback" not in out + err, (out, err)
    document, end = json.JSONDecoder().raw_decode(out)
    assert out[end:] == "\n", f"more than one JSON document on stdout: {out!r}"
    assert tuple(document) == core.ENVELOPE_KEYS
    return status, document, err


def _stdin(monkeypatch, data: bytes):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data),
                                                       encoding="utf-8"))


def _json(value):
    return json.loads(json.dumps(value))


def _refused(document, code, retry="never"):
    assert document["ok"] is False and document["data"] is None
    assert document["error"]["code"] == code, document["error"]
    assert document["error"]["retry"] == retry
    assert isinstance(document["error"]["message"], str) and document["error"]["message"]


# --- each of the 14 verbs, through the command line ---


# (tokens after `v1`, the same call made on `reads`).
VERB_CALLS = [
    (("runs",), lambda e: reads.runs(e.db)),
    (("runs", "--limit", "3", "--before", "10"),
     lambda e: reads.runs(e.db, limit=3, before=10)),
    (("run", "4"), lambda e: reads.run(e.db, 4)),
    (("sources",), lambda e: reads.sources(e.db)),
    (("source", "1", "--polls", "2"), lambda e: reads.source(e.db, 1, polls=2)),
    (("postings",), lambda e: reads.postings(e.db)),
    (("postings", "--scope", "all", "--state", "all", "--limit", "2", "--before", "5"),
     lambda e: reads.postings(e.db, selection={"scope": "all", "state": "all"},
                              limit=2, before=5)),
    (("postings", "--place", "Ireland", "--place", "Canada", "--unseen", "--scope",
      "all", "--q", "engineer"),
     lambda e: reads.postings(e.db, selection={"place": ["Ireland", "Canada"],
                                               "unseen": True, "scope": "all",
                                               "q": "engineer"})),
    (("posting", "3"), lambda e: reads.posting(e.db, 3)),
    (("posting", "3", "--text"), lambda e: reads.posting(e.db, 3, text=True)),
    (("outbox",), lambda e: reads.outbox(e.db)),
    (("outbox-show", "3"), lambda e: reads.outbox_show(e.db, 3)),
    (("digest-preview", "4"), lambda e: reads.digest_preview(e.db, e.config, 4)),
    (("config", "watchlist"), lambda e: reads.config(e.config, "watchlist")),
    (("config", "profile", "--example"),
     lambda e: reads.config(e.config, "profile", example=True)),
    (("dedupe-report",), lambda e: reads.dedupe_report(e.db)),
    (("backfill-report",), lambda e: reads.backfill_report(e.db)),
    (("check",), lambda e: reads.check(e.db)),
]

# `config-check`, with each file's candidate on stdin, and one that would not save.
CHECKS = [("profile", "profile"), ("rules", "rules"), ("settings", "settings"),
          ("watchlist", "watchlist"), ("profile", "refused")]


def _section_6_verbs():
    with open(CONTRACT, encoding="utf-8") as handle:
        text = handle.read()
    start = text.index("### Answered inside the image")
    end = text.index("### Answered by the gate itself", start)
    return tuple(re.findall(r"^\| `([a-z-]+)[ `]", text[start:end], re.MULTILINE))


def test_the_command_serves_the_contracts_in_image_verbs_and_this_file_calls_each():
    assert cli_mod.API_VERBS == _section_6_verbs()
    assert len(cli_mod.API_VERBS) == 14
    called = {tokens[0] for tokens, _ in VERB_CALLS} | {"config-check"}
    assert called == set(cli_mod.API_VERBS)


def _the_envelope_of_a_success(document, verb, before, after):
    assert document["api"] == 1 and document["verb"] == verb
    assert document["ok"] is True and document["error"] is None
    assert document["target"] == {"kind": "prod"}
    assert document["contract"] is True and document["truncated"] is False
    # The gate's own four (operator, 2026-12-15).
    assert [document[k] for k in ("caller", "seq", "gate_version", "image_id")] == [
        None] * 4
    assert isinstance(document["elapsed_ms"], int) and document["elapsed_ms"] >= 0
    at = datetime.fromisoformat(document["at"])
    assert at.utcoffset().total_seconds() == 0
    assert before.replace(microsecond=0) <= at <= after


@pytest.mark.parametrize("tokens, call", VERB_CALLS,
                         ids=[" ".join(t) for t, _ in VERB_CALLS])
def test_each_verb_answers_one_envelope_holding_the_reads_answer(
        env, capsys, tokens, call):
    before = datetime.now(timezone.utc)
    status, document, err = _answer(capsys, _argv(env.root, env.config, "v1", *tokens))
    after = datetime.now(timezone.utc)
    assert (status, err) == (0, "")
    _the_envelope_of_a_success(document, tokens[0], before, after)
    assert document["data"] == _json(call(env))


@pytest.mark.parametrize("name, candidate", CHECKS, ids=[c for _, c in CHECKS])
def test_config_check_reads_its_candidate_from_stdin(
        env, capsys, monkeypatch, name, candidate):
    text = _candidates(env)[candidate]
    _stdin(monkeypatch, text.encode("utf-8"))
    before = datetime.now(timezone.utc)
    status, document, err = _answer(capsys, _argv(env.root, env.config, "v1",
                                                  "config-check", name))
    after = datetime.now(timezone.utc)
    assert (status, err) == (0, "")
    _the_envelope_of_a_success(document, "config-check", before, after)
    want = reads.config_check(env.db, env.config, name, text)
    assert document["data"] == _json(want)
    assert want["would_save"] is (candidate != "refused")


def test_config_check_refuses_a_candidate_that_is_not_utf8(env, capsys, monkeypatch):
    _stdin(monkeypatch, b"digest:\n  subject_prefix: \xff\xfe\n")
    status, document, err = _answer(capsys, _argv(env.root, env.config, "v1",
                                                  "config-check", "settings"))
    assert (status, err) == (2, "")
    _refused(document, "bad_request")


def test_elapsed_ms_is_measured_inside_the_command(env, capsys, monkeypatch):
    real = reads.runs

    def slow(*args, **kwargs):
        time.sleep(0.05)
        return real(*args, **kwargs)

    monkeypatch.setattr(reads, "runs", slow)
    status, document, _ = _answer(capsys, _argv(env.root, env.config, "v1", "runs"))
    assert status == 0 and document["elapsed_ms"] >= 50


# --- versions: section 2 ---


@pytest.mark.parametrize("tokens", [
    (), ("v2", "runs"), ("v0", "runs"), ("V1", "runs"), ("1", "runs"), ("runs",),
    ("--limit", "5"), ("-h",), ("--", "v1", "runs"),
    # Before Python 3.12.7 the main parser refused these itself (`_api_split`).
    ("--=x",), ("--=",),
], ids=lambda t: " ".join(t) or "nothing")
def test_no_version_or_another_version_is_unsupported_version(env, capsys, tokens):
    status, document, err = _answer(capsys, _argv(env.root, env.config, *tokens))
    assert (status, err) == (2, "")
    _refused(document, "unsupported_version")
    assert document["verb"] is None


# --- verbs: section 1, "only caller verbs" ---


@pytest.mark.parametrize("tokens", [
    ("v1",), ("v1", "bogus"), ("v1", "RUNS"), ("v1", "--limit", "5"), ("v1", "--=x"),
    # The gate answers these itself; the image does not.
    ("v1", "lock"), ("v1", "health"), ("v1", "ledger"),
    # The gate's own, and those reachable only through `propose`.
    ("v1", "hold-lock"), ("v1", "copy-make"), ("v1", "config-save"),
    ("v1", "copy-drop"), ("v1", "confirm"), ("v1", "query"),
], ids=lambda t: " ".join(t))
def test_a_verb_outside_the_grammar_is_unknown_verb(env, capsys, tokens):
    status, document, err = _answer(capsys, _argv(env.root, env.config, *tokens))
    assert (status, err) == (2, "")
    _refused(document, "unknown_verb")
    assert document["verb"] is None


# --- arguments: bad_request, as an envelope, argparse silent ---


@pytest.mark.parametrize("tokens", [
    ("runs", "--limit", "500"), ("runs", "--limit", "0"), ("runs", "--limit", "x"),
    ("runs", "--limit", "5_0"), ("runs", "--limit"), ("runs", "--before", "0"),
    ("runs", "--help"), ("runs", "-h"), ("runs", "--lim", "5"), ("runs", "extra"),
    ("runs", "--root", "/elsewhere.invalid"),
    ("postings", "--colour", "red"), ("postings", "--scope", "workabel"),
    ("postings", "--scope", "all", "--scope", "open"), ("postings", "--mode", "underwater"),
    ("postings", "--unseen=yes"),
    ("run",), ("run", "x"), ("run", "-5"), ("run", "0"), ("run", str(2 ** 63)),
    ("source", "1", "--polls", "201"), ("posting", "3", "--text=yes"),
    ("config", "secrets"), ("config",), ("config-check",), ("outbox-show",),
    ("digest-preview", "four"), ("sources", "--limit", "5"), ("check", "now"),
    # Before Python 3.12.7 the main parser refused the `--=` ones itself, with a usage
    # on stderr and no envelope (`_api_split`); `-=x` never reached that refusal.
    ("runs", "--=x"), ("postings", "--q", "--=a"), ("check", "--="), ("runs", "-=x"),
], ids=lambda t: " ".join(t))
def test_a_bad_argument_is_a_bad_request_envelope_and_argparse_stays_silent(
        env, capsys, tokens):
    status, document, err = _answer(capsys, _argv(env.root, env.config, "v1", *tokens))
    assert err == "", f"argparse wrote to stderr: {err!r}"
    assert status == 2
    _refused(document, "bad_request")
    assert document["verb"] == tokens[0]


@pytest.mark.parametrize("tokens", [
    ("run", "9" * 20), ("runs", "--limit", "1" * 5000),
    ("source", "1", "--polls", "7" * 5000), ("outbox-show", "0" * 20 + "3"),
], ids=["run 20 digits", "runs --limit 5000 digits", "source --polls 5000 digits",
        "outbox-show 21 digits with leading zeros"])
def test_an_integer_too_long_is_too_large_and_is_not_echoed(env, capsys, tokens):
    """Past 4300 digits `int` itself raises, and argparse would answer that naming the
    parsing function and echoing the token whole: the length is checked first. More
    than 19 digits is refused even when leading zeros keep the value small."""
    status, document, err = _answer(capsys, _argv(env.root, env.config, "v1", *tokens))
    assert (status, err) == (2, "")
    _refused(document, "bad_request")
    message = document["error"]["message"]
    assert "too large" in message, message
    assert "_api_integer" not in message and tokens[-1] not in json.dumps(document)
    assert len(message) < 100, message


def test_the_main_parser_is_never_handed_the_tokens_after_api(env, capsys, monkeypatch):
    """The `--=` cases above fail only on Python before 3.12.7, where the main parser
    classifies every token of the line and refuses `--=x` as ambiguous. On any
    version, then: the main parser (`vedetta`) reads up to `api` and nothing after."""
    handed = []
    real = argparse.ArgumentParser.parse_known_args

    def watched(self, args=None, namespace=None):
        if self.prog == "vedetta":
            handed.append(list(args))
        return real(self, args, namespace)

    monkeypatch.setattr(argparse.ArgumentParser, "parse_known_args", watched)
    argv = _argv(env.root, env.config, "v1", "postings", "--q", "--=a")
    status, document, _ = _answer(capsys, argv)
    assert status == 2 and document["error"]["code"] == "bad_request"
    assert handed == [argv[:argv.index("api") + 1]]


# (the command line, the head the main parser reads, the tokens after `api`).
SPLITS = [
    (["api", "v1", "runs", "--=x"], ["api"], ["v1", "runs", "--=x"]),
    (["api"], ["api"], []),
    (["--root", "r", "--config-dir=c", "api", "--=x"],
     ["--root", "r", "--config-dir=c", "api"], ["--=x"]),
    (["--r", "r", "--conf", "c", "--root=", "api", "v1"],
     ["--r", "r", "--conf", "c", "--root=", "api"], ["v1"]),
    (["--root", "api", "api", "v1", "check"], ["--root", "api", "api"], ["v1", "check"]),
    (["-h", "--help", "api", "v1"], ["-h", "--help", "api"], ["v1"]),
]
# Left whole to argparse: the command is not `api`, or is not known for certain to be.
WHOLE = [
    ["--root", "api", "check"], ["--root=api", "check", "api"], ["check", "api"], [],
    ["--", "api", "v1"], ["-x", "api", "v1"], ["--verbose", "api", "v1"],
    ["--=x", "api", "v1"], ["--root", "-5", "api", "v1"], ["--root"],
    ["--help=x", "api"],
]


@pytest.mark.parametrize("argv, head, tail", SPLITS + [(w, w, None) for w in WHOLE],
                         ids=[" ".join(c[0]) or "nothing" for c in SPLITS]
                         + [" ".join(w) or "nothing" for w in WHOLE])
def test_api_split_cuts_the_line_after_the_api_command_and_nowhere_else(
        argv, head, tail):
    assert cli_mod._api_split(list(argv)) == (head, tail)


def test_api_as_the_value_of_root_is_still_the_root(monkeypatch, capsys):
    got = []
    monkeypatch.setattr(cli_mod, "cmd_check", lambda args: got.append(args) or 0)
    assert cli_mod.main(["--root", "api", "check"]) == 0
    assert [(a.command, a.root) for a in got] == [("check", "api")]


def test_the_split_knows_every_option_of_the_main_parser(capsys):
    """`_api_split` walks the main parser's options by its own list: one added to
    `main` and not to the list would leave lines using it to argparse whole."""
    with pytest.raises(SystemExit):
        cli_mod.main(["--help"])
    usage = capsys.readouterr().out.split("{", 1)[0]
    declared = dict(re.findall(r"\[(--?[a-z-]+)( [A-Z_]+)?\]", usage))
    assert {o: bool(v) for o, v in declared.items()} == {
        "-h": False, **{o: v for o, v in cli_mod._GLOBAL_OPTIONS.items()
                        if o != "--help"}}


# --- not found, a missing database ---


@pytest.mark.parametrize("tokens", [
    ("run", "999"), ("source", "999"), ("posting", "999"), ("outbox-show", "999"),
    ("digest-preview", "999"),
], ids=lambda t: " ".join(t))
def test_an_id_that_does_not_exist_is_not_found(env, capsys, tokens):
    status, document, err = _answer(capsys, _argv(env.root, env.config, "v1", *tokens))
    assert (status, err) == (1, "")
    _refused(document, "not_found")
    assert document["verb"] == tokens[0]


DATABASE_VERBS = [
    ("runs",), ("run", "1"), ("sources",), ("source", "1"), ("postings",),
    ("posting", "1"), ("outbox",), ("outbox-show", "3"), ("digest-preview", "4"),
    ("dedupe-report",), ("backfill-report",), ("check",),
]


@pytest.mark.parametrize("tokens", DATABASE_VERBS, ids=lambda t: " ".join(t))
def test_a_missing_database_is_database_missing_and_nothing_is_created(
        tmp_path, capsys, clock, tokens):
    config = _config_dir(tmp_path / "config")
    status, document, err = _answer(capsys, _argv(tmp_path, config, "v1", *tokens))
    assert (status, err) == (1, "")
    _refused(document, "database_missing")
    assert sorted(os.listdir(tmp_path)) == ["config"], "something was created"


def test_config_check_of_a_file_the_database_predicts_on_is_database_missing(
        tmp_path, capsys, monkeypatch, clock):
    config = _config_dir(tmp_path / "config")
    _stdin(monkeypatch, (config / "profile.yaml").read_bytes())
    status, document, _ = _answer(capsys, _argv(tmp_path, config, "v1",
                                                "config-check", "profile"))
    assert status == 1
    _refused(document, "database_missing")
    assert sorted(os.listdir(tmp_path)) == ["config"]


def test_config_answers_without_a_database(tmp_path, capsys, clock):
    config = _config_dir(tmp_path / "config")
    status, document, _ = _answer(capsys, _argv(tmp_path, config, "v1", "config",
                                                "watchlist"))
    assert status == 0
    assert document["data"] == _json(reads.config(config, "watchlist"))


# --- anything unexpected: internal, exit 1, no traceback, no path ---


SECRET = "/srv/private-vedetta-runtime.invalid/vedetta.db"


@pytest.mark.parametrize("failure", [
    OSError(13, "Permission denied", SECRET),
    yaml.YAMLError(f"while scanning {SECRET}"),
    ValueError(f"source collision in {SECRET}"),     # `db.source_dict`'s kind
    KeyError(f"digest state {SECRET}"),              # an unknown digest state
    RuntimeError(SECRET),
], ids=lambda e: type(e).__name__)
def test_an_unexpected_exception_is_internal_with_no_traceback_and_no_path(
        env, capsys, monkeypatch, failure):
    def broken(*args, **kwargs):
        raise failure

    monkeypatch.setattr(reads, "runs", broken)
    status, document, err = _answer(capsys, _argv(env.root, env.config, "v1", "runs"))
    assert status == 1
    _refused(document, "internal")
    assert document["error"]["detail"] == type(failure).__name__
    assert document["verb"] == "runs"
    out = json.dumps(document)
    assert "private-vedetta-runtime" not in out + err
    assert err == ""


def test_a_configuration_that_does_not_parse_is_internal(env, capsys):
    (env.config / "settings.yaml").write_text("digest: [unclosed\n", encoding="utf-8")
    status, document, err = _answer(capsys, _argv(env.root, env.config, "v1", "runs"))
    assert (status, err) == (1, "")
    _refused(document, "internal")
    assert str(env.root) not in json.dumps(document)


def test_a_code_the_contract_has_not_fixed_is_answered_internal(
        env, capsys, monkeypatch):
    """`forbidden` has no exit or retry yet (section 4): building its envelope raises
    `NotFixed`, which must still reach the caller as one envelope, never a
    traceback. That no Phase 1 path raises such a code is the next test's."""
    def refuse(*args, **kwargs):
        raise core.ApiError("forbidden", "not yours")

    monkeypatch.setattr(reads, "runs", refuse)
    status, document, err = _answer(capsys, _argv(env.root, env.config, "v1", "runs"))
    assert (status, err) == (1, "")
    _refused(document, "internal")
    assert document["error"]["detail"] == "NotFixed"


def test_an_answer_that_is_not_json_is_internal(env, capsys, monkeypatch):
    monkeypatch.setattr(reads, "runs", lambda *a, **k: {"x": float("nan")})
    status, document, _ = _answer(capsys, _argv(env.root, env.config, "v1", "runs"))
    assert status == 1
    _refused(document, "internal")


# --- every code the code can raise has its exit and retry fixed ---


def _raised_codes():
    """Every `ApiError(...)` built anywhere in the package, by its code. A code that
    is not a literal string cannot be checked, and fails here."""
    codes, unreadable = set(), []
    for directory, _, files in os.walk(PACKAGE):
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(directory, name)
            with open(path, encoding="utf-8") as handle:
                source = handle.read()
            for match in re.finditer(r"(?<![A-Za-z_])ApiError\(\s*([^\s,)]*)", source):
                if re.search(r"class\s+$", source[:match.start()]):
                    continue
                literal = re.fullmatch(r"\"([a-z_]+)\"", match.group(1))
                if literal is None:
                    unreadable.append((os.path.relpath(path, ROOT), match.group(0)))
                else:
                    codes.add(literal.group(1))
    return codes, unreadable


def test_every_code_the_verbs_and_the_command_can_raise_has_its_exit_and_retry():
    """So `NotFixed` is unreachable on every Phase 1 path, and the catch-all above
    never hides a code the contract has left open: one added later fails here."""
    codes, unreadable = _raised_codes()
    assert unreadable == [], f"an ApiError whose code is not a literal: {unreadable}"
    # Not vacuous: the codes the reads and the command are known to raise are seen.
    assert {"unsupported_version", "unknown_verb", "bad_request", "not_found",
            "database_missing", "database_unreadable", "internal"} <= codes, codes
    open_codes = sorted(c for c in codes
                        if c not in core.EXIT_FOR_CODE or c not in core.RETRY_FOR_CODE)
    assert open_codes == [], f"raised, but exit or retry not fixed: {open_codes}"
    for code in codes:
        core.exit_status(code)
        core.ApiError(code, "x").as_dict()


# --- the rest of the command line is unchanged ---


def test_help_lists_api_after_the_other_commands(capsys):
    with pytest.raises(SystemExit) as raised:
        cli_mod.main(["--help"])
    assert raised.value.code == 0
    out = capsys.readouterr().out
    assert ("{init,run,relabel,outbox,digest,dedupe,backfill-text,reread-text,replay,"
            "check,ai-review,api}") in out
    assert re.search(r"^    api +the agent interface", out, re.MULTILINE), out
