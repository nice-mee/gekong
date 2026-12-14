"""Codex setup uses a private home. No user settings or real SSH connections."""
import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import tomlkit

from gekong import cli_gekong, paths, setup_codex as setup


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GEKONG_HOME", str(tmp_path / "gk"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "profile"))
    monkeypatch.setattr(sys, "argv", [str(Path(sys.executable).with_name("gekong"))])
    monkeypatch.chdir(tmp_path)


def write_config(text):
    path = setup.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_dry_run_has_no_side_effects(tmp_path, capsys):
    assert cli_gekong.main(["setup", "codex", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert 'args = ["--mode", "direct"]' in out and "writes" in out
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("original", [
    "",
    '# stay\nmodel = "custom"  # important\n',
    '[mcp_servers.other]\ncommand = "abc"\n[agents]\nmax_threads = 2\n[mcp_servers.another]\ncommand = "xyz"\n',
    'mcp_servers = {other = {command = "abc"}}\n',
    'mcp_servers = {}\n',
    '[mcp_servers]\n',
])
def test_install_reinstall_and_uninstall(original):
    path = write_config(original)
    assert setup.install() == 0
    after = path.read_text()
    config = tomlkit.parse(after)
    assert config["mcp_servers"]["gekong"] == setup.server_config()
    assert setup.skill_link().resolve() == setup.skill_source()
    assert (setup.skill_link() / "SKILL.md").is_file()
    assert setup.install() == 0
    assert path.read_text() == after
    backups = list(path.parent.glob("config.toml.gekong-bak-*"))
    assert len(backups) == 1 and backups[0].read_text() == original
    assert setup.uninstall() == 0
    assert not setup.skill_link().is_symlink()
    assert tomlkit.parse(path.read_text()).unwrap() == tomlkit.parse(original).unwrap()
    if "# stay" in original:
        assert original in path.read_text()
    assert setup.uninstall() == 0
    assert not (paths.home() / "setup-codex.json").exists()


def test_user_entries_never_claimed():
    path = write_config(tomlkit.dumps({"mcp_servers": {"gekong": setup.server_config()}}))
    link = setup.skill_link()
    link.parent.mkdir(parents=True)
    link.symlink_to(setup.skill_source())
    before = path.read_bytes()
    setup.install()
    setup.uninstall()
    assert path.read_bytes() == before and link.is_symlink()


def test_conflicts_leave_everything_untouched(tmp_path):
    original = '[mcp_servers.gekong]\ncommand = "mine"\n'
    path = write_config(original)
    assert cli_gekong.main(["setup", "codex"]) != 0
    assert path.read_text() == original and not setup.skill_link().is_symlink()
    path.write_text("broken = [\n")
    assert cli_gekong.main(["setup", "codex"]) != 0
    assert path.read_text() == "broken = [\n"
    path.write_text("")
    setup.skill_link().parent.mkdir(parents=True)
    setup.skill_link().symlink_to(tmp_path / "missing")
    assert cli_gekong.main(["setup", "codex"]) != 0
    assert os.readlink(setup.skill_link()) == str(tmp_path / "missing")
    assert path.read_text() == ""


def test_user_modifications_survive_uninstall(tmp_path):
    setup.install()
    path = setup.config_path()
    modified = path.read_text().replace('"writes"', '"prompt"')
    path.write_text(modified)
    link = setup.skill_link()
    link.unlink()
    link.symlink_to(tmp_path)
    assert cli_gekong.main(["setup", "codex"]) != 0
    setup.uninstall()
    assert path.read_text() == modified and link.resolve() == tmp_path


def test_codex_profiles_share_one_skill(monkeypatch, tmp_path):
    setup.install()
    profile_one = setup.config_path()
    with monkeypatch.context() as m:
        m.setenv("CODEX_HOME", str(tmp_path / "profile2"))
        setup.install()
        setup.uninstall()
    assert setup.skill_link().is_symlink() and "gekong" in profile_one.read_text()
    setup.uninstall()
    assert not setup.skill_link().is_symlink()


@pytest.mark.parametrize("action", ["install", "uninstall", "first_create"])
def test_concurrent_config_edit_survives_and_skill_is_rolled_back(monkeypatch, action):
    path = setup.config_path()
    if action != "first_create":
        write_config('model = "old"\n')
    if action == "uninstall":
        setup.install()
    state_path = paths.home() / "setup-codex.json"
    before = setup._snapshot(state_path)
    live = (path.read_text().replace('"old"', '"new"') if path.exists() else 'model = "new"\n')
    replace_link = setup._replace_link

    def race(link, previous, wanted):
        replace_link(link, previous, wanted)
        if not path.exists() or '"old"' in path.read_text():
            write_config(live)

    monkeypatch.setattr(setup, "_replace_link", race)
    with pytest.raises(ValueError, match="(changed|appeared) during setup"):
        (setup.uninstall if action == "uninstall" else setup.install)()
    assert path.read_text() == live
    assert setup._snapshot(state_path) == before
    assert setup.skill_link().is_symlink() == (action == "uninstall")


def test_setup_serializes_config_and_state_changes(monkeypatch):
    load = setup._load_config

    def check_locked(path):
        with (paths.home() / "setup-codex.lock").open() as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return load(path)

    monkeypatch.setattr(setup, "_load_config", check_locked)
    setup.install()
    setup.uninstall()


def test_failed_state_write_rolls_back(monkeypatch):
    path = write_config("# my config\n")
    save = setup._save

    def fail_state(dest, data, **kwargs):
        if dest.name == "setup-codex.json":
            raise PermissionError("read-only")
        save(dest, data, **kwargs)

    monkeypatch.setattr(setup, "_save", fail_state)
    assert cli_gekong.main(["setup", "codex"]) != 0
    assert path.read_text() == "# my config\n" and not setup.skill_link().is_symlink()


def test_doctor_disconnected(monkeypatch, capsys):
    setup.install()
    monkeypatch.setattr(setup.ssh, "master_alive", lambda host: False)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert cli_gekong.main(["doctor", "codex", "lab"]) != 0
    assert "gekong up lab" in capsys.readouterr().out


@pytest.mark.parametrize("config, missing", [
    ({"enabled_tools": []}, "Read"),
    ({"enabled_tools": ["Status", "Read"]}, "Write"),
    ({"disabled_tools": ["Edit"]}, "Edit"),
    ({"enabled_tools": ["Read", "Edit"], "disabled_tools": ["Read"]}, "Read"),
    ({}, "Glob"),
])
def test_doctor_rejects_missing_and_filtered_tools(monkeypatch, config, missing):
    async def listed(command, transport):
        tools = {"Status", "Grep", "Glob", "Read", "Edit", "Write"}
        return tools if config else tools - {"Glob"}

    monkeypatch.setattr(setup, "_list_tools", listed)
    ok, detail = setup._check_tools(config, "gekong-mcp", {})
    assert not ok and missing in detail


def test_doctor_rejects_failed_handshake(monkeypatch):
    async def fail(command, transport):
        raise OSError("MCP failed to start")

    monkeypatch.setattr(setup, "_list_tools", fail)
    ok, detail = setup._check_tools({}, "gekong-mcp", {})
    assert not ok and "MCP failed to start" in detail


@pytest.mark.skipif(not shutil.which("codex"), reason="requires the local Codex CLI")
def test_real_codex_reads_setup(capsys):
    assert cli_gekong.main(["setup", "codex"]) == 0
    config = json.loads(subprocess.check_output(["codex", "mcp", "get", "gekong", "--json"]))
    assert config["transport"]["args"] == ["--mode", "direct"]
    assert config["tool_timeout_sec"] == 330
    assert cli_gekong.main(["doctor", "codex"]) == 0
    path = setup.config_path()
    original = path.read_text()
    path.write_text(original + '\ndisabled_tools = ["Write"]\n')
    assert cli_gekong.main(["doctor", "codex"]) != 0
    assert "missing or disabled: Write" in capsys.readouterr().out
    path.write_text(original)
    assert cli_gekong.main(["setup", "codex", "--uninstall"]) == 0
    assert cli_gekong.main(["doctor", "codex"]) != 0
