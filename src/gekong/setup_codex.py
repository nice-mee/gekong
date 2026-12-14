"""User-scoped Codex integration. Track ownership separately from user TOML."""
import asyncio
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from importlib import resources
from pathlib import Path

import tomlkit

from . import paths, ssh


def config_path():
    root = os.environ.get("CODEX_HOME") or "~/.codex"
    return (Path(root).expanduser() / "config.toml").resolve()


def skill_source():
    return Path(str(resources.files("gekong").joinpath("skill_codex"))).resolve()


def skill_link():
    return Path.home() / ".agents" / "skills" / "gekong"


def server_config():
    # Prefer the entry point from this installation over another on PATH.
    exe = Path(sys.argv[0]).absolute().with_name("gekong-mcp")
    if not os.access(exe, os.X_OK):
        found = shutil.which("gekong-mcp")
        if not found:
            raise ValueError("gekong-mcp executable not found. Install gekong first.")
        exe = Path(found).absolute()
    return {"command": str(exe), "args": ["--mode", "direct"],
            "default_tools_approval_mode": "writes", "tool_timeout_sec": 330,
            "env_vars": ["GEKONG_HOME", "GEKONG_SSH_CONFIG", "GEKONG_MAX_PULL_BYTES"]}


def _snapshot(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _load_config(path):
    raw = _snapshot(path)
    try:
        doc = tomlkit.parse((raw or b"").decode("utf-8"))
    except tomlkit.exceptions.TOMLKitError as e:
        raise ValueError(f"cannot parse {path}: {e}") from e
    if not isinstance(doc.get("mcp_servers", {}), dict):
        raise ValueError(f"invalid mcp_servers in {path}")
    return raw, doc


def _save(path, data, expected=None):
    """Publish a staged file only if the destination still matches the snapshot."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(data)
        if expected is None:
            try:
                os.link(tmp.name, path)
            except FileExistsError:
                raise ValueError(f"{path} appeared during setup. Retry.") from None
        else:
            # External editors don't share our lock. Recheck immediately
            # before rename, after backups, symlink changes and staging.
            if _snapshot(path) != expected:
                raise ValueError(f"{path} changed during setup. Retry.")
            os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _replace_link(link, previous, wanted):
    if previous is not None:
        if not link.is_symlink() or os.readlink(link) != previous:
            raise ValueError(f"{link} changed during setup. Retry.")
        link.unlink()
    if wanted is not None:
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            link.symlink_to(wanted, target_is_directory=True)
        except OSError:
            if previous is not None and not os.path.lexists(link):
                link.symlink_to(previous, target_is_directory=True)
            raise


def _configure(uninstall, dry_run):
    if dry_run:
        return _configure_locked(uninstall, dry_run)
    # All CODEX_HOME profiles share one state file and personal skill.
    with (paths.ensure_home() / "setup-codex.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _configure_locked(uninstall, dry_run)


def _configure_locked(uninstall, dry_run):
    path, link = config_path(), skill_link()
    state_path = paths.home() / "setup-codex.json"
    old_state = _snapshot(state_path)
    state = json.loads(old_state) if old_state is not None else {}
    if not isinstance(state, dict) or not isinstance(state.get("configs", {}), dict):
        raise ValueError(f"invalid setup state at {state_path}")
    # Multiple CODEX_HOME profiles can share the same personal skill.
    configs = state.setdefault("configs", {})
    owned = configs.get(str(path))
    target = os.readlink(link) if link.is_symlink() else None
    own_link = target is not None and target == state.get("skill")
    raw, doc = _load_config(path)
    current = doc.get("mcp_servers", {}).get("gekong")
    own_server = current is not None and current == owned
    source = str(skill_source())
    new_target = target

    if uninstall:
        if own_server:
            del doc["mcp_servers"]["gekong"]
            servers = doc["mcp_servers"]
            if not servers and isinstance(servers, tomlkit.items.Table) and servers.is_super_table():
                del doc["mcp_servers"]
            print(f"  removing [mcp_servers.gekong] from {path}")
        elif current is not None:
            print(f"  leaving unowned or modified server in {path}")
        configs.pop(str(path), None)
        if not configs and own_link:
            new_target = None
            print(f"  removing skill {link}")
    else:
        wanted = server_config()
        if current is not None and current != wanted and not own_server:
            raise ValueError(f"{path} has an existing or modified [mcp_servers.gekong]. Left it alone.")
        if (link.exists() or link.is_symlink()) and target != source and not own_link:
            raise ValueError(f"{link} already exists. Left it alone.")
        if current != wanted:
            if "mcp_servers" not in doc:
                doc.add("mcp_servers", tomlkit.table(is_super_table=True))
            doc["mcp_servers"]["gekong"] = wanted
            configs[str(path)] = wanted
        else:
            configs.setdefault(str(path), None)  # never claim an identical user entry
        if target != source:
            new_target = source
            state["skill"] = source
        print(f"  MCP server in {path}")
        print(tomlkit.dumps({"mcp_servers": {"gekong": wanted}}).rstrip())
        print(f"  skill {link} -> {source}")
        if dry_run:
            print("  dry run, nothing written")
            return 0

    data = tomlkit.dumps(doc).encode("utf-8")
    change_config = data != (raw or b"")
    if change_config:
        if tomlkit.parse(data.decode("utf-8")).unwrap() != doc.unwrap():
            raise ValueError(f"could not safely update {path}")
        if raw is not None:
            backup = path.with_name(f"{path.name}.gekong-bak-{time.time_ns()}")
            _save(backup, raw)
            print(f"  backed up {path} to {backup}")
    # If a configuration or state write fails, avoid leaving an unowned
    # server or a dangling skill that a subsequent uninstall cannot remove.
    if target != new_target:
        _replace_link(link, target, new_target)
    wrote_config = False
    try:
        if change_config:
            _save(path, data, expected=raw)
            wrote_config = True
        elif _snapshot(path) != raw:
            raise ValueError(f"{path} changed during setup. Retry.")
        new_state = json.dumps(state, indent=2).encode() if configs else None
        if new_state != old_state:
            if new_state is None:
                if _snapshot(state_path) != old_state:
                    raise ValueError(f"{state_path} changed during setup. Retry.")
                state_path.unlink(missing_ok=True)
            else:
                _save(state_path, new_state, expected=old_state)
    except (OSError, ValueError):
        try:
            if wrote_config and _snapshot(path) == data:
                if raw is not None:
                    _save(path, raw, expected=data)
                else:
                    path.unlink()
        finally:
            if target != new_target:
                _replace_link(link, new_target, target)
        raise
    print("gekong: Codex setup complete. Restart Codex to pick up changes.")
    return 0


def install(dry_run=False):
    return _configure(False, dry_run)


def uninstall():
    return _configure(True, False)


async def _list_tools(command, transport):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    # Probe only our own verified executable and gekong's environment options.
    # Never run a project-supplied command or pass arbitrary environment overrides.
    env = {}
    for name in server_config()["env_vars"]:
        if name in (transport.get("env_vars") or []) and name in os.environ:
            env[name] = os.environ[name]
        if name in (transport.get("env") or {}):
            env[name] = transport["env"][name]
    params = StdioServerParameters(command=command, args=transport["args"], env=env)
    async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
        await session.initialize()
        return {tool.name for tool in (await session.list_tools()).tools}


def _check_tools(config, command, transport):
    try:
        tools = asyncio.run(asyncio.wait_for(_list_tools(command, transport), timeout=15))
    except (asyncio.TimeoutError, TimeoutError):
        return False, "MCP initialization or tools/list timed out"
    except Exception as e:
        return False, f"MCP initialization or tools/list failed ({e})"
    allowed = config.get("enabled_tools")
    if allowed is not None:
        tools.intersection_update(allowed)
    tools.difference_update(config.get("disabled_tools") or [])
    missing = {"Status", "Grep", "Glob", "Read", "Edit", "Write"} - tools
    if missing:
        return False, "missing or disabled: " + ", ".join(sorted(missing))
    return True, ", ".join(sorted(tools))


def doctor(host=None):
    """Check Codex's effective registration, skill and CLI access from this shell."""
    problems = []

    def check(label, ok, detail):
        print(f"  {'ok' if ok else 'FAIL'}  {label}  {detail}")
        if not ok:
            problems.append(label)

    codex = shutil.which("codex")
    check("Codex CLI", bool(codex), codex or "not on PATH")
    if codex:
        p = subprocess.run([codex, "mcp", "get", "gekong", "--json"], timeout=15,
                           capture_output=True, text=True)
        config = json.loads(p.stdout) if p.returncode == 0 else {}
        transport = config.get("transport") or {}
        cmd = shutil.which(transport.get("command") or "")
        ok = (config.get("enabled") and transport.get("type") == "stdio" and cmd
              and transport.get("args") == ["--mode", "direct"]
              and Path(cmd).resolve() == Path(server_config()["command"]).resolve())
        check("MCP registration", ok, cmd if ok else "check gekong setup codex and project overrides")
        if ok:
            check("MCP tools", *_check_tools(config, cmd, transport))
    link = skill_link()
    check("Skill", link.resolve() == skill_source() and (link / "SKILL.md").is_file(), link)
    try:
        runs = paths.runs_dir()
        if not runs.exists():
            paths.ensure_private(runs)
        with tempfile.TemporaryFile(dir=runs):
            pass
        check("CLI logs", True, paths.runs_dir())
    except OSError as e:
        check("CLI logs", False, e)
    if host:
        try:
            ssh.require_master(host)
            info, _ = ssh.call(host, {"op": "hello"}, timeout=30)
            check("SSH master and remote helper", True, f"{host} (python {info['python']})")
        except (ssh.GekongError, OSError) as e:
            check("SSH master and remote helper", False, e)
    else:
        print("  SSH check skipped. Pass HOST to test an existing connection.")
    return int(bool(problems))
