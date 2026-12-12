"""LeadForge local agent: lets the Cloudflare dashboard run email verification on THIS PC.

GitHub runners cannot open port 25, so verification runs here. The agent polls the dashboard
(outbound HTTPS only, nothing listens on this PC), runs verify-local.ps1 when a job is queued,
and streams progress back. Standard library only.

Config (agent.config.json next to this file, git-ignored):
  {"url": "https://<worker>.workers.dev", "token_file": "C:/path/to/AGENT_TOKEN.txt",
   "key_files": {"APOLLO_API_KEY": "C:/path/to/apollo.txt", "HUNTER_API_KEY": "C:/path/to/hunter.txt"}}
"key_files" is optional and read by verify-local.ps1 (free enrichment). Supported names:
APOLLO_API_KEY, HUNTER_API_KEY, GETPROSPECT_API_KEY, LUSHA_API_KEY.
The dashboard's "collect" option adds -Collect (browser collectors; needs start-collector-chrome.cmd).
"""
from __future__ import annotations

import json
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

VERSION = "1.0.0"
HERE = Path(__file__).resolve().parent
POLL_S = 15
PUSH_S = 3
LOG_LINES = 80
PENDING_RE = re.compile(r"Verify-only: (\d+) row\(s\) pending across (\d+) domain")
PROGRESS_RE = re.compile(r"^PROGRESS (\d+)/(\d+)")
FINISHED_RE = re.compile(r"^(Verify-only finished: .*|STOPPED: .*|Nothing changed\. Done\.|Done\..*)$")


def say(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def load_config() -> tuple[str, str]:
    cfg_path = HERE / "agent.config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    url = (os.environ.get("LEADFORGE_DASHBOARD_URL") or cfg.get("url") or "").rstrip("/")
    token_file = os.environ.get("LEADFORGE_AGENT_TOKEN_FILE") or cfg.get("token_file") or ""
    if not url or not token_file or not Path(token_file).exists():
        sys.exit("Missing config: create agent.config.json with url and token_file (see agent.py).")
    return url, Path(token_file).read_text(encoding="utf-8").strip()


class Client:
    def __init__(self, url: str, token: str):
        self.url, self.token = url, token

    def post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(
            self.url + path, data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                     "User-Agent": f"leadforge-agent/{VERSION}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")


def kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def build_command(job: dict) -> list[str]:
    opts = job.get("options") or {}
    if job["kind"] == "selftest":
        py = HERE.parent / ".venv-leadforge" / "Scripts" / "python.exe"
        return [str(py if py.exists() else "python"), "-u", str(HERE / "leadforge.py"), "--selftest"]
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(HERE / "verify-local.ps1"),
           "-BudgetMinutes", str(max(5, min(int(opts.get("budget_minutes") or 60), 600)))]
    if opts.get("retry"):
        cmd.append("-RetryUnverified")
    if opts.get("enrich") is False:     # missing = on (verify-local.ps1 skips it when no keys are set)
        cmd.append("-NoEnrich")
    if opts.get("collect") is True:     # opt-in: browser collectors in the user's own signed-in Chrome
        cmd.append("-Collect")
    return cmd


def run_job(client: Client, job: dict) -> None:
    say(f"job {job['id']} ({job['kind']}) started")
    state = {"phase": "Starting", "done": 0, "total": None, "rows": None, "summary": ""}
    tail: deque[str] = deque(maxlen=LOG_LINES)
    lock = threading.Lock()
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen(build_command(job), cwd=HERE, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def reader():
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            with lock:
                if m := PROGRESS_RE.match(line):
                    state["done"], state["total"] = int(m[1]), int(m[2])
                    continue
                if line.startswith("==> "):
                    state["phase"] = line[4:]
                if m := PENDING_RE.search(line):
                    state["rows"], state["total"] = int(m[1]), int(m[2])
                if line.startswith("warning: in the working copy of"):
                    continue                    # git line-ending noise
                if line.startswith(("Verify-only finished", "STOPPED", "Result: ")):
                    state["summary"] = line     # the real outcome wins
                elif FINISHED_RE.match(line) and not state["summary"]:
                    state["summary"] = line
                tail.append(line)

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    cancelled = False
    while True:
        finished = proc.poll() is not None and not t.is_alive()
        with lock:
            body = {"job_id": job["id"], **state, "log": "\n".join(tail)}
        if finished:
            code = proc.returncode
            body["status"] = "cancelled" if cancelled else ("done" if code == 0 else "failed")
            body["exit_code"] = code
        try:
            resp = client.post("/api/agent/progress", body)
            if resp.get("cancel") and not cancelled and not finished:
                say(f"job {job['id']} cancel requested from the dashboard")
                cancelled = True
                kill_tree(proc)
        except (urllib.error.URLError, OSError, ValueError) as e:
            say(f"progress post failed ({type(e).__name__}); will retry")
            if finished:
                time.sleep(PUSH_S)
                continue        # keep trying to deliver the final status
        if finished:
            say(f"job {job['id']} finished: {body['status']} (exit {proc.returncode})")
            return
        time.sleep(PUSH_S)


def main() -> None:
    try:   # one agent per PC
        guard = socket.socket()
        guard.bind(("127.0.0.1", 47625))
    except OSError:
        sys.exit("Another LeadForge agent is already running on this PC.")
    url, token = load_config()
    client = Client(url, token)
    say(f"LeadForge agent {VERSION} connected to {url}. Leave this window open; Ctrl+C to stop.")
    hello = {"host": platform.node(), "version": VERSION}
    errors = 0
    while True:
        try:
            resp = client.post("/api/agent/poll", hello)
            if errors:
                say("dashboard reachable again")
            errors = 0
            if job := resp.get("job"):
                run_job(client, job)
                continue
        except urllib.error.HTTPError as e:
            errors += 1
            if e.code in (401, 403):
                sys.exit("The dashboard refused this agent's token (401/403). Check token_file.")
            say(f"dashboard error HTTP {e.code}")
        except (urllib.error.URLError, OSError, ValueError) as e:
            errors += 1
            if errors in (1, 10) or errors % 100 == 0:
                say(f"dashboard not reachable ({type(e).__name__}); retrying")
        time.sleep(POLL_S if errors < 10 else 60)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        say("stopped")
