"""Live view of the collector Chrome for the dashboard's Browser page (added with agent 1.2.0).

The PC agent starts this helper when someone opens the Browser page. It starts the collector Chrome
(start-collector-chrome.cmd) if it is not running, then about once a second sends a JPEG of the shown
tab and the tab list to the dashboard (outbound HTTPS only) and replays the clicks, scrolls and keys
typed on that page. It stops by itself when nobody has looked for 45 seconds. Nothing is stored on
this PC except the Chrome profile that the collector Chrome already uses.

Usage (normally started by agent.py): python livebrowser.py
Reads the dashboard URL and token file path from agent.config.json, like agent.py.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CDP = os.environ.get("LEADFORGE_CDP_URL", "http://127.0.0.1:9222")
FRAME_S = 0.8                 # aim: one picture about every 0.8 s
JPEG_QUALITY = 55
SKIP_PREFIXES = ("devtools://", "chrome-extension://", "chrome://")


def say(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), "browser:", msg, flush=True)


def config() -> tuple[str, str]:
    p = HERE / "agent.config.json"
    cfg = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    url = (os.environ.get("LEADFORGE_DASHBOARD_URL") or cfg.get("url") or "").rstrip("/")
    tf = os.environ.get("LEADFORGE_AGENT_TOKEN_FILE") or cfg.get("token_file") or ""
    if not url or not tf or not Path(tf).exists():
        sys.exit("Missing config: agent.config.json with url and token_file.")
    return url, Path(tf).read_text(encoding="utf-8").strip()


class Link:
    """Sends one picture (or just a status) and gets back the input typed on the dashboard."""

    def __init__(self, url: str, token: str):
        self.url, self.token = url, token

    def send(self, meta: dict, jpeg: bytes | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.token}", "User-Agent": "leadforge-livebrowser/1.0",
                   "x-meta": urllib.parse.quote(json.dumps(meta, separators=(",", ":")))}
        headers["Content-Type"] = "image/jpeg" if jpeg else "application/octet-stream"
        req = urllib.request.Request(self.url + "/api/agent/browser", data=jpeg or b"", method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")


def chrome_up() -> bool:
    import socket
    u = urllib.parse.urlparse(CDP)
    try:
        with socket.create_connection((u.hostname or "127.0.0.1", u.port or 9222), timeout=1.5):
            return True
    except OSError:
        return False


def start_chrome() -> bool:
    if chrome_up():
        return True
    say("starting the collector Chrome")
    subprocess.run(["cmd", "/c", str(HERE / "start-collector-chrome.cmd")], cwd=HERE,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for _ in range(40):
        if chrome_up():
            time.sleep(2)
            return True
        time.sleep(0.5)
    return False


class Mirror:
    """Playwright attached to the collector Chrome over CDP; one tab is 'shown' at a time."""

    def __init__(self) -> None:
        from playwright.sync_api import sync_playwright
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.connect_over_cdp(CDP, timeout=15000)
        self.ctx = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
        self.shown = None

    def pages(self) -> list:
        ps = [p for p in self.ctx.pages if not p.is_closed() and not p.url.startswith(SKIP_PREFIXES)]
        if not ps:
            ps = [self.ctx.new_page()]
        return ps

    def current(self):
        ps = self.pages()
        if self.shown not in ps:
            self.shown = ps[-1]
        return self.shown

    def show(self, page) -> None:
        self.shown = page
        try:
            page.bring_to_front()
        except Exception:
            pass

    def snapshot(self) -> tuple[dict, bytes | None]:
        cur = self.current()
        tabs = []
        for p in self.pages():
            try:
                title = p.title()
            except Exception:
                title = ""
            tabs.append({"title": title[:120], "url": p.url[:300], "active": p is cur})
        meta: dict = {"tabs": tabs}
        jpeg = None
        try:
            w, h = cur.evaluate("[innerWidth, innerHeight]")
            meta["w"], meta["h"] = int(w), int(h)
            clip = {"x": 0, "y": 0, "width": w, "height": h}
            jpeg = cur.screenshot(type="jpeg", quality=JPEG_QUALITY, scale="css", timeout=6000, clip=clip,
                                  animations="allow", caret="initial")
        except Exception as e:
            meta["note"] = f"page busy ({type(e).__name__})"
        return meta, jpeg

    def apply(self, ev: dict) -> None:
        cur = self.current()
        t = ev.get("t")
        if t == "click":
            cur.mouse.click(ev["x"], ev["y"])
        elif t == "wheel":
            cur.mouse.move(ev["x"], ev["y"])
            cur.mouse.wheel(0, ev["dy"])
        elif t == "text":
            cur.keyboard.type(ev["s"], delay=15)
        elif t == "key":
            cur.keyboard.press(ev["k"])
        elif t == "nav":
            cur.goto(ev["url"], wait_until="commit", timeout=30000)
        elif t == "newtab":
            p = self.ctx.new_page()
            self.show(p)
            if ev.get("url"):
                p.goto(ev["url"], wait_until="commit", timeout=30000)
        elif t in ("tab", "close"):
            ps = self.pages()
            if 0 <= ev["i"] < len(ps):
                if t == "tab":
                    self.show(ps[ev["i"]])
                elif len(ps) > 1:
                    ps[ev["i"]].close()
        elif t == "back":
            cur.go_back(wait_until="commit", timeout=15000)
        elif t == "forward":
            cur.go_forward(wait_until="commit", timeout=15000)
        elif t == "reload":
            cur.reload(wait_until="commit", timeout=30000)

    def close(self) -> None:
        try:
            self.pw.stop()         # detaches only; the collector Chrome keeps running
        except Exception:
            pass


def run() -> int:
    url, token = config()
    link = Link(url, token)
    try:
        import playwright  # noqa: F401
    except ImportError:
        link.send({"error": "Playwright is not installed on the PC (pip install -r requirements-collect.txt)"})
        return 1
    if not start_chrome():
        link.send({"error": "Could not start the collector Chrome (is Google Chrome installed?)"})
        return 1
    try:
        m = Mirror()
    except Exception as e:
        link.send({"error": f"Could not attach to the collector Chrome ({type(e).__name__})"})
        return 1
    say("live view started")
    errors = 0
    try:
        while True:
            t0 = time.monotonic()
            if not chrome_up():
                link.send({"error": "The collector Chrome was closed. Press Open browser to start it again."})
                return 0
            try:
                meta, jpeg = m.snapshot()
            except Exception as e:      # tab closed mid-way etc.
                meta, jpeg = {"note": f"page changing ({type(e).__name__})"}, None
            try:
                resp = link.send(meta, jpeg)
                errors = 0
            except (urllib.error.URLError, OSError, ValueError) as e:
                errors += 1
                if errors >= 10:
                    say(f"dashboard not reachable ({type(e).__name__}); stopping")
                    return 1
                time.sleep(2)
                continue
            if not resp.get("keep"):
                say("nobody is watching; live view stopped")
                return 0
            for ev in resp.get("inputs") or []:
                try:
                    m.apply(ev)
                except Exception as e:
                    say(f"could not apply {ev.get('t')} ({type(e).__name__})")
            if resp.get("inputs"):
                time.sleep(0.25)         # let the page react before the next picture
            time.sleep(max(0.0, FRAME_S - (time.monotonic() - t0)))
    finally:
        m.close()


if __name__ == "__main__":
    try:
        sys.exit(run())
    except KeyboardInterrupt:
        sys.exit(0)
