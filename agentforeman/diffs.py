"""The diff on an approval card: what an Edit, MultiEdit, or Write would change.

A Write compares the file on disk only inside the session folder, so no file content from
outside it ever reaches /api/state. SPEC.md, section Foreman, holds the rules.
"""

import difflib
import hashlib
import os
import stat
from pathlib import Path

DIFF_CAP = 20_000
WRITE_MAX_BYTES = 256 * 1024
EDIT_PREVIEW_TOOLS = frozenset({"Edit", "MultiEdit", "Write"})
# The permission hook keeps this many characters of each input string, and 40 list items.
HOOK_TEXT_CAP = 4000
HOOK_LIST_CAP = 40
CUT_NOTE = "The hook stored only the first 4000 characters of each text, so the diff can end early."


def lines_of(n):
    return f"{n} line" if n == 1 else f"{n} lines"


def unified(path, old, new):
    lines = difflib.unified_diff(
        str(old or "").splitlines(keepends=True),
        str(new or "").splitlines(keepends=True),
        path,
        path,
        lineterm="",
    )
    out = []
    for i, line in enumerate(lines):
        out.append(line.removesuffix("\n").replace("\r", r"\r"))
        if i >= 2 and line.startswith(("-", "+")) and not line.endswith("\n"):
            out.append("\\ No newline at end of text")
    return out


def capped(out, note=None):
    text = "\n".join(out)
    if not text:
        return None, note or "The old and the new text are the same."
    if len(text) > DIFF_CAP:
        cut = "The diff is cut at 20,000 characters."
        return text[: DIFF_CAP - 4] + "\n...", f"{note} {cut}" if note else cut
    return text, note


def was_cut(*texts):
    return any(len(str(t or "")) >= HOOK_TEXT_CAP for t in texts)


def inside(path, folder):
    return Path(path).is_relative_to(folder)


def file_signature(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def old_text(path, cwd):
    """Reads the text and identifies its baseline inside the session folder."""
    outside = "the file is outside the session folder"
    if not cwd or not os.path.isabs(path) or "\0" in path:
        return None, None, outside
    root = os.path.realpath(cwd)
    real = os.path.realpath(path)
    if not os.path.isdir(root) or not inside(real, root):
        return None, None, outside
    try:
        st = os.stat(real)
    except FileNotFoundError:
        return "", (real, "missing"), None
    except OSError:
        return None, None, "the file cannot be read"
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None, None, "it is not a plain file"
    if st.st_size > WRITE_MAX_BYTES:
        return None, None, "the file is larger than 256 KB"
    changed = "the file changed while AgentForeman read it"
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            fst = os.fstat(f.fileno())
            if file_signature(st) != file_signature(fst) or fst.st_nlink != 1:
                return None, None, changed
            data = f.read(WRITE_MAX_BYTES + 1)
            end = os.fstat(f.fileno())
            if (
                len(data) != fst.st_size
                or file_signature(end) != file_signature(fst)
                or os.path.realpath(path) != real
            ):
                return None, None, changed
    except OSError:
        return None, None, "the file cannot be read"
    if b"\0" in data:
        return None, None, "it is a binary file"
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return None, None, "the file is not UTF-8 text"
    baseline = real, st.st_dev, st.st_ino, hashlib.sha256(data).hexdigest()
    return text, baseline, None


def write_diff(path, content, cwd):
    n = len(content.splitlines())
    if was_cut(content):
        return None, CUT_NOTE, None
    old, baseline, why = old_text(path, cwd)
    if why:
        note = f"Writes {lines_of(n)}. AgentForeman shows no diff, because {why}."
        return None, note, None
    diff, note = capped(unified(path, old, content))
    return diff, note, baseline


def approval_diff(tool, inp, cwd):
    """Returns the diff, any reason it is incomplete, and the Write baseline."""
    path = str(inp.get("file_path") or "")
    if tool == "Write":
        return write_diff(path, str(inp.get("content") or ""), cwd)
    if tool == "Edit":
        edits = [inp]
    elif tool == "MultiEdit" and isinstance(inp.get("edits"), list):
        edits = [e for e in inp["edits"] if isinstance(e, dict)]
    else:
        return None, None, None
    out, cut, missing = [], len(edits) >= HOOK_LIST_CAP, False
    for edit in edits:
        old, new = edit.get("old_string"), edit.get("new_string")
        lines = unified(path, old, new)
        missing = missing or not lines
        if lines and edit.get("replace_all") is True:
            lines.append("\\ Replace every match in this edit")
        out += lines[2 if out else 0 :]
        cut = cut or was_cut(old, new)
    note = CUT_NOTE if cut else None
    if missing and out and not note:
        note = "One edit has identical old and new text."
    diff, note = capped(out, note)
    return diff, note, None
