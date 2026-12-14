"""Remote search for Claude's mirror, or direct file tools for Codex."""
import argparse
import json

import anyio
from jsonschema import Draft202012Validator, ValidationError
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool, ToolAnnotations

from . import file_ops, paths, ssh


def instructions(mode="mirror") -> str:
    if mode == "direct":
        return """Use gekong on an explicitly named remote Linux host. Never guess the host.
Grep and Glob return remote absolute paths. Use this server's Read, Edit and Write on those paths.
Pass each page's version and next_offset to Read. Edit accepts partial versions.
Write needs can_replace=true and that version. Omit version only to create a new file.
On conflict, Read again and reapply the change. Use gekong run / job / wait for remote commands.
If disconnected, ask the user to run gekong up HOST. Never log in yourself."""
    root = paths.mirror_root()
    return f"""gekong gives you files on remote Linux hosts through a local mirror, plus remote search.

- A remote file /abs/path on host H is at {root}/H/abs/path (e.g. /home/me/app/main.py on gpu1 is {root}/gpu1/home/me/app/main.py). Read, Edit and Write those mirror paths with your normal file tools: each Read fetches the latest remote version, each Edit/Write is written back to the remote atomically, and an edit is refused if the remote changed since you read it - then Read again and redo it.
- Search remote files only with this server's Grep and Glob, always passing host. Never use native Grep/Glob, ls or find on the mirror: it only holds files that were already read. Results come back as mirror paths you can Read directly.
- Grep first, then Read just the lines you need (offset/limit) instead of whole large files.
- If Grep/Glob output is truncated, the marker names a file with the full output: Grep it or Read a range of it instead of re-running the search.
- Run remote commands with `gekong run` / `gekong job` through Bash (see the gekong skill), never with ssh. The host is always explicit: take it from the user or the context, never guess."""


HOST = {"type": "string", "description": "Remote host, exactly as given to `gekong up` (an ~/.ssh/config alias or user@hostname). Required; never guess."}
PATH_DESC = ("Absolute remote path (or its mirror path) to search in. Defaults to the remote home directory.")

GREP_SCHEMA = {
    "type": "object",
    "properties": {
        "host": HOST,
        "pattern": {"type": "string", "description": "The regular expression pattern to search for in file contents"},
        "path": {"type": "string", "description": "File or directory to search in. " + PATH_DESC},
        "glob": {"type": "string", "description": 'Glob pattern to filter files (e.g. "*.js", "*.{ts,tsx}") - maps to rg --glob'},
        "type": {"type": "string", "description": "File type to search (rg --type), e.g. js, py, rust, go. More efficient than glob for standard file types."},
        "output_mode": {"type": "string", "enum": ["content", "files_with_matches", "count"],
                        "description": 'Output mode: "content" shows matching lines (supports -A/-B/-C context, -n line numbers, head_limit), "files_with_matches" shows file paths (supports head_limit), "count" shows match counts (supports head_limit). Defaults to "files_with_matches".'},
        "-i": {"type": "boolean", "description": "Case insensitive search (rg -i)"},
        "-n": {"type": "boolean", "description": 'Show line numbers in output (rg -n). Requires output_mode: "content". Defaults to true.'},
        "-A": {"type": "number", "description": 'Number of lines to show after each match (rg -A). Requires output_mode: "content".'},
        "-B": {"type": "number", "description": 'Number of lines to show before each match (rg -B). Requires output_mode: "content".'},
        "-C": {"type": "number", "description": 'Number of lines to show before and after each match (rg -C). Requires output_mode: "content".'},
        "context": {"type": "number", "description": "Alias for -C."},
        "multiline": {"type": "boolean", "description": "Enable multiline mode where . matches newlines and patterns can span lines (rg -U --multiline-dotall). Default: false."},
        "head_limit": {"type": "number", "description": "Limit output to the first N lines/entries, after offset."},
        "offset": {"type": "number", "description": "Skip the first N lines/entries before applying head_limit."},
    },
    "required": ["host", "pattern"],
    "additionalProperties": False,
}

GLOB_SCHEMA = {
    "type": "object",
    "properties": {
        "host": HOST,
        "pattern": {"type": "string", "description": 'The glob pattern to match files against, e.g. "**/*.py" or "src/**/*.{ts,tsx}"'},
        "path": {"type": "string", "description": "The directory to search in. " + PATH_DESC},
    },
    "required": ["host", "pattern"],
    "additionalProperties": False,
}

TOOLS = [
    Tool(name="Grep", input_schema=GREP_SCHEMA, annotations=ToolAnnotations(read_only_hint=True),
         description="Search file contents on a remote host with ripgrep (GNU grep if rg is missing). "
                     "Same parameters as the native Grep tool plus `host`; results use mirror paths, "
                     "so you can Read them directly. Long output keeps its head and tail and saves the rest remotely."),
    Tool(name="Glob", input_schema=GLOB_SCHEMA, annotations=ToolAnnotations(read_only_hint=True),
         description="Find files by glob pattern on a remote host. Same parameters as the native Glob tool plus "
                     "`host`; returns mirror paths sorted by modification time (newest first), at most 100."),
]


def _direct_tools():
    path = {"type": "string", "pattern": "^/", "description": "Absolute remote path without '..' segments."}
    version = {"type": "string", "pattern": "^(p[0-9]{1,16}:)?[a-f0-9]{64}$",
               "description": "Version returned by Read, Edit or Write for this host and path."}
    change = {"type": "object", "required": ["old_string", "new_string"], "additionalProperties": False,
              "properties": {"old_string": {"type": "string", "minLength": 1}, "new_string": {"type": "string"}}}

    def tool(name, description, properties, required=(), read_only=True):
        return Tool(name=name, description=description, annotations=ToolAnnotations(read_only_hint=read_only),
                    input_schema={"type": "object", "properties": {"host": HOST, **properties},
                                  "required": ["host", *required], "additionalProperties": False})

    return [
        tool("Grep", "Search remote file contents. Paths are remote, default root is the remote home.",
             {**GREP_SCHEMA["properties"], "path": path}, ["pattern"]),
        tool("Glob", "Find remote files by glob. Returns at most 100 absolute paths, newest first.",
             {"pattern": GLOB_SCHEMA["properties"]["pattern"], "path": path}, ["pattern"]),
        tool("Status", "Check an existing connection and report the remote home and available tools.", {}),
        tool("Read", "Read UTF-8 text, up to 32000 characters. Offset is 1-based, default 200 lines. "
             "To continue, pass the previous version and set offset to next_offset. Restart on conflict.",
             {"path": path, "version": version, "offset": {"type": "integer", "minimum": 1},
              "limit": {"type": "integer", "minimum": 1, "maximum": 2000}}, ["path"]),
        tool("Edit", "Apply ordered, exact, unique replacements to one file in one conditional write. "
             "Use the version from Read. Returns the new version and a bounded diff.",
             {"path": path, "version": version, "edits": {"type": "array", "minItems": 1, "items": change}},
             ["path", "version", "edits"], read_only=False),
        tool("Write", "Create a UTF-8 file (omit version), or replace a whole file with a version marked "
             "can_replace=true. Read all pages in order first. Prefer Edit for partial changes.",
             {"path": path, "version": version, "content": {"type": "string"}}, ["path", "content"], read_only=False),
    ]


DIRECT_TOOLS = _direct_tools()


def remote_path(host: str, path):
    """Accept a remote path or its mirror path; return the remote path."""
    if not path:
        return None
    loc = paths.split_mirror_path(path)
    if loc is None:
        return path
    if loc[0] != host:
        raise ssh.GekongError(f"path {path} is in the mirror of {loc[0]!r}, not {host!r}")
    return loc[1]


def run_tool(name: str, args: dict, mode="mirror"):
    tools = DIRECT_TOOLS if mode == "direct" else TOOLS
    tool = next((t for t in tools if t.name == name), None)
    if tool is None:
        raise ValueError(f"unknown tool {name}")
    try:
        Draft202012Validator(tool.input_schema).validate(args)
    except ValidationError as e:
        raise ValueError(f"Invalid {name} argument at {e.json_path}: {e.message[:300]}") from None
    host = paths.check_host(args["host"])
    if "path" in args:
        paths.check_file_path(args["path"])
    req = {k: v for k, v in args.items() if k != "host"}
    if mode == "direct":
        if name == "Status":
            info, _ = ssh.call(host, {"op": "hello"}, timeout=30)
            return {"host": host, **info}
        if name == "Read":
            return file_ops.read(host, **req)
        if name == "Edit":
            return file_ops.edit(host, **req)
        if name == "Write":
            return file_ops.write(host, **req)
    else:
        req.update(path=remote_path(host, args.get("path")), prefix=paths.mirror_prefix(host))
    req["op"] = name.lower()
    resp, _ = ssh.call(host, req, timeout=300)
    return resp["text"]


def build_server(mode="mirror") -> Server:
    async def list_tools(ctx, params) -> ListToolsResult:
        return ListToolsResult(tools=DIRECT_TOOLS if mode == "direct" else TOOLS)

    async def call_tool(ctx, params) -> CallToolResult:
        try:
            result = await anyio.to_thread.run_sync(run_tool, params.name, params.arguments or {}, mode)
        except (ssh.GekongError, ValueError, OSError) as e:
            return CallToolResult(content=[TextContent(type="text", text=str(e))], is_error=True)
        if isinstance(result, dict):
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
                                  structured_content=result)
        return CallToolResult(content=[TextContent(type="text", text=result)])

    return Server("gekong", instructions=instructions(mode), on_list_tools=list_tools, on_call_tool=call_tool)


async def serve(mode="mirror") -> None:
    server = build_server(mode)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["mirror", "direct"], default="mirror",
                        help="mirror search for Claude (default), or direct remote file operations for Codex")
    anyio.run(serve, parser.parse_args().mode)


if __name__ == "__main__":
    main()
