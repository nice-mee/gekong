<div align="center">

# 🪄 gekong

<sub><i>gekong</i> is 隔空 (gé kōng), Chinese for "from across a distance", as in 隔空取物: moving things without touching them.</sub>

**A remote toolkit for coding agents, built on OpenSSH connection multiplexing.**

Log in once. Then let Codex and Claude Code read, edit, search and run on your remote boxes<br>
as if they were local, with nothing to install on the remote.

![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Remote](https://img.shields.io/badge/remote-python3%20%E2%89%A5%203.6-4B8BBE)
![OpenSSH](https://img.shields.io/badge/transport-OpenSSH%20ControlMaster-231F20?logo=openssh&logoColor=white)
![Claude Code](https://img.shields.io/badge/works%20with-Claude%20Code-D97757)
![Codex](https://img.shields.io/badge/works%20with-Codex-167D68)
![License](https://img.shields.io/badge/license-MIT-blue)
![Status](https://img.shields.io/badge/status-experimental-orange)

<br>

<img src="docs/demo.svg" width="880" alt="Demo: log in to gpu1 once with gekong up, then Claude Code searches, reads and edits remote files through the mirror and runs a training job with gekong job and gekong wait">

<sub>The terminal output is real gekong output; the Claude Code session is an illustration.</sub>

<br>

[Why not …?](#-why-not-) · [Install](#-install) · [Security](#-security--disclaimer) · [Quick start](#-quick-start) · [How it works](#-how-it-works) · [Commands](#-commands) · [Slow shells](#-slow-remote-shells) · [Tests](#-tests)

</div>

---

> [!WARNING]
> gekong was vibe-coded in an afternoon for my own use. It works for me, but it hasn't been battle-tested, and it hands an agent a shell on your remote machines. Use it with care, and read [Security & disclaimer](#-security--disclaimer) first.

## ✨ Highlights

|  |  |
| --- | --- |
| 🔐 **Log in once** | `gekong up` opens one SSH master (2FA and all). Every later call is a new channel on it, with no extra handshake. |
| 📝 **Native file tools** | Claude Code edits remote files with its own **Read / Edit / Write** through a local mirror. |
| 🧑‍💻 **Codex file tools** | Codex reads and edits remote UTF-8 files directly over MCP, with version checks and a diff after each change. |
| 🔎 **Remote search** | **Grep / Glob** over MCP run on the remote, so the agent searches the whole tree rather than only what's been mirrored. |
| ⚡ **Remote commands** | `gekong run` for one-off commands; `gekong job` + `gekong wait` for long runs in remote tmux. |
| 🛑 **Clean stops** | Stopping a local command stops its remote process group too. No orphans left on the GPU box. |
| 🪶 **Zero install remotely** | The remote only needs `python3` (≥ 3.6). Nothing gets installed there. |

## 🤔 Why not …?

**…just let the agent call `ssh`?**
Every call is a fresh login, and an agent can't type a 2FA code. It ends up editing files with `sed` and heredocs instead of its own Edit tool. And killing a local `ssh` doesn't stop the remote process, so interrupted commands keep running on the box. gekong logs in once, gives the agent its native file tools, and takes the remote process group down with the local command.

**…mount the remote with sshfs?**
The agent's Grep / Glob would walk the whole tree over the wire, including datasets and checkpoints. Edits land blindly on whatever is there, and a dropped link can wedge the mount. gekong runs searches on the remote, only pulls files the agent actually reads, and writes back with compare-and-swap, so it never overwrites a change made behind its back.

**…sync the project with rsync / mutagen?**
Every rsync opens a new SSH connection, so on a 2FA host each sync means another code from your phone, and an agent can't sync on its own at all. You also end up with two copies that drift. Outputs, logs and big files live on the remote, and each sync either misses them or drags them over. With gekong the remote stays the single source of truth; the mirror is just a cache of the files the agent has read. When you do want rsync, `rsync -e 'gekong ssh'` reuses gekong's login, with no extra 2FA.

**…run Codex or Claude Code on the remote itself?**
You'd install it and put your credentials on a machine you may share with others, often a login node. You'd also leave your local settings, MCP servers and skills behind. And you'd need one session per host. gekong keeps one local agent that can work on several hosts, and leaves nothing behind on them.

## 📦 Install

```bash
uv tool install --editable .     # gekong, gekong-mcp, gekong-hook -> ~/.local/bin
# Choose either integration or install both.
gekong setup codex               # direct MCP tools and personal skill
gekong setup claude              # hooks, permissions, mirror directory, MCP server, skill
```

Upgrading an existing editable installation? Run `uv tool install --force --editable .`
from the checkout to pick up new dependencies. Restart the client after setup.
Setup backs up an existing client configuration before changing it.

| Flag | Effect |
| --- | --- |
| `--dry-run` | Preview the settings and skill link without writing |
| `--uninstall` | Remove only what setup added |

### Codex

Run local Codex and `gekong up` as the same user on the same machine. In WSL,
run both inside the same Linux distribution. Setup registers `gekong-mcp --mode direct`
in `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`) and links the skill
at `~/.agents/skills/gekong`. It leaves existing servers and skills alone and
records ownership in `~/.gekong/setup-codex.json`. Setup and uninstall share a
lock, back up the config before changing it and stop if they detect an edit.
Avoid saving the config in another editor during setup, as external editors
can still race the final rename. Uninstall preserves a server you customized.

```bash
gekong up gpu1
gekong doctor codex gpu1          # omit gpu1 to check local setup only
codex
```

Try this prompt in Codex with a host and directory that you control.

> Use $gekong on gpu1. Find the definition of greet under /home/me/project,
> change its return value from "hello" to "bonjour", then run the project's
> tests there and show me the diff.

Use `/mcp` to check the server inside Codex. The doctor checks CLI registration,
the skill and log access in the shell where you run it. It starts the registered
gekong server, lists its tools and checks that all six are available under
Codex's `enabled_tools` and `disabled_tools` settings. With a host it also
tests the existing SSH master and Python helper. If a sandbox restricts access
to the master socket or `~/.gekong/runs`, review the specific CLI invocation
when Codex requests approval.

Setup uses [Codex MCP](https://developers.openai.com/codex/mcp/) approval mode
`writes`. Read-only tools are `Status`, `Grep`, `Glob` and `Read`. Codex prompts
for `Edit` and `Write` subject to your client policy. Shell commands use Codex's
normal permissions. Setup leaves sandbox and shell approval settings unchanged.

### Claude Code

Setup pre-approves the subcommands agents work with and the read-only ones.
`gekong run` · `job` · `wait` · `status` · `ps` · `tail`.
`gekong up` · `down` · `kill` · `setup`, plain `ssh` and `gekong ssh` still ask you first.
`gekong ssh` passes any ssh option through, port forwards included, so it gets the same treatment as `ssh`.

## 🔒 Security & disclaimer

gekong is an early (0.2.0), experimental personal tool. Read this before pointing it at machines you care about.

- **The agent gets a shell on your hosts.** After `gekong setup claude`, Claude Code can run any command on a connected host through `gekong run` / `gekong job` without asking, with your privileges there. Only connect hosts you're willing to hand to an agent, and take extra care on shared clusters.
- **A connection stays open until you close it.** `gekong up` keeps the SSH master alive with no timeout. While it's up, anything running as your local user can use it without going through 2FA again. Run `gekong down` (or `gekong down --all`) when you're done.
- **Codex can access connected hosts.** MCP tools operate with your remote account's permissions. The local workspace boundary does not restrict remote paths. A permitted `gekong run` or `job start` can execute arbitrary remote commands outside MCP's version checks.
- **Data comes back to your machine.** Claude's mirror caches plaintext under `~/.gekong/mirror` indefinitely. Codex direct mode reads files into memory without creating mirror copies. Tool results can appear in session history and CLI output is logged under `~/.gekong/runs`. Mind secrets and restricted data.
- **Edits aren't backed up.** Version checks protect against stale writes. Writers outside gekong can still race the final check and rename. Keep important work in git.
- **Check your site's rules.** Some clusters and employers don't allow persistent or multiplexed SSH connections, or heavy work on login nodes (`gekong job` runs on whatever host you connected to). Following their acceptable-use policy is up to you.
- **Platforms.** Local: macOS and Linux, since gekong relies on OpenSSH connection multiplexing, which the Windows build of OpenSSH lacks. Remote: Linux with python3 ≥ 3.6.

gekong is provided as is, without warranty of any kind; see [LICENSE](LICENSE).

## 🚀 Quick start

```bash
gekong up gpu1                                  # log in once in your terminal (2FA etc.)
gekong status                                   # connections and per-call latency
gekong run gpu1 'nvidia-smi'                    # one-off command

gekong job start --name train gpu1 'python train.py'
gekong wait gpu1 --job train --pattern 'epoch 5/'

# Ask Codex or Claude Code to work on gpu1 while connected.
gekong down gpu1                                # disconnect when done
```

## 🧭 How it works

```mermaid
flowchart LR
    subgraph local["💻 Local"]
        CC["Claude Code"]
        CX["Codex"]
        D["gekong-mcp --mode direct"]
        M["~/.gekong/mirror/&lt;host&gt;/…"]
        MCP["gekong-mcp<br/>Grep · Glob"]
        CLI["gekong run / job / wait"]
    end
    subgraph remote["🖥️ Remote (python3 ≥ 3.6)"]
        FS[("files")]
        P["processes · tmux jobs"]
    end
    CC -- "Read / Edit / Write" --> M
    M <-- "hooks: pull · CAS write-back" --> FS
    CC --> MCP -- "search" --> FS
    CC --> CLI --> P
    CX --> D -- "search, read, conditional write" --> FS
    CX --> CLI
    local <== "one OpenSSH ControlMaster" ==> remote
```

**Codex direct mode** uses remote absolute paths without `..` components.
Each tool takes an explicit `host`. Use `Status` to get the remote home,
then `Grep` or `Glob` to find files.

1. `Read` returns UTF-8 text and a version scoped to the host, path and file contents. Line offsets start at 1. The default is 200 lines, capped at 2,000 lines and 32,000 characters per response. To continue, pass the previous page's `version` and set `offset` to its `next_offset`. On conflict, discard all pages and restart.
2. `Edit` accepts a version from a full or partial read and an ordered list of `old_string` / `new_string` replacements. Each match must be unique. All replacements on one file are committed together.
3. To replace a file with `Write`, read all pages in order from line 1. Pass the final version when `can_replace` is true. Use `Edit` if any line was clipped (`line_truncated`). Omit the version only to create a new file.
4. The helper checks the expected content hash under a lock. A stale edit fails and the agent reads again. A successful write returns a new version and a bounded diff. New files use an exclusive hard link in the destination directory.

The default file limit is 20 MiB (`GEKONG_MAX_PULL_BYTES`). Even a partial
read transfers the full file to the local MCP process. Use remote search for large logs.

**Claude Code mirror mode** maps `/abs/path` on `host` to `~/.gekong/mirror/<host>/abs/path`.

1. **Before a Read**, a hook pulls the latest version from the remote.
2. **After an Edit / Write**, a hook writes it back to the remote atomically, as a compare-and-swap.
3. **If the remote changed** since the model read it, the edit is refused and the model reads it again.

## 🧰 Commands

| Command | What it does |
| --- | --- |
| `gekong up HOST` | Connect: open the SSH master (interactive login, 2FA) |
| `gekong down [HOST] [--all]` | Disconnect |
| `gekong status [HOST]` | Show connections |
| `gekong run HOST 'CMD'` | Run a command |
| `gekong job start [--name N] [-C DIR] HOST 'CMD'` | Start a long job in remote tmux |
| `gekong job ls / tail / kill HOST JOB` | List, read or stop jobs |
| `gekong wait HOST --job J \| --file F [--pattern RE]` | Wait for a log line or for a job to finish |
| `gekong ssh HOST` | Interactive shell over the master |
| `gekong ps [HOST] [-a]` | List commands started by agents |
| `gekong tail ID [-n N] [-f]` | Show a command's output |
| `gekong kill ID` | Stop a command |
| `gekong setup claude` | Integrate with Claude Code |
| `gekong setup codex` | Register the direct MCP server and Codex skill |
| `gekong doctor codex [HOST]` | Check Codex configuration and optionally an existing SSH connection |

> [!TIP]
> `gekong ssh` is a drop-in for `ssh` wherever a tool takes one:
> `rsync -e 'gekong ssh' …` or `GIT_SSH_COMMAND='gekong ssh' git …`

> [!NOTE]
> `gekong job` needs `tmux` on the remote. Everything else needs only `python3`.

## 🐢 Slow remote shells

Every call goes through the remote login shell, and sshd makes it source `~/.bashrc`. On HPC login nodes the `/etc/profile.d` scripts can take a second or two, and `gekong status` then reports more than 1 s per call.

Put this line at the **very top** of the remote `~/.bashrc`:

```bash
[[ $BASH_EXECUTION_STRING == *gekong:call* ]] && return   # gekong's file reads, writes and searches need no setup
```

| Tag | Used by | rc file |
| --- | --- | --- |
| `gekong:call` | file reads, writes, searches | skipped |
| `gekong:run` | `gekong run` / `gekong job` | loaded in full, so `module` and the like work as usual |

Either way the rc file is sourced at most once per command.

## 🧪 Tests

```bash
uv run pytest tests/unit                                                # no Docker needed
uv run pytest                                                           # + sshd container e2e tests and a python 3.6 test
GEKONG_CODEX_SMOKE=1 uv run pytest tests/e2e/test_codex_smoke.py -s     # real Codex app-server, isolated settings, no model turn
GEKONG_CLAUDE_SMOKE=1 uv run pytest tests/e2e/test_claude_smoke.py -s   # real `claude -p` (spends tokens)
```

---

<sub>[MIT](LICENSE) © 2026 Chiming NI. gekong is an independent project with no affiliation with Anthropic or OpenAI. Claude and Claude Code are trademarks of Anthropic.</sub>
