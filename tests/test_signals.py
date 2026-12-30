import json
import os
from datetime import datetime, timezone

from agentforeman.collector import (
    KEEP_RESULTS,
    Collector,
    Transcript,
    now_ms,
    project_dir_name,
    repeating,
)
from agentforeman.control import Control, request_revision, write_json


def timestamp(at_ms):
    return datetime.fromtimestamp(at_ms / 1000, timezone.utc).isoformat()


def append(path, *rows):
    with path.open("a") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")


def assistant(sid, at, content, **kwargs):
    return {
        "type": "assistant",
        "sessionId": sid,
        "timestamp": timestamp(at),
        "message": {"content": content, **kwargs},
    }


def tool(tool_id, name, path):
    return {
        "type": "tool_use",
        "id": tool_id,
        "name": name,
        "input": {"file_path": path},
    }


def result(sid, at, tool_id, **kwargs):
    return {
        "type": "user",
        "sessionId": sid,
        "timestamp": timestamp(at),
        "message": {
            "content": [{"type": "tool_result", "tool_use_id": tool_id, **kwargs}],
        },
    }


def fixture_session(tmp_path, sid="test", **kwargs):
    claude = tmp_path / "claude"
    cwd = str(tmp_path / "work")
    folder = claude / "projects" / project_dir_name(cwd)
    folder.mkdir(parents=True, exist_ok=True)
    registry = claude / "sessions"
    registry.mkdir(exist_ok=True)
    (registry / f"{sid}.json").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": sid, "cwd": cwd, **kwargs})
    )
    return Collector(claude, tmp_path / "codex"), folder / f"{sid}.jsonl"


def test_fallback_needs_matching_identity(tmp_path):
    collector, path = fixture_session(tmp_path)
    t = now_ms() - 100
    append(
        path.with_name("other.jsonl"),
        assistant("other", t, [{"type": "text", "text": "Different session"}]),
    )
    assert collector.snapshot()["agents"][0]["transcript"] is None
    fresh = Collector(collector.claude, collector.codex)
    alias = path.with_name("alias.jsonl")
    append(alias, assistant("test", t, [{"type": "text", "text": "Correct session"}]))
    agent = fresh.snapshot()["agents"][0]
    assert agent["transcript"] == str(alias)
    assert agent["last_message"] == "Correct session"


def test_finished_work_and_a_new_user_prompt_do_not_need_a_decision(tmp_path):
    collector, path = fixture_session(tmp_path)
    at = now_ms() - 2000
    append(
        path,
        assistant(
            "test",
            at,
            [{"type": "text", "text": "18 proration tests passed."}],
            stop_reason="end_turn",
        ),
    )
    agent = collector.snapshot()["agents"][0]
    assert agent["attention"] == "finished"
    assert [event["kind"] for event in agent["changes"]] == ["agent_report"]
    append(
        path,
        {
            "type": "user",
            "sessionId": "test",
            "timestamp": timestamp(at + 1000),
            "message": {"content": "Run the next check"},
        },
    )
    assert collector.snapshot()["agents"][0]["attention"] is None


def test_provider_can_confirm_approval_without_a_local_hook(tmp_path):
    collector, _ = fixture_session(
        tmp_path,
        status="waiting",
        waitingFor="permission prompt",
    )
    snapshot = collector.snapshot()
    assert snapshot["agents"][0]["attention"] == "approval"
    assert snapshot["approvals"] == []
    assert snapshot["sources"]["claude"]["status"] == "ok"
    assert snapshot["sources"]["codex"]["status"] == "missing"


def test_a_stale_registry_wait_clears_after_new_user_input(tmp_path):
    at = now_ms() - 3000
    collector, path = fixture_session(
        tmp_path, status="waiting", waitingFor="input needed", statusUpdatedAt=at
    )
    append(
        path,
        assistant(
            "test",
            at,
            [{"type": "text", "text": "Do you want this?"}],
            stop_reason="end_turn",
        ),
    )
    assert collector.snapshot()["agents"][0]["attention"] == "input"
    append(
        path,
        {
            "type": "user",
            "sessionId": "test",
            "timestamp": timestamp(at + 1000),
            "message": {"content": "Yes"},
        },
    )
    assert collector.snapshot()["agents"][0]["attention"] is None


def test_registry_read_error_keeps_previous_session_with_source_status(tmp_path):
    collector, path = fixture_session(tmp_path)
    append(
        path, assistant("test", now_ms(), [{"type": "text", "text": "Latest reply"}])
    )
    before = collector.snapshot()
    registry = collector.claude / "sessions"
    registry.rename(collector.claude / "sessions_saved")
    registry.write_text("This fixture cannot be scanned as a directory.")
    snapshot = collector.snapshot()
    assert snapshot["agents"][0]["last_message"] == "Latest reply"
    assert snapshot["sources"]["claude"]["status"] == "error"
    assert (
        snapshot["sources"]["claude"]["last_ok_ms"]
        == before["sources"]["claude"]["last_ok_ms"]
    )


def test_request_remains_visible_when_its_registry_is_missing(tmp_path):
    control = Control(tmp_path / "control")
    collector = Collector(tmp_path / "claude", tmp_path / "codex", control)
    request = {
        "id": "live",
        "pid": os.getpid(),
        "session_id": "hook-session",
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": {"command": "make check"},
        "created_ms": now_ms(),
    }
    write_json(control.dir / "requests" / "live.json", request)
    snapshot = collector.snapshot()
    [agent] = snapshot["agents"]
    assert agent["source"] == "Claude hook" and agent["attention"] == "approval"
    assert not agent["controls"] and not agent["reply_ready"]
    [approval] = snapshot["approvals"]
    assert approval["cwd"] == str(tmp_path) and approval["reviewable"]
    assert approval["revision"] == request_revision(request)
    assert snapshot["sources"]["claude"]["status"] == "missing"


def test_failed_edit_does_not_create_a_conflict_or_change_event(tmp_path):
    collector, path = fixture_session(tmp_path)
    _, other = fixture_session(tmp_path, sid="other")
    at = now_ms() - 3000
    append(path, assistant("test", at, [tool("first", "Edit", "file.py")]))
    append(other, assistant("other", at, [tool("second", "Edit", "file.py")]))
    waiting = collector.snapshot()["agents"]
    for agent in waiting:
        overlap = agent["shared_files"][0]
        assert overlap["state"] == "pending"
        assert overlap["with"][0]["state"] == "pending"
    append(path, result("test", at + 1000, "first", is_error=True))
    append(other, result("other", at + 1000, "second"))
    by_id = {a["session_id"]: a for a in collector.snapshot()["agents"]}
    assert by_id["test"]["shared_files"] == []
    assert by_id["other"]["shared_files"] == []
    assert by_id["test"]["changes"][0]["kind"] == "failed"
    assert by_id["other"]["changes"][0]["kind"] == "edit"


def test_recent_count_is_independent_of_the_timeline_limit(tmp_path):
    path = tmp_path / "tests.jsonl"
    ts = now_ms() - 3000
    total = KEEP_RESULTS + 20
    with path.open("w") as stream:
        for i in range(total):
            tid = str(i)
            read = assistant("test", ts, [tool(tid, "Read", f"/work/{i}/README.md")])
            stream.write(json.dumps(read) + "\n")
            stream.write(json.dumps(result("test", ts + 5, tid)) + "\n")
    tr = Transcript(path)
    tr.update()
    assert sum(tr.activity(ts + 500)) == total
    assert not repeating(tr.recent())
    assert len(tr.results) == KEEP_RESULTS
    assert sum(tr.activity(ts + 30 * 60_000)) == 0


def test_malformed_rows_do_not_hide_later_calls_or_double_count_usage(tmp_path):
    path = tmp_path / "tests.jsonl"
    ts = now_ms() - 100
    original = assistant(
        "test",
        ts,
        [tool("first", "Read", "a.py")],
        id="message-1",
        usage={"input_tokens": 10, "output_tokens": 2},
    )
    append(
        path,
        original,
        {"type": "assistant", "message": "bad"},
        {"type": "attachment", "attachment": ["bad"]},
        assistant(
            "test",
            ts,
            [tool("first", "Read", "a.py")],
            id="message-1",
            usage={"input_tokens": "bad", "output_tokens": 5},
        ),
        assistant(
            "test",
            ts,
            [tool("second", "Read", "b.py")],
            id="message-2",
            usage={"cache_read_input_tokens": 6, "output_tokens": 3},
        ),
    )
    tr = Transcript(path)
    tr.update()
    assert sum(tr.activity(ts + 1)) == 2
    assert tr.usage == {"input": 10, "output": 8, "cache_read": 6, "cache_write": 0}
