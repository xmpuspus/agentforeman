"""Optional Codex hooks. Only a live explicit review may return a decision."""

import json
import os
import shlex
import sys
import time
import uuid
from pathlib import Path

from agentforeman import install
from agentforeman.control import now_ms, read_json, safe_id, write_json

EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PermissionRequest",
    "PostToolUse",
    "Stop",
    "SessionEnd",
)
LIFETIME_MS = 24 * 3600 * 1000
WAIT_S = 90


def entries(folder, approvals):
    # Isolate Python from the project that triggered the hook. Support source
    # checkouts as well as installed scripts without depending on shell PATH.
    root = str(Path(__file__).resolve().parent.parent)
    script = f"import sys; sys.path.insert(0,{root!r}); from agentforeman.cli import main; sys.exit(main())"
    command = [
        sys.executable,
        "-I",
        "-c",
        script,
        "codex-hook",
        "--control-dir",
        str(folder),
    ]
    if approvals:
        command.append("--approvals")
    for event in EVENTS:
        yield (
            event,
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": shlex.join(command) + " # agentforeman-hook-codex",
                        "timeout": WAIT_S + 10
                        if event == "PermissionRequest" and approvals
                        else 10,
                    }
                ]
            },
        )


def configure(args):
    path = Path(args.settings).expanduser().absolute()
    folder = Path(args.control_dir).expanduser().absolute()
    cfg = read_json(path) if path.exists() else {}
    if not isinstance(cfg, dict) or not isinstance(cfg.get("hooks", {}), dict):
        raise SystemExit("Expected a JSON object with a hooks object. Nothing changed.")
    hooks = cfg.setdefault("hooks", {})
    if any(not isinstance(hooks.get(k, []), list) for k in EVENTS):
        raise SystemExit("Expected hook groups to be arrays. Nothing changed.")
    removing = args.command == "uninstall-codex"
    if path.exists():
        install.backup(path)
    install.strip_ours(cfg)
    marker = folder / "codex-install.json"
    if removing:
        if path.exists():
            install.write_settings(path, cfg)
        marker.unlink(missing_ok=True)
        print("Removed AgentForeman hooks from Codex. Restart Codex.")
        return 0
    for event, group in entries(folder, args.approvals):
        hooks.setdefault(event, []).append(group)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    install.write_settings(path, cfg)
    write_json(marker, {"settings_path": str(path), "approvals": args.approvals})
    print(
        "Codex approval routing configured."
        if args.approvals
        else "Codex observation configured."
    )
    print("Restart Codex. Review and trust the commands in /hooks before use.")
    return 0


def listening(folder):
    try:
        return 0 <= time.time() - (folder / "listening").stat().st_mtime < 10
    except OSError:
        return False


def permission(folder, data, sid):
    from agentforeman.agentforeman_hook import record_receipt, request_revision
    from agentforeman.control import reviewable

    created = now_ms()
    rid = uuid.uuid4().hex
    req = {
        "id": rid,
        "session_id": sid,
        "provider": "codex",
        "pid": os.getpid(),
        "created_ms": created,
        "expires_ms": created + WAIT_S * 1000,
        "turn_id": data.get("turn_id"),
        "cwd": data.get("cwd"),
        "tool_name": data.get("tool_name"),
        "tool_input": data.get("tool_input"),
        "tool_use_id": safe_id(data.get("tool_use_id")),
    }
    if (
        req["tool_name"] not in ("Bash", "apply_patch")
        or not req["turn_id"]
        or not req["cwd"]
        or not reviewable(req)
        or not listening(folder)
    ):
        return
    parent = os.getppid()
    rev = request_revision(req)
    path = folder / "requests" / f"{rid}.json"
    decision = folder / "decisions" / path.name
    write_json(path, req)
    try:
        while now_ms() < req["expires_ms"]:
            if os.getppid() != parent or not listening(folder):
                record_receipt(folder, req, "closed")
                return
            d = read_json(decision)
            if (
                isinstance(d, dict)
                and d.get("revision") == rev
                and d.get("behavior") in ("allow", "deny")
            ):
                out = {"behavior": d["behavior"]}
                if out["behavior"] == "deny":
                    out["message"] = str(d.get("message") or "Denied in AgentForeman.")[
                        :500
                    ]
                print(
                    json.dumps(
                        {
                            "hookSpecificOutput": {
                                "hookEventName": "PermissionRequest",
                                "decision": out,
                            }
                        }
                    ),
                    flush=True,
                )
                record_receipt(folder, req, "ack", out["behavior"])
                return
            time.sleep(0.2)
        record_receipt(folder, req, "expired")
    finally:
        path.unlink(missing_ok=True)
        decision.unlink(missing_ok=True)


def observe(folder, data, approvals):
    event = data.get("hook_event_name")
    raw = data.get("session_id")
    if (
        not isinstance(raw, str)
        or not raw
        or not safe_id("codex-" + raw)
        or event not in EVENTS
    ):
        return
    sid = "codex-" + raw
    path = folder / "observations" / f"{sid}.json"
    cwd = data.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return
    # Keep a bounded projection. Never duplicate prompts, arguments or output.
    row = {
        "sessionId": sid,
        "cwd": cwd,
        "event": event,
        "updated": now_ms(),
        "turn": safe_id(data.get("turn_id")),
        "tool": safe_id(data.get("tool_name")),
    }
    previous = read_json(path)
    row["results"] = previous.get("results", []) if isinstance(previous, dict) else []
    if event == "PostToolUse":
        response = data.get("tool_response")
        code = response.get("exit_code") if isinstance(response, dict) else None
        row["exit_code"] = code if type(code) is int else None
        row["call"] = safe_id(data.get("tool_use_id"))
        row["results"] = [
            {
                "at_ms": row["updated"],
                "call": row["call"],
                "tool": row["tool"] or "Tool",
                "exit_code": row["exit_code"],
            },
            *row["results"][:19],
        ]
    write_json(path, row)
    if event == "PermissionRequest" and approvals:
        permission(folder, data, sid)


def receive(folder, approvals):
    try:
        raw = sys.stdin.buffer.read(131073)
        if len(raw) <= 131072 and isinstance(data := json.loads(raw), dict):
            observe(folder, data, approvals)
    except (ValueError, TypeError, RecursionError, OSError):
        # An absent decision leaves review with the native provider.
        pass
    return 0
