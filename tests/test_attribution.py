"""Keep permission requests open when transcript identity is unclear."""

import json

from test_controls import add_rows, call_row, finish, one_file, result_row, start_hook

from agentforeman.agentforeman_hook import agent_transcript, answered, find_call
from agentforeman.control import Control

INPUT = {"command": "make check"}
PAYLOAD = {"session_id": "first", "tool_name": "Bash", "tool_input": INPUT}


def test_identical_calls_do_not_guess_which_one_was_answered(tmp_path):
    path = tmp_path / "first.jsonl"
    add_rows(
        path,
        call_row("waiting", INPUT),
        call_row("finished", INPUT),
        result_row("finished"),
    )
    control = Control(tmp_path / "control")
    hook = start_hook(
        "permission", {**PAYLOAD, "transcript_path": str(path)}, control.dir
    )
    try:
        pending = json.loads(one_file(control.dir / "requests").read_text())
        assert pending["tool_use_id"] is None
        assert control.decide(pending["id"], "deny") is None
        output, _ = finish(hook)
        decision = json.loads(output)["hookSpecificOutput"]["decision"]
        assert decision["behavior"] == "deny"
    finally:
        if hook.poll() is None:
            hook.terminate()
            hook.wait(5)


def test_explicit_tool_id_selects_the_right_identical_call(tmp_path):
    path = tmp_path / "first.jsonl"
    add_rows(path, call_row("one", INPUT), call_row("two", INPUT), result_row("two"))
    assert find_call(path, {**PAYLOAD, "tool_use_id": "one"})[:2] == ("one", False)
    assert find_call(path, {**PAYLOAD, "tool_use_id": "two"})[:2] == ("two", True)


def test_other_session_and_subagent_results_do_not_close_a_call(tmp_path):
    path = tmp_path / "first.jsonl"
    add_rows(
        path,
        {"type": "assistant", "message": "Unrecognized shape"},
        {**call_row("one", INPUT), "sessionId": "first"},
        {**call_row("different", INPUT), "sessionId": "second"},
        {**result_row("one"), "sessionId": "second"},
        {**result_row("one"), "sessionId": "first", "agentId": "other-agent"},
    )
    tool_id, finished, offset = find_call(path, PAYLOAD)
    assert tool_id == "one" and not finished
    add_rows(path, {**result_row("one"), "sessionId": "second"})
    finished, offset = answered(path, offset, tool_id, PAYLOAD)
    assert not finished
    add_rows(path, {**result_row("one"), "sessionId": "first"})
    assert answered(path, offset, tool_id, PAYLOAD)[0]


def test_subagent_without_its_own_transcript_still_gets_a_request(tmp_path):
    path = tmp_path / "first.jsonl"
    add_rows(path, call_row("parent-call", INPUT), result_row("parent-call"))
    payload = {**PAYLOAD, "agent_id": "agent-one", "transcript_path": str(path)}
    control = Control(tmp_path / "control")
    hook = start_hook("permission", payload, control.dir)
    try:
        pending = json.loads(one_file(control.dir / "requests").read_text())
        assert pending["agent_id"] == "agent-one" and pending["tool_use_id"] is None
        assert control.decide(pending["id"], "deny") is None
        finish(hook)
    finally:
        if hook.poll() is None:
            hook.terminate()
            hook.wait(5)


def test_direct_subagent_transcript_path_is_supported(tmp_path):
    path = tmp_path / "first" / "subagents" / "agent-agent-one.jsonl"
    call = {**call_row("one", INPUT), "sessionId": "first", "agentId": "agent-one"}
    add_rows(path, call)
    payload = {**PAYLOAD, "agent_id": "agent-one", "transcript_path": str(path)}
    assert agent_transcript(payload) == str(path)
    assert find_call(path, payload)[:2] == ("one", False)
