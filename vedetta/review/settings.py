"""`config/review.yaml`: read once, checked once, for the editor and the worker alike.

This file is deliberately **not** loaded by `config.load`. That function parses four
files with no error handling, so a fifth there would let a malformed AI configuration
kill the daily run. The review package reads it itself, here, and reports a broken file
instead of raising.

`problems(doc)` is the single statement of what makes the file usable. The interface
calls it through `configstore.validate` before a save; the worker calls it through
`load` before every cycle. One function, so the two can never disagree about
whether a file is safe.

The example ships empty and disabled and refuses to be enabled half-written: an empty
disabled file must validate, and an enabled one must say how to talk to the server,
where to send a request, which model to ask, how much context it is run with, whether
it is local or hosted, what the reader is looking for, and at least one thing to mark.

**And it refuses three things that used to save with nothing said and then fail on
every single request** (each measured before and after): an enabled document
with no `provider.dialect` line, a `provider.extra` carrying one of the four keys that
are the request rather than parameters of it, and an answer limit above what the
bounded reply can hold. Configured, saved, reported healthy, never works is the worst
failure shape this feature can have, and all three had it.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml

INSTRUCTIONS_BUDGET_CHARS: int = 1500
"""The declared allowance, in characters, for everything a request carries that the
reader did not write.

The context-budget check counts three things exactly: the brief, each criterion's id
and ask, and the advert text up to `limits.max_advert_chars`. Everything else a request
sends must fit inside this number: the fixed instructions, the framing around each
criterion (which grows with the number of criteria), and the reference line - and
nothing else.

**And it fits up to 33 criteria, not for ever.** Measured through `review/prompt.py`:
1,337 characters with one criterion, 1,362 with six, 1,497 with 33 and 1,502 with 34,
the per-criterion framing costing 5 each. Past 33 the allowance is short, and by
more the further you go: 2 characters at 34 criteria, 82 at 50, 332 at 100. Nothing
here undercounts a request that would not fit even so, because the estimate is
pessimistic at three characters a token and that covers the shortfall to the order
of eight hundred criteria; but a reader who writes a thirty-fourth has left what this
number promises, and the figure above is the one to raise. This check does not count
the framing per criterion, which is why the number is declared here rather than
computed.

**The title and the location are inside `max_advert_chars`, and are not counted
here.** That is `prompt.advert_block`'s choice: it cuts the whole block - title,
location and text together - so a long location eats into the advert, which the page
reports, rather than growing a request nobody measured. One measurement closes the
other road: on the coherent copy the longest location is 2,691 characters, which
counted against this allowance would blow it on its own, silently, for a single
posting. And it costs nothing: of 18,295 blocks only 10 pass 16,000
characters, every one of those on its stored text alone, so no posting is cut by its
title and location.

The test that holds this honest is in `tests/test_review_prompt.py`, "everything but
the reader's own words fits the declared allowance": it measures a real request with
six criteria rather than one, because the per-criterion framing grows with their
number. Without it the estimate is not guaranteed to err high, and a budget check that
undercounts accepts a configuration whose requests do not fit. If what is sent grows
past this number, raise the number in the same change.
"""

# Pessimistic on purpose. English prose runs nearer four characters a token; counting
# three means the estimate errs high. An estimate that errs low means a request that
# does not fit is accepted, and a server given such a request may cut part of it
# without saying so - the exact failure this check exists to prevent.
_CHARS_PER_TOKEN = 3.0

_DIALECTS = ("ollama", "openai", "anthropic")

# The four keys `provider.extra` may not carry, whether set to a value or to null.
# Duplicated BY VALUE from `providers._EXTRA_RESERVED`, which is private, and for the
# reason stated there: this module must stay importable without `httpx`, because the
# interface validates a saved file through it. A test in
# tests/test_review_settings.py compares the two tuples, so a key added on one side
# and not the other goes red.
#
# They are refused here, at save time, because `providers.send` refuses them at send
# time on every request: they are not parameters of the request but the request
# itself - `messages` and `system` carry the brief, the criteria and the advert,
# `model` is what the stored row and the request hash name, and `stream` decides
# whether the reply is one JSON object or a stream of them. The three previews of a
# request are built from `prompt.build`, which knows nothing about `extra`, so a
# configuration that replaced one of these would make all three previews untrue.
_EXTRA_RESERVED = ("messages", "system", "model", "stream")

# The longest answer a request may allow, in tokens. **This is a result, not a second
# piece of arithmetic**, and that is deliberate: `providers.send` refuses a request
# whose longest allowed answer could not fit under its own reply cap - `MAX_REPLY_BYTES`
# less `_ENVELOPE_BYTES`, at the same three characters a token this file already counts
# with - and that division is written there, once, at the place the bytes are really
# read back. Two copies of one number is the defect this feature has met most often, so
# only the result is carried here, and a test in tests/test_review_settings.py
# recomputes it from `providers`' own two constants and compares. Raising the cap there
# without raising this leaves a configuration refused that the client would accept; the
# test is what makes that red instead of quiet.
MAX_OUTPUT_TOKENS: int = 2560

# This program's own policy when a key is left out. Public so that the verdict, the
# providers and the worker read these constants instead of writing
# their own; a test pins every one of them to the value the shipped example shows the
# reader. A default dialect is acceptable because a wrong one fails loudly: the server
# does not understand the request and nothing is reviewed.
#
# **But an ABSENT dialect is no longer defaulted to it once the review is enabled**, and
# that is a correction rather than a change of policy. `providers.send` applies
# no default of its own and refuses a request with no dialect outright - it says so in
# its own comment, and it leaves the disagreement to be reported rather than decided.
# Decided here: an enabled file must write the key. The permissive reading was silent,
# which is the one thing it may not be.
DEFAULT_DIALECT: str = "ollama"
DEFAULT_MAX_OUTPUT_TOKENS: int = 900
DEFAULT_TIMEOUT_SECONDS: int = 600
DEFAULT_DAILY: int = 40
DEFAULT_MAX_ADVERT_CHARS: int = 16000
DEFAULT_RECOMMEND_AT: int = 60

# There is deliberately NO default for `provider.context_tokens`, and the example ships
# it commented out. It is not this program's policy: it must match the model and the
# machine it runs on (for the ollama dialect it is also sent, as options.num_ctx, so it
# sets the context as well as describing it), and it is the number that decides whether
# a request fits. Once the review is enabled it must be written.

# Key names that are credentials, compared after removing `_` and `-` and folding case.
# EXACT names only: a substring match would refuse `max_tokens` or `budget_tokens`,
# which are legitimate request parameters under `provider.extra`.
# Not bare `key`: the walk descends into nested structures, and a JSON schema with a
# property called `key` is a realistic `extra` payload. `xapikey` is Anthropic's own
# key header, `x-api-key`.
_CREDENTIAL_NAMES = frozenset({
    "apikey", "authorization", "auth", "token", "accesstoken", "bearer", "secret",
    "password", "xapikey", "apitoken", "authorizationtoken", "accesskey", "secretkey",
    "apisecret",
})

_WHERE_THE_KEY_GOES = (
    "Put the key in the environment variable VEDETTA_AI_API_KEY, or in an owner-only "
    "file named by VEDETTA_AI_API_KEY_FILE, and set VEDETTA_AI_API_HOST to the host of "
    "provider.url so that editing the address here can never send the key anywhere "
    "else.")


@dataclass(frozen=True)
class Loaded:
    """What `load` found.

    `path` is the file that was read, None when there is no `review.yaml`. `exists` is
    True exactly when `review.yaml` exists; the example beside it is never read.
    `doc` is always a mapping: the parsed file whenever it parses as a mapping, problems
    or not, and empty when the file is absent, unreadable, not valid YAML, not a mapping
    at the top level, or could not be checked. `enabled` is False whenever `problems`
    is non-empty: a broken file never enables anything.
    """
    path: Path | None
    exists: bool
    doc: dict
    problems: tuple[str, ...]
    enabled: bool


def load(config_dir) -> Loaded:
    """Read `review.yaml`, or report that there is none. Never raises.

    **Never the example.** With no `review.yaml` the review is off, whatever the example
    beside it says (ADR-0018 A7): `review.example.yaml` is not read in its place.

    An unreadable file or invalid YAML is reported in `problems`, not raised: the daily
    run must complete when this file is broken, and the worker must say why it is idle
    rather than die.
    """
    config_dir = Path(config_dir)
    real = config_dir / "review.yaml"
    if real.exists():
        path, exists = real, True
    else:
        return Loaded(path=None, exists=False, doc={}, problems=(), enabled=False)

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return _broken(path, exists,
                       f"{path.name} could not be read ({exc}). Nothing is reviewed "
                       f"until it can be; the rest of the program is unaffected.")
    try:
        parsed = yaml.safe_load(text)
    except Exception as exc:  # any failure to parse is a broken file, never a crash
        return _broken(path, exists,
                       f"{path.name} is not valid YAML, so nothing in it can be read: "
                       f"{exc}. Nothing is reviewed until it parses; the rest of the "
                       f"program is unaffected.")

    try:
        found = tuple(problems(parsed))
    except Exception as exc:  # never raises: see the docstring of `problems`
        return _broken(path, exists,
                       f"{path.name} parses, but its contents could not be checked "
                       f"({type(exc).__name__}: {exc}). A YAML anchor that contains "
                       f"itself (&x ... *x) is one way to get here. Nothing is "
                       f"reviewed until the file can be checked; the rest of the "
                       f"program is unaffected.")
    doc = parsed if isinstance(parsed, dict) else {}
    enabled = not found and doc.get("enabled") is True
    return Loaded(path=path, exists=exists, doc=doc, problems=found, enabled=enabled)


def _broken(path: Path, exists: bool, message: str) -> Loaded:
    return Loaded(path=path, exists=exists, doc={}, problems=(message,), enabled=False)


# --------------------------------------------------------------------------- checks

def problems(doc) -> list[str]:
    """Every reason this document could not be used, in a stable order.

    An empty list means usable. Each entry is a complete sentence for a reader editing
    the file in a browser: what is wrong, what the key means, what to do. A badly
    shaped document - a string where a mapping belongs - is one more entry in the list,
    not an exception.

    One exception, stated so nobody relies on more: a document that contains itself
    (`a: &x [*x]` is valid YAML) raises RecursionError while it is walked. `load`
    catches that and reports the file as broken, so the worker never sees it;
    `configstore.validate` raises it as every configuration file already does there.
    """
    if doc is None:
        doc = {}
    if not isinstance(doc, dict):
        return [f"The review file must be made of 'key: value' lines at the top "
                f"level, like the example; this one is a {_kind(doc)}. Start again "
                f"from config/review.example.yaml."]

    out: list[str] = []

    # First, because it is the one mistake that leaks something, and it must be
    # refused whether or not the review is enabled - the worker reads this file too.
    _refuse_credentials(doc, "", out)
    _refuse_credential_in_url(doc, out)

    provider = _mapping(doc, "provider", "provider", out)
    limits = _mapping(doc, "limits", "limits", out)

    _boolean(doc, "enabled", "enabled",
             "It switches the whole review on or off.", out)
    _boolean(provider, "hosted", "provider.hosted",
             "It says whether the model runs on your own network (false) or is a "
             "service on the internet (true).", out)

    dialect = provider.get("dialect")
    if "dialect" in provider and dialect not in _DIALECTS:
        out.append(
            f"'provider.dialect' is {dialect!r}, which is not a way this program knows "
            f"how to talk to a model. It must be one of: {', '.join(_DIALECTS)} - "
            f"ollama for an Ollama server, openai for OpenAI or any server that copies "
            f"its interface, anthropic for Anthropic.")

    for key, meaning in (
            ("context_tokens", "how much text, in tokens, the model is run with room "
                               "for - question and answer together"),
            ("max_output_tokens", "how many tokens the answer is allowed"),
            ("timeout_seconds", "how long one review may take before it is given up")):
        _positive_whole(provider, key, f"provider.{key}", meaning, out)
    for key, meaning in (
            ("daily", "how many reviews the program may send to the model by itself "
                      "in one day"),
            ("max_advert_chars", "how many characters of an advert are sent before it "
                                 "is cut, and the page says so")):
        _positive_whole(limits, key, f"limits.{key}", meaning, out)

    extra = provider.get("extra")
    if extra is not None and not isinstance(extra, dict):
        out.append(
            f"'provider.extra' must be a set of 'key: value' lines that are added to "
            f"every request, or {{}} for none; it is a {_kind(extra)}. A key set to "
            f"null there removes that parameter from the request.")
    elif isinstance(extra, dict):
        # Refused whether or not the review is enabled, like the credential rule
        # above and unlike the context budget below: no dialect, no context and no
        # model makes one of these four right, so a file holding one is a file whose
        # every request would be refused the moment it is switched on. Measured
        # before this check existed: a document with `extra: {stream: false}` and
        # nothing else wrong returned no problems at all, and `providers.send`
        # answered `misconfigured` to every request made from it.
        reserved = [name for name in _EXTRA_RESERVED if name in extra]
        if reserved:
            out.append(
                f"'provider.extra' sets {', '.join(reserved)}, which is not a "
                f"parameter of the request but the request itself, so every request "
                f"would be refused before anything was sent. Those four - "
                f"{', '.join(_EXTRA_RESERVED)} - are built from the fixed "
                f"instructions, your brief and criteria, and the advert: that is what "
                f"the preview of a request shows you and what a stored review says was "
                f"sent, and replacing one here would make all of those untrue. Remove "
                f"it from 'extra'; setting it to null is refused too. Every other key, "
                f"'options' and 'format' included, is sent exactly as written.")

    recommend_at = doc.get("recommend_at")
    if "recommend_at" in doc and not (_is_number(recommend_at)
                                      and 0 <= recommend_at <= 100):
        out.append(
            f"'recommend_at' must be a number from 0 to 100; it is "
            f"{recommend_at!r}. It is the bar a posting is held to: a posting "
            f"with a checked 'not met' is not recommended when even its best case "
            f"falls below this number.")

    brief = doc.get("brief")
    if brief is not None and not isinstance(brief, str):
        out.append(
            f"'brief' must be text - the work you are looking for, in your own words; "
            f"it is a {_kind(brief)}. Put it in quotes, or use '|' and indented lines "
            f"for several paragraphs.")

    criteria = _criteria(doc, out)

    if doc.get("enabled") is True:
        _enabled_problems(doc, provider, limits, criteria, out)
    return out


def _enabled_problems(doc: dict, provider: dict, limits: dict,
                      criteria: list[dict], out: list[str]) -> None:
    """The checks that only apply once the review is switched on.

    Only then, because the shipped example is empty and disabled, and an empty
    disabled file must validate.
    """
    lead = "The review is enabled, but"

    url = provider.get("url")
    parts = None
    if url is not None and not isinstance(url, str):
        out.append(
            f"{lead} 'provider.url' must be text, the address of the model's server; "
            f"it is a {_kind(url)}. Put it in quotes, starting with http:// or "
            f"https://.")
    elif not isinstance(url, str) or not url.strip():
        out.append(
            f"{lead} 'provider.url' is empty, so there is nowhere to send a review. "
            f"Write the address of the model's server, starting with http:// or "
            f"https://. Inside a container, localhost is the container itself, not the "
            f"machine it runs on.")
    else:
        try:
            parts = urlsplit(url.strip())
            host = parts.hostname
        except ValueError:
            parts, host = None, None
        if parts is None or parts.scheme not in ("http", "https") or not host:
            parts = None
            out.append(
                f"{lead} 'provider.url' is not an http:// or https:// address with a "
                f"host name in it (it is not repeated here, in case it carries a "
                f"password). Write the full address of "
                f"the model's server, for example https://name-of-the-server/.")

    if "dialect" not in provider:
        # **There is a `DEFAULT_DIALECT`, and `providers.send` does not apply it.**
        # That disagreement was recorded in `providers.send` rather than decided
        # there; it is decided here, in favour of the stricter side, because the
        # permissive side is silent: measured, an enabled document with no `dialect`
        # key returned zero problems, saved with nothing to say, and then every
        # request was refused with `misconfigured` - a feature configured, reported
        # healthy and never working. The default stays for the shipped example and
        # for the readers of the constant; once the review is enabled the key must be
        # written, so that what the file says is what is sent.
        out.append(
            f"{lead} 'provider.dialect' is missing, and once the review is enabled it "
            f"is not filled in for you: it is how this program talks to the server, "
            f"and a request built for the wrong kind of server is refused rather than "
            f"guessed at. Write one of: {', '.join(_DIALECTS)} - ollama for an Ollama "
            f"server, openai for OpenAI or any server that copies its interface, "
            f"anthropic for Anthropic.")

    model = provider.get("model")
    if model is not None and not isinstance(model, str):
        out.append(
            f"{lead} 'provider.model' must be text, the name of the model as the "
            f"server knows it; it is a {_kind(model)}. Put it in quotes.")
    elif not isinstance(model, str) or not model.strip():
        out.append(
            f"{lead} 'provider.model' is empty. Write the name of the model exactly as "
            f"the server knows it; a server asked for a model it does not have answers "
            f"with an error, and nothing is reviewed.")

    if "context_tokens" not in provider:
        out.append(
            f"{lead} 'provider.context_tokens' is missing. Once the review is enabled "
            f"it has no default, because it is the number that decides whether a "
            f"request fits. A request that does not fit is not handled the same way "
            f"everywhere: some servers refuse it, and some cut part of it without "
            f"saying so, which is why the size is checked here before anything is "
            f"sent. Write the context the model is really run with - for the ollama "
            f"dialect this number is also sent to the server, so it must be one the "
            f"model and the machine can hold. Look it up; do not guess.")

    if "hosted" not in provider:
        out.append(
            f"{lead} 'provider.hosted' is missing. Once the review is enabled it "
            f"has no default, because it decides where your brief and the adverts "
            f"may go: false means a model on your own network, and nothing is sent "
            f"unless the address is not on the public internet; true means a service "
            f"on the internet, which must be reached over https. Write one or the "
            f"other.")
    elif (provider.get("hosted") is True and parts is not None
          and parts.scheme != "https"):
        out.append(
            f"{lead} 'provider.hosted' is true and 'provider.url' starts with "
            f"{parts.scheme}://, which would send your brief and every advert across "
            f"the internet unencrypted. Use the https:// address of the service.")

    brief = doc.get("brief")
    if brief is None or (isinstance(brief, str) and not brief.strip()):
        out.append(
            f"{lead} 'brief' is empty. The brief is the work you are looking for, in "
            f"your own words; the model reads every criterion in its light, and "
            f"without it the marks mean nothing. Write it before enabling the review.")

    raw_criteria = doc.get("criteria")
    if raw_criteria is None or (isinstance(raw_criteria, list) and not raw_criteria):
        out.append(
            f"{lead} 'criteria' is empty, so there would be nothing to mark and no "
            f"score. Add at least one criterion - the commented lines above 'criteria' "
            f"in the example show the shape.")

    _reply_cap(provider, out)
    _budget(doc, provider, limits, criteria, out)


def _reply_cap(provider: dict, out: list[str]) -> None:
    """Refuse an output limit whose answer could not fit in the reply this program
    reads back.

    The mirror image of `_budget`: that one refuses a request too big to send, this
    one a request whose **answer** is too big to read. `providers.send` refuses it
    too, off the body after `provider.extra` has been merged into it, and that
    refusal is the one that actually protects the interface - but it arrives one
    request at a time, with nothing said when the file was saved. Measured before
    this check existed: `extra: {max_tokens: 4000}`, `extra: {options: {num_predict:
    4000}}` and a plain `provider.max_output_tokens: 4000` each returned zero
    problems here and `misconfigured` from every request.

    **Only once the review is enabled**, unlike the reserved keys above, because the
    number this reads depends on the dialect: the ollama dialect carries its limit in
    `options.num_predict` and the other two in `max_tokens`, so a document with no
    dialect yet has no answer to the question. The enabled path is where the dialect
    is guaranteed to be written (above) and a request is actually sent.
    """
    dialect = provider.get("dialect")
    if dialect not in _DIALECTS:
        return  # already reported: missing, or not one this program knows
    limit, where = _output_limit(provider, dialect)
    if limit is None or limit <= MAX_OUTPUT_TOKENS:
        # None means the request as written carries no limit at all - `extra:
        # {options: null}` or `extra: {max_tokens: null}` removes ours. `providers`
        # lets that through on purpose, the server's own default then decides, and
        # the byte cap detects an answer that runs past it. Honoured identically here
        # rather than refused, so the two never disagree about what is usable.
        return
    out.append(
        f"The review is enabled, but the longest answer a request would allow is "
        f"{limit} tokens ({where}), and an answer that long could not be read back: "
        f"the program reads a bounded reply, and the bound leaves room for "
        f"{MAX_OUTPUT_TOKENS} tokens at three characters a token. Every request would "
        f"be refused before anything was sent. Lower it to {MAX_OUTPUT_TOKENS} or "
        f"less. The bound is not a guess about the model: it is what keeps a broken or "
        f"hostile server from stalling the interface with a reply nobody can parse in "
        f"reasonable time.")


def _output_limit(provider: dict, dialect: str):
    """`(tokens, where)` - the longest answer this configuration's request allows.

    **A mirror of `providers._sent_output_limit` read off the merged body, and a
    mirror on purpose rather than a second opinion.** `providers` builds the body, puts
    our `max_output_tokens` where the dialect wants it, merges `provider.extra` over
    the top level - a `null` removing a key, a mapping replacing one whole - and then
    reads the limit back off what it is about to send. This function has no body to
    read, so it follows the same three rules on the configuration itself:

    * ollama carries the limit in `options.num_predict`, and `extra: {options: ...}`
      replaces that whole mapping, so a merged `options` with no `num_predict` in it
      leaves the request with no limit at all;
    * openai and anthropic carry it in `max_tokens`, and `max_completion_tokens` is
      read beside it because a server that honours the newer name would;
    * where two could carry it, the largest wins - the question is how long an answer
      could come back, not which key we would have preferred.

    What keeps the mirror honest is not this docstring: it is the test that builds the
    body with `providers`' own two functions and compares the two answers over a table
    of configurations, so a change to either reading goes red.
    """
    extra = provider.get("extra")
    extra = extra if isinstance(extra, dict) else {}
    ours = _value_or_default(provider, "max_output_tokens",
                             DEFAULT_MAX_OUTPUT_TOKENS)
    if dialect == "ollama":
        if "options" in extra:
            options = extra["options"]
            if not isinstance(options, dict):
                return None, ""
            found = options.get("num_predict")
            if not (_is_int(found) and found > 0):
                return None, ""
            return found, "options.num_predict under provider.extra"
        return ours, "provider.max_output_tokens"
    best, where = None, ""
    for value, place in (
            (extra["max_tokens"] if "max_tokens" in extra else ours,
             "max_tokens under provider.extra" if "max_tokens" in extra
             else "provider.max_output_tokens"),
            (extra.get("max_completion_tokens"),
             "max_completion_tokens under provider.extra")):
        if _is_int(value) and value > 0 and (best is None or value > best):
            best, where = value, place
    return best, where


def _budget(doc: dict, provider: dict, limits: dict, criteria: list[dict],
            out: list[str]) -> None:
    """Layer 1 of truncation: refuse a configuration whose requests cannot fit.

    A request that does not fit is not handled the same way everywhere: some servers
    refuse it, and some cut part of it without saying so. Which part, for Ollama, is
    unverified; to be measured against a real model. So the estimate is pessimistic
    and the refusal happens here, before anything is sent.

    **The answer it counts is the limit the request really carries, not
    `provider.max_output_tokens`.** Those are two different numbers: `provider.extra`
    can raise the effective limit, and `_reply_cap` caps it at
    `MAX_OUTPUT_TOKENS` (2,560) rather than at our default of 900 - so counting our
    own figure accepted a configuration that reserves up to 1,660 tokens of answer
    this check never counted, and whose requests therefore do not fit. This is the
    only layer of the truncation defence that *prevents* rather than detects, so an
    undercount here is the hole in it.

    Read through `_output_limit`, which is the existing mirror of
    `providers._sent_output_limit` that `_reply_cap` already uses, and deliberately
    not a third reading of the same question: there are two by design - `providers`
    off the body it is about to send, and that mirror off the configuration - and a
    third copy is the drift this feature has met more often than any other defect.
    """
    if "context_tokens" not in provider:
        return  # already reported: once enabled it has no default
    context = provider["context_tokens"]
    context = context if _is_int(context) and context > 0 else None
    ours = _value_or_default(provider, "max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)
    advert = _value_or_default(limits, "max_advert_chars", DEFAULT_MAX_ADVERT_CHARS)
    if context is None or ours is None or advert is None:
        return  # already reported as not a positive whole number
    dialect = provider.get("dialect")
    output, where = (_output_limit(provider, dialect) if dialect in _DIALECTS
                     else (None, ""))
    if output is None:
        # Two cases, and our own figure is the honest answer to both. Either the
        # dialect is missing or not one this program knows - already reported, and
        # without it there is no saying which key the limit would be written in - or
        # the request as written carries no limit at all (`extra: {options: null}`
        # removes ours), the server's own default then decides, and that is a number
        # nobody here has. Both counted exactly as this check counted before it read
        # the effective limit at all, so neither becomes a new refusal; `_reply_cap`
        # honours the second case the same way, and the byte cap is what detects an
        # answer that runs past it.
        output, where = ours, "provider.max_output_tokens"
    brief = doc.get("brief")
    readers_chars = len(brief) if isinstance(brief, str) else 0
    for criterion in criteria:
        for key in ("id", "ask"):
            if isinstance(criterion.get(key), str):
                readers_chars += len(criterion[key])
    estimate = math.ceil(
        (INSTRUCTIONS_BUDGET_CHARS + readers_chars + advert) / _CHARS_PER_TOKEN)
    if estimate + output > context:
        out.append(
            f"The review is enabled, but a request would not fit in the model's "
            f"context. Some servers refuse such a request and some cut part of it "
            f"without saying so: an estimated {estimate} tokens of question plus the "
            f"{output} tokens of answer this request allows ({where}) is "
            f"{estimate + output}, more than provider.context_tokens "
            f"({context}). The estimate counts {INSTRUCTIONS_BUDGET_CHARS} characters "
            f"for the fixed instructions, {readers_chars} for your brief and criteria, "
            f"and up to {advert} of advert, at three characters a token - pessimistic "
            f"on purpose. Lower limits.max_advert_chars, lower the answer limit "
            f"({where}), or raise provider.context_tokens to what the "
            f"model is really run with.")


def _criteria(doc: dict, out: list[str]) -> list[dict]:
    """Check every criterion; return the ones that are mappings, for the budget."""
    raw = doc.get("criteria")
    if raw is None:
        return []
    if not isinstance(raw, list):
        out.append(
            f"'criteria' must be a list, one criterion per line starting with '-'; it "
            f"is a {_kind(raw)}. The commented lines above 'criteria' in the example "
            f"show the shape.")
        return []
    kept: list[dict] = []
    seen: dict[str, str] = {}
    for index, criterion in enumerate(raw, 1):
        if not isinstance(criterion, dict):
            out.append(
                f"criterion {index} must be written as {{ id: ..., weight: ..., ask: "
                f"... }}; it is a {_kind(criterion)}.")
            continue
        kept.append(criterion)
        cid = criterion.get("id")
        if cid is not None and not isinstance(cid, str):
            where = f"criterion {index}"
            out.append(
                f"{where}: 'id' must be text; it is a {_kind(cid)} ({cid!r}). YAML "
                f"reads 2024 as a number and no as false. Put it in quotes"
                + (f", for example id: \"{cid}\"." if _is_number(cid) else "."))
        elif isinstance(cid, str) and cid.strip():
            where = f"criterion '{cid.strip()}'"
            folded = cid.strip().casefold()
            if folded in seen:
                out.append(
                    f"{where} has the same id as criterion '{seen[folded]}' (ids are "
                    f"compared ignoring case). Every mark is reported against its id, "
                    f"so two criteria sharing one could not be told apart. Rename one.")
            else:
                seen[folded] = cid.strip()
        else:
            where = f"criterion {index}"
            out.append(
                f"{where} has {'an empty' if isinstance(cid, str) else 'no'} 'id'. "
                f"The id is a short name the page shows beside "
                f"each mark, such as work or level. Give it one, different from the "
                f"others.")

        if "weight" not in criterion:
            out.append(
                f"{where} has no 'weight'. The weight is how much this criterion "
                f"counts in the score, and it must be a positive number, such as 1, "
                f"2 or 3.")
        elif not (_is_number(criterion["weight"]) and criterion["weight"] > 0):
            out.append(
                f"{where}: 'weight' must be a positive number, such as 1, 2 or 3, "
                f"written without quotes; it is {criterion['weight']!r}. Zero would "
                f"let the weights add up to nothing, so there would be no score to "
                f"compute; a negative weight would turn a criterion the advert never "
                f"mentions into a reason to turn the posting down.")

        if "must" in criterion and not isinstance(criterion["must"], bool):
            out.append(
                f"{where}: 'must' must be true or false; it is {criterion['must']!r}. "
                f"true means a checked 'not met' on this criterion is enough on its "
                f"own to make a posting not recommended.")

        ask = criterion.get("ask")
        if ask is not None and not isinstance(ask, str):
            out.append(
                f"{where}: 'ask' must be text, the question itself; it is a "
                f"{_kind(ask)} ({ask!r}). Put it in quotes.")
        elif not isinstance(ask, str) or not ask.strip():
            out.append(
                f"{where} has {'an empty' if isinstance(ask, str) else 'no'} 'ask'. "
                f"The ask is the question the model answers about "
                f"each advert, phrased so that 'met' is good for you - for example "
                f"\"Is it open to someone with my experience?\".")
    return kept


def _refuse_credentials(node, prefix: str, out: list[str]) -> None:
    """Refuse a credential anywhere in the document, `provider.extra` included.

    The point is not the spelling `api_key`: it is that no credential belongs in a file
    edited in a browser with no login in front of it. `extra` is merged into the
    request body verbatim, so `Authorization: Bearer ...` there would be a key in this
    file as surely as `api_key` is.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            folded = str(key).replace("_", "").replace("-", "").lower()
            if folded in _CREDENTIAL_NAMES:
                out.append(
                    f"'{path}' is the name of a credential - an API key, token, "
                    f"password or secret - and no credential belongs in this file. "
                    f"The interface edits this file in a browser, and the file is read "
                    f"by a process that has no authentication in front of it, so "
                    f"anyone who can open the page could read the key. Remove it from "
                    f"this file. " + _WHERE_THE_KEY_GOES)
            _refuse_credentials(value, path, out)
    elif isinstance(node, list):
        for item in node:
            _refuse_credentials(item, prefix + "[]", out)


def _refuse_credential_in_url(doc: dict, out: list[str]) -> None:
    """Refuse `provider.url` carrying a user name or password, enabled or not.

    `https://user:secret@host/` is a credential in a browser-edited file by another
    route. The message never repeats the address, so the secret is not echoed back
    into the page or a log.
    """
    provider = doc.get("provider")
    url = provider.get("url") if isinstance(provider, dict) else None
    if not isinstance(url, str):
        return
    try:
        parts = urlsplit(url.strip())
        has_credential = parts.username is not None or parts.password is not None
    except ValueError:
        has_credential = "@" in url
    if has_credential:
        out.append(
            "'provider.url' carries a user name or password before the host "
            "(user:password@host). That is a credential, and no credential belongs in "
            "this file: the interface edits it in a browser, and the file is read by a "
            "process that has no authentication in front of it. Remove it from the "
            "address. " + _WHERE_THE_KEY_GOES)


# ------------------------------------------------------------------------ helpers

def _mapping(doc: dict, key: str, path: str, out: list[str]) -> dict:
    value = doc.get(key)
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    out.append(
        f"'{path}' must be a group of indented 'key: value' lines, like the example; "
        f"it is a {_kind(value)}. Nothing under it can be read until it is.")
    return {}


def _boolean(node: dict, key: str, path: str, meaning: str, out: list[str]) -> None:
    if key in node and not isinstance(node[key], bool):
        out.append(f"'{path}' must be true or false; it is {node[key]!r}. {meaning}")


def _positive_whole(node: dict, key: str, path: str, meaning: str,
                    out: list[str]) -> None:
    if key in node and not (_is_int(node[key]) and node[key] > 0):
        out.append(
            f"'{path}' must be a whole number greater than 0, written without quotes; "
            f"it is {node[key]!r}. It is {meaning}.")


def _value_or_default(node: dict, key: str, default: int) -> int | None:
    """The configured number, the default when absent, None when it is unusable."""
    if key not in node:
        return default
    value = node[key]
    return value if _is_int(value) and value > 0 else None


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value) -> bool:
    """A finite int or float. Not a bool, which YAML would let through as 1."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _kind(value) -> str:
    if isinstance(value, dict):
        return "group of keys"
    if isinstance(value, list):
        return "list"
    if isinstance(value, str):
        return "piece of text"
    if isinstance(value, bool):
        return "true/false value"
    if isinstance(value, (int, float)):
        return "number"
    return type(value).__name__
