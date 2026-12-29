"""LeadForge local agent: lets the Cloudflare dashboard run email verification on THIS PC.

GitHub runners cannot open port 25, so verification runs here. The agent polls the dashboard
(outbound HTTPS only, nothing listens on this PC), runs verify-local.ps1 when a job is queued,
and streams progress back. Standard library only.

Config (agent.config.json next to this file, git-ignored):
  {"url": "https://<worker>.workers.dev", "token_file": "C:/path/to/AGENT_TOKEN.txt",
   "key_files": {"HUNTER_API_KEY": ["C:/path/to/hunter1.txt", "C:/path/to/hunter2.txt"],
                 "LUSHA_API_KEY": "C:/path/to/lusha.txt"}}
"key_files" is optional and accepts a single file path or a list of file paths (or plural *_KEYS).
Enabled keys saved in the dashboard Settings -> API keys tab are also fetched automatically in memory.
HUNTER_API_KEY, GETPROSPECT_API_KEY, LUSHA_API_KEY, APOLLO_API_KEY (company details only),
QUICKEMAILVERIFICATION_API_KEY (email check through an API, for rows SMTP could not settle).
The agent also reports each lead source's free limits (leadforge.py --quota: free balance calls only)
at start, after every job, every 6 hours and when the dashboard asks. "data_dir" (optional) is the
private data repo, default ../leadforge-data. That repo is pulled first, so the numbers include
what the GitHub runs used.

The agent keeps itself current: at start and every 6 hours, while idle, it fast-forwards this folder
to the latest code and restarts when something changed ("auto_update": false turns that off).

  agent.py               run in a console window (start-agent.cmd)
  agent.py --background  no window, output goes to agent.log (what agent-setup.ps1 registers for
                         sign-in and for the dashboard's "Start PC agent" button)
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

VERSION = "1.6.0"
HERE = Path(__file__).resolve().parent
POLL_S = 10
PUSH_S = 3
LOG_LINES = 80
LOG_MAX_BYTES = 1_000_000
START_LINK = "leadforge-agent"      # leadforge-agent://start, registered by agent-setup.ps1
QUOTA_EVERY_S = 6 * 3600
QUOTA_KEYS = ("HUNTER_API_KEY", "GETPROSPECT_API_KEY", "LUSHA_API_KEY", "APOLLO_API_KEY",
              "QUICKEMAILVERIFICATION_API_KEY")
PENDING_RE = re.compile(r"Verify-only: (\d+) row\(s\) pending across (\d+) domain")
PROGRESS_RE = re.compile(r"^PROGRESS (\d+)/(\d+)")
FINISHED_RE = re.compile(r"^(Verify-only finished: .*|STOPPED: .*|Nothing changed\. Done\.|Done\..*)$")


def say(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def read_config() -> dict:
    cfg_path = HERE / "agent.config.json"
    return json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}


def data_dir(cfg: dict | None = None) -> Path:
    cfg = cfg if cfg is not None else read_config()
    return Path(cfg.get("data_dir") or HERE.parent / "leadforge-data")


def git(folder: Path, *args: str, timeout: int = 90) -> tuple[int, str]:
    """Run git quietly. It never asks for a sign-in: nobody is looking at a background agent."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    try:
        r = subprocess.run(["git", "-C", str(folder), *args], env=env, timeout=timeout, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return r.returncode, r.stdout.decode("utf-8", "replace").strip()


def self_update(cfg: dict | None = None) -> bool:
    """Fast-forward this folder to the latest code. True when the code changed (restart needed)."""
    cfg = cfg if cfg is not None else read_config()
    if cfg.get("auto_update") is False or not (HERE / ".git").exists():
        return False
    code, before = git(HERE, "rev-parse", "HEAD")
    if code != 0:
        return False
    if git(HERE, "pull", "--ff-only", "--quiet")[0] != 0:
        say("could not update the agent code; continuing with this version")
        return False
    return git(HERE, "rev-parse", "HEAD")[1] not in ("", before)


def restart(guard: socket.socket, background: bool) -> None:
    say("new version downloaded; restarting")
    guard.close()                       # the new copy needs the one-agent-per-PC port
    cmd = [sys.executable, "-u", str(HERE / "agent.py"), *sys.argv[1:]]
    if background:
        subprocess.Popen(cmd, cwd=HERE, stdin=subprocess.DEVNULL)
        sys.exit(0)
    sys.exit(subprocess.call(cmd, cwd=HERE))      # keep the console window attached


def has_start_link() -> bool:
    """True when the dashboard's "Start PC agent" button can start THIS copy (Windows only)."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{START_LINK}\shell\open\command") as k:
            return str(HERE / "agent.py").lower() in str(winreg.QueryValueEx(k, "")[0]).lower()
    except (ImportError, OSError):
        return False


def log_to_file() -> None:
    """--background runs under pythonw, which has no console: send all output to agent.log."""
    path = HERE / "agent.log"
    try:
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            path.replace(path.with_suffix(".log.1"))
    except OSError:
        pass                            # another process still has it open; keep appending
    sys.stdout = sys.stderr = open(path, "a", encoding="utf-8", errors="replace", buffering=1)


def load_config() -> tuple[str, str]:
    cfg = read_config()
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
    return cmd


def apply_key_env(env: dict, cfg: dict | None = None) -> dict:
    """Expose key file paths (single or list) and dashboard key access without reading secrets."""
    cfg = cfg if cfg is not None else read_config()
    if cfg.get("url") and not env.get("LEADFORGE_DASHBOARD_URL"):
        env["LEADFORGE_DASHBOARD_URL"] = str(cfg["url"]).rstrip("/")
    if cfg.get("token_file") and Path(cfg["token_file"]).exists() and not env.get("LEADFORGE_AGENT_TOKEN_FILE"):
        env["LEADFORGE_AGENT_TOKEN_FILE"] = str(cfg["token_file"])
    files = cfg.get("key_files") or {}
    for name in QUOTA_KEYS:
        for entry_name in (name, name + "S"):
            raw = files.get(entry_name)
            if not raw:
                continue
            paths = raw if isinstance(raw, list) else [raw]
            for raw_path in paths:
                p = str(raw_path or "").strip()
                if not p or not Path(p).exists():
                    continue
                if entry_name == name + "S" and not env.get(name + "S_FILE"):
                    env[name + "S_FILE"] = p
                    continue
                if not env.get(name + "_FILE"):
                    env[name + "_FILE"] = p
                    continue
                slot = 2
                while env.get(f"{name}_{slot}_FILE") or env.get(f"{name}_{slot}"):
                    slot += 1
                env[f"{name}_{slot}_FILE"] = p
    return env


def run_job(client: Client, job: dict) -> None:
    say(f"job {job['id']} ({job['kind']}) started")
    state = {"phase": "Starting", "done": 0, "total": None, "rows": None, "summary": ""}
    tail: deque[str] = deque(maxlen=LOG_LINES)
    lock = threading.Lock()
    env = apply_key_env(dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8"))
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


def python_exe() -> str:
    venv = HERE.parent / ".venv-leadforge" / "Scripts" / "python.exe"
    return str(venv if venv.exists() else sys.executable)


def quota_env() -> dict:
    """Key FILE paths from agent.config.json (the keys themselves are never read here)."""
    return apply_key_env(dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8"))


def refresh_quota(client: Client) -> None:
    """Run leadforge.py --quota and send the result (no keys in it) to the dashboard."""
    repo = data_dir()
    if (repo / ".git").exists() and git(repo, "pull", "--ff-only", "--quiet")[0] != 0:
        say("could not update the data folder; limits may miss the latest GitHub runs")
    out = repo / "out"
    body: dict = {}
    try:
        r = subprocess.run([python_exe(), "-u", str(HERE / "leadforge.py"), "--quota", "--out", str(out)],
                           cwd=HERE, env=quota_env(), capture_output=True, stdin=subprocess.DEVNULL, timeout=120,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        line = next((x for x in r.stdout.decode("utf-8", "replace").splitlines() if x.startswith("QUOTA_JSON ")), "")
        body = {"quota": json.loads(line[len("QUOTA_JSON "):])} if line else {"error": f"limits check failed (exit {r.returncode})"}
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        body = {"error": f"limits check failed ({type(e).__name__})"}
    try:
        client.post("/api/agent/quota", body)
        say("limits sent to the dashboard" if "quota" in body else body["error"])
    except (urllib.error.URLError, OSError, ValueError) as e:
        say(f"could not send limits ({type(e).__name__})")


def main() -> None:
    background = "--background" in sys.argv[1:]
    if background:
        log_to_file()
    try:   # one agent per PC
        guard = socket.socket()
        guard.bind(("127.0.0.1", 47625))
    except OSError:
        sys.exit("Another LeadForge agent is already running on this PC.")
    (HERE / "agent.pid").write_text(str(os.getpid()), encoding="ascii")     # agent-setup.ps1 stops it by this
    if self_update():
        restart(guard, background)
    url, token = load_config()
    client = Client(url, token)
    say(f"LeadForge agent {VERSION} connected to {url}." +
        ("" if background else " Leave this window open; Ctrl+C to stop."))
    hello = {"host": platform.node(), "version": VERSION, "launch": has_start_link()}
    errors = 0
    last_quota = 0.0
    while True:
        try:
            if time.monotonic() - last_quota > QUOTA_EVERY_S or not last_quota:
                if last_quota and self_update():
                    restart(guard, background)
                last_quota = time.monotonic()
                refresh_quota(client)
            resp = client.post("/api/agent/poll", hello)
            if errors:
                say("dashboard reachable again")
            errors = 0
            if job := resp.get("job"):
                updated = self_update()     # the job starts its own process, so it already runs the newest code
                run_job(client, job)
                last_quota = time.monotonic()
                refresh_quota(client)       # credits changed during the run
                if updated:
                    restart(guard, background)
                continue
            if resp.get("quota_refresh"):
                last_quota = time.monotonic()
                refresh_quota(client)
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
