"""The server's side of the control folder: approval requests, replies, stops, steering notes,
rules, and the same-file guard.

The hooks in agentforeman_hook.py write requests, waiting files, note receipts, and the
auto-allow log. The server writes decisions, replies, stop files, notes, rules, the guard
mode, and edits.json. A file whose hook process is gone is stale, so the server ignores and
deletes it. SPEC.md, sections Controls and Foreman, hold the contract.
"""

import hashlib
import json
import os
import re
import threading
import time
from collections import deque
from pathlib import Path

from agentforeman.collector import pid_alive
from agentforeman.diffs import EDIT_PREVIEW_TOOLS, approval_diff
from agentforeman.rulelib import HOOK_SOURCE, hook

STOP_MAX_S = 6 * 3600
NOTE_MAX_S = 6 * 3600
RECEIPT_MAX_S = 3600
HISTORY_MAX_S = 7 * 24 * 3600
HISTORY_KEEP = 200
SENT_KEEP = 200
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
REVISION = re.compile(r"[0-9a-f]{64}")
TEXT_CAP = 4000
MESSAGE_CAP = 500
BATCH_CAP = 100
GUARD_MODES = ("off", "warn", "block")
SUGGEST_MIN = 3
RECENT_AUTO = 20
EDITS_REWRITE_S = 60
AUTO_FIELDS = (
    "at_ms",
    "session_id",
    "agent_id",
    "tool_name",
    "summary",
    "rule",
    "mode",
    "rule_id",
)
RULE_FIELDS = hook.RULE_FIELDS
rule_identity = hook.rule_identity
request_revision = hook.request_revision
REVIEW_ROOTS_KEEP = 1000


def safe_id(value):
    value = str(value or "")
    return value if SAFE_ID.fullmatch(value) else None


def reviewable(request):
    """Limits decisions to tool inputs that the page can show in full."""
    tool = request.get("tool_name")
    provider = request.get("provider") or "claude"
    data = request.get("tool_input")
    if not isinstance(data, dict) or request.get("input_truncated"):
        return False
    if hook.trimmed(data) != data or (
        "input_truncated" not in request and input_at_limit(data)
    ):
        return False
    if provider in ("claude", "codex") and (
        tool == "Bash" or (provider == "codex" and tool == "apply_patch")
    ):
        return isinstance(data.get("command"), str) and bool(data["command"].strip())
    if provider != "claude" or not isinstance(data.get("file_path"), str):
        return False
    if not data["file_path"].strip():
        return False
    if tool == "Write":
        return isinstance(data.get("content"), str)
    if tool == "Edit":
        return edit_strings_are_present(data)
    if tool == "MultiEdit":
        edits = data.get("edits")
        return (
            isinstance(edits, list)
            and bool(edits)
            and all(edit_strings_are_present(item) for item in edits)
        )
    return False


def input_at_limit(value):
    """Old hooks did not mark input truncation."""
    if isinstance(value, str):
        return len(value) >= TEXT_CAP
    if isinstance(value, list):
        return len(value) >= 40 or any(input_at_limit(item) for item in value)
    if isinstance(value, dict):
        return len(value) >= 40 or any(input_at_limit(item) for item in value.values())
    return False


def edit_strings_are_present(data):
    return isinstance(data, dict) and all(
        isinstance(data.get(key), str) for key in ("old_string", "new_string")
    )


def preview_revision(request, diff, baseline):
    revision = request_revision(request)
    if request.get("tool_name") in EDIT_PREVIEW_TOOLS:
        return request_revision(
            {"request": revision, "diff": diff, "baseline": baseline}
        )
    return revision


def request_expired(request, at_ms):
    expires = request.get("expires_ms")
    return expires is not None and (type(expires) is not int or expires <= at_ms)


def hook_alive(record):
    pid = record.get("pid")
    return type(pid) is int and pid > 0 and pid_alive(pid)


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def now_ms():
    return int(time.time() * 1000)


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, path)


def write_json_once(path, obj):
    """Writes the file only when it does not exist. Returns False when it exists already.
    The link is atomic, so of two answers that race, only the first one lands."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj))
    try:
        os.link(tmp, path)
        return True
    except FileExistsError:
        return False
    finally:
        tmp.unlink(missing_ok=True)


class Control:
    def __init__(self, folder):
        self.dir = Path(folder).expanduser()
        self._hook_sha = (None, "")  # (file stamp, hash) of agentforeman_hook.py
        # Note id -> (text, at_ms). A receipt holds only the id, so the page keeps the text here.
        self.sent = {}
        # The server answers each POST on its own thread, and rules.json and approvals.json
        # are read, changed, and written whole.
        self.lock = threading.Lock()
        self._cache = {}  # file name -> ((mtime, size), data)
        self._approvals = None  # rule key -> allows through /api/approve
        self._auto = (
            0,
            {},
            deque(maxlen=RECENT_AUTO),
        )  # (offset, hits per rule, newest)
        self._edits = (None, 0.0)  # (files last written, time.time() of that write)
        self._history = (None, [])
        self._write_review_roots = {}

    def _files(self, sub):
        try:
            return [
                self.dir / sub / n
                for n in os.listdir(self.dir / sub)
                if n.endswith(".json")
            ]
        except OSError:
            return []

    def installed(self):
        info = read_json(self.dir / "installed.json")
        if not info:
            return None
        # An update can change the hook while the server runs, so the hash follows the file.
        try:
            st = HOOK_SOURCE.stat()
            stamp = (st.st_mtime_ns, st.st_size)
            if self._hook_sha[0] != stamp:
                self._hook_sha = (
                    stamp,
                    hashlib.sha256(HOOK_SOURCE.read_bytes()).hexdigest(),
                )
        except OSError:
            self._hook_sha = (None, "")
        return {
            "installed_ms": info.get("installed_ms"),
            "current": info.get("hook_sha256") == self._hook_sha[1],
        }

    def _live(self, sub):
        """Files of this kind whose hook process still runs. Deletes the stale ones."""
        out = []
        for path in self._files(sub):
            data = read_json(path)
            if not isinstance(data, dict):
                continue
            if not hook_alive(data):
                if sub == "requests":
                    self._close_approval(path, data, "closed")
                    continue
                path.unlink(missing_ok=True)
                continue
            out.append(data)
        return out

    def _close_approval(self, path, data, status):
        rid = safe_id(data.get("id"))
        if rid is not None and path.stem == rid:
            decision = self.dir / "decisions" / f"{rid}.json"
            answer = read_json(decision)
            behavior = answer.get("behavior") if isinstance(answer, dict) else None
            hook.record_receipt(self.dir, data, status, behavior)
            decision.unlink(missing_ok=True)
        path.unlink(missing_ok=True)

    def requests(self):
        by_session = {}
        at = now_ms()
        for r in sorted(
            self._live("requests"),
            key=lambda r: r["created_ms"] if type(r.get("created_ms")) is int else 0,
        ):
            rid = safe_id(r.get("id"))
            if not rid or not isinstance(r.get("session_id"), str):
                continue
            if request_expired(r, at):
                self._close_approval(
                    self.dir / "requests" / f"{rid}.json", r, "expired"
                )
                continue
            if (self.dir / "decisions" / f"{rid}.json").exists():
                continue  # answered, the hook is about to exit
            by_session.setdefault(r.get("session_id"), []).append(r)
        return by_session

    def history(self):
        folder = self.dir / "receipts"
        try:
            stamp = folder.stat().st_mtime_ns
        except OSError:
            return []
        if self._history[0] != stamp:
            files = []
            for path in self._files("receipts"):
                try:
                    files.append((path.stat().st_mtime_ns, path))
                except OSError:
                    continue
            rows = []
            for i, (_, path) in enumerate(sorted(files, reverse=True)):
                if i >= HISTORY_KEEP:
                    path.unlink(missing_ok=True)
                    continue
                row = read_json(path)
                if isinstance(row, dict) and type(row.get("at_ms")) is int:
                    rows.append(row)
            self._history = stamp, sorted(rows, key=lambda r: -r["at_ms"])
        cutoff = now_ms() - HISTORY_MAX_S * 1000
        return [row.copy() for row in self._history[1] if row["at_ms"] >= cutoff]

    def waiting(self):
        return {w.get("session_id"): w for w in self._live("waiting")}

    def pending_replies(self, waiting=None):
        waiting = self.waiting() if waiting is None else waiting
        out = {}
        for path in self._files("replies"):
            data = read_json(path)
            if not isinstance(data, dict):
                continue
            sid = data.get("session_id") or path.stem
            wait = waiting.get(sid)
            if not wait or wait.get("id") != data.get("reply_id"):
                hook.record_receipt(
                    self.dir,
                    {**data, "session_id": sid, "tool_name": "Reply"},
                    "closed" if not wait else "superseded",
                )
                path.unlink(missing_ok=True)
                continue
            out[sid] = {"id": data.get("id"), "sent_ms": data.get("sent_ms")}
        return out

    def stops(self):
        out = self._fresh("stop", "at_ms", STOP_MAX_S)
        self._sync_any("stop", bool(out))
        return out

    def _fresh(self, sub, field, max_s):
        """Files of this kind by name stem. Deletes the ones older than max_s."""
        out = {}
        now = time.time()
        for path in self._files(sub):
            data = read_json(path) or {}
            stamp = data.get(field) if isinstance(data, dict) else None
            if type(stamp) not in (int, float) or now - stamp / 1000 > max_s:
                if sub in ("stop", "notes") and isinstance(data, dict):
                    tool = "Stop" if sub == "stop" else "Steer"
                    hook.record_receipt(
                        self.dir, {**data, "tool_name": tool}, "expired"
                    )
                path.unlink(missing_ok=True)
                continue
            out[path.stem] = data
        return out

    def notes(self):
        """Returns the notes that wait for a tool call, and the receipts of delivered notes."""
        pending = self._fresh("notes", "at_ms", NOTE_MAX_S)
        self._sync_any("notes", bool(pending))
        return pending, self._fresh("notes/delivered", "delivered_ms", RECEIPT_MAX_S)

    def _sync_any(self, sub, on):
        # The PreToolUse command starts Python only while this marker exists.
        self._sync_marker(self.dir / sub / ".any", on)

    @staticmethod
    def _sync_marker(marker, on):
        if on and not marker.exists():
            marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            marker.touch()
        elif not on and marker.exists():
            marker.unlink(missing_ok=True)

    def _cached(self, name):
        """Reads a small file of the control folder again only when it changed."""
        try:
            st = os.stat(self.dir / name)
        except OSError:
            self._cache.pop(name, None)
            return None
        stamp = (st.st_mtime_ns, st.st_size)
        hit = self._cache.get(name)
        if not hit or hit[0] != stamp:
            hit = self._cache[name] = (stamp, read_json(self.dir / name))
        return hit[1]

    def rules(self):
        """rules.json as {"enabled", "items"}. A missing or broken file means off and empty."""
        data = self._cached("rules.json")
        data = data if isinstance(data, dict) else {}
        items = data.get("items") if isinstance(data.get("items"), list) else []
        return {
            "enabled": data.get("enabled") is True,
            "items": [
                {
                    "rule": i["rule"],
                    "added_ms": i.get("added_ms"),
                    **{k: i[k] for k in RULE_FIELDS if k in i},
                }
                for i in items
                if isinstance(i, dict) and isinstance(i.get("rule"), str)
            ],
        }

    def guard_mode(self):
        data = self._cached("guard.json")
        mode = data.get("mode") if isinstance(data, dict) else None
        return mode if mode in GUARD_MODES else "warn"

    def approval_counts(self):
        if self._approvals is None:
            data = read_json(self.dir / "approvals.json")
            self._approvals = {
                k: v
                for k, v in (data if isinstance(data, dict) else {}).items()
                if isinstance(k, str) and isinstance(v, int)
            }
        return self._approvals

    def auto_log(self):
        """Hits per rule and the newest entries of auto.jsonl, newest first. Reads only the
        lines that the hook added since the last call."""
        path = self.dir / "auto.jsonl"
        offset, hits, recent = self._auto
        try:
            size = os.stat(path).st_size
        except OSError:
            size = 0
        if size < offset:  # the file was replaced or cut, so count again
            offset, hits, recent = 0, {}, deque(maxlen=RECENT_AUTO)
        if size > offset:
            try:
                with open(path, "rb") as f:
                    f.seek(offset)
                    data = f.read(size - offset)
            except OSError:
                data = b""
            end = data.rfind(b"\n") + 1
            for line in data[:end].splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and isinstance(row.get("rule"), str):
                    key = row["rule"]
                    if row.get("rule_id") and row.get("mode") in ("allow", "observe"):
                        key = f"{row['rule_id']}:{row['mode']}"
                    hits[key] = hits.get(key, 0) + 1
                    recent.append({k: row.get(k) for k in AUTO_FIELDS})
            offset += end
        self._auto = (offset, hits, recent)
        return hits, list(reversed(recent))

    def rules_state(self):
        r = self.rules()
        hits, recent = self.auto_log()
        taken = {i["rule"] for i in r["items"]}
        suggestions = [
            {"rule": k, "approvals": n}
            for k, n in self.approval_counts().items()
            if n >= SUGGEST_MIN and k not in taken and hook.rule_valid(k)
        ]
        return {
            "enabled": r["enabled"],
            "items": [
                {
                    **i,
                    "rule_id": rule_identity(i),
                    "hits": hits.get(
                        rule_identity(i) + ":allow"
                        if any(k in i for k in RULE_FIELDS)
                        else i["rule"],
                        0,
                    ),
                    "observed_hits": hits.get(rule_identity(i) + ":observe", 0),
                }
                for i in r["items"]
            ],
            "suggestions": sorted(
                suggestions, key=lambda s: (-s["approvals"], s["rule"])
            ),
            "recent": recent,
        }

    def write_edits(self, files):
        """Writes edits.json when the files change, and at least every 60 s, so the edit hook
        can tell a live server from a stopped one. Keeps edits.any for the installed command."""
        last, written = self._edits
        if files != last or time.time() - written >= EDITS_REWRITE_S:
            try:
                write_json(self.dir / "edits.json", {"at_ms": now_ms(), "files": files})
            except (
                OSError
            ):  # a full disk must not stop the page; the hook sees a stale file
                return
            self._edits = (files, time.time())
        self._sync_marker(
            self.dir / "edits.any", bool(files) and self.guard_mode() != "off"
        )

    # Writers. Each returns None on success or an error string for the caller.

    def decide(self, request_id, behavior, message=""):
        err, _ = self.decide_all(request_id, behavior, message)
        return err

    def decide_all(self, request_id, behavior, message="", similar=False):
        """Keeps the in-process single decision API for earlier callers."""
        if similar:
            return "bad request", 0
        err, results = self.decide_request(request_id, behavior, message)
        if err:
            return err, 0
        status = results[0]["status"]
        return (None, 1) if status == "submitted" else (status.replace("_", " "), 0)

    def decide_request(self, request_id, behavior, message=None, revision=None):
        return self._decide(
            [{"request_id": request_id, "revision": revision}], behavior, message, False
        )

    def decide_selection(self, requests, behavior, message=None):
        return self._decide(requests, behavior, message, True)

    def remember_write_review_root(self, request, cwd):
        """Keeps the directory the collector used to make the Write preview."""
        key = request_revision(request)
        with self.lock:
            self._write_review_roots.pop(key, None)
            if cwd:
                self._write_review_roots[key] = cwd
            if len(self._write_review_roots) > REVIEW_ROOTS_KEEP:
                self._write_review_roots.pop(next(iter(self._write_review_roots)))

    def _decide(self, requests, behavior, message, batch):
        if (
            not isinstance(requests, list)
            or not 1 <= len(requests) <= BATCH_CAP
            or behavior not in ("allow", "deny")
            or (message is not None and not isinstance(message, str))
        ):
            return "bad request", []
        targets = {}
        for choice in requests:
            if not isinstance(choice, dict):
                return "bad request", []
            rid, revision = choice.get("request_id"), choice.get("revision")
            if not isinstance(rid, str) or not safe_id(rid) or rid in targets:
                return "bad request", []
            if (batch or revision is not None) and (
                not isinstance(revision, str) or not REVISION.fullmatch(revision)
            ):
                return "bad request", []
            targets[rid] = revision
        results = []
        for rid, revision in targets.items():
            status = self._decide_one(rid, behavior, message, revision, batch)
            results.append({"request_id": rid, "status": status})
        return None, results

    def _decide_one(self, rid, behavior, message, revision, batch):
        path = self.dir / "requests" / f"{rid}.json"
        req = read_json(path)
        if (
            not isinstance(req, dict)
            or req.get("id") != rid
            or not hook_alive(req)
            or request_expired(req, now_ms())
        ):
            return "expired"
        actual = request_revision(req)
        tool = req.get("tool_name")
        is_edit = tool in EDIT_PREVIEW_TOOLS
        if not is_edit and revision is not None and actual != revision:
            return "changed"
        if not reviewable(req) or (is_edit and revision is None):
            return "native_review"
        if is_edit:
            with self.lock:
                cwd = self._write_review_roots.get(actual, "")
            diff, note, baseline = approval_diff(tool, req["tool_input"], cwd)
            if not diff or note:
                return "native_review"
            if revision != preview_revision(req, diff, baseline):
                return "changed"
        decision = self.dir / "decisions" / f"{rid}.json"
        try:
            if not path.is_file():
                return "expired"
            if not write_json_once(
                decision,
                {
                    "behavior": behavior,
                    "message": (message or "")[:MESSAGE_CAP],
                    "revision": actual,
                    "at_ms": now_ms(),
                },
            ):
                return "already_answered"
        except OSError:
            return "unavailable"
        hook.record_receipt(self.dir, req, "submitted", behavior)
        if (
            behavior == "allow"
            and not batch
            and (req.get("provider") or "claude") == "claude"
        ):
            key = hook.rule_key(req.get("tool_name"), req.get("tool_input"))
            try:
                self._count_allows(1, key)
            except OSError:
                pass
        return "submitted"

    def open_requests(self):
        """Live requests that wait for an answer, in any session."""
        return [
            r for rs in self.requests().values() for r in rs if safe_id(r.get("id"))
        ]

    def _count_allows(self, n, key):
        with self.lock:
            counts = self.approval_counts()
            counts[key] = counts.get(key, 0) + n
            write_json(self.dir / "approvals.json", counts)

    def change_rules(
        self,
        action,
        rule=None,
        enabled=None,
        *,
        cwd=None,
        session_id=None,
        expires_ms=None,
        observe=None,
        rule_id=None,
    ):
        """Adds, removes, or switches rules. Adding never turns rules on."""
        with self.lock:
            cur = self.rules()
            items = cur["items"]
            if action == "add" and hook.rule_valid(rule):
                if (
                    (
                        cwd is not None
                        and (
                            not isinstance(cwd, str)
                            or not os.path.isabs(cwd)
                            or "\0" in cwd
                            or os.path.normpath(cwd) == "/"
                        )
                    )
                    or (
                        session_id is not None
                        and (not isinstance(session_id, str) or not safe_id(session_id))
                    )
                    or (
                        expires_ms is not None
                        and (type(expires_ms) is not int or expires_ms <= now_ms())
                    )
                    or (observe is not None and type(observe) is not bool)
                ):
                    return "bad request"
                item = {"rule": rule, "added_ms": now_ms()}
                if cwd is not None:
                    item["cwd"] = os.path.realpath(cwd)
                if session_id is not None:
                    item["session_id"] = session_id
                if expires_ms is not None:
                    item["expires_ms"] = expires_ms
                if observe is not None:
                    item["observe"] = observe
                if rule_identity(item) not in {rule_identity(i) for i in items}:
                    items.append(item)
            elif action == "remove" and isinstance(rule_id, str):
                items = [i for i in items if rule_identity(i) != rule_id]
            elif action == "remove" and isinstance(rule, str):
                items = [i for i in items if i["rule"] != rule]
            elif action == "enable" and isinstance(enabled, bool):
                cur["enabled"] = enabled
            else:
                return "bad request"
            write_json(
                self.dir / "rules.json", {"enabled": cur["enabled"], "items": items}
            )
            return None

    def set_guard(self, mode):
        if mode not in GUARD_MODES:
            return "bad request"
        write_json(self.dir / "guard.json", {"mode": mode})
        if mode == "off":
            self._sync_marker(self.dir / "edits.any", False)
        return None

    def reply(self, session_id, text, reply_id=None):
        sid = safe_id(session_id)
        text = str(text or "").strip()
        if not sid or not text:
            return "bad request"
        w = read_json(self.dir / "waiting" / f"{sid}.json")
        if not isinstance(w, dict) or not hook_alive(w):
            return "not waiting"
        wait_id = w.get("id")
        if wait_id is not None and (not safe_id(wait_id) or wait_id != reply_id):
            return "not waiting"
        if wait_id is None and reply_id is not None:
            return "not waiting"
        rid = os.urandom(6).hex()
        name = f"{sid}.{wait_id}" if wait_id else sid
        data = {
            "id": rid,
            "session_id": sid,
            "reply_id": wait_id,
            "text": text[:TEXT_CAP],
            "sent_ms": now_ms(),
        }
        if not write_json_once(self.dir / "replies" / f"{name}.json", data):
            return "already answered"
        hook.record_receipt(self.dir, {**data, "tool_name": "Reply"}, "submitted")
        return None

    def stop(self, session_id, agent_id):
        aid = safe_id(agent_id)
        if not aid:
            return "bad request"
        path = self.dir / "stop" / f"{aid}.json"
        data = {
            "id": os.urandom(6).hex(),
            "session_id": str(session_id),
            "agent_id": aid,
            "at_ms": now_ms(),
        }
        if write_json_once(path, data):
            hook.record_receipt(self.dir, {**data, "tool_name": "Stop"}, "submitted")
        self._sync_any("stop", True)
        return None

    def stop_session(self, session_id):
        sid = safe_id(session_id)
        if not sid:
            return "bad request"
        data = {"id": os.urandom(6).hex(), "session_id": sid, "at_ms": now_ms()}
        if write_json_once(self.dir / "stop" / f"session-{sid}.json", data):
            hook.record_receipt(self.dir, {**data, "tool_name": "Stop"}, "submitted")
        self._sync_any("stop", True)
        return None

    def clear_stop(self, name):
        """Deletes stop/<name>.json: an agent ID, or session-<session id>."""
        name = safe_id(name)
        if name:
            path = self.dir / "stop" / f"{name}.json"
            data = read_json(path)
            if isinstance(data, dict):
                hook.record_receipt(self.dir, {**data, "tool_name": "Stop"}, "closed")
            path.unlink(missing_ok=True)

    def note(self, session_id, agent_id, text):
        """Writes a note for the main thread of a session, or for one subagent of it."""
        sid, aid = safe_id(session_id), safe_id(agent_id)
        text = str(text or "").strip()[:TEXT_CAP]
        if not sid or (agent_id and not aid) or not text:
            return "bad request"
        nid = os.urandom(6).hex()
        at = int(time.time() * 1000)
        path = self.dir / "notes" / f"{aid or sid}.json"
        data = {
            "id": nid,
            "session_id": sid,
            "agent_id": aid,
            "text": text,
            "at_ms": at,
        }
        with self.lock:
            previous = read_json(path)
            write_json(path, data)
        if isinstance(previous, dict):
            hook.record_receipt(
                self.dir, {**previous, "tool_name": "Steer"}, "superseded"
            )
        hook.record_receipt(self.dir, {**data, "tool_name": "Steer"}, "submitted")
        self.sent[nid] = (text, at)
        if len(self.sent) > SENT_KEEP:
            del self.sent[next(iter(self.sent))]
        self._sync_any("notes", True)
        return None

    def clear_note(self, key):
        key = safe_id(key)
        if key:
            path = self.dir / "notes" / f"{key}.json"
            data = read_json(path)
            if isinstance(data, dict):
                hook.record_receipt(self.dir, {**data, "tool_name": "Steer"}, "closed")
            path.unlink(missing_ok=True)
