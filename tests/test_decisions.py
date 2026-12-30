"""Tests for fixed request selections and control receipts."""

import json
import os

from test_controls import add_rows, finish, one_file, reply_payload, start_hook

from agentforeman.control import Control, hook, now_ms, request_revision, write_json


def request(folder, rid="one", **fields):
    data = {
        "id": rid,
        "pid": os.getpid(),
        "session_id": "session-1",
        "cwd": "/work/app",
        "tool_name": "Bash",
        "tool_input": {"command": "make test"},
        **fields,
    }
    write_json(folder / "requests" / f"{rid}.json", data)
    return data


def selection(*rows):
    return [
        {"request_id": row["id"], "revision": request_revision(row)} for row in rows
    ]


def test_stale_entries_are_reported_without_replacing_them(tmp_path):
    ctl = Control(tmp_path)
    keep = request(tmp_path, "keep")
    edited = request(tmp_path, "edited")
    expired = request(tmp_path, "expired", expires_ms=now_ms() - 1)
    closed = request(tmp_path, "closed")
    request(tmp_path, "edited", cwd="/work/other")
    (tmp_path / "requests" / "closed.json").unlink()
    choices = selection(keep, edited, expired, closed)
    err, results = ctl.decide_selection(choices, "allow")
    assert err is None
    assert results == [
        {"request_id": "keep", "status": "submitted"},
        {"request_id": "edited", "status": "changed"},
        {"request_id": "expired", "status": "expired"},
        {"request_id": "closed", "status": "expired"},
    ]
    assert [p.stem for p in (tmp_path / "decisions").glob("*.json")] == ["keep"]
    assert ctl.approval_counts() == {}


def test_duplicate_selection_has_no_side_effects(tmp_path):
    ctl = Control(tmp_path)
    row = request(tmp_path)
    assert ctl.decide_selection(selection(row, row), "allow") == ("bad request", [])
    assert not (tmp_path / "decisions").exists()


def test_incomplete_and_native_requests_are_not_actionable(tmp_path):
    ctl = Control(tmp_path)
    ask = request(tmp_path, "ask", tool_name="AskUserQuestion")
    cut = request(tmp_path, "cut", input_truncated=True)
    mcp = request(tmp_path, "mcp", tool_name="mcp__tool__action")
    err, results = ctl.decide_selection(selection(ask, cut, mcp), "allow")
    assert err is None
    assert [row["status"] for row in results] == ["native_review"] * 3
    assert not (tmp_path / "decisions").exists()


def test_permission_receipt_records_provider_response_without_private_text(tmp_path):
    ctl = Control(tmp_path)
    payload = {
        "session_id": "sid",
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": {"command": "make package"},
    }
    process = start_hook("permission", payload, tmp_path)
    pending = json.loads(one_file(tmp_path / "requests").read_text())
    [choice] = selection(pending)
    err, results = ctl.decide_request(
        choice["request_id"],
        "deny",
        "Run the unit checks first.",
        choice["revision"],
    )
    assert err is None and results[0]["status"] == "submitted"
    stdout, _ = finish(process)
    decision = json.loads(stdout)["hookSpecificOutput"]["decision"]
    assert decision["message"] == "Run the unit checks first."
    history = ctl.history()
    assert {row["status"] for row in history} == {"submitted", "ack"}
    assert all(
        row["provider"] == "claude" and row["behavior"] == "deny" for row in history
    )
    encoded = json.dumps(history)
    assert "make package" not in encoded and "Run the unit checks" not in encoded


def test_native_reply_wins_when_already_present(tmp_path):
    ctl = Control(tmp_path)
    payload, transcript = reply_payload(tmp_path)
    process = start_hook("reply", payload, tmp_path)
    pending = json.loads(one_file(tmp_path / "waiting").read_text())
    add_rows(
        transcript,
        {"type": "user", "message": {"content": "Continue in this session."}},
    )
    assert (
        ctl.reply(pending["session_id"], "AgentForeman reply.", pending["id"]) is None
    )
    stdout, stderr = finish(process)
    assert stdout == stderr == ""
    assert process.returncode == 0
    assert {row["status"] for row in ctl.history()} == {"submitted", "outside"}


def test_reply_to_older_wait_id_is_refused(tmp_path):
    ctl = Control(tmp_path)
    write_json(
        tmp_path / "waiting" / "session-1.json",
        {"id": "new-turn", "pid": os.getpid(), "session_id": "session-1"},
    )
    assert ctl.reply("session-1", "Old reply", "old-turn") == "not waiting"
    assert ctl.reply("session-1", "Fresh reply", "new-turn") is None
    assert ctl.reply("session-1", "Later reply", "new-turn") == "already answered"
    assert (
        json.loads((tmp_path / "replies" / "session-1.new-turn.json").read_text())[
            "text"
        ]
        == "Fresh reply"
    )


def test_scoped_and_observed_rules_are_separate(tmp_path, monkeypatch):
    ctl = Control(tmp_path)
    monkeypatch.setattr(hook, "HOME", tmp_path)
    rule = "Bash(make test)"
    cwd = str(tmp_path.resolve())
    msg = {
        "session_id": "one",
        "tool_name": "Bash",
        "tool_input": {"command": "make test"},
        "cwd": cwd,
    }
    assert ctl.change_rules("add", rule, cwd=cwd, observe=True) is None
    assert ctl.change_rules("add", rule, cwd=cwd, session_id="one") is None
    observed = hook.rule_entry(msg, observe=True)
    assert observed["observe"] is True
    assert hook.log_auto(msg, observed, "observe")
    assert hook.rule_entry(msg) is None
    assert ctl.change_rules("enable", enabled=True) is None
    allowed = hook.rule_entry(msg)
    assert allowed["session_id"] == "one"
    assert hook.log_auto(msg, allowed)
    assert hook.rule_entry({**msg, "session_id": "two"}) is None
    assert hook.rule_entry({**msg, "cwd": str(tmp_path / "other")}) is None
    preview, active = ctl.rules_state()["items"]
    assert (preview["observed_hits"], preview["hits"]) == (1, 0)
    assert (active["observed_hits"], active["hits"]) == (0, 1)
    assert ctl.change_rules("remove", rule_id=active["rule_id"]) is None
    assert hook.rule_entry(msg) is None
    assert hook.rule_entry(msg, observe=True)["observe"] is True
