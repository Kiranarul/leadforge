"""PC agent: self-update, start link, background log. No network: git runs against local repos."""
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent  # noqa: E402


def git(folder, *args):
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@localhost", *args],
                   check=True, capture_output=True)


@pytest.fixture
def copies(tmp_path, monkeypatch):
    """(source repo, the agent's own clone of it)"""
    src, clone = tmp_path / "src", tmp_path / "clone"
    src.mkdir()
    git(src, "init", "-q")
    (src / "agent.py").write_text("v1")
    git(src, "add", "."); git(src, "commit", "-qm", "v1")
    subprocess.run(["git", "clone", "-q", str(src), str(clone)], check=True, capture_output=True)
    monkeypatch.setattr(agent, "HERE", clone)
    return src, clone


def commit_v2(src):
    (src / "agent.py").write_text("v2")
    git(src, "commit", "-qam", "v2")


def test_self_update_only_reports_real_changes(copies):
    src, clone = copies
    assert agent.self_update({}) is False
    commit_v2(src)
    assert agent.self_update({}) is True
    assert (clone / "agent.py").read_text() == "v2"
    assert agent.self_update({}) is False           # so a restart cannot loop


def test_self_update_can_be_turned_off(copies):
    src, clone = copies
    commit_v2(src)
    assert agent.self_update({"auto_update": False}) is False
    assert (clone / "agent.py").read_text() == "v1"


def test_self_update_never_overwrites_local_changes(copies):
    src, clone = copies
    commit_v2(src)
    (clone / "agent.py").write_text("my edit")
    assert agent.self_update({}) is False
    assert (clone / "agent.py").read_text() == "my edit"


def test_missing_git_is_not_fatal(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(agent, "HERE", tmp_path)

    def no_git(*a, **k):
        raise FileNotFoundError("git")
    monkeypatch.setattr(agent.subprocess, "run", no_git)
    assert agent.self_update({}) is False


def test_background_log_rotates(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "HERE", tmp_path)
    monkeypatch.setattr(sys, "stdout", None)        # what pythonw gives a program
    monkeypatch.setattr(sys, "stderr", None)
    (tmp_path / "agent.log").write_text("x" * (agent.LOG_MAX_BYTES + 1))
    agent.log_to_file()
    agent.say("hello")
    sys.stdout.close()
    assert (tmp_path / "agent.log").read_text(encoding="utf-8").endswith("hello\n")
    assert (tmp_path / "agent.log.1").stat().st_size > agent.LOG_MAX_BYTES


def test_start_link_must_point_at_this_copy(monkeypatch):
    winreg = pytest.importorskip("winreg")

    class Key:
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(winreg, "OpenKey", lambda *a: Key())
    for path, ok in ((agent.HERE / "agent.py", True), (Path("C:/other/agent.py"), False)):
        monkeypatch.setattr(winreg, "QueryValueEx", lambda k, n, p=path: (f'"pythonw.exe" "{p}" --background', 1))
        assert agent.has_start_link() is ok


def test_a_job_runs_on_the_newest_code(monkeypatch, tmp_path):
    did = []
    class Port:
        def bind(self, _addr): pass
    def stop(*_a):
        did.append("restart")
        raise SystemExit
    monkeypatch.setattr(agent, "HERE", tmp_path)
    monkeypatch.setattr(agent.sys, "argv", ["agent.py"])
    monkeypatch.setattr(agent.socket, "socket", Port)
    monkeypatch.setattr(agent, "load_config", lambda: ("https://dash.example", "t"))
    monkeypatch.setattr(agent, "self_update", lambda cfg=None: did.append("update") or did.count("update") == 2)
    monkeypatch.setattr(agent.Client, "post", lambda self, path, body: {"job": {"id": 1, "kind": "verify"}})
    monkeypatch.setattr(agent, "refresh_quota", lambda client: None)
    monkeypatch.setattr(agent, "run_job", lambda client, job: did.append("job"))
    monkeypatch.setattr(agent, "restart", stop)
    with pytest.raises(SystemExit):
        agent.main()
    assert did == ["update", "update", "job", "restart"]
