"""Tests for livebrowser.py (dashboard Browser page helper). No network, no Chrome: fakes answer."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import livebrowser as lb  # noqa: E402


class FakeLink:
    def __init__(self, replies):
        self.replies, self.sent = list(replies), []

    def send(self, meta, jpeg=None):
        self.sent.append((meta, jpeg))
        return self.replies.pop(0) if self.replies else {"keep": False}


class FakeMirror:
    instances = []

    def __init__(self):
        self.applied, self.closed = [], False
        FakeMirror.instances.append(self)

    def snapshot(self):
        return {"tabs": [{"title": "t", "url": "https://example.com/", "active": True}], "w": 800, "h": 600}, b"\xff\xd8jpeg"

    def apply(self, ev):
        if ev["t"] == "boom":
            raise RuntimeError("bad")
        self.applied.append(ev)

    def close(self):
        self.closed = True


def setup(monkeypatch, replies, chrome=True):
    link = FakeLink(replies)
    FakeMirror.instances.clear()
    monkeypatch.setattr(lb, "config", lambda: ("https://dash.example", "tok"))
    monkeypatch.setattr(lb, "Link", lambda url, token: link)
    monkeypatch.setattr(lb, "start_chrome", lambda: chrome)
    monkeypatch.setattr(lb, "chrome_up", lambda: chrome)
    monkeypatch.setattr(lb, "Mirror", FakeMirror)
    monkeypatch.setattr(lb.time, "sleep", lambda s: None)
    return link


def test_streams_until_nobody_watches_and_applies_input(monkeypatch):
    link = setup(monkeypatch, [{"keep": True, "inputs": [{"t": "click", "x": 1, "y": 2}, {"t": "boom"}, {"t": "text", "s": "hi"}]},
                               {"keep": True}, {"keep": False}])
    assert lb.run() == 0
    assert len(link.sent) == 3 and all(j == b"\xff\xd8jpeg" for _, j in link.sent)
    m = FakeMirror.instances[0]
    assert [e["t"] for e in m.applied] == ["click", "text"]      # a failing event does not stop the others
    assert m.closed


def test_reports_when_chrome_cannot_start(monkeypatch):
    link = setup(monkeypatch, [], chrome=False)
    assert lb.run() == 1
    assert "Could not start" in link.sent[0][0]["error"] and link.sent[0][1] is None
    assert not FakeMirror.instances
