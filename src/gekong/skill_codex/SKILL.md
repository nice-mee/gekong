---
name: gekong
description: Work on a remote Linux host, GPU box or cluster through an existing gekong SSH connection. Use for remote file search, edits, commands, builds and long-running jobs when the user names a host or asks to use gekong.
---

# Remote work with gekong

Use the exact host the user identified for this task. Ask when unclear. Start
with the gekong MCP `Status` tool to check the connection and find the remote
home directory. If disconnected, ask the user to run `gekong up HOST` in their
terminal. Stop there until connected. Never log in yourself or fall back to ssh.

## Remote files

- Use gekong MCP tools with an explicit `host` and remote absolute paths
  without `..` components.
  Local shell commands and local file tools operate on a different machine.
- Use `Glob` and `Grep` to locate files, then `Read` with a 1-based `offset`
  and a line `limit`. To continue, pass the previous page's `version` and
  set `offset` to its `next_offset`. A search result can include a remote
  overflow file.
- Pass the returned `version` unchanged to `Edit` for the same host and path.
  Supply an ordered `edits` list of exact `old_string` and `new_string` pairs.
  Each old string must match once after earlier replacements. Include context.
- Use `Write` without a version only to create a new file. To replace a file,
  read all pages in order from line 1 and pass the final `version` only when
  `can_replace` is true. Use `Edit` for partial reads or if `line_truncated`
  is true.
- On conflict, discard the old pages, read again and reapply changes while preserving
  others' work. After a timeout, verify the remote content before retrying.
  Do not bypass version checks with shell writes or local patches.

## Commands

Use the local gekong CLI. Quote shell commands and pass a remote directory with
`-C`. Respect Codex approvals. If the sandbox denies the SSH socket or log
directory, request approval for the specific invocation.

```bash
gekong run -C /home/me/project HOST 'make test'
gekong job start --name train -C /home/me/project HOST 'python train.py'
gekong job ls HOST
gekong job tail HOST train -n 50
gekong wait HOST --job train --pattern 'epoch 5/|Traceback' --timeout 600
gekong wait HOST --job train
```

Use `run` for short commands. Interrupting it stops the remote process group.
Use a tmux job for work that must survive disconnects. Wait for completion
or a log pattern instead of repeatedly polling. Without a pattern the job's
exit status is returned. Leave connection management, setup and killing
commands or jobs to the user unless specifically requested.
