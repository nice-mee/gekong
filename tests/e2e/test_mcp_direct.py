"""Direct MCP over stdio and SSH, including races with the Claude mirror."""
import asyncio
import json

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from conftest import BIN, HOST


def test_direct_stdio(up):
    root = up.remote("echo $HOME").strip() + "/w"
    path = root + "/file name.py"

    async def exercise():
        params = StdioServerParameters(command=str(BIN / "gekong-mcp"), args=["--mode", "direct"], env=up.env)
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            init = await session.initialize()
            assert "mirror" not in init.instructions and "version" in init.instructions
            tools = (await session.list_tools()).tools
            assert {t.name: t.annotations.read_only_hint for t in tools} == {
                "Grep": True, "Glob": True, "Status": True, "Read": True, "Edit": False, "Write": False,
            }

            async def call(name, error=None, **kwargs):
                result = await session.call_tool(name, {"host": HOST, **kwargs})
                text = result.content[0].text
                if error:
                    assert result.is_error and error in text, text
                    return
                assert not result.is_error, text
                if result.structured_content is not None:
                    assert json.loads(text) == result.structured_content
                    return result.structured_content
                return text

            assert (await call("Status"))["home"] + "/w" == root
            await call("Status", host="missing-host", error="gekong up missing-host")
            await call("Read", path="relative", error="Invalid")
            made = await call("Write", path=path, content="x = 2\nanswer = 42\n")
            assert made["created"]
            await call("Write", path=path, content="blind", error="Conflict")
            assert await call("Glob", path=root, pattern="**/*.py") == path
            assert await call("Grep", path=root, pattern="answer", output_mode="content") == path + ":2:answer = 42"
            up.remote("mkdir -p ~/w/other/src && ln -s other/src ~/w/link && mkfifo ~/w/pipe")
            await call("Read", path=root + "/pipe", error="regular")
            ambiguous = root + "/link/../file name.py"
            await call("Read", path=ambiguous, error="components")
            await call("Write", path=ambiguous, content="wrong", error="components")
            await call("Glob", path=root, pattern="link/../*.py", error="components")
            part = await call("Read", path=path, offset=2, limit=1)
            assert not part["can_replace"] and part["content"] == "answer = 42\n"
            await call("Write", path=path, version=part["version"], content="partial", error="Partial")
            result = await call("Edit", path=path, version=part["version"],
                                edits=[{"old_string": "42", "new_string": "43"}])
            assert "+answer = 43" in result["diff"]
            assert not result["can_replace"]
            assert up.remote("cat ~/w/'file name.py'") == "x = 2\nanswer = 43\n"
            assert not up.mirror(path).exists()

            # A Claude edit lands after Codex's Read.
            first = await call("Read", path=path, limit=1)
            last = await call("Read", path=path, offset=first["next_offset"], version=first["version"])
            assert last["can_replace"] and last["next_offset"] is None
            mirror = up.mirror(path)
            args = {"file_path": str(mirror)}
            assert up.hook("PreToolUse", "Read", args) is None
            assert up.hook("PreToolUse", "Edit", args, tool_use_id="first") is None
            mirror.write_text("x = 3\nanswer = 43\n")
            assert up.hook("PostToolUse", "Edit", args, tool_use_id="first") is None
            await call("Read", path=path, version=first["version"], offset=first["next_offset"], error="Conflict")
            await call("Write", path=path, version=last["version"], content="stale", error="Conflict")

            # Codex now wins a race between Claude's pre- and post-edit hooks.
            assert up.hook("PreToolUse", "Edit", args, tool_use_id="second") is None
            current = await call("Read", path=path)
            await call("Edit", path=path, version=current["version"], edits=[{"old_string": "43", "new_string": "44"}])
            mirror.write_text("stale\n")
            blocked = up.hook("PostToolUse", "Edit", args, tool_use_id="second")
            assert blocked["decision"] == "block"
            assert up.remote("cat ~/w/'file name.py'") == mirror.read_text() == "x = 3\nanswer = 44\n"

    asyncio.run(asyncio.wait_for(exercise(), timeout=60))
