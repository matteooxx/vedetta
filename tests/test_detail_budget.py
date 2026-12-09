"""Past its detail budget a poll leaves a new posting OUT and says so.

Recording a posting from the listing alone, with no advert text, lets the rule engine
judge it on a title: a gate that lives in prose never fires. So a posting whose advert
cannot be read this poll is not recorded; a note declares it, and a later poll reads it.
"""
from __future__ import annotations

from vedetta.adapters import workday
from vedetta.adapters.workday import WorkdayAdapter

ENDPOINT = "https://x.wd1.myworkdayjobs.com/wday/cxs/x/Site/jobs"
PUBLIC = "https://x.wd1.myworkdayjobs.com/Site"
SOURCE = {"endpoint": ENDPOINT}


class _Response:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class _Client:
    def __init__(self, entries):
        self.entries = entries
        self.detail_calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, headers=None):
        offset, limit = json["offset"], json["limit"]
        return _Response({"jobPostings": self.entries[offset: offset + limit],
                          "total": len(self.entries)})

    def get(self, url):
        self.detail_calls.append(url)
        n = url.rsplit("-", 1)[-1]
        return _Response({"jobPostingInfo": {
            "jobDescription": f"<p>Advert {n}</p>", "location": "Dublin, Ireland"}})


def _entries(n):
    return [{"title": f"Role {i}", "externalPath": f"/job/Dublin/Role-{i}",
             "locationsText": "2 Locations"} for i in range(n)]


def _fetch(monkeypatch, entries, **kwargs):
    monkeypatch.setattr(workday, "POLITE_DELAY", 0)
    adapter = WorkdayAdapter()
    client = _Client(entries)
    monkeypatch.setattr(adapter, "client", lambda: client)
    return adapter, adapter.fetch(SOURCE, **kwargs)


def _key(i):
    return f"/job/Dublin/Role-{i}"


def _deferral_notes(adapter):
    return [n for n in adapter.notes if "not read and not recorded on this poll" in n]


def test_workday_past_the_budget_a_new_posting_is_left_out_and_declared(monkeypatch):
    adapter, items = _fetch(monkeypatch, _entries(5), detail_budget=2)
    assert [i.platform_key for i in items] == [_key(0), _key(1)]
    assert all(f"Advert {n}" in i.text for n, i in enumerate(items))
    assert len(adapter.notes) == 1, adapter.notes
    note = adapter.notes[0]
    assert note.startswith("3 adverts were not read and not recorded on this poll")
    assert "detail budget of 2" in note
    assert f"{PUBLIC}{_key(2)}" in note and f"{PUBLIC}{_key(3)}" in note
    assert "and 1 more" in note
    assert adapter.incomplete is True, "a deferral sets incomplete"


def test_workday_the_deferred_posting_is_read_on_a_later_poll(monkeypatch):
    first, items = _fetch(monkeypatch, _entries(5), detail_budget=2)
    read = {i.platform_key for i in items}
    assert read == {_key(0), _key(1)}

    second, items = _fetch(monkeypatch, _entries(5), known_keys=set(read),
                           detail_budget=2)
    resighted = [i for i in items if i.resighting]
    fresh = [i for i in items if not i.resighting]
    assert {i.platform_key for i in resighted} == read and len(resighted) == 2
    assert [i.platform_key for i in fresh] == [_key(2), _key(3)]
    assert all(i.text for i in fresh)
    assert len(second.notes) == 1, second.notes
    assert second.notes[0].startswith(
        "1 advert was not read and not recorded on this poll")
    assert f"{PUBLIC}{_key(4)}" in second.notes[0]
    assert second.incomplete is True, "a deferral sets incomplete"

    known = read | {i.platform_key for i in fresh}
    third, items = _fetch(monkeypatch, _entries(5), known_keys=known, detail_budget=2)
    last = [i for i in items if not i.resighting]
    assert [i.platform_key for i in last] == [_key(4)]
    assert "Advert 4" in last[0].text
    assert third.notes == []


def test_workday_without_a_budget_every_posting_is_read_and_nothing_is_said(monkeypatch):
    adapter, items = _fetch(monkeypatch, _entries(5), detail_budget=None)
    assert len(items) == 5
    assert all(f"Advert {n}" in i.text for n, i in enumerate(items))
    assert adapter.notes == []


def test_workday_an_entry_with_no_path_is_still_emitted_past_a_spent_budget(monkeypatch):
    entries = _entries(2) + [{"title": "Pathless", "locationsText": "Cork"}]
    adapter, items = _fetch(monkeypatch, entries, detail_budget=1)
    titles = [i.title for i in items]
    assert "Pathless" in titles, "nothing can be read for it, so the budget is moot"
