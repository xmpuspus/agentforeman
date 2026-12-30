"""Builds the AgentForeman state from the Claude session registry, transcripts, and Codex SQLite files.

Everything here is read-only. Security software on some Macs scans each file that AgentForeman
opens, so every reader keeps its file offset and only opens a file again when its size or mtime moved.
"""

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import Counter, deque
from datetime import datetime
from pathlib import Path

from agentforeman.diffs import approval_diff
from agentforeman.rulelib import hook

TAIL_BYTES = 2_000_000
RECENT_ACTIONS = 8
TIMELINE_ACTIONS = 40
MESSAGE_CHARS = 4000
KEEP_ACTIONS = 200
KEEP_RESULTS = 1000
KEEP_USAGE = 4000
KEEP_CHANGES = 40
ACTIVITY_MINUTES = 30
MINUTE_MS = 60_000
SUBAGENT_WINDOW_S = 6 * 3600
SUBAGENT_QUIET_S = 120
SUBAGENT_GONE_S = 15 * 60
TEAMMATE_ACTIVE_S = 60
SUBAGENTS_PER_SESSION = 12
CODEX_WINDOW_MS = 48 * 3600 * 1000
CODEX_REFRESH_S = 5
FALLBACK_REFRESH_S = 30
# The permission hook keeps this many characters of each input string.
HOOK_TEXT_CAP = 4000
REPEAT_WINDOW = 8
REPEAT_MIN = 4
TEAM_HEAD_BYTES = 64 * 1024
CODEX_LIMIT = 20
QUESTION_END = re.compile(r"""\?["'`*_ )\]]*$""")
PS_REFRESH_S = 3
EDIT_WINDOW_MS = 30 * 60_000
USAGE_FIELDS = {
    "input": "input_tokens",
    "output": "output_tokens",
    "cache_read": "cache_read_input_tokens",
    "cache_write": "cache_creation_input_tokens",
}
NO_RULES = {"enabled": False, "items": [], "suggestions": [], "recent": []}

NOTICE = re.compile(r"<task-notification>(.*?)</task-notification>", re.S)
NOTICE_FIELD = re.compile(r"<(task-id|tool-use-id|status)>(.*?)</\1>", re.S)
FINISHED = {"completed", "failed", "killed"}
CD_PREFIX = re.compile(r"^\s*cd\s+(\"[^\"]*\"|'[^']*'|\S+)\s*(&&|;|\n)\s*")
# Claude Code appends these rows again and again, so the transcript tail holds the newest title.
TITLE_ROWS = {
    "custom-title": "customTitle",
    "agent-name": "agentName",
    "ai-title": "aiTitle",
}
SUMMARY_KEY = {
    "Grep": "pattern",
    "Glob": "pattern",
    "Agent": "description",
    "Task": "description",
    "WebFetch": "url",
    "WebSearch": "query",
    "SendMessage": "to",
    "Skill": "skill",
}


def now_ms():
    return int(time.time() * 1000)


def project_dir_name(cwd):
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def parse_ts(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(
            datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000
        )
    except (ValueError, OverflowError, OSError):
        return None


def summarize(name, inp):
    if not isinstance(inp, dict):
        return ""
    if name in ("Read", "Edit", "Write", "NotebookEdit"):
        return os.path.basename(
            str(inp.get("file_path") or inp.get("notebook_path") or "")
        )
    if name == "Bash":
        return " ".join(CD_PREFIX.sub("", str(inp.get("command") or "")).split())[:80]
    key = SUMMARY_KEY.get(name)
    return str(inp.get(key) or "") if key else ""


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            c["text"]
            for c in content
            if isinstance(c, dict)
            and c.get("type") == "text"
            and isinstance(c.get("text"), str)
        )
    return ""


def message_text(text):
    """Collapses spaces but keeps line breaks. A long text keeps its end, where the ask usually is."""
    lines = []
    for line in str(text).splitlines():
        line = " ".join(line.split())
        if line or (lines and lines[-1]):
            lines.append(line)
    out = "\n".join(lines).strip()
    return out if len(out) <= MESSAGE_CHARS else "..." + out[-MESSAGE_CHARS:]


def pid_alive(pid):
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (TypeError, ValueError, OverflowError):
        return False
    return True


def add_bins(total, bins):
    return [a + b for a, b in zip(total, bins)]


def repeating(actions):
    """The tool and full target of at least four recent calls."""
    counts = Counter(
        (a["tool"], a["target"]) for a in actions[:REPEAT_WINDOW] if a.get("target")
    )
    if not counts:
        return None
    (tool, target), n = counts.most_common(1)[0]
    return {"tool": tool, "target": target, "count": n} if n >= REPEAT_MIN else None


def epoch_ms(value):
    """A team config stores joinedAt as epoch ms, as a number or a string."""
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return parse_ts(value)


class Tail:
    """Reads only the complete lines a file gained since the last call."""

    def __init__(self, path):
        self.path = path
        self.offset = None
        self.size = -1
        self.mtime = -1
        self.identity = None
        self.reset = False
        self.partial = False
        self.discard_partial = False
        self.unavailable = False

    def read(self):
        self.reset = False
        try:
            st = os.stat(self.path)
        except OSError:
            self.unavailable = True
            return []
        identity = (st.st_dev, st.st_ino)
        self.reset = self.identity is not None and (
            identity != self.identity or st.st_size < self.size
        )
        if not self.reset and st.st_size == self.size and st.st_mtime_ns == self.mtime:
            self.unavailable = False
            return []
        first = self.offset is None or self.reset
        start = max(0, st.st_size - TAIL_BYTES) if first else self.offset
        try:
            with open(self.path, "rb") as f:
                f.seek(start)
                data = f.read(st.st_size - start)
        except OSError:
            self.reset = False
            self.unavailable = True
            return []
        self.identity = identity
        self.unavailable = False
        if first:
            self.partial = start > 0
            self.discard_partial = self.partial
        if self.discard_partial:
            cut = data.find(b"\n")
            if cut == -1:
                self.offset = st.st_size
                self.size, self.mtime = st.st_size, st.st_mtime_ns
                return []
            self.discard_partial = False
            data = data[cut + 1 :]
            start += cut + 1
        end = data.rfind(b"\n") + 1
        self.offset = start + end
        self.size, self.mtime = st.st_size, st.st_mtime_ns
        rows = []
        for line in data[:end].splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows


class Transcript:
    """What one transcript says: actions, results, the last reply, and subagent completions."""

    def __init__(self, path, cwd="", session_id=None):
        self.path = path
        self.cwd = cwd
        self.session_id = session_id
        self.tail = Tail(path)
        self._reset()

    def _reset(self):
        self.actions = {}
        self.order = []
        self.results = {}
        self.activity_calls = {}
        self.tool_calls = 0
        self.by_tool_use = {}
        self.by_task = {}
        self.last_assistant = None
        self.first_ms = None
        self.last_entry_ms = None
        self.last_message = None
        self.last_prompt = None
        self.user_after_assistant = False
        self.last_prompt_ms = None
        self.interrupted_ms = None
        self.model = None
        self.context_tokens = None
        self.usage = dict.fromkeys(USAGE_FIELDS, 0)
        self.usage_ids = {}
        self.usage_trimmed = False
        self.titles = {}
        self.edits = {}
        self.pending_edits = {}
        self.changes = deque(maxlen=KEEP_CHANGES)

    @property
    def title(self):
        return next((self.titles[k] for k in TITLE_ROWS if self.titles.get(k)), None)

    @property
    def partial(self):
        return self.tail.partial or self.tail.unavailable or self.usage_trimmed

    def update(self):
        rows = self.tail.read()
        if self.tail.reset:
            self._reset()
        for row in rows:
            self._take(row)

    def _take(self, row):
        if self.session_id and (sid := row.get("sessionId")) and sid != self.session_id:
            return
        if row.get("isSidechain") and "agentId" not in row:
            return
        kind = row.get("type")
        if not isinstance(kind, str):
            return
        if kind in TITLE_ROWS:
            text = " ".join(str(row.get(TITLE_ROWS[kind]) or "").split())
            if text:
                self.titles[kind] = text[:120]
            return
        ts = parse_ts(row.get("timestamp"))
        if kind == "queue-operation":
            self._notices(str(row.get("content") or ""), ts)
            return
        if kind == "attachment":
            att = row.get("attachment")
            if isinstance(att, dict) and att.get("type") == "queued_command":
                self._notices(str(att.get("prompt") or ""), ts)
            return
        if ts and kind in ("user", "assistant"):
            self.first_ms = min(self.first_ms or ts, ts)
            self.last_entry_ms = max(self.last_entry_ms or 0, ts)
        msg = row.get("message")
        if not isinstance(msg, dict):
            return
        content = msg.get("content")
        if kind == "user":
            self._take_user(content, ts, bool(row.get("isMeta")))
        elif kind == "assistant":
            self._take_assistant(msg, content, ts, row.get("uuid"))

    def _notices(self, text, ts):
        if "<task-notification>" not in text:
            return
        for body in NOTICE.findall(text):
            fields = dict(NOTICE_FIELD.findall(body))
            status = fields.get("status", "").strip()
            for key, store in (
                ("task-id", self.by_task),
                ("tool-use-id", self.by_tool_use),
            ):
                ident = fields.get(key, "").strip()
                if ident and (
                    ident not in store or (ts or 0) >= (store[ident][1] or 0)
                ):
                    store.pop(ident, None)
                    store[ident] = (status, ts)
                    if len(store) > KEEP_RESULTS:
                        store.pop(next(iter(store)))

    def _take_user(self, content, ts, meta=False):
        has_result = False
        if isinstance(content, list):
            for c in content:
                if (
                    isinstance(c, dict)
                    and c.get("type") == "tool_result"
                    and isinstance(c.get("tool_use_id"), str)
                    and c["tool_use_id"]
                ):
                    has_result = True
                    tid = c["tool_use_id"]
                    self._finish_tool(tid, ts, bool(c.get("is_error")))
        text = text_of(content)
        self._notices(text, ts)
        clean = " ".join(text.split())
        if clean.startswith("[Request interrupted"):
            self.interrupted_ms = ts or 0
            self.user_after_assistant = True
            self.last_prompt_ms = ts
        # isMeta rows hold skill text that Claude Code adds, not something the user typed.
        if (
            not has_result
            and not meta
            and clean
            and not clean.startswith(("<", "[Request interrupted", "Caveat"))
        ):
            self.last_prompt = clean[:200]
            self.user_after_assistant = True
            self.last_prompt_ms = ts

    def _change(self, at_ms, kind, label):
        if at_ms is not None:
            self.changes.append({"at_ms": at_ms, "kind": kind, "label": label})

    def _finish_tool(self, tid, ts, error):
        seen = tid in self.results
        self.results[tid] = (ts, error)
        if len(self.results) > KEEP_RESULTS:
            self.results.pop(next(iter(self.results)))
        act = self.actions.get(tid)
        pending = self.pending_edits.pop(tid, None)
        if pending and not error:
            target, started = pending
            at_ms = ts or started
            self.edits[target] = max(self.edits.get(target, 0), at_ms)
            self._change(at_ms, "edit", target)
        if act:
            act.update(done=True, end_ms=ts, error=error)
            if not seen and (error or act["tool"] == "Bash"):
                name = act["desc"] or act["summary"] or act["tool"]
                self._change(ts, "failed" if error else "tool_result", name)

    def _take_assistant(self, msg, content, ts, row_id=None):
        # A reply after an interruption means the agent runs again.
        self.interrupted_ms = None
        self.user_after_assistant = False
        tool_ids = []
        text = ""
        for c in content if isinstance(content, list) else []:
            if not isinstance(c, dict):
                continue
            if (
                c.get("type") == "tool_use"
                and isinstance(c.get("id"), str)
                and isinstance(c.get("name"), str)
            ):
                tid = c["id"]
                tool_ids.append(tid)
                is_new = tid not in self.actions and tid not in self.activity_calls
                if tid not in self.actions:
                    self.order.append(tid)
                inp = c.get("input") if isinstance(c.get("input"), dict) else {}
                tool = c["name"]
                target = self._target(tool, inp)
                if is_new:
                    self._count_tool(tid, ts)
                result = self.results.get(tid)
                if tool in hook.EDIT_TOOLS and target and ts and not result:
                    self.pending_edits.setdefault(tid, (target, ts))
                if tool in hook.EDIT_TOOLS and target and result and not result[1]:
                    at_ms = result[0] or ts
                    if at_ms and at_ms > self.edits.get(target, 0):
                        self.edits[target] = at_ms
                        self._change(at_ms, "edit", target)
                self.actions[tid] = {
                    "tool": tool,
                    "summary": summarize(tool, inp),
                    "target": target,
                    "desc": str(inp.get("description") or "")[:120]
                    if c.get("name") == "Bash"
                    else "",
                    "ts_ms": ts,
                    "done": result is not None,
                    "end_ms": result[0] if result else None,
                    "error": bool(result and result[1]),
                }
            elif c.get("type") == "text" and isinstance(c.get("text"), str):
                if c["text"].strip():
                    text = message_text(c["text"])
                    self.last_message = text
        if len(self.order) > KEEP_ACTIONS:
            for tid in self.order[:-KEEP_ACTIONS]:
                self.actions.pop(tid, None)
            self.order = self.order[-KEEP_ACTIONS:]
        self.last_assistant = {
            "stop": msg.get("stop_reason"),
            "ts_ms": ts,
            "tools": tool_ids,
            "question": QUESTION_END.search(text) is not None,
        }
        if msg.get("stop_reason") == "end_turn" and text:
            self._change(ts, "agent_report", text)
        model = msg.get("model")
        if isinstance(model, str) and model and model != "<synthetic>":
            self.model = model
        self._take_usage(msg.get("usage"), msg.get("id") or row_id)

    def _target(self, tool, inp):
        if tool == "Bash":
            command = inp.get("command")
            return command.strip() if isinstance(command, str) else ""
        if tool == "Read" or tool in hook.EDIT_TOOLS:
            value = hook.file_path(inp)
            return os.path.normpath(os.path.join(self.cwd, value)) if value else ""
        return summarize(tool, inp)

    def _count_tool(self, tid, ts):
        self.tool_calls += 1
        if ts is not None:
            self.activity_calls[tid] = ts

    def _take_usage(self, raw, ident):
        if not isinstance(raw, dict):
            return
        counts = {}
        for key, field in USAGE_FIELDS.items():
            count = raw.get(field)
            if type(count) is int and count >= 0:
                counts[key] = count
        if not counts:
            return
        if isinstance(ident, str) and ident:
            prev = self.usage_ids.pop(ident, {})
            updated = {**prev, **counts}
            self.usage_ids[ident] = updated
            if len(self.usage_ids) > KEEP_USAGE:
                self.usage_ids.pop(next(iter(self.usage_ids)))
                self.usage_trimmed = True
        else:
            prev, updated = {}, counts
        for key, count in updated.items():
            self.usage[key] += count - prev.get(key, 0)
        self.context_tokens = sum(
            updated.get(key, 0) for key in ("input", "cache_read", "cache_write")
        )

    def recent(self, n=RECENT_ACTIONS):
        return [
            dict(self.actions[t])
            for t in reversed(self.order[-n:])
            if t in self.actions
        ]

    def activity(self, at_ms):
        bins = [0] * ACTIVITY_MINUTES
        for tid, ts in list(self.activity_calls.items()):
            age = (at_ms - ts) // MINUTE_MS
            if age >= ACTIVITY_MINUTES:
                del self.activity_calls[tid]
            elif age >= 0:
                bins[ACTIVITY_MINUTES - 1 - age] += 1
        return bins

    def unanswered(self):
        la = self.last_assistant
        return bool(
            la
            and any(
                t not in self.results and not self.actions.get(t, {}).get("done")
                for t in la["tools"]
            )
        )

    def recent_edits(self, at_ms):
        """Return edits in the last 30 minutes with their observed state."""
        self.edits = {
            p: t for p, t in self.edits.items() if 0 <= at_ms - t <= EDIT_WINDOW_MS
        }
        self.pending_edits = {
            tid: (p, t)
            for tid, (p, t) in self.pending_edits.items()
            if at_ms - t <= EDIT_WINDOW_MS
        }
        found = {p: {"last_ms": t, "state": "edited"} for p, t in self.edits.items()}
        for p, t in self.pending_edits.values():
            if 0 <= at_ms - t and t > found.get(p, {}).get("last_ms", 0):
                found[p] = {"last_ms": t, "state": "pending"}
        return found


class Subagents:
    """The subagents folder of one session, listed again only when the folder changes."""

    def __init__(self, folder):
        self.folder = folder
        self.mtime = None
        self.files = []
        self.meta = {}
        self.transcripts = {}
        self.shown = []  # the transcripts of the last view

    def update(self):
        try:
            mtime = os.stat(self.folder).st_mtime_ns
        except OSError:
            self.files = []
            return
        if mtime != self.mtime:
            self.mtime = mtime
            try:
                self.files = sorted(
                    n
                    for n in os.listdir(self.folder)
                    if n.startswith("agent-") and n.endswith(".jsonl")
                )
            except OSError:
                self.files = []

    def _meta(self, agent_id):
        if agent_id not in self.meta:
            try:
                with open(
                    os.path.join(self.folder, f"agent-{agent_id}.meta.json")
                ) as f:
                    data = json.load(f)
                    self.meta[agent_id] = data if isinstance(data, dict) else {}
            except (OSError, ValueError):
                self.meta[agent_id] = {}
        return self.meta[agent_id]

    def view(self, parent, at_s, cwd=""):
        """Return displayed subagents and the number found in the time window."""
        found = []
        for name in self.files:
            path = os.path.join(self.folder, name)
            try:
                mtime = os.stat(path).st_mtime
            except OSError:
                continue
            if at_s - mtime <= SUBAGENT_WINDOW_S:
                found.append((mtime, name[len("agent-") : -len(".jsonl")], path))
        found.sort(reverse=True)
        total = len(found)
        loaded = []
        for mtime, agent_id, path in found[:SUBAGENTS_PER_SESSION]:
            tr = self.transcripts.setdefault(agent_id, Transcript(path, cwd))
            tr.update()
            loaded.append((mtime, agent_id, self._meta(agent_id), tr))
        self.shown = [tr for *_, tr in loaded]
        # A subagent can start its own subagents. They share this folder, and the
        # Agent call that started each one sits in its parent subagent's transcript.
        owner = {tid: aid for _, aid, _, tr in loaded for tid in tr.actions}
        views = []
        for mtime, agent_id, meta, tr in loaded:
            tool_use_id = meta.get("toolUseId")
            parent_id = owner.get(tool_use_id) if isinstance(tool_use_id, str) else None
            if parent_id == agent_id:
                parent_id = None
            caller = self.transcripts[parent_id] if parent_id else parent
            view = self._one(agent_id, meta, tr, caller, mtime, at_s)
            view["parent_agent_id"] = parent_id
            depth = meta.get("spawnDepth")
            view["depth"] = depth if type(depth) is int else 2 if parent_id else 1
            views.append(view)
        keep = {aid for _, aid, _, _ in loaded}
        self.transcripts = {k: tr for k, tr in self.transcripts.items() if k in keep}
        self.meta = {k: data for k, data in self.meta.items() if k in keep}
        return views, total

    @staticmethod
    def _finish(agent_id, meta, tr, caller, mtime, at_s):
        """Returns (done, outcome, ended_ms) for one subagent."""
        tool_use_id = meta.get("toolUseId")
        if not isinstance(tool_use_id, str):
            tool_use_id = None
        if meta.get("requestShape") == "background":
            notice = (
                caller.by_task.get(agent_id) or caller.by_tool_use.get(tool_use_id)
                if caller
                else None
            )
            # A notice older than the subagent's newest entry belongs to an earlier
            # run that was resumed since.
            last = tr.last_entry_ms or mtime * 1000
            if notice and notice[0] in FINISHED and (notice[1] or 0) >= last - 5000:
                return True, notice[0], notice[1]
        elif caller is not None and tool_use_id in caller.results:
            end_ms, error = caller.results[tool_use_id]
            return True, "failed" if error else "completed", end_ms
        if tr.interrupted_ms is not None:
            return True, "killed", tr.interrupted_ms or int(mtime * 1000)
        quiet = at_s - mtime
        la = tr.last_assistant
        if la and la["stop"] == "end_turn" and quiet >= SUBAGENT_QUIET_S:
            return True, "completed", int(mtime * 1000)
        if quiet >= SUBAGENT_GONE_S and not tr.unanswered():
            return True, "ended", int(mtime * 1000)
        return False, None, None

    @classmethod
    def _one(cls, agent_id, meta, tr, caller, mtime, at_s):
        at_ms = int(at_s * 1000)
        teammate = meta.get("taskKind") == "in_process_teammate"
        if teammate:
            busy = at_s - mtime < TEAMMATE_ACTIVE_S or tr.unanswered()
            state, outcome, ended = ("running" if busy else "idle"), None, None
        else:
            done, outcome, ended = cls._finish(agent_id, meta, tr, caller, mtime, at_s)
            state = "done" if done else "running"
        tool_use_id = meta.get("toolUseId")
        start_call = (
            caller.actions.get(tool_use_id)
            if caller and isinstance(tool_use_id, str)
            else None
        )
        recent = tr.recent(RECENT_ACTIONS)
        return {
            "agent_id": agent_id,
            "kind": "teammate" if teammate else "subagent",
            "name": meta.get("name") or meta.get("description") or agent_id,
            "description": meta.get("description") or "",
            "model": meta.get("model") or "",
            "agent_type": meta.get("agentType") or "",
            "state": state,
            "outcome": outcome,
            "started_ms": (start_call or {}).get("ts_ms") or tr.first_ms,
            "ended_ms": ended,
            "tool_calls": tr.tool_calls,
            "last_action": recent[0] if recent else None,
            "recent_actions": recent,
            "last_message": tr.last_message,
            "activity": tr.activity(at_ms),
            "partial": tr.partial,
            "usage": dict(tr.usage) if tr.context_tokens is not None else None,
            "changes": list(tr.changes),
            "updated_ms": int(mtime * 1000),
        }


class Teams:
    """Split-pane (tmux) Agent Teams teammates. Each one runs as its own claude process and
    writes its own top-level transcript in the project folder of its cwd."""

    def __init__(self, claude):
        self.root = claude / "teams"
        self.projects = claude / "projects"
        self.configs = {}  # config path -> (mtime, data)
        self.listings = {}  # project folder -> (mtime, .jsonl names)
        self.heads = {}  # transcript path -> (mtime, (teamName, agentName) or None, final)
        self.found = {}  # (team, member name, joinedAt) -> transcript path
        self.transcripts = {}
        self.members = (
            set()
        )  # (team, name) of every split-pane member, live lead or not
        self.ps = (
            0.0,
            [],
            frozenset(),
        )  # (time, command lines, transcripts it checked)
        # Teammate session id -> (name, recent edits). A split-pane teammate is a session of
        # its own, so the same-file guard counts its edits under its own id.
        self.edits = {}

    def _configs(self):
        try:
            names = os.listdir(self.root)
        except OSError:
            return []
        seen = {}
        for name in names:
            path = os.path.join(self.root, name, "config.json")
            try:
                mtime = os.stat(path).st_mtime_ns
            except OSError:
                continue
            hit = self.configs.get(path)
            if not hit or hit[0] != mtime:
                try:
                    with open(path) as f:
                        hit = (mtime, json.load(f))
                except (OSError, ValueError):
                    continue
            seen[path] = hit
        self.configs = seen
        return [data for _, data in seen.values() if isinstance(data, dict)]

    def _listing(self, folder):
        try:
            mtime = os.stat(folder).st_mtime_ns
        except OSError:
            return []
        hit = self.listings.get(folder)
        if not hit or hit[0] != mtime:
            try:
                names = [n for n in os.listdir(folder) if n.endswith(".jsonl")]
            except OSError:
                names = []
            hit = self.listings[folder] = (mtime, names)
        return hit[1]

    def _head(self, path, mtime):
        """(teamName, agentName) from the first 64 KB. A hit stays, and so does a miss whose
        first 64 KB were already full. Another miss is read again only when its mtime moves."""
        hit = self.heads.get(path)
        if hit and (hit[1] or hit[2] or hit[0] == mtime):
            return hit[1]
        found = None
        try:
            with open(path, "rb") as f:
                data = f.read(TEAM_HEAD_BYTES)
        except OSError:
            data = b""
        for line in data.split(b"\n"):
            if b"teamName" not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("teamName") and row.get("agentName"):
                found = (row["teamName"], row["agentName"])
                break
        self.heads[path] = (mtime, found, len(data) == TEAM_HEAD_BYTES)
        return found

    def _find(self, team, member):
        """The newest top-level transcript changed after the member joined, whose rows carry
        its team and name."""
        key = (team, member.get("name"), member.get("joinedAt"))
        path = self.found.get(key)
        if path and os.path.exists(path):
            return path
        if not member.get("cwd"):
            return None  # never list the projects folder itself
        folder = self.projects / project_dir_name(str(member["cwd"]))
        joined_s = (epoch_ms(member.get("joinedAt")) or 0) / 1000
        best = None
        for name in self._listing(folder):
            path = str(folder / name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_mtime < joined_s or self._head(path, st.st_mtime_ns) != key[:2]:
                continue
            if best is None or st.st_mtime > best[0]:
                best = (st.st_mtime, path)
        if best:
            self.found[key] = best[1]
        return best[1] if best else None

    def _commands(self, shown):
        """Command lines of every process, from at most one `ps` call per tick. The list is
        kept a few seconds, but a new teammate gets a fresh one, as its process just started."""
        stamp, cmds, checked = self.ps
        if time.time() - stamp < PS_REFRESH_S and shown <= checked:
            return cmds
        try:
            out = subprocess.run(
                ["ps", "-axo", "pid=,command="],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=5,
            ).stdout
            cmds = [f" {line.strip()} " for line in out.splitlines()]
        except (OSError, subprocess.SubprocessError):
            pass  # keep the last list
        self.ps = (time.time(), cmds, shown)
        return cmds

    def is_mate(self, path):
        """True when a transcript belongs to a split-pane member of any team. A teammate
        whose lead died still runs its own claude process, and it must not show as a session."""
        if not self.members or not path:
            return False
        try:
            mtime = os.stat(path).st_mtime_ns
        except OSError:
            return False
        return self._head(path, mtime) in self.members

    @staticmethod
    def _alive(cmds, team, lead, member):
        agent = f" --agent-id {member.get('name')}@{team} "
        parent = f" --parent-session-id {lead} "
        return any(agent in c and parent in c for c in cmds)

    def view(self, live_ids, at_s):
        """Returns {lead session id: [teammate views]} and the set of teammate transcripts."""
        found, members = [], set()
        for cfg in self._configs():
            lead = cfg.get("leadSessionId")
            team = str(cfg.get("name") or "")
            for m in cfg.get("members") or []:
                if not isinstance(m, dict) or m.get("backendType") == "in-process":
                    continue
                members.add((team, m.get("name")))
                if lead not in live_ids:
                    continue
                path = self._find(team, m)
                if path:
                    found.append((team, lead, m, path))
        self.members = members
        paths = {f[3] for f in found}
        cmds = self._commands(frozenset(paths)) if found else []
        out = {}
        self.edits = {}
        for team, lead, m, path in found:
            tr = self.transcripts.get(path) or self.transcripts.setdefault(
                path, Transcript(path, str(m.get("cwd") or ""))
            )
            tr.update()
            alive = self._alive(cmds, team, lead, m)
            view = self._one(m, tr, path, alive, at_s)
            out.setdefault(lead, []).append(view)
            if alive:
                self.edits[view["agent_id"]] = (
                    view["name"],
                    tr.recent_edits(int(at_s * 1000)),
                )
        for stale in set(self.transcripts) - paths:
            del self.transcripts[stale]
        self.found = {k: v for k, v in self.found.items() if v in paths}
        return out, paths

    @staticmethod
    def _one(m, tr, path, alive, at_s):
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            mtime = 0
        if alive:
            busy = at_s - mtime < TEAMMATE_ACTIVE_S or tr.unanswered()
            state, outcome, ended = ("running" if busy else "idle"), None, None
        else:
            state, outcome, ended = "done", "ended", int(mtime * 1000)
        recent = tr.recent(RECENT_ACTIONS)
        prompt = str(m.get("prompt") or "").strip()
        sid = Path(path).stem
        return {
            # Hooks in the teammate's process carry this as session_id and no agent_id.
            "agent_id": sid,
            "kind": "teammate",
            "backend": "tmux",
            "name": str(m.get("name") or sid),
            "description": (prompt.splitlines() or [""])[0][:200],
            "model": m.get("model") or tr.model or "",
            "agent_type": m.get("agentType") or "",
            "state": state,
            "outcome": outcome,
            "started_ms": epoch_ms(m.get("joinedAt")) or tr.first_ms,
            "ended_ms": ended,
            "tool_calls": tr.tool_calls,
            "last_action": recent[0] if recent else None,
            "recent_actions": recent,
            "last_message": tr.last_message,
            "activity": tr.activity(int(at_s * 1000)),
            "partial": tr.partial,
            "usage": dict(tr.usage) if tr.context_tokens is not None else None,
            "changes": list(tr.changes),
            "cwd": str(m.get("cwd") or ""),
            "updated_ms": int(mtime * 1000),
            "parent_agent_id": None,
            "depth": 1,
        }


class Collector:
    def __init__(self, claude_dir, codex_dir, control=None):
        self.claude = Path(claude_dir).expanduser()
        self.codex = Path(codex_dir).expanduser()
        self.control = control
        self.registry = {}
        self.transcripts = {}
        self.subagents = {}
        self.teams = Teams(self.claude)
        self.mate_status = {}
        self.fallback = {}
        self.codex_cache = (0.0, [])
        self.codex_error = None
        self.sources = {}
        # Request id -> (diff, note). A Write diff opens the file, so each request reads it once.
        self.diffs = {}
        self.diffs_seen = set()

    def _source(self, name, status, detail, at_ms=None):
        self.sources[name] = {
            "status": status,
            "detail": detail,
            "last_ok_ms": (
                at_ms or now_ms()
                if status in ("ok", "partial")
                else self.sources.get(name, {}).get("last_ok_ms")
            ),
        }

    def direct_path(self, entry):
        cwd, sid = entry.get("cwd"), entry.get("sessionId")
        if not isinstance(cwd, str) or not cwd or not isinstance(sid, str):
            return None
        if not sid or "/" in sid or "\x00" in sid:
            return None
        return str(
            self.claude
            / "projects"
            / project_dir_name(entry["cwd"])
            / f"{entry['sessionId']}.jsonl"
        )

    def live_sessions(self):
        folder = self.claude / "sessions"
        try:
            names = {n for n in os.listdir(folder) if n.endswith(".json")}
        except FileNotFoundError:
            self._source("claude", "missing", "Claude session registry was not found.")
            return []
        except OSError:
            self._source(
                "claude", "error", "Could not read the Claude session registry."
            )
            return self._live_registry()
        for gone in set(self.registry) - names:
            del self.registry[gone]
        incomplete = False
        for name in names:
            path = folder / name
            try:
                mtime = os.stat(path).st_mtime_ns
            except OSError:
                incomplete = True
                continue
            cached = self.registry.get(name)
            if not cached or cached[0] != mtime:
                try:
                    with open(path) as f:
                        cached = (mtime, json.load(f))
                except (OSError, ValueError):
                    incomplete = True
                    continue
                self.registry[name] = cached
                incomplete = incomplete or not isinstance(cached[1], dict)
        self._source(
            "claude",
            "partial" if incomplete else "ok",
            "Some session records could not be read."
            if incomplete
            else "Local session registry",
        )
        return self._live_registry()

    def _live_registry(self):
        active = {}
        for modified, entry in self.registry.values():
            if not isinstance(entry, dict):
                continue
            sid, pid = entry.get("sessionId"), entry.get("pid")
            if not isinstance(sid, str) or not sid or not pid_alive(pid):
                continue
            prior = active.get(sid)
            if prior is None or modified > prior[0]:
                active[sid] = modified, entry
        return [entry for _, entry in active.values()]

    @staticmethod
    def _matches_session(path, sid):
        try:
            with open(path, "rb") as stream:
                head = stream.read(TEAM_HEAD_BYTES)
        except OSError:
            return False
        identities = set()
        for line in head.splitlines():
            if b'"sessionId"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            value = row.get("sessionId") if isinstance(row, dict) else None
            if isinstance(value, str) and value:
                identities.add(value)
        return identities == {sid}

    def _transcript_path(self, entry, claimed):
        direct = self.direct_path(entry)
        if direct is None:
            return None
        if os.path.exists(direct):
            return direct
        sid = entry["sessionId"]
        hit = self.fallback.get(sid)
        if (
            hit
            and time.time() - hit[0] < FALLBACK_REFRESH_S
            and (hit[1] is None or os.path.exists(hit[1]))
        ):
            return hit[1] if hit[1] not in claimed else None
        folder = os.path.dirname(direct)
        started = (epoch_ms(entry.get("startedAt")) or 0) / 1000
        best = None
        try:
            for name in os.listdir(folder):
                path = os.path.join(folder, name)
                if not name.endswith(".jsonl") or path in claimed:
                    continue
                try:
                    mtime = os.stat(path).st_mtime
                except OSError:
                    continue
                if mtime < started or (best and mtime <= best[0]):
                    continue
                if self._matches_session(path, sid):
                    best = (mtime, path)
        except OSError:
            pass
        found = best[1] if best else None
        self.fallback[sid] = (time.time(), found)
        return found

    @staticmethod
    def _columns(con, table):
        return {r[1] for r in con.execute(f"pragma table_info({table})")}

    def codex_threads(self):
        stamp, cached = self.codex_cache
        if time.time() - stamp < CODEX_REFRESH_S:
            return cached
        threads = []
        state_db = self.codex / "state_5.sqlite"
        try:
            state_db.stat()
        except FileNotFoundError:
            self._source("codex", "missing", "Codex state_5.sqlite was not found.")
        except OSError:
            self._source("codex", "error", "Could not read the Codex state database.")
            threads = cached
        else:
            try:
                con = sqlite3.connect(
                    f"{state_db.absolute().as_uri()}?mode=ro", uri=True, timeout=1
                )
                try:
                    cols = self._columns(con, "threads")
                    extra = [
                        c if c in cols else "null"
                        for c in ("thread_source", "agent_nickname")
                    ]
                    rows = con.execute(
                        f"select id, title, cwd, model, updated_at_ms, {extra[0]}, {extra[1]} from threads "
                        "where archived = 0 and updated_at_ms >= ? "
                        "order by updated_at_ms desc limit ?",
                        (now_ms() - CODEX_WINDOW_MS, CODEX_LIMIT),
                    ).fetchall()
                    parents = {}
                    if rows and self._columns(con, "thread_spawn_edges"):
                        slots = ", ".join("?" for _ in rows)
                        parents = dict(
                            con.execute(
                                "select child_thread_id, parent_thread_id "
                                f"from thread_spawn_edges where child_thread_id in ({slots})",
                                [r[0] for r in rows],
                            )
                        )
                finally:
                    con.close()
                threads = [
                    {
                        "thread_id": r[0],
                        "title": r[1] or "",
                        "cwd": r[2] or "",
                        "model": r[3] or "",
                        "updated_ms": r[4],
                        "status": None,
                        "source": r[5] or "",
                        "nickname": r[6] or "",
                        "parent_thread_id": parents.get(r[0]),
                    }
                    for r in rows
                ]
                self._source("codex", "ok", "Recent local thread history")
            except sqlite3.Error as e:
                self._codex_failed(state_db, e)
                self._source(
                    "codex", "error", "Codex state database could not be read."
                )
                threads = cached
        hist_db = self.codex / "thread_history_1.sqlite"
        if threads and self.sources["codex"]["status"] == "ok":
            try:
                hist_db.stat()
                con = sqlite3.connect(
                    f"{hist_db.absolute().as_uri()}?mode=ro", uri=True, timeout=1
                )
                try:
                    for t in threads:
                        row = con.execute(
                            "select status from thread_turns where thread_id = ? order by started_at desc, rowid desc limit 1",
                            (t["thread_id"],),
                        ).fetchone()
                        t["status"] = row[0] if row else None
                finally:
                    con.close()
            except FileNotFoundError:
                self._source(
                    "codex", "partial", "Local thread turn history was not found."
                )
            except (sqlite3.Error, OSError) as e:
                self._codex_failed(hist_db, e)
                self._source(
                    "codex", "partial", "Local thread turn history could not be read."
                )
        self.codex_cache = (time.time(), threads)
        return threads

    def _codex_failed(self, db, err):
        """Prints one line per new error, not one every refresh."""
        line = f"Codex threads: cannot read {db.name}: {err}"
        if line != self.codex_error:
            print(line, file=sys.stderr, flush=True)
        self.codex_error = line

    def _control_state(self):
        ctl = self.control
        if ctl is None:
            return {
                "requests": {},
                "keys": [],
                "waiting": {},
                "replies": {},
                "stops": {},
                "notes": {},
                "delivered": {},
                "installed": None,
                "rules": NO_RULES,
                "guard": "warn",
            }
        waiting = ctl.waiting()
        replies = ctl.pending_replies(waiting)
        notes, delivered = ctl.notes()
        requests = ctl.requests()
        return {
            "requests": requests,
            # Every waiting call in any session, with its rule key, for "similar".
            "keys": [
                (r, hook.rule_key(r.get("tool_name"), r.get("tool_input")))
                for rs in requests.values()
                for r in rs
            ],
            "waiting": waiting,
            "replies": replies,
            "stops": ctl.stops(),
            "notes": notes,
            "delivered": delivered,
            "installed": ctl.installed(),
            "rules": ctl.rules_state(),
            "guard": ctl.guard_mode(),
        }

    def snapshot(self):
        at_ms = now_ms()
        self.ctl = self._control_state()
        live = self.live_sessions()
        mates, mate_paths = self.teams.view(
            {e.get("sessionId") for e in live}, at_ms / 1000
        )
        if self.control and self.sources["claude"]["status"] == "ok":
            alive = {e.get("sessionId") for e in live} | {
                s["agent_id"]
                for subs in mates.values()
                for s in subs
                if s["state"] != "done"
            }
            self._drop_orphans(alive)
        # A split-pane teammate runs its own claude process. It shows under its lead only.
        mate_ids = {Path(p).stem for p in mate_paths}
        mate_ids |= {
            e.get("sessionId") for e in live if self.teams.is_mate(self.direct_path(e))
        }
        # A teammate's turn ends as a session's does: its own registry status leaves busy.
        self.mate_status = {
            e.get("sessionId"): e.get("status")
            for e in live
            if e.get("sessionId") in mate_ids
        }
        live = sorted(
            (e for e in live if e.get("sessionId") not in mate_ids),
            key=lambda x: epoch_ms(x.get("startedAt")) or 0,
        )
        direct = {p for p in map(self.direct_path, live) if p}
        agents, edits, used = [], [], set()
        self.diffs_seen = set()
        for e in live:
            claimed = direct | used | mate_paths
            path = self._transcript_path(e, claimed - {self.direct_path(e)})
            tr = None
            if path:
                used.add(path)
                tr = self.transcripts.get(path) or self.transcripts.setdefault(
                    path, Transcript(path, e.get("cwd") or "", e.get("sessionId"))
                )
                tr.update()
            agents.append(
                self._agent(e, tr, path, at_ms, mates.get(e.get("sessionId"), []))
            )
            edits.append(self._edits_of(tr, path, at_ms))
        for stale in set(self.transcripts) - used:
            del self.transcripts[stale]
        self._forget_ended(live, used)
        self.diffs = {k: v for k, v in self.diffs.items() if k in self.diffs_seen}
        files = self._shared(agents, edits)
        agents.extend(self._orphan_approvals(agents, at_ms))
        if self.control and self.sources["claude"]["status"] in ("ok", "partial"):
            self.control.write_edits(files)
        counts = {"working": 0, "your_turn": 0, "waiting": 0, "idle": 0}
        for a in agents:
            counts[a["status"]] += 1
        codex = self.codex_threads()
        return {
            "generated_at": at_ms,
            "agents": agents,
            "codex": codex,
            "approvals": [r for a in agents for r in a["approvals"]],
            "history": self._history(agents),
            "sources": {name: dict(info) for name, info in self.sources.items()},
            "counts": counts,
            "controls_installed": self.ctl["installed"],
            "rules": self.ctl["rules"],
            "guard": {"mode": self.ctl["guard"]},
        }

    def _orphan_approvals(self, agents, at_ms):
        """Expose a live Claude hook when its session cannot be found."""
        seen = {a["session_id"] for a in agents}
        seen.update(
            s["agent_id"]
            for a in agents
            for s in a["subagents"]
            if s.get("backend") == "tmux"
        )
        for sid, requests in self.ctl["requests"].items():
            if not isinstance(sid, str) or not sid or sid in seen:
                continue
            request = next(
                (r for r in requests if (r.get("provider") or "claude") == "claude"),
                None,
            )
            if not request:
                continue
            cwd = request.get("cwd")
            entry = {
                "sessionId": sid,
                "cwd": cwd if isinstance(cwd, str) else "",
                "entrypoint": "hook",
                "status": "waiting",
            }
            agent = self._agent(entry, None, None, at_ms)
            agent.update(
                source="Claude hook",
                controls=False,
                shared_files=[],
                reply_ready=False,
                reply_id=None,
            )
            yield agent

    def _history(self, agents):
        if self.control is None:
            return []
        targets = {}
        for a in agents:
            sid = a["session_id"]
            targets[(sid, None)] = self.transcripts.get(a["transcript"])
            transcript = a["transcript"]
            if transcript:
                folder = os.path.splitext(transcript)[0] + "/subagents"
                subs = self.subagents.get(folder)
                if subs:
                    targets.update(
                        {(sid, aid): tr for aid, tr in subs.transcripts.items()}
                    )
        targets.update(
            {(Path(path).stem, None): tr for path, tr in self.teams.transcripts.items()}
        )
        history = []
        for record in self.control.history():
            target = (record.get("session_id"), record.get("agent_id") or None)
            tr = targets.get(target) if record.get("provider") == "claude" else None
            result = tr.results.get(record.get("tool_use_id")) if tr else None
            if result:
                record = {
                    **record,
                    "result": "error" if result[1] else "success",
                    "result_ms": result[0],
                }
            history.append(record)
        return history

    def _forget_ended(self, live, used):
        """Drops the subagent trackers and fallback paths of sessions that ended, so a server
        that runs for weeks does not grow."""
        folders = {os.path.join(os.path.splitext(p)[0], "subagents") for p in used}
        for gone in set(self.subagents) - folders:
            del self.subagents[gone]
        sids = {e.get("sessionId") for e in live}
        for gone in set(self.fallback) - sids:
            del self.fallback[gone]

    def _edits_of(self, tr, path, at_ms):
        """Files that the session and its subagents edited in the last 30 minutes."""
        sa = (
            self.subagents.get(os.path.join(os.path.splitext(path)[0], "subagents"))
            if path
            else None
        )
        found = {}
        for t in ([tr] if tr else []) + (sa.shown if sa else []):
            for p, info in t.recent_edits(at_ms).items():
                if p not in found or found[p]["last_ms"] < info["last_ms"]:
                    found[p] = info
        return found

    def _shared(self, agents, edits):
        """Sets each session's shared_files and returns the files map for edits.json."""
        owners = [(a["session_id"], a["name"], e) for a, e in zip(agents, edits)]
        owners += [(sid, name, e) for sid, (name, e) in self.teams.edits.items()]
        files = {}
        for sid, name, e in owners:
            for p, info in e.items():
                files.setdefault(p, []).append(
                    {"session_id": sid, "name": name, **info}
                )
        for a, e in zip(agents, edits):
            a["shared_files"] = [
                {"path": p, "state": e[p]["state"], "with": others}
                for p in sorted(e)
                if (
                    others := [
                        {
                            "session_id": x["session_id"],
                            "name": x["name"],
                            "state": x["state"],
                        }
                        for x in files[p]
                        if x["session_id"] != a["session_id"]
                    ]
                )
            ]
        return {
            p: sorted(v, key=lambda x: x["session_id"])
            for p, v in sorted(files.items())
        }

    @staticmethod
    def _status(e, tr):
        reg = e.get("status")
        la = tr.last_assistant if tr else None
        updated = epoch_ms(e.get("statusUpdatedAt"))
        if reg == "busy":
            return "working", False, updated or (tr.last_entry_ms if tr else None)
        if (
            tr
            and tr.user_after_assistant
            and (reg != "waiting" or (updated and (tr.last_prompt_ms or 0) > updated))
        ):
            return "idle", False, tr.last_entry_ms
        if reg == "waiting":
            return "waiting", False, updated or (la["ts_ms"] if la else None)
        if la and la["stop"] == "end_turn":
            return "your_turn", False, la["ts_ms"]
        if tr and tr.unanswered():
            return "waiting", True, la["ts_ms"]
        return "idle", False, tr.last_entry_ms if tr else None

    @staticmethod
    def _attention(e, tr, status, approval):
        if approval:
            return "approval"
        reason = str(e.get("waitingFor") or "").strip().casefold()
        if status == "waiting" and e.get("status") == "waiting":
            if reason in ("permission prompt", "sandbox request"):
                return "approval"
            if reason in ("input needed", "worker request", "dialog open"):
                return "input"
        if status in ("your_turn", "waiting") and tr and not tr.user_after_assistant:
            if tr.last_assistant and tr.last_assistant["question"]:
                return "input"
        if status == "your_turn" or e.get("state") == "done":
            return "finished"
        if status == "waiting":
            return "uncertain"
        return None

    def _approval(self, req, cwd):
        from agentforeman.control import preview_revision, request_revision, reviewable
        from agentforeman.diffs import EDIT_PREVIEW_TOOLS

        inp = req.get("tool_input") if isinstance(req.get("tool_input"), dict) else {}
        tool = req.get("tool_name") or ""
        detail = str(inp.get("command") or inp.get("file_path") or inp.get("url") or "")
        key = hook.rule_key(tool, inp)
        rid = req.get("id")
        provider = req.get("provider") or "claude"
        diff_key = (rid, request_revision(req), cwd)
        if tool == "Write":
            diff, note, baseline = approval_diff(tool, inp, cwd)
            if self.control:
                self.control.remember_write_review_root(req, cwd)
        else:
            if diff_key not in self.diffs:
                self.diffs[diff_key] = approval_diff(tool, inp, cwd)
            self.diffs_seen.add(diff_key)
            diff, note, baseline = self.diffs[diff_key]
        revision = preview_revision(req, diff, baseline)
        can_review = reviewable(req) and (
            tool not in EDIT_PREVIEW_TOOLS or (bool(diff) and not note)
        )
        similar = sum(
            1
            for r, k in self.ctl["keys"]
            if k == key
            and r.get("id") != rid
            and (r.get("provider") or "claude") == provider
        )
        return {
            "request_id": rid,
            "revision": revision,
            "reviewable": can_review,
            "session_id": req.get("session_id"),
            "provider": provider,
            "cwd": req.get("cwd") or cwd,
            "tool": tool,
            "summary": summarize(tool, inp),
            # The whole stored command, because Approve runs exactly this.
            "detail": detail,
            "detail_cut": bool(req.get("input_truncated"))
            or len(detail) >= HOOK_TEXT_CAP,
            "desc": str(inp.get("description") or "")[:200],
            "agent_id": req.get("agent_id"),
            "created_ms": req.get("created_ms"),
            "diff": diff,
            "diff_note": note,
            "rule_key": key,
            "rule_ok": provider == "claude" and can_review and hook.rule_valid(key),
            "similar": similar,
        }

    def _note(self, key):
        """What the page shows about the newest note for this thread."""
        pending = self.ctl["notes"].get(key)
        if pending:
            return {
                "pending": True,
                "text": pending.get("text"),
                "at_ms": pending.get("at_ms"),
                "delivered_ms": None,
            }
        got = self.ctl["delivered"].get(key) or {}
        sent = self.control.sent.get(got.get("id")) if self.control and got else None
        return {
            "pending": False,
            "text": sent[0] if sent else None,
            "at_ms": sent[1] if sent else None,
            "delivered_ms": got.get("delivered_ms"),
        }

    def _drop_orphans(self, alive):
        """A note or stop for a session that ended can never arrive, so it goes at once."""
        for kind in ("notes", "stops"):
            for key, data in list(self.ctl[kind].items()):
                if (data or {}).get("session_id") not in alive:
                    self._drop(kind, key)

    def _drop(self, kind, key):
        """Deletes a note or stop that can no longer arrive, and forgets it for this tick."""
        if key in self.ctl[kind]:
            del self.ctl[kind][key]
            if kind == "notes":
                self.control.clear_note(key)
            else:
                self.control.clear_stop(key)

    def _sub_controls(self, subs):
        for s in subs:
            tmux = s.get("backend") == "tmux"
            stop = f"session-{s['agent_id']}" if tmux else s["agent_id"]
            # A thread is over when it is done. A teammate's turn also ends when its own
            # registry status leaves busy. Without an entry, it waits for its process to end.
            reg = self.mate_status.get(s["agent_id"]) if tmux else None
            over = s["state"] == "done" or reg not in (None, "busy")
            if over and self.control:
                self._drop("stops", stop)
                self._drop("notes", s["agent_id"])
            s["stop_requested"] = stop in self.ctl["stops"]
            s["note"] = self._note(s["agent_id"])
            s["repeating"] = repeating(s["recent_actions"])

    def _agent(self, e, tr, path, at_ms, mates=()):
        status, guess, since = self._status(e, tr)
        sid = e.get("sessionId") or ""
        cwd = e["cwd"] if isinstance(e.get("cwd"), str) else ""
        provider = e.get("provider") or "claude"
        hook_only = e.get("entrypoint") == "hook"
        approvals = [
            self._approval(r, "" if hook_only else cwd)
            for r in self.ctl["requests"].get(sid, [])
            if (r.get("provider") or "claude") == provider
        ]
        # Display the teammate under its lead. Revision still covers the original request.
        for m in mates:
            for r in self.ctl["requests"].get(m["agent_id"], []):
                if r.get("provider") != "codex":
                    item = self._approval(r, m.get("cwd") or cwd)
                    approvals.append({**item, "agent_id": m["agent_id"]})
        approvals.sort(key=lambda r: (r["created_ms"] or 0, r["request_id"] or ""))
        approval = approvals[0] if approvals else None
        if approval:
            status, guess, since = "waiting", False, approval["created_ms"]
        attention = self._attention(e, tr, status, approval)
        # A daisy chain of reply hooks does not make a completed turn a question.
        waiting = self.ctl["waiting"].get(sid) or {}
        current = None
        if tr and status in ("working", "waiting"):
            pending = next((a for a in tr.recent(KEEP_ACTIONS) if not a["done"]), None)
            if pending:
                current = {**pending, "started_ms": pending["ts_ms"]}
        subs, total = [], 0
        if path:
            folder = os.path.join(os.path.splitext(path)[0], "subagents")
            sa = self.subagents.setdefault(folder, Subagents(folder))
            sa.update()
            subs, total = sa.view(tr, at_ms / 1000, cwd)
        subs, total = subs + list(mates), total + len(mates)
        self._sub_controls(subs)
        busy = e.get("status") == "busy"
        if not busy and self.control and provider == "claude" and not hook_only:
            # The turn ended, so the next tool call starts a new turn.
            self._drop("notes", sid)
            self._drop("stops", f"session-{sid}")
        activity = tr.activity(at_ms) if tr else [0] * 30
        team = activity
        for s in subs:
            team = add_bins(team, s["activity"])
        busy_subs = [s["updated_ms"] for s in subs if s["state"] == "running"]
        last_entry = tr.last_entry_ms if tr else None
        stamps = [t for t in [last_entry, *busy_subs] if t]
        installed = self.ctl["installed"]
        bridge = e.get("bridgeSessionId")
        return {
            "kind": provider,
            "provider": provider,
            "pid": e.get("pid"),
            "session_id": sid,
            "name": e.get("name") or sid[:8],
            "title": tr.title if tr else None,
            "cwd": cwd,
            "project": os.path.basename(cwd.rstrip("/")) or cwd,
            "entrypoint": e.get("entrypoint") or "",
            "status": status,
            "status_guess": guess,
            "since_ms": since,
            "attention": attention,
            "attention_id": (
                approval["request_id"]
                if approval
                else f"{sid}:{attention}:{since or waiting.get('id') or ''}"
                if attention
                else None
            ),
            "current_action": current,
            "recent_actions": tr.recent() if tr else [],
            "last_action": (tr.recent(1) or [None])[0] if tr else None,
            "timeline": tr.recent(TIMELINE_ACTIONS) if tr else [],
            "last_message": tr.last_message if tr else None,
            "last_prompt": tr.last_prompt if tr else None,
            "activity": activity,
            "team_activity": team,
            "model": tr.model if tr else None,
            "context_tokens": tr.context_tokens if tr else None,
            "usage": dict(tr.usage) if tr and tr.context_tokens is not None else None,
            "partial": (
                tr is None
                or tr.partial
                or total > len(subs)
                or any(s.get("partial") for s in subs)
            ),
            "coverage_since_ms": tr.first_ms if tr else None,
            "changes": self._changes(tr, subs),
            "transcript": path,
            "subagents": subs,
            "subagents_total": total,
            "started_ms": e.get("startedAt"),
            "last_entry_ms": last_entry,
            "last_activity_ms": max(stamps) if stamps else None,
            "approval": approval,
            "approvals": approvals,
            "approvals_waiting": len(approvals),
            "reply_ready": bool(waiting),
            "reply_id": waiting.get("id"),
            "reply_pending": self.ctl["replies"].get(sid),
            "busy": busy,
            "note": self._note(sid),
            "stop_requested": f"session-{sid}" in self.ctl["stops"],
            "repeating": repeating(tr.recent()) if tr else None,
            # Running sessions reload ~/.claude/settings.json, so they pick up the hooks too.
            "controls": bool(installed),
            "remote_url": f"https://claude.ai/code/{bridge}"
            if isinstance(bridge, str) and bridge.startswith("session_")
            else None,
        }

    @staticmethod
    def _changes(tr, subs):
        items = list(tr.changes) if tr else []
        for s in subs:
            items.extend(s.get("changes", []))
            if s["ended_ms"]:
                items.append(
                    {
                        "at_ms": s["ended_ms"],
                        "kind": "subagent",
                        "label": f"{s['name']} · {s['outcome']}",
                    }
                )
        return sorted(items, key=lambda item: item["at_ms"], reverse=True)[
            :KEEP_CHANGES
        ]
