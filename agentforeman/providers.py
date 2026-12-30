"""Provider configuration, live session metadata and setup diagnostics."""

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from agentforeman import codex, install
from agentforeman.collector import Collector, now_ms, pid_alive
from agentforeman.control import read_json, safe_id
from agentforeman.workspace import Workspaces


def configured(settings, entries):
    data = read_json(settings)
    if not isinstance(data, dict) or data.get("disableAllHooks"):
        return False
    hooks = data.get("hooks")
    return isinstance(hooks, dict) and all(
        isinstance(hooks.get(key), list) and entry in hooks[key]
        for key, entry in entries
    )


def inspect_install(folder, claude, provider):
    is_codex = provider == "codex"
    info = read_json(folder / ("codex-install.json" if is_codex else "installed.json"))
    if not isinstance(info, dict):
        return "disabled", "Hooks are off."
    target = info.get("settings_path")
    path = Path(target) if isinstance(target, str) else claude / "settings.json"
    if is_codex:
        approvals = info.get("approvals") is True
        if configured(path, codex.entries(folder, approvals)):
            mode = "Approvals" if approvals else "Observation"
            return "ok", mode + " configured. Check trust in /hooks."
    else:
        try:
            match = install.sha256(
                folder / "hooks" / install.HOOK_NAME
            ) == install.sha256(install.HOOK_SOURCE)
        except OSError:
            match = False
        if match and configured(path, install.entries(folder)):
            return "ok", "Hook copy and settings match."
    return "error", f"Check {path} and reinstall the {provider} hooks."


def doctor(args):
    claude, cx, folder = (
        Path(x).expanduser().absolute()
        for x in (args.claude_dir, args.codex_dir, args.control_dir)
    )
    results = {}
    for name, path in (
        ("Claude sessions", claude / "sessions"),
        ("Codex home", cx),
        ("Control folder", folder),
    ):
        results[name] = {
            "path": str(path),
            "status": "ok"
            if path.is_dir() and os.access(path, os.R_OK | os.X_OK)
            else "missing",
        }
    for name in ("claude", "codex"):
        status, detail = inspect_install(folder, claude, name)
        results[name + " hooks"] = {"status": status, "detail": detail}
    results["Claude CLI"] = {
        "status": "available" if shutil.which("claude") else "missing"
    }
    if args.json:
        print(json.dumps(results))
    else:
        for label, row in results.items():
            print(
                label, row["status"], row.get("detail", row.get("path", "")), sep="  "
            )
    return int(any(r["status"] == "error" for r in results.values()))


def clear_history(folder):
    count = 0
    for name in ("receipts", "observations", "checks"):
        path = folder / name
        if path.is_symlink():
            continue
        for file in path.glob("*.json"):
            if file.is_file():
                file.unlink(missing_ok=True)
                count += 1
    print(f"Removed {count} local records.")
    return 0


def merge_sessions(live, rows):
    sessions = [dict(r) for r in live]
    by_id = {s["sessionId"]: s for s in sessions if s.get("sessionId")}
    for row in rows:
        if not isinstance(row, dict):
            continue
        sid = row.get("sessionId")
        if (
            not isinstance(sid, str)
            or not safe_id(sid)
            or not isinstance(row.get("cwd"), str)
        ):
            continue
        target = by_id.get(sid)
        pid = row.get("pid")
        if target is not None:
            if (pid and target.get("pid") != pid) or target.get("cwd") != row["cwd"]:
                continue
        else:
            if not (
                row.get("state") in ("working", "blocked")
                or (type(pid) is int and pid > 0 and pid_alive(pid))
            ):
                continue
            target = {
                "sessionId": sid,
                "cwd": row["cwd"],
                "pid": pid,
                "startedAt": row.get("startedAt")
                if type(row.get("startedAt")) is int
                else 0,
                "name": row.get("name") if isinstance(row.get("name"), str) else None,
            }
            by_id[sid] = target
            sessions.append(target)
        for key in ("kind", "state", "waitingFor", "status"):
            if isinstance(row.get(key), str):
                target[key] = row[key]
        if row.get("state") == "blocked":
            target["status"] = "waiting"
        elif row.get("state") == "working" and not row.get("status"):
            target["status"] = "busy"
        target["from_cli"] = True
    return sessions


class IntegratedCollector(Collector):
    def __init__(self, claude_dir, codex_dir, control, agent_list=True):
        super().__init__(claude_dir, codex_dir, control)
        self.folder = control.dir.absolute()
        self.demo = (self.folder / "demo.json").exists()
        self.workspaces = Workspaces(self.folder)
        default = Path(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude").expanduser()
        self.use_cli = (
            agent_list
            and not self.demo
            and self.claude.absolute() == default.absolute()
        )
        self.worker = None
        self.next_poll = 0
        self.feed = ("disabled", "Using the session registry.", [], 0)
        self.next_install = 0

    def poll(self):
        try:
            data = subprocess.run(
                ["claude", "agents", "--json"],
                capture_output=True,
                timeout=4,
                check=True,
                stdin=subprocess.DEVNULL,
                cwd=Path.home(),
            )
            rows = json.loads(data.stdout)
            if not isinstance(rows, list):
                raise ValueError()
            self.feed = ("ok", "Claude session list.", rows, now_ms())
        except (ValueError, subprocess.SubprocessError, OSError):
            self.feed = (
                "missing",
                "Session list unavailable. Using the registry.",
                [],
                0,
            )

    def live_sessions(self):
        live = super().live_sessions()
        if (
            self.use_cli
            and time.monotonic() >= self.next_poll
            and (not self.worker or not self.worker.is_alive())
        ):
            self.next_poll = time.monotonic() + 5
            self.worker = threading.Thread(target=self.poll, daemon=True)
            self.worker.start()
        status, detail, rows, stamp = self.feed
        if stamp and now_ms() - stamp > 12000:
            status, detail, rows = (
                "error",
                "Session list expired. Using the registry.",
                [],
            )
        self._source("claude_cli", status, detail, stamp)
        return merge_sessions(live, rows)

    def _agent(self, e, *args):
        agent = super()._agent(e, *args)
        agent["waiting_for"] = e.get("waitingFor")
        agent["provider_state"] = e.get("state")
        agent["session_kind"] = e.get("kind")
        agent["source"] = "claude agents" if e.get("from_cli") else "registry"
        return agent

    def observations(self, state):
        at = state["generated_at"]
        rows = {}
        for file in (self.folder / "observations").glob("codex-*.json"):
            row = read_json(file)
            if not isinstance(row, dict) or type(row.get("updated")) is not int:
                continue
            if at - row["updated"] > codex.LIFETIME_MS:
                file.unlink(missing_ok=True)
                continue
            if row.get("sessionId") == file.stem and safe_id(file.stem):
                rows[file.stem] = row
        for sid, reqs in self.ctl["requests"].items():
            if reqs and reqs[0].get("provider") == "codex":
                rows.setdefault(
                    sid,
                    {
                        "sessionId": sid,
                        "event": "PermissionRequest",
                        "cwd": reqs[0].get("cwd"),
                        "updated": reqs[0]["created_ms"],
                    },
                )
        for entry in rows.values():
            event = entry.get("event")
            updated = entry["updated"]
            finished = event in ("Stop", "SessionEnd")
            status = (
                "waiting"
                if event == "PermissionRequest"
                else "idle"
                if finished or event == "SessionStart"
                else "busy"
            )
            agent = self._agent({**entry, "status": status}, None, None, at)
            agent.update(
                provider="codex",
                kind="codex",
                name="Codex " + entry["sessionId"][6:14],
                controls=False,
                busy=False,
                source="Codex hook",
                last_entry_ms=updated,
                last_activity_ms=updated,
                since_ms=updated,
                partial=True,
            )
            if not agent["approval"]:
                if finished:
                    agent.update(status="your_turn", attention="finished")
                elif status == "waiting" or at - updated > 120000:
                    agent.update(
                        status="waiting", attention="uncertain", status_guess=True
                    )
                agent["attention_id"] = f"{entry['sessionId']}:{event}:{updated}"
            result = entry.get("exit_code")
            label = event + " " + (entry.get("tool") or "")
            if result is not None:
                label += f" (exit {result})"
            agent["changes"] = [
                {"at_ms": updated, "kind": "hook", "label": label.strip()}
            ]
            state["agents"].append(agent)
            state["approvals"].extend(agent["approvals"])
            state["counts"][agent["status"]] += 1

    def snapshot(self):
        if time.monotonic() >= self.next_install:
            self.installations = {
                p: inspect_install(self.folder, self.claude, p)
                for p in ("claude", "codex")
            }
            self.next_install = time.monotonic() + 5
        self._source("codex_hooks", *self.installations["codex"])
        state = super().snapshot()
        state["demo"] = self.demo
        info = state.get("controls_installed")
        if info:
            status, detail = self.installations["claude"]
            info.update(
                verified=self.demo or status == "ok",
                detail="Sample controls" if self.demo else detail,
            )
            if not info["verified"]:
                for agent in state["agents"]:
                    agent["controls"] = False
        self.observations(state)
        if not self.demo:
            self.workspaces.attach(state["agents"])
        return state
