# ADR-0023 — Every POST of the web interface carries the session's form token, with a switch in settings.yaml to go back without a deployment

**Date:** 2026-12-28
**Status:** Proposed. Built on 2026-12-28, not deployed, not yet accepted by the operator.
Code is cited by function and file rather than by line, because the lines move with the
change that adds it; the base is commit e1c7fd8.

## Context

The web interface has no login of its own (ADR-0016; README, "The interface"). It is
meant to be reached only over a private network, and nothing else stands between a
browser that can reach it and every button it has. Any page the reader has open in the
same browser, on any site, can submit a form to it: the browser sends the request, and
the interface cannot tell it from one of its own forms.

What such a form could do, before this record:

- overwrite any configuration file through `/config/<name>` (`config_edit` in
  `vedetta/web/app.py`, then `configstore.save`), `settings.yaml` and its `database`
  path included, with a timestamped backup beside it and nothing on screen;
- triage a posting, save or remove a saved view, re-apply the rules, start a run, fetch
  a sample from a platform;
- queue, clear or retry rows of the optional AI review (`vedetta/web/review_page.py`).

The interface already keeps a signed session cookie for its flash messages, under the key
`app.secret_key`, which is `VEDETTA_SECRET_KEY` or, when that is unset, 32 random bytes
made at start (backlog item C6).

## Decision

### The token

1. Each browser session gets one random token, `secrets.token_urlsafe(32)`, made the
   first time a page needs it and kept in the Flask session (`form_token` in
   `vedetta/web/app.py`). It does not change between page loads of one session.
2. Every `<form method="post">` of the interface carries it in a hidden field named
   `form_token`, rendered by one template helper, `form_token_field()`. The helper is
   never put in a GET form: the token would then travel in an address, and from there
   into history and logs.
3. The token is read from the POSTed form body only - never from the query string, a
   header or a cookie - and compared with `hmac.compare_digest`. A request is refused
   when the session holds no token, when the field is missing or empty, or when the two
   differ.

### The check

4. One `before_request` hook in `create_app` acts on every POST, the review blueprint's
   routes included, so a POST route added later is guarded without anybody remembering
   to. GET, HEAD and OPTIONS are never refused. No rule of the application accepts PUT,
   PATCH or DELETE, and a test turns red if one ever does.
5. No `Origin` or `Host` value is read. The session cookie's flags and the handling of
   the secret key are not changed by this record.
6. A refused POST answers **403** and nothing of its route runs. The page says what
   failed, tells the reader to reload and submit again, and gives the two lines to write
   in `settings.yaml` to switch the check off.
7. A refused POST to the configuration editor (`/config/<name>`, for a name the editor
   serves) still answers 403, and the page is the editor exactly as a GET opens it: the
   file as it is on disk (the example when the real file does not exist), that file's
   digest and path, and the same prompt and tabs. One helper, `_editor_page` in
   `vedetta/web/app.py`, builds both pages. Above the editor, a notice says that nothing
   was saved; below the notice, the text the request carried is shown once, read-only,
   in a box with no name, outside every form, under the heading "The text that was sent
   (not saved)". With no text sent, the box is not shown. If the file cannot be read for
   that page, the refusal page of point 6 answers instead, still 403. A name the editor
   does not serve, and `review` while the review is off, get the refusal page too.

   Text from a refused request never enters a form that carries the token. A page on
   another site chooses that text; if it came back inside the editor's form, a working
   token beside it, one press of Save would write it. Shown read-only outside every
   form, it can still be copied back by hand when it was the reader's own edit, typed
   into a tab left open across a restart.

### The switch

8. `interface.cross_site_guard` in `settings.yaml`, read on every request, so a change
   needs no restart and no deployment:
   - `enforce`, or the key absent: a POST without the session's token is refused;
   - `report`: the request passes, and a flash says it would have been refused;
   - `off`: no check.
   The shipped example sets `enforce`. YAML 1.1, which the program's reader speaks,
   reads a bare `off`, `no` or `false`, in lower, title or upper case, as the boolean
   false. False is read as `off`, so each of the three switches the check off, as does
   `off` in quotes; the line the refusal page tells the operator to write does what it
   says. A quoted `no` or `false`, and `oFF`, are not the word and not a boolean: they
   enforce, and the editor refuses to save them.
9. A value outside the three, a settings file that cannot be read or parsed, a document
   that is not a mapping, or an `interface` entry that is not a mapping: the check
   **enforces**. A broken file must never be what opens the interface to a forged
   request. A request with a valid token still passes, so the file can be corrected from
   the editor.
10. While the check is not enforcing as configured - `report`, `off`, or a setting that
    cannot be used - the dashboard carries one line saying so. On a normal day the
    dashboard does not change by one byte.
11. The editor refuses to save any other value of the key (`_validate_settings` in
    `vedetta/configstore.py`), and the key is among the keys the program reads.

### The secret key

12. `VEDETTA_SECRET_KEY` is documented in `README.md` and `.env.example`. With it unset,
    the key changes at every restart of the interface: the session, its token and any
    pending flash message do not survive, and a form left open across a restart is
    refused once. Reloading the page gives a new token. Setting the variable is the
    operator's.

## Why

A token tied to the session is the check that does not depend on what the browser
chooses to send. A page on another site can make the browser submit a form, but it cannot
read the interface's pages, so it cannot know the token. Checking `Origin` or `Referer`
instead would depend on headers that browsers, extensions and proxies send, strip or
rewrite differently; the cookie's `SameSite` attribute alone leaves the decision to the
browser too.

Failing closed on a setting that cannot be used follows the rest of the project: a
configuration that silently disables a safety check is the class of failure this program
exists to prevent. The way back still exists in every state: with a valid token the
editor saves, and `off` written by hand takes effect on the next request.

## Consequences

- A POST from a page on another site, which cannot read this session's token, is
  answered 403 and runs nothing of its route: no file, row or queue changes. When it
  targets the configuration editor, the answer shows the editor holding the file on
  disk, with the forged text in a read-only box outside every form, so no press on that
  page writes the forged text.
- A POST without the token to a path that matches no route also answers 403, since the
  check runs before routing.
- After a restart with `VEDETTA_SECRET_KEY` unset, the first submit of a page opened
  before the restart is refused, with the reload instruction. Nothing else changes for
  the reader.
- A client that is not a browser and POSTs to the interface would need a session and its
  token. None exists in this repository: the scheduled run, the runner script and the AI
  review's worker do not call the interface.
- A settings file that does not parse already stopped every page that loads the
  configuration before this record, and still does; the configuration editor still opens
  then, and the check does not change either.

## What is not proven

The tests are in `tests/test_cross_site_guard.py`, with mutants in
`tests/mutations/cross_site.toml`. Known limits:

- The tests drive the application through Flask's test client. That a real browser sends
  the hidden field and the session cookie with each form is not exercised by a test.
- The forms are checked as rendered by the fixtures. A form that only renders in a state
  no fixture reaches would not be checked, and would fail visibly when pressed; `off`
  restores it.
- Framing is not covered. The interface sends no `X-Frame-Options` header and no
  `frame-ancestors` policy, so a page on another site can show it in a frame, where the
  reader's own presses carry the token; this record does not prevent that.
- DNS rebinding is not covered. No `Host` value is checked, so a page whose name is made
  to resolve to the interface's address reads the interface's pages as its own, the
  token included, and nothing in this record refuses it.
