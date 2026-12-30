"""Local worktree facts and user-invoked, revision-bound checks."""

import hashlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from agentforeman.control import now_ms, read_json, write_json


def git(cwd, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", *args],
        cwd=cwd,
        env=env,
        timeout=3,
        capture_output=True,
        check=True,
    ).stdout


def inspect_tree(cwd):
    try:
        top = (
            git(
                cwd,
                "rev-parse",
                "--show-toplevel",
                "--absolute-git-dir",
                "--path-format=absolute",
                "--git-common-dir",
                "HEAD",
            )
            .decode()
            .splitlines()
        )
        root, worktree, common, revision = top
        branch = git(root, "branch", "--show-current").decode().strip()
        raw = git(
            root,
            "status",
            "--porcelain=v1",
            "--no-renames",
            "--ignore-submodules=all",
            "--untracked-files=normal",
            "-z",
        )
        paths = [os.fsdecode(x[3:]) for x in raw.split(b"\0") if x]
        return {
            "root": root,
            "id": hashlib.sha256(worktree.encode()).hexdigest(),
            "common": common,
            "branch": branch or "detached",
            "sampled_ms": now_ms(),
            "revision": revision,
            "changed": paths[:200],
            "partial": len(paths) > 200,
            "overlap": [],
        }
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def check_path(folder, tree):
    return folder / "checks" / (tree["id"] + ".json")


def run_check(args):
    argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
    if not argv:
        raise SystemExit("Supply a command after --")
    before = inspect_tree(args.cwd)
    if not before:
        raise SystemExit("Run inside a Git checkout with a commit.")
    try:
        result = subprocess.run(argv, cwd=args.cwd)
    except OSError as exc:
        print(exc, file=sys.stderr)
        return 127
    after = inspect_tree(args.cwd)
    folder = Path(args.control_dir).expanduser()
    folder.mkdir(mode=0o700, exist_ok=True, parents=True)
    record = {
        "name": args.name[:100],
        "revision": before["revision"],
        "at_ms": now_ms(),
        "exit_code": result.returncode,
        "clean": bool(
            after
            and before["id"] == after["id"]
            and after["revision"] == before["revision"]
            and not before["changed"]
            and not after["changed"]
        ),
    }
    write_json(check_path(folder, before), record)
    return result.returncode


def with_checks(folder, tree):
    check = read_json(check_path(folder, tree))
    checks = []
    if isinstance(check, dict):
        current = (
            check.get("clean")
            and not tree["changed"]
            and check.get("revision") == tree["revision"]
        )
        status = (
            ("passed" if check.get("exit_code") == 0 else "failed")
            if current
            else "stale"
        )
        checks.append({**check, "status": status})
    return {**tree, "checks": checks, "overlap": []}


class Workspaces:
    """Sample active checkouts off the snapshot thread. Expire old results."""

    def __init__(self, folder):
        self.folder = folder
        self.cache = {}
        self.next = 0
        self.worker = None

    def sample(self, paths):
        cache = {}
        for cwd in paths:
            tree = inspect_tree(cwd)
            if tree:
                cache[cwd] = (time.monotonic(), tree)
        self.cache = cache

    def attach(self, agents):
        paths = {a["cwd"] for a in agents if a.get("cwd") and os.path.isabs(a["cwd"])}
        now = time.monotonic()
        if now >= self.next and (not self.worker or not self.worker.is_alive()):
            self.next = now + 10
            self.worker = threading.Thread(
                target=self.sample, args=(paths,), daemon=True
            )
            self.worker.start()
        trees = {}
        cache = self.cache
        for agent in agents:
            pair = cache.get(agent.get("cwd"))
            if pair and now - pair[0] < 30:
                tree = with_checks(self.folder, pair[1])
                agent["workspace"] = tree
                trees[tree["id"]] = tree
        for agent in agents:
            tree = agent.get("workspace")
            if tree:
                tree["overlap"] = sorted(
                    {
                        p
                        for other in trees.values()
                        if other["id"] != tree["id"]
                        and other["common"] == tree["common"]
                        for p in set(tree["changed"]).intersection(other["changed"])
                    }
                )
