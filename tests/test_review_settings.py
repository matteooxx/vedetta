"""config/review.yaml: the file that must stay private, and must not be half-written.

Two failures this file guards against are silent. A missing `.gitignore` line fails
nothing - the reader's own brief is simply committed to a public repository. And a
top-level import of the review package inside `configstore.py` fails nothing until the
day that package is broken, when saving a saved view starts raising. Each has a test
below that can go red.
"""
from __future__ import annotations

import copy
import math
import os
import subprocess
import sys

import pytest
import yaml

from vedetta import configstore
from vedetta.review import settings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLE = os.path.join(ROOT, "config", "review.example.yaml")

BRIEF = ("Hands-on work keeping production systems observable: dashboards, alerting, "
         "on-call that is shared and sane.")
CRITERIA = [
    {"id": "work", "weight": 3, "ask": "Is the day-to-day work the kind described above?"},
    {"id": "level", "weight": 3, "must": True,
     "ask": "Is it open to someone with my experience?"},
]


def _example() -> dict:
    with open(EXAMPLE, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _enabled() -> dict:
    """The shipped example, filled in and switched on. Usable as it stands."""
    doc = _example()
    doc["enabled"] = True
    # A reserved name (RFC 2606): no real address goes in this repository (ADR-0013).
    doc["provider"]["url"] = "http://model.invalid"
    doc["provider"]["model"] = "some-model"
    # The example ships it commented out; the reader must write their own.
    doc["provider"]["context_tokens"] = 8192
    doc["brief"] = BRIEF
    doc["criteria"] = copy.deepcopy(CRITERIA)
    return doc


def _mentioning(found: list[str], text: str) -> list[str]:
    return [message for message in found if text in message]


def test_a_complete_enabled_file_has_no_problems():
    """The control for every refusal below: each starts from this document and takes
    one thing away, so a refusal can only be caused by what was taken away."""
    assert settings.problems(_enabled()) == []


# The shipped example -------------------------------------------------------------

def test_the_shipped_example_validates_and_is_disabled():
    with open(EXAMPLE, encoding="utf-8") as fh:
        text = fh.read()
    doc = configstore.validate("review", text)
    assert doc["enabled"] is False
    assert settings.problems(doc) == []


@pytest.mark.parametrize("example", ["enabled", "broken"])
def test_with_no_review_yaml_the_example_is_never_read(tmp_path, example):
    """The example does not count (ADR-0018 A7): with no `review.yaml` the review is
    off, whatever the example beside it says.

    The example written here is one that could not go unnoticed if it were read: a
    usable enabled file would load as enabled, and one that does not parse would be
    reported as a problem. Nothing of either may come back.
    """
    text = (yaml.safe_dump(_enabled()) if example == "enabled"
            else "enabled: true\nprovider: [unclosed\n")
    (tmp_path / "review.example.yaml").write_text(text, encoding="utf-8")
    loaded = settings.load(tmp_path)
    assert loaded.enabled is False, "the example switched the review on"
    assert loaded.problems == (), "the example was read and reported"
    assert loaded.path is None, f"read {loaded.path}, which is not review.yaml"
    assert loaded.exists is False
    assert loaded.doc == {}


# Required pieces when enabled ----------------------------------------------------

@pytest.mark.parametrize("remove, key", [
    (lambda d: d["provider"].update(url=""), "'provider.url'"),
    (lambda d: d["provider"].update(model=""), "'provider.model'"),
    (lambda d: d["provider"].pop("hosted"), "'provider.hosted'"),
    (lambda d: d.update(brief="   "), "'brief'"),
    (lambda d: d.update(criteria=[]), "'criteria'"),
    (lambda d: d["provider"].pop("context_tokens"), "'provider.context_tokens'"),
], ids=["url", "model", "hosted", "brief", "criterion", "context_tokens"])
def test_enabled_is_refused_when_something_is_missing(remove, key):
    doc = _enabled()
    remove(doc)
    found = settings.problems(doc)
    assert found, f"an enabled file without {key} was accepted"
    assert _mentioning(found, key), found
    with pytest.raises(configstore.ConfigError) as caught:
        configstore.validate("review", yaml.safe_dump(doc))
    assert key in str(caught.value)


def test_the_same_gaps_are_fine_while_disabled():
    """The example ships with every one of them empty, and must still save."""
    doc = _example()
    doc["provider"].pop("hosted")
    assert "context_tokens" not in doc["provider"]
    assert settings.problems(doc) == []


def test_the_example_does_not_prefill_the_context_size():
    """Pre-filled, a reader copying the example would never meet the requirement,
    and a number nobody chose would simply be written into their file."""
    assert "context_tokens" not in _example()["provider"]


# Credentials are refused ---------------------------------------------------------

@pytest.mark.parametrize("place", ["top", "provider", "provider.extra"])
def test_an_api_key_in_the_file_is_refused(place):
    doc = _example()
    if place == "top":
        doc["api_key"] = "sk-not-a-real-key"
        path = "'api_key'"
    elif place == "provider":
        doc["provider"]["api_key"] = "sk-not-a-real-key"
        path = "'provider.api_key'"
    else:
        doc["provider"]["extra"] = {"api_key": "sk-not-a-real-key"}
        path = "'provider.extra.api_key'"
    # The worker's path: problems() alone, with no configstore in between.
    found = _mentioning(settings.problems(doc), path)
    assert found, "an api_key in the file was not refused"
    assert "VEDETTA_AI_API_KEY " in found[0] or "VEDETTA_AI_API_KEY," in found[0]
    assert "VEDETTA_AI_API_KEY_FILE" in found[0]
    assert "no authentication" in found[0]
    # The editor's path, which must answer with that message and not "nothing reads".
    with pytest.raises(configstore.ConfigError) as caught:
        configstore.validate("review", yaml.safe_dump(doc))
    assert "VEDETTA_AI_API_KEY_FILE" in str(caught.value)


@pytest.mark.parametrize("name", [
    "api_key", "API-KEY", "Authorization", "auth", "token", "access_token", "Bearer",
    "secret", "password", "x-api-key", "api_token", "authorization_token",
    "access_key", "secret_key", "api_secret"])
def test_a_credential_under_extra_is_refused_by_exact_name(name):
    """`extra` is merged into the request body verbatim, so a credential there is a
    credential in a file edited in a browser with no login in front of it."""
    doc = _example()
    doc["provider"]["extra"] = {name: "Bearer sk-not-a-real-key"}
    found = _mentioning(settings.problems(doc), f"'provider.extra.{name}'")
    assert found, f"a credential named {name!r} under extra was accepted"
    assert "VEDETTA_AI_API_KEY_FILE" in found[0]


def test_a_parameter_that_merely_contains_a_credential_word_is_accepted():
    """Exact names only. A substring match would refuse these, and they are real
    request parameters a provider may need."""
    doc = _example()
    doc["provider"]["extra"] = {
        "max_tokens": 512, "budget_tokens": 1024, "num_predict": 4, "auth_mode": None,
        # Bare `key` is not refused: a JSON schema in `extra` may well have one.
        "format": {"type": "object", "properties": {"key": {"type": "string"}}}}
    assert settings.problems(doc) == []
    configstore.validate("review", yaml.safe_dump(doc))


@pytest.mark.parametrize("url", ["https://user:hunter2@model.invalid/",
                                 "https://user@model.invalid/"],
                         ids=["user-and-password", "user-only"])
@pytest.mark.parametrize("enabled", [False, True], ids=["disabled", "enabled"])
def test_a_credential_in_the_url_is_refused_and_not_repeated(url, enabled):
    doc = _enabled() if enabled else _example()
    doc["provider"]["url"] = url
    found = settings.problems(doc)
    in_url = _mentioning(found, "user name or password")
    assert in_url, f"a url carrying a credential was accepted: {found}"
    assert "VEDETTA_AI_API_KEY_FILE" in in_url[0]
    assert "VEDETTA_AI_API_HOST" in in_url[0]
    assert not _mentioning(found, "hunter2"), "the password was echoed back"


# Defaults and the context budget -------------------------------------------------

def test_the_policy_defaults_are_the_numbers_the_example_shows():
    """One source of truth. The worker and the providers read these constants; the
    reader reads the example. If they differ, the reader is told one number and the
    program uses another."""
    doc = _example()
    assert doc["provider"]["dialect"] == settings.DEFAULT_DIALECT
    assert doc["provider"]["max_output_tokens"] == settings.DEFAULT_MAX_OUTPUT_TOKENS
    assert doc["provider"]["timeout_seconds"] == settings.DEFAULT_TIMEOUT_SECONDS
    assert doc["limits"]["daily"] == settings.DEFAULT_DAILY
    assert doc["limits"]["max_advert_chars"] == settings.DEFAULT_MAX_ADVERT_CHARS
    assert doc["recommend_at"] == settings.DEFAULT_RECOMMEND_AT


def test_the_budget_uses_the_defaults_when_those_keys_are_left_out():
    """With both left out, the budget must still count them: a context that only the
    default advert allowance overflows is refused."""
    doc = _enabled()
    doc["provider"].pop("max_output_tokens")
    doc["limits"].pop("max_advert_chars")
    doc["provider"]["context_tokens"] = 4096
    assert _mentioning(settings.problems(doc), "provider.context_tokens")
    doc["provider"]["context_tokens"] = 8192
    assert settings.problems(doc) == []


def _readers_chars(doc: dict) -> int:
    return len(doc["brief"]) + sum(len(c["id"]) + len(c["ask"]) for c in doc["criteria"])


def test_the_context_budget_refuses_what_cannot_fit_and_accepts_the_defaults():
    doc = _enabled()
    assert settings.problems(doc) == [], "the shipped numbers must fit"

    doc["limits"]["max_advert_chars"] = 30000
    found = _mentioning(settings.problems(doc), "provider.context_tokens")
    assert found, "an advert allowance the context cannot hold was accepted"
    # Recomputed here by hand, not read back from the code.
    estimate = math.ceil((1500 + _readers_chars(doc) + 30000) / 3.0)
    assert f"{estimate + 900}" in found[0]
    assert "(8192)" in found[0]
    for key in ("limits.max_advert_chars", "provider.max_output_tokens",
                "provider.context_tokens"):
        assert key in found[0]


def test_the_context_budget_boundary_is_exact():
    """A request that exactly fills the context fits; three characters more do not.
    Pins the ratio of three characters a token and the direction of the comparison."""
    doc = _enabled()
    context, output = 8192, 900
    room_chars = int((context - output) * 3.0)
    doc["limits"]["max_advert_chars"] = room_chars - 1500 - _readers_chars(doc)
    assert settings.problems(doc) == []
    doc["limits"]["max_advert_chars"] += 3
    assert _mentioning(settings.problems(doc), "provider.context_tokens")


def test_the_budget_counts_the_answer_limit_extra_really_sends(tmp_path):
    """**The limit `provider.extra` raises is the limit the context has to hold.**

    The budget counted `provider.max_output_tokens` while the request carried
    whatever `extra` had put in its place, and `_reply_cap` caps that at
    `MAX_OUTPUT_TOKENS` rather than at the default of 900 - so a configuration could
    be accepted that reserves up to 1,660 tokens of answer this check never counted,
    in the one layer of the truncation defence that *prevents* rather than detects.

    Behaviour first and wording second: refused, `Loaded.enabled` false, and only
    then the message. The advert allowance is three characters past what the raised
    limit leaves room for and comfortably inside what 900 would leave, so the
    refusal can come from nothing but reading the limit that is really sent - and
    `extra: {}` at the end is the control that says so.
    """
    doc = _enabled()
    context, raised = 8192, settings.MAX_OUTPUT_TOKENS
    doc["provider"]["context_tokens"] = context
    doc["provider"]["max_output_tokens"] = 900
    doc["provider"]["extra"] = {"options": {"num_predict": raised}}
    room_chars = int((context - raised) * 3.0)
    doc["limits"]["max_advert_chars"] = room_chars - 1500 - _readers_chars(doc) + 3

    loaded = _saved(tmp_path, doc)
    assert loaded.problems, f"a request reserving {raised} tokens of answer was accepted"
    assert loaded.enabled is False
    # One problem, so this is the budget's refusal and not the reply cap's: the
    # raised limit is exactly `MAX_OUTPUT_TOKENS`, which the cap allows.
    assert len(loaded.problems) == 1, loaded.problems
    found = _mentioning(list(loaded.problems), "provider.context_tokens")
    assert found, loaded.problems
    message = found[0]
    estimate = math.ceil(
        (1500 + _readers_chars(doc) + doc["limits"]["max_advert_chars"]) / 3.0)
    assert f"{estimate + raised}" in message, message
    assert f"{estimate + 900}" not in message, "our own limit was counted instead"
    assert "options.num_predict under provider.extra" in message, message

    doc["provider"]["extra"] = {}
    assert settings.problems(doc) == [], "the same file fits with the default limit"


@pytest.mark.parametrize("dialect, extra, where", [
    ("ollama", {"options": {"num_predict": settings.MAX_OUTPUT_TOKENS}},
     "options.num_predict under provider.extra"),
    ("openai", {"max_tokens": settings.MAX_OUTPUT_TOKENS},
     "max_tokens under provider.extra"),
    ("anthropic", {"max_completion_tokens": settings.MAX_OUTPUT_TOKENS},
     "max_completion_tokens under provider.extra"),
])
def test_the_budget_boundary_moves_with_the_limit_extra_sends(
        tmp_path, dialect, extra, where):
    """The boundary, on both sides, per dialect - because where the limit is written
    is the dialect's business and the budget must read all three places.

    A request that exactly fills the context fits; three characters of advert more do
    not. The number the boundary sits at is the one in `extra`, which is what makes
    this a test of the reading and not of the comparison.
    """
    doc = _enabled()
    context, raised = 8192, settings.MAX_OUTPUT_TOKENS
    doc["provider"]["dialect"] = dialect
    doc["provider"]["context_tokens"] = context
    doc["provider"]["max_output_tokens"] = 900
    doc["provider"]["extra"] = extra
    room_chars = int((context - raised) * 3.0)
    doc["limits"]["max_advert_chars"] = room_chars - 1500 - _readers_chars(doc)
    assert settings.problems(doc) == [], (dialect, settings.problems(doc))

    doc["limits"]["max_advert_chars"] += 3
    found = _mentioning(settings.problems(doc), "provider.context_tokens")
    assert found, (dialect, settings.problems(doc))
    assert where in found[0], found[0]
    loaded = _saved(tmp_path, doc)
    assert loaded.enabled is False, "refused and still loaded as enabled"


# Free-form extra -----------------------------------------------------------------

def test_extra_is_free_form_and_a_typo_outside_it_is_still_refused():
    doc = _example()
    doc["provider"]["extra"] = {"num_predict": 4, "stop": None,
                                "options": {"num_ctx": 4096}}
    configstore.validate("review", yaml.safe_dump(doc))

    doc["provider"]["temperture"] = 0.2
    with pytest.raises(configstore.ConfigError) as caught:
        configstore.validate("review", yaml.safe_dump(doc))
    message = str(caught.value)
    assert "provider.temperture" in message
    assert "did you mean" in message
    assert "num_predict" not in message, "extra's keys must never be reported"


# Criterion weights ---------------------------------------------------------------

@pytest.mark.parametrize("weight", [0, -1, "3", None], ids=["zero", "negative",
                                                              "text", "null"])
def test_a_weight_that_is_not_a_positive_number_is_refused(weight):
    doc = _example()  # disabled: the weight rule holds whether or not it is enabled
    doc["criteria"] = [{"id": "work", "weight": weight, "ask": "Is it the work?"}]
    found = _mentioning(settings.problems(doc), "criterion 'work'")
    assert found, f"a weight of {weight!r} was accepted"
    assert "positive number" in found[0]


def test_positive_weights_whole_or_not_are_accepted():
    doc = _example()
    doc["criteria"] = [{"id": "a", "weight": 3, "ask": "a?"},
                       {"id": "b", "weight": 0.5, "ask": "b?"}]
    assert settings.problems(doc) == []


# Loading a file ------------------------------------------------------------------

def test_invalid_yaml_is_reported_not_raised(tmp_path):
    (tmp_path / "review.yaml").write_text("enabled: true\nprovider: [unclosed\n",
                                          encoding="utf-8")
    loaded = settings.load(tmp_path)
    assert loaded.exists is True
    assert loaded.problems, "a file that does not parse was reported as fine"
    assert "not valid YAML" in loaded.problems[0]
    assert loaded.enabled is False


def test_a_good_enabled_file_does_load_as_enabled(tmp_path):
    """The control for the test above: `enabled` can be True, so its False there is
    the broken file's doing."""
    (tmp_path / "review.yaml").write_text(yaml.safe_dump(_enabled()), encoding="utf-8")
    loaded = settings.load(tmp_path)
    assert loaded.problems == ()
    assert loaded.enabled is True


# The reader's file is ignored by git ---------------------------------------------

def test_the_readers_review_file_is_ignored_by_git():
    with open(os.path.join(ROOT, ".gitignore"), encoding="utf-8") as fh:
        lines = [line.strip() for line in fh]
    assert "config/review.yaml" in lines, (
        "config/review.yaml would be committed to a public repository with the "
        "reader's brief and criteria in it")
    assert "config/*.yaml.tmp" in lines, (
        "configstore.save's temporary copy, brief included, would be committable "
        "after a crash between the write and the rename")


# Saving a view does not import the review package --------------------------------

_PROBE = """
import sys
import vedetta
from vedetta import configstore
configstore.validate("settings", "saved_views:\\n  - {name: mine, query: 'q=engineer'}\\n")
print("FILE", vedetta.__file__)
print("AFTER_SETTINGS", "vedetta.review" in sys.modules)
configstore.validate("review", "enabled: false\\n")
print("AFTER_REVIEW", "vedetta.review" in sys.modules)
"""


def test_saving_a_saved_view_does_not_import_the_review_package():
    """The configuration editor's half of G10. In a fresh interpreter, because this
    process has imported vedetta.review already. The second probe is the control:
    validating the review file does load the package, so the first answer is not a
    probe that can only say no."""
    env = dict(os.environ, PYTHONPATH=ROOT)
    result = subprocess.run([sys.executable, "-B", "-c", _PROBE], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    lines = dict(line.split(" ", 1) for line in result.stdout.splitlines())
    assert os.path.normcase(lines["FILE"]).startswith(os.path.normcase(ROOT)), (
        f"measured {lines['FILE']}, not this checkout")
    assert lines["AFTER_SETTINGS"] == "False", (
        "validating settings.yaml imported vedetta.review")
    assert lines["AFTER_REVIEW"] == "True"


# Recommend-at, dialect and hosted https ------------------------------------------

@pytest.mark.parametrize("value", [-1, 101])
def test_recommend_at_outside_0_to_100_is_refused(value):
    doc = _example()
    doc["recommend_at"] = value
    assert _mentioning(settings.problems(doc), "'recommend_at'")


@pytest.mark.parametrize("value", [0, 100, 59.5])
def test_recommend_at_inside_0_to_100_is_accepted(value):
    doc = _example()
    doc["recommend_at"] = value
    assert settings.problems(doc) == []


def test_an_unknown_dialect_is_refused():
    doc = _example()
    doc["provider"]["dialect"] = "gemini"
    assert _mentioning(settings.problems(doc), "'provider.dialect'")


def test_hosted_needs_https():
    doc = _enabled()
    doc["provider"]["hosted"] = True
    doc["provider"]["url"] = "http://model.invalid"
    found = _mentioning(settings.problems(doc), "https")
    assert found and "'provider.hosted'" in found[0]
    doc["provider"]["url"] = "https://model.invalid"
    assert settings.problems(doc) == []


# Criteria ids and self-referencing documents -------------------------------------

def test_two_criteria_whose_ids_differ_only_in_case_are_refused():
    doc = _example()
    doc["criteria"] = [{"id": "work", "weight": 1, "ask": "a?"},
                       {"id": "WORK", "weight": 1, "ask": "b?"}]
    found = _mentioning(settings.problems(doc), "same id")
    assert found and "'WORK'" in found[0] and "'work'" in found[0]


@pytest.mark.parametrize("field, value, kind", [
    ("id", 2, "number"), ("id", 2024, "number"), ("id", False, "true/false value"),
    ("ask", 42, "number")])
def test_an_id_or_ask_that_is_not_text_is_told_so_not_that_it_is_missing(
        field, value, kind):
    """The reader can see `id: 2024` in front of them; "has no 'id'" would be false."""
    doc = _example()
    criterion = {"id": "work", "weight": 1, "ask": "Is it the work?"}
    criterion[field] = value
    doc["criteria"] = [criterion]
    found = settings.problems(doc)
    told = _mentioning(found, f"'{field}' must be text")
    assert told, found
    assert kind in told[0]
    assert not _mentioning(found, f"has no '{field}'"), found


def test_a_document_that_contains_itself_is_reported_by_load_not_raised(tmp_path):
    """`a: &x [*x]` is valid YAML that cannot be walked. The worker calls `load` every
    cycle, and `load` promises never to raise."""
    (tmp_path / "review.yaml").write_text("a: &x [*x]\n", encoding="utf-8")
    loaded = settings.load(tmp_path)
    assert loaded.problems and "could not be checked" in loaded.problems[0]
    assert loaded.enabled is False


# ---------------------------------------------------------------------------------

# Missing dialect, reserved extra keys, reply cap, malformed documents ------------
#
# **The three configurations that saved with nothing to say and then failed on every
# request.** Each was measured before the check existed: `settings.problems` returned
# an empty list, the editor showed a green tick, and `providers.send` answered
# `misconfigured` to every request built from the document - a feature configured,
# saved, reported healthy and never working, which is the worst failure shape this
# feature has met. So each test below asserts the **behaviour** first - that the document
# is refused and that `load` therefore reports it disabled - and only then that the
# message tells the reader what to change. A message is worth nothing if the document
# it describes is still accepted.

def _saved(tmp_path, doc) -> settings.Loaded:
    """The document written as the reader would save it and read back as the worker
    reads it, because `Loaded.enabled` is the consequence that matters."""
    (tmp_path / "review.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    return settings.load(tmp_path)


def test_an_enabled_file_with_no_dialect_line_at_all_is_refused(tmp_path):
    """There is a `DEFAULT_DIALECT` and `providers.send` does not apply it: an absent
    `dialect` is refused there on every request, not read as ollama. Measured before
    this check: zero problems, and `misconfigured` from every request."""
    doc = _enabled()
    del doc["provider"]["dialect"]
    loaded = _saved(tmp_path, doc)
    assert loaded.problems, "an enabled file with no provider.dialect was accepted"
    assert loaded.enabled is False
    found = _mentioning(list(loaded.problems), "'provider.dialect'")
    assert found, loaded.problems
    for name in settings._DIALECTS:
        assert name in found[0], f"the message does not name {name}"


def test_the_missing_dialect_is_fine_while_the_review_is_off(tmp_path):
    """The control for the test above, and the rule the shipped example rests on: a
    half-written disabled file must still save."""
    doc = _enabled()
    del doc["provider"]["dialect"]
    doc["enabled"] = False
    assert settings.problems(doc) == []
    assert _saved(tmp_path, doc).problems == ()


@pytest.mark.parametrize("value", ["something", None], ids=["set", "null"])
@pytest.mark.parametrize("name", list(settings._EXTRA_RESERVED))
def test_a_reserved_key_under_extra_is_refused_before_it_is_ever_sent(
        tmp_path, name, value):
    """`null` too: removing one of the four is as much a rewrite of the request as
    replacing it, and `providers` refuses both."""
    doc = _enabled()
    doc["provider"]["extra"] = {name: value}
    loaded = _saved(tmp_path, doc)
    assert loaded.problems, f"provider.extra with {name!r} in it was accepted"
    assert loaded.enabled is False
    found = _mentioning(list(loaded.problems), "'provider.extra'")
    assert found, loaded.problems
    assert name in found[0]
    assert "Remove it from 'extra'" in found[0], "the message must say what to change"


# `vedetta.review.providers` is not in this tree yet. Strict, and only for a failed
# import: any other failure is a failure, and the day the module arrives these pass,
# which a strict xfail reports as a failure until this mark is removed.
_NEEDS_PROVIDERS = pytest.mark.xfail(
    strict=True, raises=ImportError,
    reason="vedetta.review.providers is not in this tree yet")


@_NEEDS_PROVIDERS
def test_the_four_reserved_names_are_the_ones_the_client_itself_refuses():
    """Duplicated by value so that this module needs no `httpx`; this is what keeps
    the two tuples from drifting into disagreement about what is usable."""
    from vedetta.review import providers
    assert settings._EXTRA_RESERVED == providers._EXTRA_RESERVED


def test_a_free_form_extra_key_is_still_accepted():
    """The control: the refusal above is the four names, not a check of `extra`."""
    doc = _enabled()
    doc["provider"]["extra"] = {"keep_alive": "10m", "format": "json",
                                "options": {"num_predict": 900, "temperature": 0}}
    assert settings.problems(doc) == []


@pytest.mark.parametrize("dialect, output, extra, where", [
    ("ollama", 4000, {}, "provider.max_output_tokens"),
    ("ollama", 900, {"options": {"num_predict": 4000}},
     "options.num_predict under provider.extra"),
    ("openai", 900, {"max_tokens": 4000}, "max_tokens under provider.extra"),
    ("anthropic", 900, {"max_completion_tokens": 4000},
     "max_completion_tokens under provider.extra"),
], ids=["configured", "ollama-extra", "openai-extra", "anthropic-extra"])
def test_an_answer_the_reply_cap_could_not_hold_is_refused(
        tmp_path, dialect, output, extra, where):
    """All four routes to the limit, including the plain `provider.max_output_tokens`
    - which is as silent as the two in `extra` and was measured so."""
    doc = _enabled()
    doc["provider"]["dialect"] = dialect
    doc["provider"]["max_output_tokens"] = output
    doc["provider"]["extra"] = extra
    # Room enough that the context budget has nothing to say: this refusal must be
    # the reply cap's, and the assertion on the count below is what proves it.
    doc["provider"]["context_tokens"] = 65536
    loaded = _saved(tmp_path, doc)
    assert loaded.problems, f"an output limit of 4000 ({where}) was accepted"
    assert loaded.enabled is False
    assert len(loaded.problems) == 1, loaded.problems
    message = loaded.problems[0]
    assert where in message, message
    assert "4000" in message
    assert str(settings.MAX_OUTPUT_TOKENS) in message, "the message must say the bar"


def test_the_reply_cap_boundary_is_exact_and_no_limit_at_all_is_honoured():
    doc = _enabled()
    doc["provider"]["context_tokens"] = 65536
    doc["provider"]["max_output_tokens"] = settings.MAX_OUTPUT_TOKENS
    assert settings.problems(doc) == []
    doc["provider"]["max_output_tokens"] = settings.MAX_OUTPUT_TOKENS + 1
    assert _mentioning(settings.problems(doc), "could not be read back")
    # `extra: {options: null}` removes our limit and leaves the server's own default
    # to decide. `providers` lets that through on purpose and the byte cap detects it;
    # refusing it here would make the two disagree about what is usable.
    doc["provider"]["max_output_tokens"] = 900
    doc["provider"]["extra"] = {"options": None}
    assert settings.problems(doc) == []


@_NEEDS_PROVIDERS
def test_the_bar_and_the_reading_are_both_the_client_s_own():
    """**The whole point of this test is that neither number is copied from
    `settings`.** The bar is recomputed from the client's two constants, and the
    reading is compared against the client's own function over the body it would
    really send - so raising the reply cap, or changing where a limit is read from,
    goes red here instead of leaving a configuration refused that the client accepts.
    """
    from vedetta.review import providers
    assert settings.MAX_OUTPUT_TOKENS == int(
        (providers.MAX_REPLY_BYTES - providers._ENVELOPE_BYTES)
        / providers._CHARS_PER_TOKEN)

    context, output, ids = 8192, 900, ("work",)
    for dialect in settings._DIALECTS:
        for extra in ({}, {"options": {"num_predict": 1200}}, {"options": None},
                      {"options": {"temperature": 0.2}}, {"options": 7},
                      {"max_tokens": 1500}, {"max_tokens": None},
                      {"max_completion_tokens": 1800},
                      {"max_tokens": 1500, "max_completion_tokens": 1800},
                      {"max_tokens": 1800, "max_completion_tokens": 1500},
                      {"max_tokens": "big"}, {"num_predict": 1200}):
            body = providers._merge_extra(
                providers._request_body(dialect, "a-model", "system", "user",
                                        context, output, ids),
                extra, dialect, context)
            theirs, _where = providers._sent_output_limit(dialect, body)
            ours, _mine = settings._output_limit(
                {"dialect": dialect, "max_output_tokens": output, "extra": extra},
                dialect)
            assert ours == theirs, (
                f"{dialect} with extra {extra!r}: this file reads {ours!r} and the "
                f"client reads {theirs!r} off the body it would send")


# ---------------------------------------------------------------------------------

@pytest.mark.parametrize("doc", [
    "just text",
    ["a", "list"],
    {"provider": "text", "limits": [1, 2], "criteria": "text"},
    {"enabled": True, "provider": {"url": 5, "model": ["x"], "context_tokens": "big"},
     "criteria": ["text", {"id": ["x"], "weight": {"a": 1}, "must": "yes"}]},
], ids=["string", "list", "wrong-shapes", "wrong-types-enabled"])
def test_a_badly_shaped_document_is_reported_never_raised(doc):
    """problems() serves the worker too, which must say why it is idle, not crash."""
    found = settings.problems(doc)
    assert found and all(isinstance(message, str) for message in found)


@pytest.mark.parametrize("path", ["provider.context_tokens", "provider.max_output_tokens",
                                  "provider.timeout_seconds", "limits.daily",
                                  "limits.max_advert_chars"])
@pytest.mark.parametrize("value", [0, -1, "40", 1.5, True])
def test_a_limit_that_is_not_a_positive_whole_number_is_refused(path, value):
    doc = _enabled()
    group, key = path.split(".")
    doc[group][key] = value
    found = _mentioning(settings.problems(doc), f"'{path}'")
    assert found and "whole number greater than 0" in found[0], settings.problems(doc)
    if path == "limits.daily":
        assert "by itself" in found[0] and "postings may be reviewed" not in found[0]
