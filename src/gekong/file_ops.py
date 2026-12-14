"""Direct MCP text operations. Only the remote helper touches the filesystem."""
import difflib
import hashlib
from io import StringIO
from itertools import islice

from . import ssh
from .mirror import MAX_PULL_BYTES

READ_CHARS = 32_000
DIFF_CHARS = 12_000


def _version(host, path, sha, continuation=None):
    # Bind the next contiguous line to the snapshot. Zero marks a sparse or
    # clipped read (Edit only). Only complete versions omit the prefix.
    prefix = "" if continuation is None else f"p{continuation}:"
    # Old tokens didn't distinguish partial and complete reads. Require a
    # fresh read after upgrading, even if the file itself hasn't changed.
    key = f"v2\0{prefix}\0{host}\0{path}\0{sha}"
    return prefix + hashlib.sha256(key.encode()).hexdigest()


def _continuation(version):
    if version and version.startswith("p"):
        return int(version[1:].split(":", 1)[0])
    return None


def _fetch(host, path, version=None):
    info, data = ssh.call(host, {"op": "read", "path": path, "max_bytes": MAX_PULL_BYTES}, timeout=120)
    if not info["exists"]:
        if version is not None:
            raise ValueError(f"Conflict: {path} on {host} was deleted. Check before recreating it.")
        raise ValueError(f"{path} does not exist on {host}. Omit version on Write only to create a new file.")
    if info["kind"] != "file":
        raise ValueError(f"{path} on {host} is not a regular file.")
    if info.get("too_large"):
        raise ValueError(f"{path} exceeds the {MAX_PULL_BYTES} byte limit. Use Grep to search it.")
    if version is not None and _version(host, path, info["sha"], _continuation(version)) != version:
        raise _conflict(host, path)
    if b"\0" in data:
        raise ValueError(f"{path} looks binary. Only UTF-8 text files are supported.")
    try:
        return info["sha"], data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{path} is not UTF-8 text.") from None


def read(host, path, offset=1, limit=200, version=None):
    sha, text = _fetch(host, path, version)
    # Count LF-delimited lines just like remote grep, retaining CRLF and the
    # final newline exactly so the returned text can be used verbatim in Edit.
    total = text.count("\n") + int(bool(text) and not text.endswith("\n"))
    offset, limit = int(offset), int(limit)
    expected = _continuation(version)
    if expected and expected != offset:
        raise ValueError(f"Continue this version at offset {expected}, or start a new Read without version.")
    lines = islice(StringIO(text), min(offset - 1, total), None)
    # Stop at a line boundary so advancing to next_offset skips no text.
    # Only a single oversized line needs clipping.
    page = []
    remaining = READ_CHARS
    for line in islice(lines, limit):
        if len(line) > remaining and page:
            break
        page.append(line[:remaining])
        remaining -= len(line)
        if remaining <= 0:
            break
    content = "".join(page)
    following = offset + len(page) if offset + len(page) <= total else None
    contiguous = (offset == 1 or offset == expected) and remaining >= 0
    continuation = following if contiguous else 0
    return {"host": host, "path": path, "version": _version(host, path, sha, continuation),
            "total_lines": total, "offset": offset, "truncated": len(content) < len(text),
            "next_offset": following, "line_truncated": remaining < 0, "can_replace": continuation is None,
            "content": content}


def _diff(path, old, new):
    if old == new:
        return ""
    # Avoid quadratic diff work for large or highly repetitive files.
    if len(old) + len(new) > 256_000 or old.count("\n") + new.count("\n") > 10_000:
        return "[diff omitted for a large file]"
    lines = difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                 fromfile=path, tofile=path)
    diff = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                   for line in islice(lines, DIFF_CHARS + 1))
    return diff if len(diff) <= DIFF_CHARS else diff[:DIFF_CHARS] + "\n[diff truncated]"


def _conflict(host, path):
    return ValueError(f"Conflict: {path} on {host} changed or already exists. Read it again and redo the edit.")


def _commit(host, path, expected, original, updated, can_replace=True):
    data = updated.encode("utf-8")
    if b"\0" in data or len(data) > MAX_PULL_BYTES:
        raise ValueError(f"Write requires UTF-8 text without NUL bytes, at most {MAX_PULL_BYTES} bytes.")
    req = {"op": "write", "path": path, "expect": expected, "create_only": expected is None,
           "max_bytes": MAX_PULL_BYTES}
    resp, _ = ssh.call(host, req, data, timeout=120)
    if not resp["ok"]:
        raise _conflict(host, path)
    return {"host": host, "path": path, "version": _version(host, path, resp["sha"], None if can_replace else 0),
            "can_replace": can_replace,
            "created": expected is None, "unchanged": bool(resp.get("unchanged")),
            "diff": _diff(path, original, updated)}


def edit(host, path, version, edits):
    if not version:
        raise ValueError("Edit requires the version from Read.")
    sha, original = _fetch(host, path, version)
    updated = original
    for i, change in enumerate(edits, start=1):
        old = change["old_string"]
        pos = updated.find(old)
        if not old or pos < 0 or updated.find(old, pos + 1) >= 0:
            raise ValueError(f"Edit {i}: old_string must match exactly once. Include more context. No edits applied.")
        updated = updated.replace(old, change["new_string"], 1)
        if len(updated) > MAX_PULL_BYTES:
            raise ValueError("Edited file exceeds the size limit.")
    return _commit(host, path, sha, original, updated, can_replace=_continuation(version) is None)


def write(host, path, content, version=None):
    if _continuation(version) is not None:
        raise ValueError("Partial version. Use Edit or Read from line 1, passing each page's version and "
                         "next_offset until can_replace is true.")
    sha, original = (None, "") if version is None else _fetch(host, path, version)
    return _commit(host, path, sha, original, content)
