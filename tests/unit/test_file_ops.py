"""Direct-mode file operations against the real helper, with no SSH server."""
import fcntl
import hashlib
import json
import os
import subprocess
import sys

import pytest

from gekong import file_ops, hooks, mcp_server, paths, ssh


@pytest.fixture
def remote(tmp_path, monkeypatch):
    monkeypatch.setenv("GEKONG_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(ssh, "helper_argv", lambda host, op: [sys.executable, "-c", ssh.BOOTSTRAP])
    return tmp_path / "code file.py"


def call(name, path, **args):
    return mcp_server.run_tool(name, {"host": "lab", "path": str(path), **args}, mode="direct")


def change(old, new):
    return {"old_string": old, "new_string": new}


def test_direct_read_and_ordered_edits(remote):
    remote.write_bytes("你好\r\nsecond\r\nlast".encode())
    part = call("Read", remote, offset=2, limit=1)
    assert part["content"] == "second\r\n" and part["total_lines"] == 3 and part["truncated"]
    version = part["version"]
    assert not part["can_replace"]
    result = call("Edit", remote, version=version, edits=[change("second", "two"), change("two", "2")])
    assert result["version"] != version and "-second" in result["diff"] and "+2" in result["diff"]
    assert remote.read_bytes() == "你好\r\n2\r\nlast".encode()
    assert not result["can_replace"]
    with pytest.raises(ValueError, match="Partial"):
        call("Write", remote, version=result["version"], content="new\n")
    result = call("Write", remote, version=call("Read", remote)["version"], content="new\n")
    assert remote.read_bytes() == b"new\n"
    assert call("Write", remote, version=result["version"], content="new\n")["unchanged"]
    assert not (remote.parent / "state").exists()


def test_create_is_exclusive_and_handles_empty_files(remote):
    result = call("Write", remote, content="")
    assert result["created"] and result["version"] == call("Read", remote)["version"]
    with pytest.raises(ValueError, match="Conflict"):
        call("Write", remote, content="blind")
    assert remote.read_bytes() == b""
    remote.unlink()
    remote.symlink_to(remote.parent / "absent")
    with pytest.raises(ValueError, match="Conflict"):
        call("Write", remote, content="blind")
    assert remote.is_symlink() and not remote.exists()


def test_read_paginates_without_losing_partial_lines(remote, monkeypatch):
    monkeypatch.setattr(file_ops, "READ_CHARS", 5)
    remote.write_text("one\ntwo\nlong line\nlast")
    offset = 1
    params = {}
    for expected, clipped in [("one\n", False), ("two\n", False), ("long ", True), ("last", False)]:
        page = call("Read", remote, offset=offset, **params)
        assert page["content"] == expected and page["line_truncated"] is clipped
        assert not page["can_replace"]
        offset = page["next_offset"]
        params["version"] = page["version"]
    assert offset is None
    with pytest.raises(ValueError, match="Partial"):
        call("Write", remote, version=page["version"], content="clipped")


def test_paginated_versions_require_contiguous_coverage(remote):
    remote.write_text("one\ntwo\nthree\n")
    first = call("Read", remote, limit=1)
    with pytest.raises(ValueError, match="offset 2"):
        call("Read", remote, offset=3, version=first["version"])
    with pytest.raises(ValueError, match="Conflict"):
        call("Read", remote, offset=3, version=first["version"].replace("p2:", "p3:"))
    with pytest.raises(ValueError, match="Conflict"):
        call("Write", remote, version=first["version"].split(":")[-1], content="skipped")
    second = call("Read", remote, offset=first["next_offset"], limit=1, version=first["version"])
    last = call("Read", remote, offset=second["next_offset"], limit=1, version=second["version"])
    assert last["next_offset"] is None and last["can_replace"]
    assert last["version"] == call("Read", remote)["version"]
    call("Write", remote, content="replacement", version=last["version"])
    assert remote.read_text() == "replacement"


def test_cannot_mix_pages_across_a_concurrent_change(remote):
    remote.write_text("original=1\nextra=2\n")
    first = call("Read", remote, limit=1)
    remote.write_text("concurrent=3\nextra=2\n")
    with pytest.raises(ValueError, match="Conflict"):
        call("Read", remote, offset=first["next_offset"], version=first["version"])
    second = call("Read", remote, offset=first["next_offset"])
    with pytest.raises(ValueError, match="Partial"):
        call("Write", remote, content=first["content"] + second["content"], version=second["version"])
    assert remote.read_text() == "concurrent=3\nextra=2\n"


def test_create_race_keeps_other_writer(remote, monkeypatch):
    # A third party creates the name after the existence check and fsync.
    inject = ("import os; orig=os.link;"
              f"os.link=lambda src,dst:(open({str(remote)!r},'w').write('theirs'),orig(src,dst));")
    monkeypatch.setattr(ssh, "helper_argv", lambda host, op: [sys.executable, "-c", inject + ssh.BOOTSTRAP])
    with pytest.raises(ValueError, match="Conflict"):
        call("Write", remote, content="mine")
    assert remote.read_text() == "theirs"
    assert list(remote.parent.iterdir()) == [remote]


def test_versions_scoped_and_stale_edits_refused(remote):
    remote.write_text("same")
    other = remote.with_name("other")
    other.write_text("same")
    version = call("Read", remote)["version"]
    for path, host in [(other, "lab"), (remote, "another")]:
        with pytest.raises(ValueError, match="Conflict"):
            call("Write", path, host=host, version=version, content="x")
    remote.write_text("changed")
    call("Read", remote)  # another session must not advance the first one's base
    with pytest.raises(ValueError, match="Conflict"):
        call("Edit", remote, version=version, edits=[change("changed", "oops")])
    assert remote.read_text() == "changed"
    remote.unlink()
    with pytest.raises(ValueError, match="was deleted"):
        call("Write", remote, version=version, content="stale")
    assert not remote.exists()


def test_race_between_check_and_commit(remote, monkeypatch):
    remote.write_text("original")
    version = call("Read", remote)["version"]
    original = ssh.call

    def race(host, req, *args, **kw):
        if req["op"] == "write":
            remote.write_text("concurrent")
        return original(host, req, *args, **kw)

    monkeypatch.setattr(ssh, "call", race)
    with pytest.raises(ValueError, match="Conflict"):
        call("Edit", remote, version=version, edits=[change("original", "lost")])
    assert remote.read_text() == "concurrent"


@pytest.mark.parametrize("old", ["absent", "aa"])
def test_entire_edit_fails_on_missing_or_ambiguous_match(remote, old):
    remote.write_text("aaa b")
    version = call("Read", remote)["version"]
    with pytest.raises(ValueError, match="Edit 2"):
        call("Edit", remote, version=version, edits=[change("b", "c"), change(old, "d")])
    assert remote.read_text() == "aaa b"


def test_size_encoding_special_and_mode(remote, monkeypatch):
    monkeypatch.setattr(file_ops, "MAX_PULL_BYTES", 4)
    for data in [b"\xff", b"\0", b"long text"]:
        remote.write_bytes(data)
        with pytest.raises(ValueError):
            call("Read", remote)
    remote.unlink()
    with pytest.raises(ValueError):
        call("Write", remote, content="你好")
    os.mkfifo(remote)
    with pytest.raises(ValueError, match="regular"):
        call("Read", remote)
    remote.unlink()
    remote.write_text("abcd")
    remote.chmod(0o751)
    link = remote.with_name("link")
    link.symlink_to(remote)
    call("Write", link, version=call("Read", link)["version"], content="x")
    assert link.is_symlink() and remote.read_text() == "x" and remote.stat().st_mode & 0o777 == 0o751


def test_tool_validation_is_local_and_modes_are_isolated(monkeypatch):
    monkeypatch.setattr(ssh, "call", lambda *a, **kw: pytest.fail("unexpected remote call"))
    for name, args in [
        ("Read", {"path": "./file"}), ("Read", {"path": "/file", "offset": 0}),
        ("Edit", {"path": "/file", "edits": [change("a", "b")]}),
        ("Write", {"path": "/file", "content": "x", "version": None}),
        ("Write", {"path": "/file", "content": "x", "expect": None}),
        ("Status", {"host": "-x"}), ("run", {}), ("Grep", {"pattern": "x", "prefix": "fake"}),
    ]:
        with pytest.raises(ValueError):
            mcp_server.run_tool(name, {"host": "lab", **args}, "direct")
    with pytest.raises(ValueError, match="unknown tool"):
        mcp_server.run_tool("Write", {"host": "lab", "path": "/file", "content": "x"})
    assert {t.name for t in mcp_server.TOOLS} == {"Grep", "Glob"}
    assert "mirror" not in mcp_server.instructions("direct")


def test_parent_component_after_symlink_is_never_folded(tmp_path, remote):
    actual = tmp_path / "other"
    (actual / "src").mkdir(parents=True)
    (tmp_path / "link").symlink_to(actual / "src")
    remote.write_text("same")
    (actual / remote.name).write_text("same")
    ambiguous = tmp_path / "link" / ".." / remote.name
    assert ambiguous.resolve() == actual / remote.name
    for tool, args in [("Read", {}), ("Write", {"content": "wrong"}), ("Grep", {"pattern": "same"})]:
        with pytest.raises(ValueError, match="components"):
            call(tool, ambiguous, **args)
    for op in ("read", "write"):
        with pytest.raises(ssh.RemoteError, match="components"):
            ssh.call("lab", {"op": op, "path": str(ambiguous), "expect": hashlib.sha256(b"same").hexdigest()},
                     b"wrong" if op == "write" else None)
    mirror = paths.mirror_path("lab", str(ambiguous))
    for tool in ("Read", "Write", "Edit"):
        denied = hooks.handle({"tool_name": tool, "hook_event_name": "PreToolUse",
                               "tool_input": {"file_path": str(mirror)}})
        assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert remote.read_text() == ambiguous.read_text() == "same"


@pytest.mark.parametrize("phase", ["before_lock", "before_rename"])
@pytest.mark.parametrize("replacement", ["fifo", "oversize"])
def test_write_rechecks_file_type_and_limit_under_lock(remote, phase, replacement):
    remote.write_text("base")
    swap = ("os.unlink(p);os.mkfifo(p)" if replacement == "fifo" else "open(p, 'wb').write(b'oversized')")
    code = f"import os;p={str(remote)!r}\n"
    if phase == "before_lock":
        code += swap + "\n"
    else:
        code += f"fsync=os.fsync\ndef race(fd):\n fsync(fd)\n {swap}\nos.fsync=race\n"
    req = {"op": "write", "path": str(remote), "expect": hashlib.sha256(b"base").hexdigest(), "max_bytes": 4}
    p = subprocess.run([sys.executable, "-c", code + ssh.BOOTSTRAP], input=ssh.payload(req, b"new"),
                       capture_output=True, timeout=4, check=True)
    reply = json.loads(p.stdout)
    assert not reply["ok"] and ("regular" if replacement == "fifo" else "limit") in reply["error"]
    assert remote.is_fifo() if replacement == "fifo" else remote.read_bytes() == b"oversized"
    assert list(remote.parent.iterdir()) == [remote]
    fd = os.open(remote.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)
