# mcp-ssh

Give an AI agent temporary access to one SSH account, through a terminal you are watching.

An agent may be sandboxed and unable to use SSH, or you may simply not want it to do so unobserved. You run
`mcp-ssh user@ip`; the agent asks it to run commands over [MCP](https://modelcontextprotocol.io/).
You see each command and approve or reject it. The agent never gets SSH credentials and cannot
choose another machine. Press Ctrl+C and its access is gone.

```text
$ mcp-ssh alice@192.0.2.10
mcp-ssh 0.1.0
Target:    alice@192.0.2.10:22
Session:   -Er2HyAykwvt1F7pmrvWwQ
Endpoint:  http://127.0.0.1:8765/mcp
Mode:      confirm every command
State:     ready; SSH login not tested yet. Press Ctrl+C to revoke access.

22:48:01  REQUEST  38c79955  alice@192.0.2.10:22  timeout=60s
          │ hostname
          Execute 38c79955? [y/N] y
22:48:03  START    38c79955
22:48:03  EXIT     38c79955  status=0  elapsed=0.12s
22:48:03  STDOUT
          │ satan
```

## Install

Needs Linux, the OpenSSH client and [uv](https://docs.astral.sh/uv/). From a checkout:

```sh
uv tool install .
```

Plain `ssh` to the target must already work without a password prompt: the host key is in
`~/.ssh/known_hosts`, and you log in with a default key, an SSH agent or `--identity-file`. Your
`~/.ssh/config` is deliberately ignored, so that nothing in it can redirect the connection. Check with:

```sh
ssh -F /dev/null -o BatchMode=yes alice@192.0.2.10 true
```

## Connect ChatGPT / Codex

Do this once. In `~/.codex/config.toml`, with the path that `which mcp-ssh` prints:

```toml
[mcp_servers.ssh]
url = "http://127.0.0.1:8765/mcp"
http_headers_helper = "/home/YOU/.local/bin/mcp-ssh auth-headers"
required = false
startup_timeout_sec = 10
tool_timeout_sec = 720

# Optional: approve commands only in the mcp-ssh terminal, not in Codex as well.
[mcp_servers.ssh.tools.execute]
approval_mode = "approve"
```

By default Codex asks for its own approval before `execute`, because the tool can change data. That is a
second question on top of the one from `mcp-ssh`, and `codex exec`, which cannot ask, cancels the call.
The optional setting removes Codex's question. **With it, `mcp-ssh --auto` runs commands with nobody
approving them.**

The helper fetches the running session's credential, so there is nothing to copy. `tool_timeout_sec`
has to exceed the longest command timeout plus 60 seconds for your approval.

Then start `mcp-ssh` and tell the agent what you want, for example: *"I started mcp-ssh for satan.
Inspect the NTFS recovery image. Do not write to it."*

Tested with codex-cli 0.180.0, by calling the tools through its app server:

| Situation | What happens |
| --- | --- |
| `mcp-ssh` was running when the chat started | Works |
| `mcp-ssh` restarted, even for another target | The same chat reconnects by itself |
| Chat started while `mcp-ssh` was offline | Tools stay missing in that chat. Start `mcp-ssh`, then open a new chat or reload MCP servers |

The ChatGPT desktop app itself has not been tested yet.

### Other clients

Any client that supports Streamable HTTP with an `Authorization` header should work. The credential
changes on every start, so the client should be able to run `mcp-ssh auth-headers`, which prints
`{"Authorization": "Bearer …"}`. Claude Code calls this setting `headersHelper` (not tested here):

```json
{"mcpServers": {"ssh": {
  "type": "http",
  "url": "http://127.0.0.1:8765/mcp",
  "headersHelper": "/home/YOU/.local/bin/mcp-ssh auth-headers"
}}}
```

## Use

```text
mcp-ssh USER@IP [--port SSH_PORT] [--listen-port MCP_PORT] [--confirm | --auto]
                [--sudo] [--timeout SECONDS] [--max-timeout SECONDS] [--identity-file PATH]
```

- The host must be a literal address, `192.0.2.10` or `[2001:db8::1]`. Names and `root` are refused.
- Only `y` or `yes` approves. Enter, anything else, or 60 seconds of silence rejects.
- `--auto` runs everything without asking, except commands that use sudo. That gives the agent the full power of the account; it is
  not a read-only mode.
- Commands are colored: command names green, switches yellow, expansions cyan. Words over 40 characters
  are dimmed, but code inside them (`$(…)`, `bash -c '…'`) is not. A command that cannot be parsed with
  certainty is shown without colors. Set `NO_COLOR=1` to turn colors off.
- The terminal bell rings when a sudo command waits for you. Your terminal's settings decide whether
  that makes a sound.
- The agent can describe each command. The description appears above it, marked `»`. It is only the
  agent's claim and may be wrong, so approve what the command says, not what the description says.
- One command runs at a time. Others are refused as `busy`, not queued. One session runs at a time per user.
- Each command gets a fresh shell, with no terminal and no input. Nothing carries over between commands.
- The agent receives up to 192 KiB of stdout and 64 KiB of stderr. You see a short preview.
- Control, invisible and text-reordering characters are shown as `⟨U+001B⟩`. `│` starts a line of the
  command and `┊` continues a long one, so text cannot pose as a log entry or prompt.

### Root commands

With `--sudo`, `mcp-ssh` asks for the remote account's sudo password once, checks it, and keeps it in
memory until you press Ctrl+C. The agent can then request a command with `sudo: true`. It is marked
`AS ROOT` in white on red, and **you are asked every time, even with `--auto`**.

- The password goes to the remote `/usr/bin/sudo` over SSH's standard input. It is not logged, not on any
  command line, and not readable by the command.
- The whole command runs in root's `/bin/sh`. The login shell must be sh-like (bash, zsh, dash), not fish.
- `--auto` also asks about any ordinary command containing the text `sudo`. This is only a safety net: if
  the account has passwordless sudo, a script or a disguised command can still use it unasked. Do not
  combine passwordless sudo with `--auto`.
- An approved root command can do anything, including giving itself permanent root access.
- If the remote account is already compromised, the password can be captured, as when you type it there.

### When the outcome is uncertain

After a timeout, a lost connection or a cancelled command, the command may have run partly or may
still be running. Closing SSH does not reliably stop it. `mcp-ssh` never retries. It refuses further
commands until you have checked the machine and typed `ack`.

## Security

- The endpoint listens on 127.0.0.1 only. Every request needs the session's random credential, and
  requests from web pages are rejected.
- The credential is in `$XDG_RUNTIME_DIR/mcp-ssh/`, readable only by you, and is deleted on exit. After a
  crash it is useless, and the next start replaces it.
- Programs running under your own user account can read that credential. `mcp-ssh` does not protect
  against them.
- An approved command can do anything the remote account can, including passwordless `sudo` if it has
  it. For firm limits use a restricted remote account.
- Keep secrets out of commands. They appear in your terminal, in the agent's context, and in the local
  and remote process lists while they run.
- Revoking access does not undo what already ran.
- Remote output goes to the agent and may contain text meant to mislead it. Approval is your safeguard.

## Troubleshooting

| Symptom | Cause and remedy |
| --- | --- |
| Client reports that the headers helper failed | No session is running, or the chat began before it was. Start one, then open a new chat |
| `interactive approval is unavailable in exec mode` | Codex's own approval, not `mcp-ssh`. See the optional setting under [Connect](#connect-chatgpt--codex) |
| Server is registered but the chat has no tools | The chat may be running in the cloud, which cannot reach this computer. Use a local one |
| `connection_failed` | Nothing ran. The message quotes ssh's own error; try the `ssh` check under [Install](#install) |
| `sudo: a terminal is required to read the password` | The agent wrote `sudo` in the command instead of passing `sudo: true`. Start `mcp-ssh` with `--sudo`, and after an upgrade open a new chat so that the client sees the option |
| `REJECTED … credential` | A client is using an old credential. Reconnect it |
| `ssh_error` | The connection dropped after login, or the command exited with 255. ssh reports both the same way |
| `another mcp-ssh session is already running` | Stop the other one. Locks do not outlive their process |
| `cannot listen on 127.0.0.1:8765` | Something else has the port. Use `--listen-port` and change the client's URL |

## Develop

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

The tests need no remote host. They run the real `ssh` against a temporary server on loopback, and the
real command in a pseudo-terminal.

Before a release, also check by hand, against an account you are authorized to use:

1. Through the client, run `hostname`, `id`, `lsblk` and `ps aux | head -3`. Compare with direct `ssh`.
2. Reject a command. Send a second one while the first waits; it should be `busy`.
3. Run `sleep 30` with a 2-second timeout, then clear the block with `ack`.
4. Press Ctrl+C and confirm the client has lost access. Restart for another target and confirm
   `session_info` shows it.

[docs/BLUEPRINT.md](docs/BLUEPRINT.md) holds the original design. It calls the program `ssh-mcp`.
