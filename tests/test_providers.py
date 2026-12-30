"""Exercise the provider bridge with temporary settings and isolated repositories."""

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from agentforeman import cli, codex
from agentforeman.control import Control, now_ms
from agentforeman.providers import IntegratedCollector, merge_sessions
from agentforeman.server import Hub
from agentforeman.workspace import Workspaces


def test_claude_native_and_background_status_match_by_identity():
    one = {"sessionId": "one", "pid": os.getpid(), "cwd": "/a", "status": "idle"}
    prompt = {**one, "status": "waiting", "waitingFor": "input needed"}
    two = {"sessionId": "two", "state": "working", "kind": "background", "cwd": "/b"}
    merged = merge_sessions([one], [prompt, two, {"cwd": "/a", "status": "busy"}, None])
    assert merged[0]["waitingFor"] == "input needed"
    assert merged[1]["status"] == "busy"
    assert one["status"] == "idle"
    assert merge_sessions(
        [one], [{**prompt, "pid": 123456}, {**prompt, "cwd": "/b"}]
    ) == [one]


def test_health_refresh_does_not_replay_unchanged_data():
    h = Hub(None)

    def sample(t):
        return {
            "generated_at": t,
            "agents": [{"name": "example"}],
            "sources": {"claude": {"last_ok_ms": t, "status": "ok"}},
        }

    t = now_ms()
    h.publish(sample(t))
    h.publish(sample(t + 1))
    assert h.version == 1 and not h.health()["stale"]
    h.publish(None)
    assert (
        h.version == 2
        and h.state["stale"]
        and h.state["agents"][0]["name"] == "example"
    )
    h.publish(sample(t + 2))
    assert h.version == 3 and not h.health()["stale"]


def test_doctor_checks_hook_copy_and_settings_without_writing(
    tmp_path, monkeypatch, capsys
):
    folder, claude, cx = tmp_path / "control", tmp_path / "claude", tmp_path / "codex"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(cx))
    control = ["--control-dir", str(folder)]
    doctor = ["doctor", "--json", *control]
    assert cli.main(doctor) == 0
    assert not list(tmp_path.iterdir())
    assert cli.main(["install", *control]) == 0
    capsys.readouterr()
    assert cli.main(doctor) == 0
    assert json.loads(capsys.readouterr().out)["claude hooks"]["status"] == "ok"
    (folder / "hooks" / "agentforeman_hook.py").write_text("older")
    assert cli.main(doctor) == 1
    assert cli.main(["install", *control]) == 0
    (claude / "settings.json").write_text("{}")
    assert cli.main(doctor) == 1
    assert cli.main(["uninstall", *control]) == 0
    cx.mkdir()
    (cx / "state_5.sqlite").write_bytes(b"invalid database")
    assert cli.main(doctor) == 1


def test_codex_review_via_installed_command_and_lifecycle(tmp_path):
    settings = tmp_path / "example home" / "hooks.json"
    folder = tmp_path / "control area"
    settings.parent.mkdir()
    other = {
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo sample"}]}]}
    }
    settings.write_text(json.dumps(other))
    args = ["--control-dir", str(folder), "--settings", str(settings)]
    data = {
        "hook_event_name": "PermissionRequest",
        "session_id": "thread",
        "turn_id": "t1",
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": {"command": "make build"},
    }

    def command():
        cfg = json.loads(settings.read_text())
        return shlex.split(
            cfg["hooks"]["PermissionRequest"][0]["hooks"][0]["command"], comments=True
        )

    assert cli.main(["install-codex", *args]) == 0
    assert (
        subprocess.run(
            command(),
            input=json.dumps(data),
            cwd=tmp_path,
            text=True,
            capture_output=True,
            timeout=10,
            check=True,
        ).stdout
        == ""
    )
    ctl = Control(folder)
    collector = IntegratedCollector(tmp_path / "c", settings.parent, ctl)
    first = collector.snapshot()["agents"][0]
    assert first["provider"] == "codex" and first["attention"] == "uncertain"
    assert not first["controls"] and not first["approval"]
    assert (
        "make build" not in next((folder / "observations").glob("*.json")).read_text()
    )
    assert cli.main(["install-codex", *args, "--approvals"]) == 0
    assert len(json.loads(settings.read_text())["hooks"]["PermissionRequest"]) == 1
    # Without the page, even an opted-in hook defers immediately to Codex.
    codex.observe(folder, data, True)
    assert not ctl.open_requests()
    (folder / "listening").touch()
    process = subprocess.Popen(
        command(),
        cwd=tmp_path,
        text=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        process.stdin.write(json.dumps(data))
        process.stdin.close()
        for _ in range(160):
            (folder / "listening").touch()
            if ctl.open_requests():
                break
            assert process.poll() is None
            time.sleep(0.05)
        state = collector.snapshot()
        a = state["approvals"][0]
        assert a["reviewable"] and a["detail"] == "make build" and not a["rule_ok"]
        err, result = ctl.decide_request(
            a["request_id"], "deny", "Run the unit suite first.", a["revision"]
        )
        assert not err and result[0]["status"] == "submitted"
        assert process.wait(timeout=5) == 0
        output = json.loads(process.stdout.read())["hookSpecificOutput"]
        assert output == {
            "hookEventName": "PermissionRequest",
            "decision": {"behavior": "deny", "message": "Run the unit suite first."},
        }
        assert not ctl.open_requests()
        assert {r["status"] for r in ctl.history()} == {"submitted", "ack"}
    finally:
        if process.poll() is None:
            (folder / "listening").unlink(missing_ok=True)
            process.wait(timeout=5)
    codex.observe(
        folder,
        {**data, "hook_event_name": "PostToolUse", "tool_response": {"exit_code": 2}},
        True,
    )
    assert "exit 2" in collector.snapshot()["agents"][0]["changes"][0]["label"]
    codex.observe(folder, {**data, "hook_event_name": "Stop"}, True)
    completed = collector.snapshot()["agents"][0]
    assert completed["attention"] == "finished"
    assert any("exit 2" in c["label"] for c in completed["changes"])
    assert cli.main(["uninstall-codex", *args]) == 0
    assert json.loads(settings.read_text()) == other
    assert cli.main(["clear-history", "--control-dir", str(folder)]) == 0
    assert not ctl.history() and not collector.snapshot()["agents"]


def test_worktree_overlap_and_check_freshness(tmp_path):
    root, peer = tmp_path / "repo", tmp_path / "other"
    root.mkdir()

    def git(*args):
        return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

    git("init", "-q")
    (root / "README.md").write_text("one")
    git("add", "README.md")
    git(
        "-c",
        "user.name=fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "Initial",
    )
    git("worktree", "add", "--detach", str(peer), "HEAD")
    folder = tmp_path / "control"

    def check(code):
        return cli.main(
            [
                "check",
                "--control-dir",
                str(folder),
                "--cwd",
                str(root),
                "--",
                sys.executable,
                "-c",
                f"raise SystemExit({code})",
            ]
        )

    def read():
        workspaces = Workspaces(folder)
        agents = [{"cwd": str(root)}, {"cwd": str(peer)}]
        workspaces.next = time.monotonic() + 100
        workspaces.sample({str(root), str(peer)})
        workspaces.attach(agents)
        return [a["workspace"] for a in agents]

    assert check(0) == 0
    left, right = read()
    assert left["checks"][0]["status"] == "passed" and right["checks"] == []
    assert check(3) == 3 and read()[0]["checks"][0]["status"] == "failed"
    for tree in (root, peer):
        Path(tree, "README.md").write_text("two")
    left, right = read()
    assert left["overlap"] == right["overlap"] == ["README.md"]
    assert left["checks"][0]["status"] == "stale"
