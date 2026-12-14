"""Real Codex app-server, isolated user settings and no model turn or tokens."""
import asyncio
import json
import os
import shutil

import pytest

from conftest import BIN, HOST


@pytest.mark.skipif(os.environ.get("GEKONG_CODEX_SMOKE") != "1", reason="set GEKONG_CODEX_SMOKE=1 to run Codex")
def test_codex_mcp_and_skill(up, tmp_path):
    assert shutil.which("codex"), "Install the Codex CLI to run this smoke test"
    env = {"HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / ".codex"),
           "GEKONG_HOME": str(up.home), "GEKONG_SSH_CONFIG": str(up.config),
           "PATH": str(BIN) + os.pathsep + os.environ["PATH"]}
    up.env = env
    up.run("gekong", "setup", "codex", check=True)
    up.run("gekong", "doctor", "codex", HOST, check=True)
    root = up.remote("echo $HOME").strip() + "/w"
    up.remote("echo 'answer = 42' > ~/w/question.py")

    async def exercise():
        proc = await asyncio.create_subprocess_exec(
            "codex", "app-server", "--stdio", cwd=tmp_path, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=2**22)
        counter = 0

        async def request(method, **params):
            nonlocal counter
            counter += 1
            data = {"id": counter, "method": method, "params": params}
            proc.stdin.write(json.dumps(data).encode() + b"\n")
            await proc.stdin.drain()
            while True:
                line = await proc.stdout.readline()
                assert line, f"Codex exited during {method}"
                reply = json.loads(line)
                if reply.get("id") == counter and "method" not in reply:
                    assert "error" not in reply, reply
                    return reply["result"]

        try:
            await request("initialize", clientInfo={"name": "gekong_test", "version": "1"},
                          capabilities={"experimentalApi": True})
            proc.stdin.write(b'{"method":"initialized"}\n')
            skills = await request("skills/list", cwds=[str(tmp_path)])
            assert any(s["name"] == "gekong" and s["enabled"] for s in skills["data"][0]["skills"])
            thread = await request("thread/start", ephemeral=True, cwd=str(tmp_path))
            thread_id = thread["thread"]["id"]

            async def call(tool, **arguments):
                result = await request("mcpServer/tool/call", threadId=thread_id, server="gekong",
                                       tool=tool, arguments={"host": HOST, **arguments})
                assert not result.get("isError"), result
                return result.get("structuredContent") or result["content"][0]["text"]

            assert "question.py" in await call("Grep", path=root, pattern="answer")
            path = root + "/question.py"
            read = await call("Read", path=path)
            assert read["content"] == "answer = 42\n"
            await call("Edit", path=path, version=read["version"], edits=[{"old_string": "42", "new_string": "43"}])
        finally:
            proc.stdin.close()
            if proc.returncode is None:
                proc.terminate()
            await proc.wait()

    asyncio.run(asyncio.wait_for(exercise(), timeout=60))
    assert up.remote("cat ~/w/question.py") == "answer = 43\n"
    up.run("gekong", "setup", "codex", "--uninstall", check=True)
