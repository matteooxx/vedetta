"""The cross-site request guard (ADR-0023): every POST of the interface carries the
session's form token, or it is refused before its route runs.

The interface has no login of its own, so without this a page on any other site the
reader has open could submit a form to it: overwrite a configuration file -
`settings.yaml` and its `database` path included - triage a posting, or queue the AI
review, with nothing on screen to say so.

What is measured here, and how:

* **Every POST rule is walked**, from `app.url_map` and not from a list written here,
  so a POST route added later is refused without a token on the day it is added.
* **Every POST form that renders carries the token**, read from the rendered pages
  with an HTML parser: a form without it is a button that would fail.
* **A refusal writes nothing**: configuration files, triage, saved views, postings and
  the AI review's queue are compared before and after, row by row.
* **The switch** - `interface.cross_site_guard` in settings.yaml - is read on every
  request, and a value that cannot be used enforces.

The pages are those of the AI review's own fixture (`tests/test_review_page.py`),
because that is the one configuration in the suite in which every POST form of the
interface renders: postings with triage, saved views, a retired review with its
Try again button, and the review's queue buttons.
"""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

import form_token
# The AI review page's fixture, reused rather than copied: see the docstring above.
from test_review_page import NOW, page  # noqa: F401  (a fixture, used by name)

from vedetta import config as config_mod
from vedetta import configstore
from vedetta import triage as triage_mod
from vedetta.review import store

FIELD = "form_token"

# The fixed words. Written out here, not imported, so a change of wording is a
# change to this file too.
REFUSED_HEADING = "Request refused"
REFUSED_SENTENCES = [
    "This form did not carry this session's token, so nothing was changed.",
    ("Reload the page and submit again. This happens once after the interface restarts "
     "without VEDETTA_SECRET_KEY set, or when a page was left open across a restart."),
    "To switch this check off without a deployment, write in settings.yaml:",
]
REFUSED_LINES = "interface:\n  cross_site_guard: off"
REPORT_FLASH = ("Cross-site guard, report mode: this request carried no valid form "
                "token and would have been refused.")
CONFIG_NOTICE = ("Nothing was saved: the form did not carry this session's token. "
                 "The text that was sent is shown below, read-only, and is not in the "
                 "form. If it is yours, copy it into the editor and save again.")
SENT_HEADING = "The text that was sent (not saved)"
LINE_REPORT = ("The cross-site request guard is in report mode: a request without the "
               "form token passes and is only reported (settings.yaml, "
               "interface.cross_site_guard).")
LINE_OFF = ("The cross-site request guard is switched off (settings.yaml, "
            "interface.cross_site_guard).")
LINE_UNUSABLE = ("The cross-site request guard setting could not be read or holds an "
                 "unknown value: the guard is enforcing.")
ALL_LINES = (LINE_REPORT, LINE_OFF, LINE_UNUSABLE)

# The pages a reader opens. `/health` answers 503 on an installation with nothing
# delivered yet, which is its own business and not a refusal.
GET_PAGES = ["/", "/postings", "/postings?scope=all", "/sources", "/insights",
             "/config/profile", "/config/rules", "/config/watchlist",
             "/config/settings", "/config/review", "/ai-review", "/health"]

# Values each POST rule's address needs, by argument name.
ARGUMENTS = {"posting_id": 1, "source_id": 1, "name": "settings"}

# The POST endpoints at the time of writing, the review blueprint's three included.
# The walk below must reach every one of them; it may find more.
KNOWN_POST_ENDPOINTS = {
    "triage", "sample", "config_edit", "run_now", "relabel_now", "save_view",
    "delete_view", "review_page.queue_older", "review_page.clear_queue",
    "review_page.retry",
}


# ---- reading pages -------------------------------------------------------------------

class Forms(HTMLParser):
    """Every form of a page: its method, its action and the inputs inside it."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms: list[dict] = []
        self._open: dict | None = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self._open = {"method": (attrs.get("method") or "get").lower(),
                          "action": attrs.get("action"), "class": attrs.get("class"),
                          "inputs": []}
            self.forms.append(self._open)
        elif tag == "input" and self._open is not None:
            self._open["inputs"].append(attrs)

    def handle_endtag(self, tag):
        if tag == "form":
            self._open = None


class Parsed(HTMLParser):
    """What a refused editor page is judged on, read with a parser rather than by
    substring: every form with every string inside it (text and attribute values),
    every textarea with the form it sits in, the script elements, the headings and
    the links."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms: list[dict] = []
        self.textareas: list[dict] = []
        self.scripts = 0
        self.headings: list[str] = []
        self.links: list[str] = []
        self._form: dict | None = None
        self._textarea: dict | None = None
        self._heading: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self._form is not None:
            self._form["strings"].extend(v for v in attrs.values() if v)
        if tag == "form":
            self._form = {"method": (attrs.get("method") or "get").lower(),
                          "action": attrs.get("action"), "inputs": [],
                          "textareas": [], "buttons": [],
                          "strings": [v for v in attrs.values() if v]}
            self.forms.append(self._form)
        elif tag == "input" and self._form is not None:
            self._form["inputs"].append(attrs)
        elif tag == "button" and self._form is not None:
            self._form["buttons"].append(attrs)
        elif tag == "textarea":
            self._textarea = {"attrs": attrs, "text": "",
                              "in_form": self._form is not None}
            self.textareas.append(self._textarea)
            if self._form is not None:
                self._form["textareas"].append(self._textarea)
        elif tag == "script":
            self.scripts += 1
        elif tag in ("h1", "h2"):
            self._heading = []
        elif tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])

    def handle_data(self, data):
        if self._textarea is not None:
            self._textarea["text"] += data
        if self._form is not None:
            self._form["strings"].append(data)
        if self._heading is not None:
            self._heading.append(data)

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "textarea":
            self._textarea = None
        elif tag in ("h1", "h2") and self._heading is not None:
            self.headings.append(" ".join("".join(self._heading).split()))
            self._heading = None


def parse(body: str) -> Parsed:
    parser = Parsed()
    parser.feed(body)
    parser.close()
    return parser


def fields_of(form: dict) -> dict:
    """What submitting this form sends, its submit buttons apart: every named input
    and every named textarea, as the page holds them."""
    out = {}
    for field in form["inputs"]:
        if field.get("name"):
            out[field["name"]] = field.get("value") or ""
    for area in form["textareas"]:
        if area["attrs"].get("name"):
            out[area["attrs"]["name"]] = area["text"]
    return out


def editor_form(parsed: Parsed) -> dict:
    """The editor's form: the POST form whose textarea is named `text`."""
    found = [f for f in parsed.forms if f["method"] == "post"
             and any(a["attrs"].get("name") == "text" for a in f["textareas"])]
    assert len(found) == 1, len(found)
    return found[0]


def forms_of(body: str) -> list[dict]:
    parser = Forms()
    parser.feed(body)
    return parser.forms


def tokens_in(form: dict) -> list[str]:
    return [i.get("value") for i in form["inputs"] if i.get("name") == FIELD]


def text_of(body: str) -> str:
    """The page as a reader sees its words: entities decoded, nothing else changed."""
    return html.unescape(body)


def session_token(client):
    from vedetta.web import app as app_module
    with client.session_transaction() as session:
        return session.get(app_module.FORM_TOKEN_SESSION_KEY)


def flashes(client) -> list[str]:
    with client.session_transaction() as session:
        return [message for _, message in session.get("_flashes", [])]


# ---- the configuration ---------------------------------------------------------------

def example_settings() -> str:
    return (Path(__file__).resolve().parent.parent / "config"
            / "settings.example.yaml").read_text(encoding="utf-8")


SHIPPED = "interface:\n  cross_site_guard: enforce\n"


def without_guard_key(text: str) -> str:
    assert text.count(SHIPPED) == 1, "the shipped example no longer carries the key"
    return text.replace(SHIPPED, "")


def write_settings(place, text: str) -> None:
    (place.config_dir / "settings.yaml").write_text(text, encoding="utf-8")


def set_guard(place, value: str) -> None:
    """settings.yaml as the example, with the guard's line holding `value` as written."""
    write_settings(place, example_settings().replace(
        SHIPPED, f"interface:\n  cross_site_guard: {value}\n"))


# Settings the guard cannot use, each with whether the pages that load the
# configuration can still use the file.
UNUSABLE = {
    "an unknown value": ("interface:\n  cross_site_guard: disabled\n", True),
    "a list at the top level": ("- a\n", False),
    "a bare scalar at the top level": ("just some words\n", False),
    "a boolean true": ("interface:\n  cross_site_guard: on\n", True),
    "a number": ("interface:\n  cross_site_guard: 0\n", True),
    "an entry that is not a mapping": ("interface: report\n", True),
    "a bare off on the entry": ("interface: off\n", True),
    "a file that does not parse": ("interface:\n  cross_site_guard: [enforce\n", False),
}


# The cases above that are a whole settings file, not an entry added to the example.
WHOLE_FILE = {"a list at the top level", "a bare scalar at the top level"}


def unusable_settings(snippet: str) -> str:
    return without_guard_key(example_settings()) + "\n" + snippet


def unusable_text(case: str) -> str:
    snippet, _ = UNUSABLE[case]
    return snippet if case in WHOLE_FILE else unusable_settings(snippet)


# ---- the pages and their state -------------------------------------------------------

def furnish(place) -> None:
    """Postings with and without triage, a retired review (its Try again button), a
    requested review row (a queue to clear) and the watchlist's sources."""
    place.posting(1)
    place.posting(2)
    place.posting(3)
    place.triage(2, "interested")
    place.retire(1)
    store.request(place.review_conn, 3, "reader", now=NOW)
    config_mod.sync_watchlist(place.conn, place.cfg.watchlist)
    place.conn.commit()


def state_of(place) -> dict:
    """Everything a POST of the interface can change, read whole."""
    files = {p.name: p.read_bytes() for p in sorted(place.config_dir.iterdir())}
    tables = {}
    for table in ("triage", "posting", "ai_review", "run"):
        tables[table] = [tuple(row) for row in place.conn.execute(
            f"SELECT * FROM {table} ORDER BY rowid")]
    return {"files": files, **tables}


def post_rules(application):
    """Every rule of the url_map that accepts POST, with an address to send it to."""
    out = []
    with application.test_request_context():
        from flask import url_for
        for rule in application.url_map.iter_rules():
            if "POST" not in rule.methods:
                continue
            values = {name: ARGUMENTS[name] for name in rule.arguments}
            out.append((rule.endpoint, url_for(rule.endpoint, **values)))
    return out


def triage_state(place, pid=1):
    row = place.conn.execute("SELECT state FROM triage WHERE posting_id = ?",
                             (pid,)).fetchone()
    return row[0] if row else None


# ---- every POST rule is refused without a token --------------------------------------

def test_every_post_rule_is_refused_without_a_token(page):
    furnish(page)
    application = page.client.application
    walked = post_rules(application)
    endpoints = {endpoint for endpoint, _ in walked}
    # The walk reaches the blueprint's routes too, or it would prove nothing about them.
    assert KNOWN_POST_ENDPOINTS <= endpoints, KNOWN_POST_ENDPOINTS - endpoints
    before = state_of(page)
    for endpoint, url in walked:
        # A client that never saw a page: no token in its session at all.
        bare = application.test_client()
        answer = bare.post(url, data={"state": "applied", "name": "a view",
                                      "text": "database: elsewhere.db\n",
                                      "action": "save"})
        assert answer.status_code == 403, (endpoint, url, answer.status_code)
        body = text_of(answer.data.decode("utf-8"))
        assert REFUSED_HEADING in body or CONFIG_NOTICE in body, (endpoint, body[:300])
        # A session that holds a token, and a form that does not carry it.
        form_token.give_token(page.client)
        answer = page.client.post(url, data={"state": "applied"})
        assert answer.status_code == 403, (endpoint, url, answer.status_code)
    assert state_of(page) == before


def test_no_rule_accepts_put_patch_or_delete(page):
    """The guard acts on POST. A rule taking another writing method would pass it, so
    such a rule turns this red instead of escaping the check."""
    rules = list(page.client.application.url_map.iter_rules())
    assert {"review_page.queue_older", "config_edit"} <= {r.endpoint for r in rules}
    writing = {r.rule: sorted(r.methods & {"PUT", "PATCH", "DELETE"})
               for r in rules if r.methods & {"PUT", "PATCH", "DELETE"}}
    assert writing == {}, writing


# ---- every rendered POST form carries the token --------------------------------------

def test_every_rendered_post_form_carries_the_token(page):
    furnish(page)
    client = page.client
    pages = {path: client.get(path) for path in
             ("/", "/sources", "/postings?scope=all", "/ai-review", "/config/settings")}
    # The editor's second form appears only beside a conflicting version on disk.
    write_settings(page, example_settings())
    pages["conflict"] = form_token.post(client, "/config/settings", data={
        "action": "save", "text": example_settings() + "\n", "digest": "0" * 16})
    assert "Nothing was overwritten" in pages["conflict"].data.decode("utf-8")

    token = session_token(client)
    assert token and len(token) >= 40, token
    counted = {}
    for where, answer in pages.items():
        assert answer.status_code == 200, (where, answer.status_code)
        body = answer.data.decode("utf-8")
        posts = [f for f in forms_of(body) if f["method"] == "post"]
        for index, form in enumerate(posts):
            assert tokens_in(form) == [token], (where, index, form["action"],
                                                form["class"])
            hidden = [i for i in form["inputs"] if i.get("name") == FIELD]
            assert hidden[0].get("type") == "hidden", (where, index)
        for form in forms_of(body):
            if form["method"] != "post":
                assert tokens_in(form) == [], (where, "a GET form carries the token")
        # The token appears once per POST form and nowhere else: not in a GET form,
        # not in a link.
        assert body.count(token) == len(posts), (where, body.count(token), len(posts))
        counted[where] = len(posts)
    # Every form of the six templates rendered: the dashboard's Run Now, a Sample per
    # source, save view, remove view twice (the example's two saved views), relabel,
    # the quick moves, the stage select and Clear on the triaged posting, Try again,
    # queue and clear, and the editor's two forms.
    postings_forms = (1 + 2 + 1 + 3 * len(triage_mod.QUICK) + 3 + 1)
    assert counted == {"/": 1, "/sources": 1, "/postings?scope=all": postings_forms,
                       "/ai-review": 3, "/config/settings": 1, "conflict": 1}, counted


def test_the_search_form_carries_no_token(page):
    furnish(page)
    body = page.client.get("/postings?scope=all").data.decode("utf-8")
    gets = [f for f in forms_of(body) if f["method"] == "get"]
    assert len(gets) == 1
    assert tokens_in(gets[0]) == []
    assert 'name="form_token"' not in body.split('<form method="get"', 1)[1].split(
        "</form>", 1)[0]


def test_the_token_does_not_change_between_two_page_loads(page):
    furnish(page)
    page.client.get("/postings?scope=all")
    first = session_token(page.client)
    body = page.client.get("/").data.decode("utf-8")
    assert first and session_token(page.client) == first
    assert tokens_in([f for f in forms_of(body) if f["method"] == "post"][0]) == [first]


# ---- a refused request writes nothing ------------------------------------------------

def test_a_refused_request_writes_nothing(page):
    furnish(page)
    write_settings(page, example_settings())
    before = state_of(page)
    digest = configstore.read(page.config_dir, "settings").digest
    attempts = [
        ("/postings/1/triage", {"state": "applied"}),
        ("/postings/2/triage", {"state": "clear"}),
        ("/views", {"name": "A view nobody asked for", "query": "scope=all"}),
        ("/views/delete", {"name": "Workable in Ireland"}),
        ("/config/settings", {"action": "save", "digest": digest,
                              "text": "database: /elsewhere/vedetta.db\n"}),
        ("/relabel", {}),
        ("/ai-review/queue", {}),
        ("/ai-review/clear", {}),
        ("/ai-review/retry/1", {}),
    ]
    for url, form in attempts:
        answer = page.client.post(url, data=form)
        assert answer.status_code == 403, (url, answer.status_code)
    after = state_of(page)
    assert after["triage"] == before["triage"]
    assert after["ai_review"] == before["ai_review"]
    assert after["files"] == before["files"]
    assert after == before


# ---- the modes -----------------------------------------------------------------------

def test_enforce_refuses(page):
    page.posting(1)
    set_guard(page, "enforce")
    answer = page.client.post("/postings/1/triage", data={"state": "applied"})
    assert answer.status_code == 403
    assert triage_state(page) is None


def test_report_passes_and_says_it_would_have_refused(page):
    page.posting(1)
    set_guard(page, "report")
    answer = page.client.post("/postings/1/triage", data={"state": "applied"})
    assert answer.status_code == 302
    assert triage_state(page) == "applied"
    assert flashes(page.client) == [REPORT_FLASH]


def test_report_says_nothing_of_a_valid_token(page):
    page.posting(1)
    set_guard(page, "report")
    answer = form_token.post(page.client, "/postings/1/triage", data={"state": "applied"})
    assert answer.status_code == 302
    assert flashes(page.client) == []


# What switches the guard off. YAML 1.1 reads a bare off, no or false, in lower, title
# or upper case, as the boolean false; quoted, only `off` in lower case is the word.
OFF_WRITTEN = ["off", "no", "false", "Off", "OFF", "No", "False", '"off"', "'off'"]
# What looks like it should and does not: a quoted no or false is a string the guard
# does not know, and `oFF` is neither the word nor a YAML boolean.
NOT_OFF_WRITTEN = ['"no"', '"false"', "oFF"]


@pytest.mark.parametrize("written", OFF_WRITTEN)
def test_off_does_not_check(page, written):
    """`off` unquoted is what YAML 1.1 reads as false, and it is what the refusal page
    tells the operator to write."""
    page.posting(1)
    set_guard(page, written)
    answer = page.client.post("/postings/1/triage", data={"state": "applied"})
    assert answer.status_code == 302
    assert triage_state(page) == "applied"
    assert REPORT_FLASH not in flashes(page.client)


@pytest.mark.parametrize("written", NOT_OFF_WRITTEN)
def test_a_value_that_is_not_off_refuses_and_cannot_be_saved(page, written):
    from vedetta.web import app as app_module
    page.posting(1)
    set_guard(page, written)
    assert app_module.cross_site_guard_setting(page.config_dir) == ("enforce", False)
    answer = page.client.post("/postings/1/triage", data={"state": "applied"})
    assert answer.status_code == 403, answer.status_code
    assert triage_state(page) is None
    with pytest.raises(configstore.ConfigError, match="cross_site_guard"):
        configstore.validate("settings", example_settings().replace(
            SHIPPED, f"interface:\n  cross_site_guard: {written}\n"))


# The key absent, written three ways: no interface entry, an empty one, and the key
# with no value.
ABSENT_KEY = {
    "no entry": "",
    "an empty entry": "interface: {}\n",
    "the key without a value": "interface:\n  cross_site_guard:\n",
}


def test_an_absent_key_refuses(page):
    page.posting(1)
    for case, snippet in ABSENT_KEY.items():
        write_settings(page, without_guard_key(example_settings()) + "\n" + snippet)
        answer = page.client.post("/postings/1/triage", data={"state": "applied"})
        assert answer.status_code == 403, (case, answer.status_code)
        assert triage_state(page) is None, case
        assert flashes(page.client) == [], case


def test_no_settings_file_at_all_refuses(page):
    page.posting(1)
    for name in ("settings.yaml", "settings.example.yaml"):
        (page.config_dir / name).unlink(missing_ok=True)
    answer = page.client.post("/postings/1/triage", data={"state": "applied"})
    assert answer.status_code == 403
    assert triage_state(page) is None


@pytest.mark.parametrize("case", sorted(UNUSABLE))
def test_an_unusable_setting_enforces_and_a_valid_token_still_passes(page, case):
    page.posting(1)
    write_settings(page, unusable_text(case))
    answer = page.client.post("/postings/1/triage", data={"state": "applied"})
    assert answer.status_code == 403, case
    assert triage_state(page) is None
    assert REPORT_FLASH not in flashes(page.client)
    # The operator can still correct the file from the interface: with this session's
    # token the editor's save goes through.
    corrected = example_settings()
    answer = form_token.post(page.client, "/config/settings",
                             data={"action": "save", "text": corrected})
    assert answer.status_code == 302, (case, answer.status_code)
    assert (page.config_dir / "settings.yaml").read_text(encoding="utf-8") == corrected
    answer = form_token.post(page.client, "/postings/1/triage", data={"state": "applied"})
    assert answer.status_code == 302, case
    assert triage_state(page) == "applied"


@pytest.mark.parametrize("case", sorted(UNUSABLE))
def test_an_unusable_setting_refuses_no_get_and_the_dashboard_says_so(page, case):
    _, loadable = UNUSABLE[case]
    furnish(page)
    write_settings(page, unusable_text(case))
    if not loadable:
        # A settings file that does not parse, or whose top level is not a mapping,
        # already stops every page that loads the configuration, as it did before
        # this guard existed: those answer 500 here,
        # and none of them is refused. The editor, which is how the file is corrected,
        # still opens; the guard's own read never raises.
        from vedetta.web import app as app_module
        assert app_module.cross_site_guard_setting(page.config_dir) == ("enforce", False)
        page.client.application.testing = False
        for path in GET_PAGES:
            answer = page.client.get(path)
            assert answer.status_code != 403, path
            assert REFUSED_HEADING not in answer.data.decode("utf-8"), path
        assert page.client.get("/config/settings").status_code == 200
        return
    for path in GET_PAGES:
        answer = page.client.get(path)
        assert answer.status_code in ((200, 503) if path == "/health" else (200,)), (
            path, answer.status_code)
    body = text_of(page.client.get("/").data.decode("utf-8"))
    assert LINE_UNUSABLE in body
    assert LINE_REPORT not in body and LINE_OFF not in body


# A settings.yaml the guard cannot read at all, as opposed to one it reads and cannot
# parse: each makes the hook's read fail before YAML is involved.
def _a_directory(place):
    (place / "settings.yaml").mkdir()


def _bytes_that_are_not_utf8(place):
    (place / "settings.yaml").write_bytes(
        b"interface:\n  cross_site_guard: \xff\xfe\xfa\n")


UNREADABLE = {"a directory": _a_directory,
              "bytes that are not UTF-8": _bytes_that_are_not_utf8}


@pytest.mark.parametrize("case", sorted(UNREADABLE))
def test_an_unreadable_settings_file_enforces(page, case):
    from vedetta.web import app as app_module
    page.posting(1)
    (page.config_dir / "settings.yaml").unlink(missing_ok=True)
    UNREADABLE[case](page.config_dir)
    assert app_module.cross_site_guard_setting(page.config_dir) == ("enforce", False)
    answer = page.client.post("/postings/1/triage", data={"state": "applied"})
    assert answer.status_code == 403, (case, answer.status_code)
    assert REFUSED_HEADING in answer.data.decode("utf-8"), case
    assert triage_state(page) is None, case


@pytest.mark.parametrize("case", sorted(UNUSABLE))
def test_the_guard_reads_an_unusable_setting_as_enforcing(tmp_path, case):
    from vedetta.web import app as app_module
    (tmp_path / "settings.yaml").write_text(unusable_text(case), encoding="utf-8")
    assert app_module.cross_site_guard_setting(tmp_path) == ("enforce", False)


def test_the_guard_reads_the_three_values_and_the_absent_key(tmp_path):
    from vedetta.web import app as app_module
    path = tmp_path / "settings.yaml"
    for written, mode in ([("enforce", "enforce"), ("report", "report")]
                          + [(w, "off") for w in OFF_WRITTEN]):
        path.write_text(f"interface:\n  cross_site_guard: {written}\n", encoding="utf-8")
        assert app_module.cross_site_guard_setting(tmp_path) == (mode, True), written
    for case, snippet in ABSENT_KEY.items():
        path.write_text("database: runtime/vedetta.db\n" + snippet, encoding="utf-8")
        assert app_module.cross_site_guard_setting(tmp_path) == ("enforce", True), case


# A settings file with no document in it: YAML reads it as nothing at all, which is
# the absent key, written here whole rather than after a database line.
EMPTY_SETTINGS = {"an empty file": "", "a comment line only": "# nothing set here\n"}


@pytest.mark.parametrize("case", sorted(EMPTY_SETTINGS))
def test_an_empty_settings_file_enforces_and_the_dashboard_says_nothing(page, case):
    from vedetta.web import app as app_module
    page.posting(1)
    write_settings(page, EMPTY_SETTINGS[case])
    assert app_module.cross_site_guard_setting(page.config_dir) == ("enforce", True)
    before = state_of(page)
    answer = page.client.post("/postings/1/triage", data={"state": "applied"})
    assert answer.status_code == 403, answer.status_code
    assert REFUSED_HEADING in answer.data.decode("utf-8")
    assert state_of(page) == before
    dashboard = page.client.get("/")
    assert dashboard.status_code == 200
    body = text_of(dashboard.data.decode("utf-8"))
    assert [line for line in ALL_LINES if line in body] == []
    assert "cross-site" not in body.lower()


# ---- GET is never refused ------------------------------------------------------------

@pytest.mark.parametrize("mode", ["enforce", "report", "off"])
def test_get_is_never_refused(page, mode):
    furnish(page)
    set_guard(page, mode)
    for path in GET_PAGES:
        # A fresh client every time: no session, no token.
        answer = page.client.application.test_client().get(path)
        assert answer.status_code in ((200, 503) if path == "/health" else (200,)), (
            mode, path, answer.status_code)
        assert REFUSED_HEADING not in answer.data.decode("utf-8"), (mode, path)


def test_head_and_options_are_never_refused(page):
    furnish(page)
    set_guard(page, "enforce")
    application = page.client.application
    for path in GET_PAGES:
        answer = application.test_client().head(path)
        assert answer.status_code != 403, ("HEAD", path)
        assert answer.status_code in ((200, 503) if path == "/health" else (200,)), (
            "HEAD", path, answer.status_code)
    for endpoint, url in post_rules(application):
        answer = application.test_client().options(url)
        assert answer.status_code == 200, ("OPTIONS", endpoint, answer.status_code)
        assert "POST" in answer.headers.get("Allow", ""), endpoint


# ---- a valid token passes, whatever the Origin ---------------------------------------

@pytest.mark.parametrize("origin", [None, "http://elsewhere.invalid"])
def test_a_valid_token_from_the_page_passes(page, origin):
    furnish(page)
    body = page.client.get("/postings?scope=all").data.decode("utf-8")
    token = tokens_in([f for f in forms_of(body) if f["method"] == "post"][0])[0]
    headers = {"Origin": origin} if origin else {}
    answer = page.client.post("/postings/1/triage",
                              data={"state": "applied", FIELD: token}, headers=headers)
    assert answer.status_code == 302, answer.status_code
    assert triage_state(page) == "applied"


def _other_token(page):
    other = page.client.application.test_client()
    other.get("/")
    token = session_token(other)
    assert token
    return token


# Each is a request that must be refused: a name, and what the client does first.
def _no_session_empty_field(page, client):
    return client.post("/postings/1/triage", data={"state": "applied", FIELD: ""})


def _no_session_some_field(page, client):
    return client.post("/postings/1/triage",
                       data={"state": "applied", FIELD: form_token.TOKEN})


def _missing_field(page, client):
    form_token.give_token(client)
    return client.post("/postings/1/triage", data={"state": "applied"})


def _empty_field(page, client):
    form_token.give_token(client)
    return client.post("/postings/1/triage", data={"state": "applied", FIELD: ""})


def _wrong_token(page, client):
    token = form_token.give_token(client)
    return client.post("/postings/1/triage",
                       data={"state": "applied", FIELD: token + "x"})


def _the_token_less_its_last_character(page, client):
    token = form_token.give_token(client)
    return client.post("/postings/1/triage",
                       data={"state": "applied", FIELD: token[:-1]})


def _the_first_character_of_the_token(page, client):
    token = form_token.give_token(client)
    return client.post("/postings/1/triage",
                       data={"state": "applied", FIELD: token[:1]})


def _another_sessions_token(page, client):
    client.get("/")
    return client.post("/postings/1/triage",
                       data={"state": "applied", FIELD: _other_token(page)})


def _token_in_the_query_string(page, client):
    token = form_token.give_token(client)
    return client.post(f"/postings/1/triage?{FIELD}={token}", data={"state": "applied"})


def _token_in_a_header(page, client):
    token = form_token.give_token(client)
    return client.post("/postings/1/triage", data={"state": "applied"},
                       headers={"X-Form-Token": token, "Form-Token": token,
                                "X-CSRF-Token": token, FIELD: token})


def _token_as_a_cookie(page, client):
    token = form_token.give_token(client)
    client.set_cookie(FIELD, token)
    return client.post("/postings/1/triage", data={"state": "applied"})


def _token_in_a_json_body(page, client):
    token = form_token.give_token(client)
    return client.post("/postings/1/triage", json={"state": "applied", FIELD: token})


def _token_in_a_text_plain_body(page, client):
    token = form_token.give_token(client)
    return client.post("/postings/1/triage", data=f"state=applied&{FIELD}={token}",
                       content_type="text/plain")


def _a_wrong_token_first_then_the_right_one(page, client):
    token = form_token.give_token(client)
    return client.post("/postings/1/triage",
                       data={"state": "applied", FIELD: [token + "x", token]})


REFUSED_REQUESTS = [_no_session_empty_field, _no_session_some_field, _missing_field,
                    _empty_field, _wrong_token, _the_token_less_its_last_character,
                    _the_first_character_of_the_token, _another_sessions_token,
                    _token_in_the_query_string, _token_in_a_header, _token_as_a_cookie,
                    _token_in_a_json_body, _token_in_a_text_plain_body,
                    _a_wrong_token_first_then_the_right_one]


@pytest.mark.parametrize("attempt", REFUSED_REQUESTS, ids=lambda f: f.__name__[1:])
def test_a_request_without_this_sessions_token_in_the_body_is_refused(page, attempt):
    page.posting(1)
    client = page.client.application.test_client()
    answer = attempt(page, client)
    assert answer.status_code == 403, answer.status_code
    assert triage_state(page) is None


# ---- a refused configuration POST shows the file on disk -----------------------------

# Text a page on another site could send. The marker line is looked for in every form.
SENT_MARKER = "# sent-from-elsewhere.invalid"
SENT_TEXT = ("database: /elsewhere.invalid/vedetta.db\n"
             f"{SENT_MARKER} & kept <exactly> as sent.\n")


def settings_files(place) -> dict:
    """Every settings file of the configuration directory, backups included."""
    return {p.name: p.read_bytes() for p in sorted(place.config_dir.iterdir())
            if p.name.startswith("settings")}


def on_disk_text(place) -> str:
    """What the editor shows for settings: the real file, or the example beside it."""
    real = place.config_dir / "settings.yaml"
    path = real if real.exists() else place.config_dir / "settings.example.yaml"
    return path.read_text(encoding="utf-8")


def visible_words(body: str, refused: bool) -> str:
    """The words of an editor page, tags dropped, with the refusal's notice, the sent
    text's heading and its box taken out when the page is a refusal."""
    if refused:
        body, notices = re.subn(r'<div class="flash error">.*?</div>', "", body,
                                count=1, flags=re.S)
        assert notices == 1
        body = re.sub(r"<h2>" + re.escape(SENT_HEADING) + r"</h2>\s*"
                      r"<textarea readonly.*?</textarea>", "", body, flags=re.S)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", body)).split())


def assert_sent_text_outside_every_form(body: str, sent: str) -> None:
    """The sent text appears once, in a readonly textarea with no name and no form
    attribute and outside every form, and in no form at all."""
    parsed = parse(body)
    assert text_of(body).count(sent) == 1, text_of(body).count(sent)
    boxes = [t for t in parsed.textareas if t["text"] == sent]
    assert len(boxes) == 1, [t["attrs"] for t in parsed.textareas]
    box = boxes[0]
    assert "readonly" in box["attrs"], box["attrs"]
    assert "name" not in box["attrs"] and "form" not in box["attrs"], box["attrs"]
    assert box["in_form"] is False
    marker = sent.splitlines()[-1]
    for index, form in enumerate(parsed.forms):
        joined = "\n".join(form["strings"])
        assert sent not in joined and marker not in joined, (index, form["action"])
        assert not any(marker in piece for piece in form["strings"]), index


@pytest.mark.parametrize("digest", ["another digest", "no digest"])
@pytest.mark.parametrize("action", ["save", "check"])
@pytest.mark.parametrize("exists", [True, False], ids=["file exists", "no file"])
def test_a_refused_config_post_shows_the_file_on_disk_and_the_sent_text_outside_every_form(
        page, exists, action, digest):
    if exists:
        write_settings(page, example_settings().replace(
            "# The web interface's", "# The file on disk.\n# The web interface's", 1))
    expected_text = on_disk_text(page)
    assert SENT_MARKER not in expected_text
    before = settings_files(page)
    form = {"action": action, "text": SENT_TEXT}
    if digest == "another digest":
        form["digest"] = "0" * 16
    answer = page.client.post("/config/settings", data=form)
    assert answer.status_code == 403, answer.status_code
    body = answer.data.decode("utf-8")
    shown = text_of(body)
    parsed = parse(body)

    # The notice, then the heading and the sent text, then the editor's form.
    assert CONFIG_NOTICE in shown
    assert SENT_HEADING in parsed.headings, parsed.headings
    assert (shown.index(CONFIG_NOTICE) < shown.index(SENT_HEADING)
            < shown.index(SENT_TEXT) < shown.index('<form method="post"'))
    assert_sent_text_outside_every_form(body, SENT_TEXT)

    # Every POST form carries this session's token.
    token = session_token(page.client)
    posts = [f for f in parsed.forms if f["method"] == "post"]
    assert posts and all(tokens_in(f) == [token] for f in posts)

    # The editor's form is the one a GET opens: the file on disk and its digest.
    editor = editor_form(parsed)
    plain = parse(page.client.get("/config/settings").data.decode("utf-8"))
    plain_editor = editor_form(plain)
    assert fields_of(editor)["text"] == expected_text
    assert fields_of(editor)["digest"] == fields_of(plain_editor)["digest"]
    assert fields_of(editor) == fields_of(plain_editor)
    assert editor["action"] == plain_editor["action"]
    # The rest of the page is the GET page too: its headings, apart from the sent
    # text's, its links, and its other boxes (the prompts).
    assert [h for h in parsed.headings if h != SENT_HEADING] == plain.headings
    assert parsed.links == plain.links
    assert ([t for t in parsed.textareas if t["text"] != SENT_TEXT]
            == plain.textareas)

    # The same words as the GET page, once the notice and the sent text with its
    # heading are taken out: the example note when there is no file, the path line
    # when there is one.
    words = visible_words(body, refused=True)
    assert words == visible_words(
        page.client.get("/config/settings").data.decode("utf-8"), refused=False)
    if exists:
        assert "You are looking at" not in words
        assert str(page.config_dir / "settings.yaml") in words
    else:
        assert "You are looking at settings.example.yaml, because" in words
        assert "settings.yaml does not exist yet" in words

    # Nothing written, no backup kept.
    assert settings_files(page) == before


@pytest.mark.parametrize("form", [{"action": "save"}, {"action": "save", "text": ""},
                                  {"action": "check", "text": ""}],
                         ids=["no text field", "an empty text", "an empty check"])
def test_a_refused_config_post_without_text_shows_no_sent_box(page, form):
    answer = page.client.post("/config/settings", data=form)
    assert answer.status_code == 403
    body = answer.data.decode("utf-8")
    parsed = parse(body)
    assert CONFIG_NOTICE in text_of(body)
    assert SENT_HEADING not in text_of(body)
    plain = parse(page.client.get("/config/settings").data.decode("utf-8"))
    assert parsed.textareas == plain.textareas


@pytest.mark.parametrize("exists", [True, False], ids=["file exists", "no file"])
def test_the_refused_page_cannot_be_used_to_save_the_sent_text(page, exists):
    """The attack the refused page must not complete: a page on another site sends
    its text without a token, and the reader then presses what the refused page
    offers. Every form of that page is submitted with every one of its buttons,
    exactly as it holds its fields."""
    if exists:
        write_settings(page, example_settings())
    target = page.config_dir / "settings.yaml"
    answer = page.client.post("/config/settings",
                              data={"action": "save", "text": SENT_TEXT})
    assert answer.status_code == 403
    posts = [f for f in parse(answer.data.decode("utf-8")).forms
             if f["method"] == "post"]
    assert posts
    pressed = 0
    for form in posts:
        buttons = [b for b in form["buttons"] if b.get("name")] or [{}]
        for button in buttons:
            data = fields_of(form)
            if button:
                data[button["name"]] = button.get("value") or ""
            url = form["action"] or "/config/settings"
            again = page.client.post(url, data=data)
            assert again.status_code in (200, 302), (button, again.status_code)
            pressed += 1
    assert pressed >= 2
    if target.exists():
        assert SENT_MARKER not in target.read_text(encoding="utf-8")
        assert "elsewhere.invalid" not in target.read_text(encoding="utf-8")


def test_the_sent_text_is_shown_escaped(page):
    sent = ("database: runtime/vedetta.db\n"
            '</textarea><form method="post" action="/relabel"><input name="x">\n'
            "<script>document.title = 'x'</script>\n"
            f"{SENT_MARKER}\n")
    answer = page.client.post("/config/settings", data={"action": "save", "text": sent})
    assert answer.status_code == 403
    body = answer.data.decode("utf-8")
    parsed = parse(body)
    plain = parse(page.client.get("/config/settings").data.decode("utf-8"))
    assert len(parsed.forms) == len(plain.forms), len(parsed.forms)
    assert parsed.scripts == plain.scripts, parsed.scripts
    assert_sent_text_outside_every_form(body, sent)


@pytest.mark.parametrize("error", [OSError, ValueError, RuntimeError])
def test_a_refused_config_post_whose_page_cannot_be_built_gets_the_refusal_page(
        page, monkeypatch, error):
    def unreadable(*args, **kwargs):
        raise error("the file cannot be read")

    page.client.application.testing = False
    monkeypatch.setattr(configstore, "read", unreadable)
    answer = page.client.post("/config/settings",
                              data={"action": "save", "text": SENT_TEXT})
    assert answer.status_code == 403, answer.status_code
    body = text_of(answer.data.decode("utf-8"))
    assert f"<h1>{REFUSED_HEADING}</h1>" in body
    assert CONFIG_NOTICE not in body and SENT_TEXT not in body


def test_a_refused_post_to_the_review_editor_while_the_review_is_off_is_the_refusal_page(
        page):
    page.drop_review_yaml()
    assert page.client.get("/config/review").status_code == 404
    answer = page.client.post("/config/review",
                              data={"action": "save", "text": "enabled: true\n"})
    assert answer.status_code == 403, answer.status_code
    body = answer.data.decode("utf-8")
    assert f"<h1>{REFUSED_HEADING}</h1>" in text_of(body)
    assert CONFIG_NOTICE not in text_of(body)
    assert parse(body).textareas == []
    assert not (page.config_dir / "review.yaml").exists()


def test_the_refused_review_editor_carries_what_its_get_carries(page):
    sent = f"enabled: true\n{SENT_MARKER}\n"
    before = (page.config_dir / "review.yaml").read_bytes()
    answer = page.client.post("/config/review", data={"action": "save", "text": sent})
    assert answer.status_code == 403
    body = answer.data.decode("utf-8")
    parsed = parse(body)
    plain_body = page.client.get("/config/review").data.decode("utf-8")
    plain = parse(plain_body)
    assert CONFIG_NOTICE in text_of(body)
    assert_sent_text_outside_every_form(body, sent)
    # The review's tab is on both pages.
    assert "/config/review" in plain.links
    assert parsed.links == plain.links
    assert [h for h in parsed.headings if h != SENT_HEADING] == plain.headings
    assert [t for t in parsed.textareas if t["text"] != sent] == plain.textareas
    assert fields_of(editor_form(parsed)) == fields_of(editor_form(plain))
    assert (page.config_dir / "review.yaml").read_bytes() == before


# Words that belong to a refusal alone.
NOTICE_START = "Nothing was saved: the form did not carry this session's token."


def assert_no_refusal_words(body: str, where: str) -> None:
    shown = text_of(body)
    assert NOTICE_START not in shown, where
    assert SENT_HEADING not in shown, where
    assert "The text that was sent" not in shown, where


def test_the_notice_and_the_sent_text_appear_only_on_a_refusal(page):
    write_settings(page, example_settings())
    client = page.client
    assert_no_refusal_words(client.get("/config/settings").data.decode("utf-8"), "GET")

    answer = form_token.post(client, "/config/settings",
                             data={"action": "check", "text": example_settings()})
    assert answer.status_code == 200, answer.status_code
    assert_no_refusal_words(answer.data.decode("utf-8"), "check")

    # A save the validator refuses: the text is not a configuration.
    answer = form_token.post(client, "/config/settings",
                             data={"action": "save", "text": "database: [unclosed\n"})
    assert answer.status_code == 200, answer.status_code
    body = answer.data.decode("utf-8")
    assert_no_refusal_words(body, "invalid save")
    assert "database: [unclosed" in text_of(body)

    # A save whose digest is stale: the conflict view.
    answer = form_token.post(client, "/config/settings", data={
        "action": "save", "text": example_settings() + "\n# mine\n",
        "digest": "0" * 16})
    assert "Nothing was overwritten" in answer.data.decode("utf-8")
    assert_no_refusal_words(answer.data.decode("utf-8"), "conflict")

    # And the same request without the token is the refusal, with both.
    answer = client.post("/config/settings",
                         data={"action": "save", "text": SENT_TEXT})
    shown = text_of(answer.data.decode("utf-8"))
    assert answer.status_code == 403
    assert NOTICE_START in shown and SENT_HEADING in shown


@pytest.mark.parametrize("name", ["elsewhere", "a..b", "x%20y", "caf%C3%A9", "Settings",
                                  "settings.yaml", "a;b"])
def test_a_refused_post_to_a_name_the_editor_does_not_serve_is_the_refusal_page(
        page, name):
    assert name not in configstore.EDITABLE
    before = {p.name: p.read_bytes() for p in sorted(page.config_dir.iterdir())}
    answer = page.client.post(f"/config/{name}",
                              data={"action": "save", "text": SENT_TEXT})
    assert answer.status_code == 403, answer.status_code
    body = answer.data.decode("utf-8")
    parsed = parse(body)
    assert f"<h1>{REFUSED_HEADING}</h1>" in text_of(body)
    assert parsed.headings == [REFUSED_HEADING], parsed.headings
    assert NOTICE_START not in text_of(body) and SENT_HEADING not in text_of(body)
    assert parsed.textareas == []
    assert SENT_MARKER not in text_of(body)
    assert {p.name: p.read_bytes() for p in sorted(page.config_dir.iterdir())} == before


def test_the_sent_text_is_read_from_the_form_body_only(page):
    marker = "in-the-query-only.invalid"
    answer = page.client.post(f"/config/settings?text={marker}&action=save",
                              data={"action": "save"})
    assert answer.status_code == 403
    body = answer.data.decode("utf-8")
    assert NOTICE_START in text_of(body)
    assert marker not in text_of(body)
    assert SENT_HEADING not in text_of(body)
    plain = parse(page.client.get("/config/settings").data.decode("utf-8"))
    assert parse(body).textareas == plain.textareas


def test_a_post_to_a_path_that_matches_no_rule_is_refused_before_routing(page):
    answer = page.client.application.test_client().post("/nowhere",
                                                        data={"text": SENT_TEXT})
    assert answer.status_code == 403, answer.status_code
    body = answer.data.decode("utf-8")
    assert f"<h1>{REFUSED_HEADING}</h1>" in text_of(body)
    assert NOTICE_START not in text_of(body)
    assert parse(body).textareas == []


# ---- the fixed words -----------------------------------------------------------------

def test_the_refusal_page_says_what_failed_and_how_to_switch_it_off(page):
    page.posting(1)
    answer = page.client.post("/postings/1/triage", data={"state": "applied"})
    assert answer.status_code == 403
    body = text_of(answer.data.decode("utf-8"))
    places = [body.index(REFUSED_HEADING)] + [body.index(s) for s in REFUSED_SENTENCES]
    assert places == sorted(places), places
    assert f"<h1>{REFUSED_HEADING}</h1>" in body
    block = re.search(r"<pre>(.*?)</pre>", body, re.S)
    assert block and block.group(1) == REFUSED_LINES, block and block.group(1)
    assert places[-1] < block.start()

    # And the two lines do what the page says, written into settings.yaml as shown.
    write_settings(page, without_guard_key(example_settings()) + "\n"
                   + block.group(1) + "\n")
    answer = page.client.post("/postings/1/triage", data={"state": "applied"})
    assert answer.status_code == 302
    assert triage_state(page) == "applied"


@pytest.mark.parametrize("mode, line", [("report", LINE_REPORT), ("off", LINE_OFF)],
                         ids=["report", "off"])
def test_the_dashboard_says_when_the_guard_is_not_enforcing(page, mode, line):
    set_guard(page, mode)
    body = text_of(page.client.get("/").data.decode("utf-8"))
    assert line in body
    assert [other for other in ALL_LINES if other != line and other in body] == []


@pytest.mark.parametrize("settings", ["enforce", "absent key", "no file"])
def test_the_dashboard_says_nothing_while_enforcing(page, settings):
    if settings == "enforce":
        set_guard(page, "enforce")
    elif settings == "absent key":
        write_settings(page, without_guard_key(example_settings()))
    body = text_of(page.client.get("/").data.decode("utf-8"))
    assert [line for line in ALL_LINES if line in body] == []
    assert "cross-site" not in body.lower()


# ---- saving the setting --------------------------------------------------------------

@pytest.mark.parametrize("written", ["enforce", "report"] + OFF_WRITTEN + [None])
def test_the_editor_accepts_the_three_values_and_the_absent_key(written):
    text = without_guard_key(example_settings())
    if written is not None:
        text += f"\ninterface:\n  cross_site_guard: {written}\n"
    configstore.validate("settings", text)


@pytest.mark.parametrize("written", ["disabled", "on", "true", "1", "Enforce", "[off]"]
                         + NOT_OFF_WRITTEN)
def test_the_editor_refuses_any_other_value(written):
    text = (without_guard_key(example_settings())
            + f"\ninterface:\n  cross_site_guard: {written}\n")
    with pytest.raises(configstore.ConfigError, match="cross_site_guard"):
        configstore.validate("settings", text)


@pytest.mark.parametrize("entry", ["report", "off", "[enforce]"])
def test_the_editor_refuses_an_interface_entry_that_is_not_a_mapping(entry):
    text = without_guard_key(example_settings()) + f"\ninterface: {entry}\n"
    with pytest.raises(configstore.ConfigError, match="'interface' must be a mapping"):
        configstore.validate("settings", text)


def test_the_shipped_example_enforces():
    assert SHIPPED in example_settings()
    configstore.validate("settings", example_settings())
