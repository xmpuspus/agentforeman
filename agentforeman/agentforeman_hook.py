"""Claude Code hooks that let AgentForeman approve, reply, stop, steer, and guard.

Usage, from ~/.claude/settings.json: python3 agentforeman_hook.py permission | reply | pre | edit
The mode `stop` is the old name of `pre`. Settings from an older install still call it.

The hooks and the server talk through files in the control folder (AGENTFOREMAN_HOME,
default ~/.agentforeman). Every mode fails open: on any error it exits 0 with no output,
so a broken hook never blocks a tool call. Rules fail closed: a call that they cannot read
safely goes to the page as before. SPEC.md, sections Controls and Foreman, hold the
contract. The server imports the rule functions from this file. The installer copies this
file alone, so it imports only the standard library.
"""

import hashlib
import json
import os
import re
import shlex
import signal
import sys
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

HOME = Path(os.environ.get("AGENTFOREMAN_HOME") or Path.home() / ".agentforeman")
# Another hook that allows at once, such as an auto-approver, answers within this time.
PERMISSION_GRACE_S = float(os.environ.get("AGENTFOREMAN_PERMISSION_GRACE_S", "1.5"))
PERMISSION_WAIT_S = 3500
REPLY_WAIT_S = 6 * 3600
REPLY_PREFIX = "Reply from the user, sent from AgentForeman:\n\n"
STOP_REASON = (
    "STOPPED from AgentForeman: the user stopped this subagent. "
    "Do not call any more tools. Reply now with one short paragraph that says what you "
    "finished and what is left."
)
SESSION_STOP_REASON = "The user stopped this session from AgentForeman."
NOTE_PREFIX = "Note from the user, sent from AgentForeman while you work:\n\n"
TEXT_CAP = 4000
RECEIPT_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
RECEIPT_STATES = {"submitted", "ack", "outside", "closed", "expired", "superseded"}
RULE_FIELDS = ("cwd", "session_id", "expires_ms", "observe")
# The tool call's own row sits near the end of the transcript when the dialog opens.
TAIL_BYTES = 512 * 1024
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
FILE_RULE_TOOLS = ("Read", *EDIT_TOOLS)
BARE_RULE_TOOLS = ("Grep", "Glob", "LS", "WebSearch")
# A rule never starts with a word that runs the rest of the line as a command.
WRAPPERS = {
    "eval", "exec", "sudo", "su", "env", "xargs", "nohup", "command", "builtin",
    "source", ".", "time", "nice", "timeout", "watch", "doas",
}  # fmt: skip
INTERPRETERS = {
    "bash", "sh", "zsh", "fish", "dash", "python", "python3", "node", "deno", "bun",
    "perl", "ruby", "php", "osascript", "pwsh", "npx",
}  # fmt: skip
# The matcher refuses these anywhere, so no expansion, redirect, group, or escape can hide a
# second command.
UNSAFE_BASH = ("`", "$", "<", ">", "\n", "\r", "(", ")", "{", "}", "\\")
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=")
# These variables change which program runs or what it loads, so a call that sets one
# never matches a rule.
RISKY_VAR = re.compile(
    r"^(PATH|IFS|ENV|BASH_ENV|SHELLOPTS|BASHOPTS|PS4|PROMPT_COMMAND|NODE_OPTIONS|NODE_PATH"
    r"|PERL5OPT|PERL5LIB|RUBYOPT|RUBYLIB|LD_\w*|DYLD_\w*|PYTHON\w*|GIT_\w*|npm_config_\w*"
    r"|NPM_CONFIG_\w*)$"
)
RULE = re.compile(r"^([A-Za-z]+)(?:\((.+)\))?$", re.S)
PLAIN_WORD = re.compile(r"^[A-Za-z0-9_./:@%+=,~-]+$")
HOST = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*$")
EDITS_STALE_MS = 120_000
EDIT_WINDOW_MS = 30 * 60_000


def now_ms():
    return int(time.time() * 1000)


def log(*parts):
    """Writes one line to hook.log while the file `debug` exists in the control folder."""
    try:
        if (HOME / "debug").exists():
            with open(HOME / "hook.log", "a") as f:
                f.write(
                    f"{time.strftime('%H:%M:%S')} pid={os.getpid()} ppid={os.getppid()} "
                    + " ".join(map(str, parts))
                    + "\n"
                )
    except OSError:
        pass


def write_json(path, obj):
    """Writes a whole file or nothing, so a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, path)


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def request_revision(request):
    """Identifies the stored request, including its target and available input."""
    value = json.dumps(request, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode()).hexdigest()


def record_receipt(folder, request, status, behavior=None):
    """Stores a control outcome without saving the command or user message."""
    rid = request.get("id")
    if (
        not isinstance(rid, str)
        or not RECEIPT_ID.fullmatch(rid)
        or status not in RECEIPT_STATES
    ):
        return
    try:
        path = Path(folder) / "receipts" / f"{rid}.{status}.json"
        if path.exists():
            return
        write_json(
            path,
            {
                "at_ms": now_ms(),
                "request_id": rid,
                "session_id": request.get("session_id"),
                "agent_id": request.get("agent_id"),
                "provider": request.get("provider") or "claude",
                "tool": request.get("tool_name"),
                "tool_use_id": request.get("tool_use_id"),
                "status": status,
                "behavior": behavior,
            },
        )
    except OSError:
        pass


def remove(*paths):
    for p in paths:
        try:
            p.unlink()
        except OSError:
            pass


def trimmed(value):
    if isinstance(value, str):
        return value[:TEXT_CAP]
    if isinstance(value, dict):
        return {str(k)[:200]: trimmed(v) for k, v in list(value.items())[:40]}
    if isinstance(value, list):
        return [trimmed(v) for v in value[:40]]
    return value


def on_exit_remove(path, decision=None, request=None):
    """Claude Code ends the hook when the dialog is answered locally, so clean up on a signal."""

    def handler(signum, frame):
        if request:
            record_receipt(HOME, request, "closed")
        if decision is not None:
            remove(decision)
        remove(path)
        os._exit(0)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, handler)


def attended():
    """True only when a person can answer. A `claude -p` run sets 0, and a waiting hook would hang it."""
    return os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "1"


def agent_transcript(data):
    """Use a subagent transcript only when its file belongs to that subagent."""
    path = data.get("transcript_path")
    if not isinstance(path, str) or not path:
        return ""
    aid = data.get("agent_id")
    if not aid:
        return path
    if not isinstance(aid, str) or not RECEIPT_ID.fullmatch(aid):
        return ""
    name = f"agent-{aid}.jsonl"
    source = Path(path)
    if source.name == name and source.parent.name == "subagents":
        return path
    sub = source.with_suffix("") / "subagents" / name
    return str(sub) if sub.is_file() else ""


def matching_row(row, data):
    if not isinstance(row, dict):
        return False
    sid, aid = data.get("session_id"), data.get("agent_id")
    if sid and row.get("sessionId") and row["sessionId"] != sid:
        return False
    if row.get("agentId") and row["agentId"] != aid:
        return False
    return bool(aid) or not row.get("isSidechain")


def row_blocks(row):
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, list) else []


def result_ids(row):
    if row.get("type") != "user":
        return set()
    return {
        b["tool_use_id"]
        for b in row_blocks(row)
        if isinstance(b, dict)
        and b.get("type") == "tool_result"
        and isinstance(b.get("tool_use_id"), str)
    }


def find_call(path, data):
    """Match an explicit ID or a unique tool input in the transcript tail."""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - TAIL_BYTES))
            chunk = f.read()
    except OSError:
        return None, False, 0
    end = size - len(chunk) + chunk.rfind(b"\n") + 1
    want = data.get("tool_use_id")
    if not isinstance(want, str) or not want:
        want = None
    candidates, done = set(), set()
    for line in chunk[: end - (size - len(chunk))].splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not matching_row(row, data):
            continue
        done |= result_ids(row)
        if want or row.get("type") != "assistant":
            continue
        for b in row_blocks(row):
            if (
                isinstance(b, dict)
                and b.get("type") == "tool_use"
                and b.get("name") == data.get("tool_name")
                and b.get("input") == data.get("tool_input")
                and isinstance(b.get("id"), str)
                and b["id"]
            ):
                candidates.add(b["id"])
    if want is None and len(candidates) == 1:
        want = candidates.pop()
    return want, want in done, end


def answered(path, offset, tool_use_id, data):
    """Reads whole new lines after offset. Returns (answered, new offset)."""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            chunk = f.read()
    except OSError:
        return False, offset
    cut = chunk.rfind(b"\n") + 1
    for line in chunk[:cut].splitlines():
        if tool_use_id.encode() not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if matching_row(row, data) and tool_use_id in result_ids(row):
            return True, offset + cut
    return False, offset + cut


def file_path(inp):
    return str(inp.get("file_path") or inp.get("notebook_path") or "")


def url_host(url):
    try:
        u = urlparse(str(url or ""))
    except ValueError:
        return ""
    return (u.hostname or "") if u.scheme in ("http", "https") else ""


def split_parts(command):
    """Splits on &&, ||, ; and | outside quotes. None for a quoted ;&| or a lone &."""
    parts, cur, quote, i = [], "", None, 0
    while i < len(command):
        c = command[i]
        if quote:
            if c == quote:
                quote = None
            elif c in ";&|":
                return None
        elif c in "'\"":
            quote = c
        elif c in ";&|":
            op = command[i : i + 2] if command[i : i + 2] in ("&&", "||") else c
            if op == "&":
                return None
            parts.append(cur)
            cur, i = "", i + len(op)
            continue
        cur += c
        i += 1
    return None if quote else [*parts, cur]


def bash_parts(command):
    """Each part of a command as its words, after leading VAR=value words. None when the
    command holds anything that the split cannot read safely. SPEC.md lists the cases."""
    if any(c in command for c in UNSAFE_BASH):
        return None
    pieces = split_parts(command)
    if pieces is None:
        return None
    out = []
    for piece in pieces:
        try:
            words = shlex.split(piece)
        except ValueError:
            return None
        while words and (m := ASSIGNMENT.match(words[0])):
            if RISKY_VAR.match(m[1]):
                return None
            words.pop(0)
        if not words:
            return None
        out.append(words)
    return out


def loose_parts(command):
    """The parts of a command that the safe split refuses, good enough to name its key."""
    out = []
    for piece in re.split(r"&&|\|\||[;|&\n]", command):
        try:
            words = shlex.split(piece)
        except ValueError:
            words = piece.split()
        while words and ASSIGNMENT.match(words[0]):
            words.pop(0)
        if words:
            out.append(words)
    return out


def is_cd(words):
    return len(words) == 2 and words[0] == "cd"


def rule_key(tool, inp):
    """The rule that would allow calls like this one, for example Bash(npm test)."""
    inp = inp if isinstance(inp, dict) else {}
    if tool == "Bash":
        command = str(inp.get("command") or "")
        parts = bash_parts(command) or loose_parts(command)
        words = next((w for w in parts if not is_cd(w)), parts[0] if parts else [])
        return f"Bash({' '.join(words[:2])})" if words else "Bash"
    if tool in EDIT_TOOLS:
        return f"{tool}({file_path(inp)})" if file_path(inp) else tool
    if tool == "WebFetch":
        host = url_host(inp.get("url"))
        return f"WebFetch({host})" if host else "WebFetch"
    return str(tool or "")


def parse_rule(rule):
    m = RULE.match(rule) if isinstance(rule, str) else None
    return (m[1], m[2]) if m else (None, None)


def program(word):
    """The program a word runs, without its folder or version: /usr/bin/python3.12 is python."""
    return re.sub(r"[\d.]+$", "", os.path.basename(word)) or word


def bash_rule_words(arg):
    """The words of a valid Bash rule, or None."""
    words = arg.split(" ")
    if not 1 <= len(words) <= 3 or not all(PLAIN_WORD.match(w) for w in words):
        return None
    first = words[0]
    # /bin/bash or .venv/bin/python3.12 runs the same program as bash or python.
    names = {first, os.path.basename(first), program(first)}
    if names & WRAPPERS or first.startswith("-") or "=" in first:
        return None
    if names & (INTERPRETERS | {program(i) for i in INTERPRETERS}):
        # Any flag can run inline code or change what runs, except -m with a module name.
        rest = words[2:] if words[1:2] == ["-m"] else words[1:]
        if not rest or rest[0].startswith("-"):
            return None
    return words


def path_prefix_ok(arg):
    base = arg.rstrip("/")
    return (
        arg.startswith("/")
        and "//" not in arg
        and os.path.normpath(base or "/") == base
        and len([p for p in base.split("/") if p]) >= 2
    )


def rule_valid(rule):
    tool, arg = parse_rule(rule)
    if tool == "Bash":
        return arg is not None and bash_rule_words(arg) is not None
    if tool in FILE_RULE_TOOLS:
        return arg is not None and path_prefix_ok(arg)
    if tool == "WebFetch":
        return arg is not None and bool(HOST.match(arg))
    return tool in BARE_RULE_TOOLS and arg is None


def under(path, prefix):
    base = prefix.rstrip("/")
    return path == base or path.startswith(base + "/")


def file_match(prefix, inp):
    path = file_path(inp)
    if not path.startswith("/") or ".." in path.split("/"):
        return False
    path = os.path.normpath(path)
    # A link inside the folder can point out of it, so the resolved path must stay inside too.
    return under(path, prefix) and under(
        os.path.realpath(path), os.path.realpath(prefix.rstrip("/"))
    )


def matching_rule(rules, tool, inp):
    """The first valid rule that allows this call, or None. Every part of a Bash command
    must match a rule, except a part that is exactly `cd <path>`."""
    inp = inp if isinstance(inp, dict) else {}
    parsed = [(r, *parse_rule(r)) for r in rules if rule_valid(r)]
    if tool == "Bash":
        bash = [(r, arg.split(" ")) for r, t, arg in parsed if t == "Bash"]
        found = []
        for words in bash_parts(str(inp.get("command") or "")) or []:
            if is_cd(words):
                continue
            hit = next((r for r, rw in bash if words[: len(rw)] == rw), None)
            if hit is None:
                return None
            found.append(hit)
        return found[0] if found else None
    for r, t, arg in parsed:
        if t != tool:
            continue
        if (
            arg is None
            or (t in FILE_RULE_TOOLS and file_match(arg, inp))
            or (t == "WebFetch" and url_host(inp.get("url")) == arg.lower())
        ):
            return r
    return None


def rule_matches(rule, tool, inp):
    return matching_rule([rule], tool, inp) is not None


def rule_identity(item):
    fields = ("rule", *RULE_FIELDS)
    return request_revision({k: item.get(k) for k in fields})[:16]


def rule_in_scope(item, data):
    expires = item.get("expires_ms")
    if "expires_ms" in item and (type(expires) is not int or expires <= now_ms()):
        return False
    if "session_id" in item and item["session_id"] != data.get("session_id"):
        return False
    if "cwd" in item:
        cwd = data.get("cwd")
        if not cwd or os.path.realpath(cwd) != item["cwd"]:
            return False
        if data.get("tool_name") == "Bash":
            command = (data.get("tool_input") or {}).get("command", "")
            if any(is_cd(words) for words in (bash_parts(command) or [])):
                return False
    return True


def rule_entry(data, *, observe=False):
    """The active rule that covers this call in the requested mode."""
    try:
        cfg = read_json(HOME / "rules.json")
        if not isinstance(cfg, dict) or (
            not observe and cfg.get("enabled") is not True
        ):
            return None
        entries = {
            i["rule"]: i
            for i in (cfg.get("items") or [])
            if isinstance(i, dict)
            and rule_valid(i.get("rule"))
            and i.get("observe", False) is observe
            and rule_in_scope(i, data)
        }
        rule = matching_rule(entries, data.get("tool_name"), data.get("tool_input"))
        return entries.get(rule)
    except Exception:  # a broken rules file allows nothing
        return None


def log_auto(data, item, mode="allow"):
    """Appends the allowed call to auto.jsonl. Returns False when it cannot, so the call
    goes to the page instead of an allow that nobody can see."""
    inp = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    entry = {
        "at_ms": now_ms(),
        "session_id": data.get("session_id") or "",
        "agent_id": data.get("agent_id") or None,
        "tool_name": data.get("tool_name") or "",
        "summary": str(inp.get("command") or file_path(inp) or inp.get("url") or "")[
            :200
        ],
        "rule": item["rule"],
        "mode": mode,
    }
    if any(key in item for key in RULE_FIELDS):
        entry["rule_id"] = rule_identity(item)
    try:
        HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(HOME / "auto.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        return False
    return True


def print_decision(decision):
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": decision,
                }
            }
        ),
        flush=True,
    )


def permission(data):
    if not attended():
        return
    watched = rule_entry(data, observe=True)
    if watched:
        log_auto(data, watched, "observe")
    rule = rule_entry(data)
    if rule and log_auto(data, rule):
        return print_decision({"behavior": "allow"})
    time.sleep(PERMISSION_GRACE_S)
    # An answer in the terminal ends this hook, but an answer in the Claude app does not.
    # The tool call's result in the transcript shows that someone answered.
    transcript = agent_transcript(data)
    call, done, offset = find_call(transcript, data) if transcript else (None, False, 0)
    if done:
        return
    parent = os.getppid()
    rid = uuid.uuid4().hex[:12]
    req = HOME / "requests" / f"{rid}.json"
    decision = HOME / "decisions" / f"{rid}.json"
    original = data.get("tool_input") or {}
    bounded = trimmed(original)
    created = now_ms()
    request = {
        "id": rid,
        "pid": os.getpid(),
        "session_id": data.get("session_id") or "",
        "agent_id": data.get("agent_id") or None,
        "cwd": data.get("cwd") or "",
        "tool_name": data.get("tool_name") or "",
        "tool_input": bounded,
        "input_truncated": bounded != original,
        "tool_use_id": call,
        "created_ms": created,
        "expires_ms": created + PERMISSION_WAIT_S * 1000,
    }
    revision = request_revision(request)
    on_exit_remove(req, decision, request)
    write_json(req, request)
    end = time.time() + PERMISSION_WAIT_S
    tick = 0
    try:
        while time.time() < end:
            tick += 1
            if tick % 3 == 0:
                if os.getppid() != parent:
                    record_receipt(HOME, request, "closed")
                    return
                if call:
                    done, offset = answered(transcript, offset, call, data)
                    if done:
                        log("permission end: answered outside AgentForeman")
                        record_receipt(HOME, request, "outside")
                        return
            d = read_json(decision) if decision.exists() else None
            if (
                isinstance(d, dict)
                and d.get("behavior") in ("allow", "deny")
                and d.get("revision", revision) == revision
            ):
                out = {"behavior": d["behavior"]}
                if d["behavior"] == "deny":
                    out["message"] = str(
                        d.get("message") or "Denied from AgentForeman."
                    )[:500]
                print_decision(out)
                record_receipt(HOME, request, "ack", out["behavior"])
                return
            time.sleep(0.3)
        record_receipt(HOME, request, "expired")
    finally:
        remove(req, decision)


def new_turn_started(path, offset, since_ms):
    """True when the transcript gained a user or assistant entry stamped after the turn ended.

    Claude Code can write the turn's last reply just after the Stop hook starts, so a late
    line with an older timestamp is not a new turn.
    """
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return False
    for line in data.splitlines():
        try:
            row = json.loads(line)
            kind = row.get("type")
            if kind not in ("user", "assistant"):
                continue
            if kind == "user" and not row.get("isMeta"):
                content = (row.get("message") or {}).get("content")
                if isinstance(content, str) and content.strip():
                    return True
                if isinstance(content, list) and any(
                    isinstance(item, dict) and item.get("type") == "text"
                    for item in content
                ):
                    return True
            ts = (
                datetime.fromisoformat(
                    str(row.get("timestamp")).replace("Z", "+00:00")
                ).timestamp()
                * 1000
            )
        except (ValueError, TypeError, AttributeError):
            continue
        if ts > since_ms + 1000:
            return True
    return False


def reply(data):
    if data.get("agent_id") or not attended():
        return
    sid = str(data.get("session_id") or "")
    if not RECEIPT_ID.fullmatch(sid):
        return
    waiting = HOME / "waiting" / f"{sid}.json"
    wait_id = uuid.uuid4().hex
    incoming = HOME / "replies" / f"{sid}.{wait_id}.json"
    transcript = data.get("transcript_path") or ""
    try:
        offset = os.stat(transcript).st_size
    except OSError:
        offset = None
    me = os.getpid()
    parent = os.getppid()
    since = now_ms()
    write_json(
        waiting, {"id": wait_id, "pid": me, "session_id": sid, "since_ms": since}
    )
    log("reply wait", sid, "parent", parent)

    def mine():
        w = read_json(waiting)
        return isinstance(w, dict) and w.get("id") == wait_id

    def finish(status):
        msg = claim(incoming)
        if isinstance(msg, dict):
            record_receipt(HOME, {**msg, "tool_name": "Reply"}, status)
        if mine():
            remove(waiting)

    def handler(signum, frame):
        log("reply end: signal", signum)
        finish("closed")
        os._exit(0)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, handler)
    end = time.time() + REPLY_WAIT_S
    try:
        while time.time() < end:
            if not mine():
                log("reply end: a newer hook took over")
                finish("superseded")
                return
            if os.getppid() != parent:
                log("reply end: parent changed to", os.getppid())
                finish("closed")
                return
            if offset is not None and new_turn_started(transcript, offset, since):
                log("reply end: the transcript gained a user or assistant entry")
                finish("outside")
                return
            if incoming.exists():
                msg = claim(incoming)
                if isinstance(msg, dict) and msg.get("reply_id") == wait_id:
                    receipt = {**msg, "tool_name": "Reply"}
                    text = str(msg.get("text") or "").strip()[:TEXT_CAP]
                    if not mine():
                        record_receipt(HOME, receipt, "superseded")
                        return
                    if offset is not None and new_turn_started(
                        transcript, offset, since
                    ):
                        record_receipt(HOME, receipt, "outside")
                        return
                    if text:
                        remove(waiting)
                        sys.stderr.write(REPLY_PREFIX + text)
                        sys.stderr.flush()
                        record_receipt(HOME, receipt, "ack")
                        os._exit(2)
            time.sleep(1)
    finally:
        finish("expired")


def claim(path):
    """Moves the file aside, so only one of two parallel tool calls uses it. Returns its data."""
    taken = path.with_name(f".{path.name}.{os.getpid()}.claim")
    try:
        os.rename(path, taken)
    except OSError:
        return None
    data = read_json(taken)
    remove(taken)
    return data


def pre_tool(output):
    print(
        json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **output}}),
        flush=True,
    )


def deny_stopped():
    pre_tool({"permissionDecision": "deny", "permissionDecisionReason": STOP_REASON})


def pre(data):
    """PreToolUse: ends a stopped session, denies a stopped subagent, or hands over a note."""
    sid = str(data.get("session_id") or "")
    aid = str(data.get("agent_id") or "")
    if "/" in sid or "/" in aid:
        return
    session_stop = HOME / "stop" / f"session-{sid}.json"
    if sid and session_stop.exists():
        if aid:
            return deny_stopped()
        stop = claim(session_stop)
        if isinstance(stop, dict):
            print(
                json.dumps({"continue": False, "stopReason": SESSION_STOP_REASON}),
                flush=True,
            )
            record_receipt(HOME, {**stop, "tool_name": "Stop"}, "ack")
        return
    if aid:
        stop = read_json(HOME / "stop" / f"{aid}.json")
        if isinstance(stop, dict):
            deny_stopped()
            record_receipt(HOME, {**stop, "tool_name": "Stop"}, "ack")
            return
    note(sid, aid)


def note(sid, aid):
    """A subagent note waits for that agent_id. A main-thread note waits for a call of its
    session with no agent_id. The note adds context and never answers the call."""
    key = aid or sid
    path = HOME / "notes" / f"{key}.json"
    if not key or not path.exists():
        return
    found = read_json(path) or {}
    if (found.get("agent_id") or "") != aid or (
        not aid and found.get("session_id") != sid
    ):
        return
    found = claim(path)
    if found is None:
        return
    text = str(found.get("text") or "").strip()[:TEXT_CAP]
    if text:
        pre_tool({"additionalContext": NOTE_PREFIX + text})
        record_receipt(HOME, {**found, "tool_name": "Steer"}, "ack")
    write_json(
        HOME / "notes" / "delivered" / f"{key}.json",
        {"id": found.get("id"), "delivered_ms": now_ms()},
    )


def edit(data):
    """PreToolUse on a file edit: names the other live sessions that edited the same file."""
    mode = (read_json(HOME / "guard.json") or {}).get("mode", "warn")
    if mode not in ("warn", "block"):
        return
    edits = read_json(HOME / "edits.json")
    now = now_ms()
    # The server rewrites edits.json at least every 60 s, so an old file means it is down.
    if not isinstance(edits, dict) or now - edits["at_ms"] > EDITS_STALE_MS:
        return
    path = os.path.normpath(file_path(data.get("tool_input") or {}))
    sid = data.get("session_id")
    names = [
        str(e.get("name") or e.get("session_id"))
        for e in edits["files"].get(path) or []
        if e.get("session_id") != sid and now - e["last_ms"] <= EDIT_WINDOW_MS
    ]
    if not names:
        return
    text = (
        f"Another live session ({', '.join(dict.fromkeys(names))}) also edited {path} in "
        "the last 30 minutes. Read the file again before you change it, so that you do "
        "not undo that work."
    )
    if mode == "block":
        pre_tool({"permissionDecision": "ask", "permissionDecisionReason": text})
    else:
        pre_tool({"additionalContext": text})


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            return
        modes = {
            "permission": permission,
            "reply": reply,
            "pre": pre,
            "stop": pre,
            "edit": edit,
        }
        modes[mode](data)
    except Exception:  # fail open: never block Claude Code because of this hook
        log("error in mode", mode, traceback.format_exc().strip().replace("\n", " | "))


if __name__ == "__main__":
    main()
    sys.exit(0)
