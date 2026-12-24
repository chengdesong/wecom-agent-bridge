<div align="center">

# `wecom-agent-bridge`

**Connect WeCom Smart Bots to Claude Code, Codex, Gemini CLI, OpenCode & Antigravity — Zero public IP, Security-First**

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![CI](https://github.com/chengdesong/wecom-agent-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/chengdesong/wecom-agent-bridge/actions/workflows/ci.yml)
[![Dependencies: websockets only](https://img.shields.io/badge/dependencies-websockets%20only-0A7EA4)](pyproject.toml)
[![Zero Public IP](https://img.shields.io/badge/network-Zero%20Public%20IP-success)](#architecture)

**English** | [简体中文](README.zh-CN.md)

</div>

---

`wecom-agent-bridge` is a lightweight, security-first local daemon that bridges **WeCom (企业微信) Smart Bots** directly to your local AI coding CLIs over WeCom's official outbound WebSocket long-connection protocol (`wss://openws.work.weixin.qq.com`).

Chat with **Claude Code**, **OpenAI Codex CLI**, **Google Gemini CLI**, **OpenCode**, **Antigravity CLI**, or your own custom CLI from WeCom on your phone or desktop — with **no public server**, **no ngrok/frp tunnel**, **no vendor lock-in**, and **zero `--yolo` flags**.

---

## Why `wecom-agent-bridge`?

| Capability | `wecom-agent-bridge` | WorkBuddy / Managed SaaS | Public Webhook / Relay Server | `--yolo` Community Scripts |
| :--- | :---: | :---: | :---: | :---: |
| **Zero public IP / no domain or ICP filing** | Yes (outbound WSS) | Yes | No (needs public HTTPS / tunnel) | Varies |
| **Multi-agent switching in one chat** (`/backend`) | **6 backends** (Claude, Codex, Gemini, OpenCode, Antigravity, Custom) | Single vendor lock-in | Usually single agent | Usually single agent |
| **Read-only by default + `/exec` → `/confirm` gate** | **Enforced** | Partial / opaque | Rarely enforced | None (`--yolo` / full bypass) |
| **Hard-blocked unsafe flags** (`--yolo`, `--dangerously-*`) | **Always rejected** | N/A | Rarely | Actively enabled |
| **Local-only execution & secrets stay on your machine** | **100% local (`0600`)** | Cloud-mediated | Exposed via relay | Local, often plaintext |
| **Live streaming card updates + Markdown fence-safe chunking** | **Built-in** | Yes | Often plain final dump | Rarely |
| **Minimal runtime footprint** | **1 dependency (`websockets`)** | Heavy desktop app | Web server + reverse proxy | Heavy frameworks |
| **Kick-loop-safe daemon** (`launchd` / `systemd --user`) | **Clean exit `0` on `disconnected_event`** | Managed | N/A | Infinite reconnect fights |

---

## Architecture

### End-to-End Outbound Flow

Your machine initiates an outbound TLS WebSocket connection to WeCom. No inbound ports are opened, and your source code never leaves your local workstation unless sent by your chosen CLI provider.

```mermaid
flowchart LR
    U[WeCom Mobile / Desktop] <-->|Official Smart Bot WSS| W[WeCom OpenWS<br/>wss://openws.work.weixin.qq.com]
    W <-->|Outbound TLS<br/>No Public IP| B[WeComBridgeClient<br/>StreamThrottler + SecretScrubber]
    B --> G[PolicyGate<br/>Allowlist · Workspace Aliases · /exec Gate]
    G --> R[Adapter Registry<br/>validate_command_safety]
    R --> C1[Claude Code]
    R --> C2[Codex CLI]
    R --> C3[Gemini CLI]
    R --> C4[OpenCode]
    R --> C5[Antigravity CLI]
    R --> C6[Custom CLI]
```

### Security Gate (`/exec` → `/confirm`)

Normal chat prompts always execute in **`readonly`** mode. Any write/edit task requires a two-step confirmation with a single-use, cryptographically random 6-character code bound to the exact backend, workspace alias, and instruction.

```mermaid
sequenceDiagram
    actor User as Authorized WeCom User
    participant Bridge as wecom-agent-bridge
    participant Gate as PolicyGate (state.json)
    participant CLI as Local Agent CLI

    User->>Bridge: "Explain how auth works"
    Bridge->>Gate: evaluate(readonly)
    Gate-->>Bridge: run_agent (mode=readonly)
    Bridge->>CLI: spawn with plan / read-only flags
    CLI-->>Bridge: stream-json deltas & tool activity
    Bridge-->>User: Throttled live stream card + final answer

    User->>Bridge: /exec Refactor auth middleware and run pytest
    Bridge->>Gate: stage pending_confirm (TTL 300s)
    Gate-->>User: Confirmation required — send /confirm A7K9P2

    User->>Bridge: /confirm A7K9P2
    Bridge->>Gate: secrets.compare_digest() & consume code
    Gate-->>Bridge: run_agent (mode=edit, bound backend/workspace)
    Bridge->>CLI: validate_command_safety() -> spawn in edit mode
    CLI-->>Bridge: stream-json progress & result
    Bridge-->>User: Scrubbed final Markdown reply
```

---

## Supported AI Agents

Run `wecom-agent-bridge backends` to inspect which CLIs are installed and detected on your `PATH`.

| Backend (`name`) | Vendor | Default Binary | `readonly` Mode | `edit` Mode (after `/confirm`) | Live Streaming | Session Resume | Hard-Blocked Flags |
| :--- | :--- | :--- | :--- | :--- | :---: | :--- | :--- |
| **`claude`** (Claude Code) | Anthropic | `claude` | `--permission-mode plan` | `--permission-mode acceptEdits` | Yes (`stream-json`) | `--resume <id>` | Global + `--dangerously-skip-permissions` |
| **`codex`** (OpenAI Codex CLI) | OpenAI | `codex` | `exec --sandbox read-only` *(resume: `-c sandbox_mode="read-only"`)* | `exec --sandbox workspace-write` *(resume: `-c sandbox_mode="workspace-write"`)* | Yes (`--json`) | `exec resume <thread_id>` | Global + `--dangerously-bypass-approvals-and-sandbox`, `--dangerously-bypass-hook-trust`, `danger-full-access` |
| **`gemini`** (Google Gemini CLI) | Google | `gemini` | `--approval-mode plan` | `--approval-mode auto_edit` | Yes (`-o stream-json`) | `--resume <id>` | Global + `--yolo`, `-y`, `yolo` |
| **`opencode`** (OpenCode) | OpenCode | `opencode` | `run --format json --agent plan --archived` | `run --format json --auto --archived` | Yes (`--format json`) | `-s <id>` | Global policy |
| **`agy`** (Antigravity CLI) | Google | `agy` | `--mode plan` *(+ safe read-only `allow_permissions` defaults)* | `--mode accept-edits` | Yes (`stream-json`, pre-turn EOF retry & recovery) | `--conversation <id>` | Global + `--dangerously-skip-permissions` |
| **`custom`** (Custom CLI) | User-defined | `backends.custom.binary` | `backends.custom.readonly_args` template | `backends.custom.edit_args` template | Line-by-line stdout | Optional via `{session_id}` & JSON output | Global policy *(validated pre-substitution)* |

> **Global hard-blocked flags** apply to **every** backend (including `extra_args` and `custom` templates): `--dangerously-skip-permissions`, `--dangerously-bypass-approvals-and-sandbox`, `--yolo`, `danger-full-access`, plus dangerous option pairs such as `--sandbox danger-full-access`, `-s danger-full-access`, `--approval-mode yolo`, `--permission-mode bypassPermissions`, and `--mode yolo`.

---

## 60-Second Quick Start

### Prerequisites

- **Python 3.10+**
- At least one supported local agent CLI installed and logged in (e.g., `claude`, `codex`, `gemini`, `opencode`, or `agy`)
- A **WeCom Smart Bot** configured for **Long Connection (长连接)** mode with its **Bot ID** and **Secret**

### 1. Install

```bash
# Install from PyPI (when published)
pip install wecom-agent-bridge

# Or run directly with uvx
uvx wecom-agent-bridge --help

# Or install editable from source
git clone https://github.com/chengdesong/wecom-agent-bridge.git
cd wecom-agent-bridge
python3 -m pip install -e .
```

> Both `wecom-agent-bridge` and the short alias `wab` are installed.

### 2. Initialize Credentials & Config

```bash
wecom-agent-bridge init
```

The interactive wizard detects installed local CLIs, prompts for your default backend, WeCom Smart Bot ID, hidden Bot Secret, initial allowed WeCom `userid`, and default workspace directory, then writes `credentials.json` and `config.json` atomically with `0600` permissions.

### 3. Verify Environment & Connection

```bash
# Check Python, websockets, 0600 permissions, detected CLIs, workspace, and allowlist
wecom-agent-bridge doctor

# Verify WebSocket authentication and confirm no other client kicks your bot session
wecom-agent-bridge probe --duration 10
```

### 4. Start the Bridge

```bash
# Foreground run (Ctrl+C to stop)
wecom-agent-bridge start

# Temporarily override backend or workspace alias for one run
wecom-agent-bridge start --backend codex --workspace sample-app
```

### 5. Install as a User Background Service (Optional)

```bash
# macOS (launchd LaunchAgent) or Linux (systemd --user)
wecom-agent-bridge service install
wecom-agent-bridge service status

# Remove when no longer needed
wecom-agent-bridge service uninstall
```

### Useful Management Commands

```bash
wecom-agent-bridge status [--json]
wecom-agent-bridge backends [--json]
wecom-agent-bridge allow-user <wecom_userid>
wecom-agent-bridge remove-user <wecom_userid>
wecom-agent-bridge list-users [--json]
wecom-agent-bridge configure --backend claude --model sonnet --add-workspace app=~/projects/app
```

---

## Chat Commands

Send these slash commands directly in WeCom (or `@BotName /command` in enabled group chats):

| Command | Description | Works While Busy? |
| :--- | :--- | :---: |
| `/help` | Show available chat commands | Yes |
| `/status` | Show idle/running state, active backend, session ID, model, agent, workspace, modes, and pending confirmation TTL | Yes |
| `/backend [name]` | List allowed backends or switch active backend (each backend preserves its own isolated session ID and model override) | No |
| `/model [name\|default]` | Show current model, set a per-backend model override (supports aliases like `sonnet`/`opus`/`haiku` on `claude`), or reset via `default`/`reset`/`clear` | No |
| `/workspace [alias]` | List registered workspace aliases or switch active workspace (strict allowlist — raw paths are never accepted from chat) | No |
| `/new [all]` | Clear the saved session for the active backend, or clear all backends with `/new all` | No |
| `/exec <instruction>` *(alias `/run`)* | Stage a write-mode (`confirmed_mode`, default `edit`) task and receive a 6-character confirmation code (default TTL: 300s) | No |
| `/confirm <CODE>` | Verify and consume the single-use 6-character code, executing the staged task in `edit` mode | No |
| `/cancel` | Cancel the currently running agent subprocess (`SIGTERM` → `SIGKILL`) and clear any pending `/exec` confirmation | Yes |

> **Tip:** If you send a normal prompt containing write intent (e.g., `"edit file"`, `"refactor"`, `"修改文件"`, `"重构"`) while in `readonly` mode, the bridge still executes safely in `readonly` mode and appends a bilingual reminder to use `/exec` + `/confirm`.

---

## Configuration Reference

By default, all bridge files live in `~/.wecom-agent-bridge/` (permissions `0700` directory, `0600` JSON files):

- `credentials.json` — WeCom Smart Bot `bot_id` and `secret`
- `config.json` — Non-secret bridge configuration (validated on every load/save)
- `state.json` — Per-user active backend, workspace, per-backend session IDs, model overrides, and pending `/exec` confirmations
- `logs/` — Daemon stdout/stderr logs (`bridge.out.log`, `bridge.err.log`)

Set **`WECOM_AGENT_BRIDGE_HOME`** to relocate the home directory (useful for isolated profiles or testing).

See [`config.example.json`](config.example.json) for a full template. Key settings:

- **Workspace Alias Allowlist (`workspaces` & `default_workspace`)**: Map safe aliases (`^[a-zA-Z0-9_-]{1,32}$`) to local directories, e.g. via `wecom-agent-bridge configure --add-workspace api=~/projects/api --default-workspace api`. Chat users can only switch between pre-registered aliases.
- **Fail-Closed User Allowlist (`allowed_userids`)**: Empty by default — every user is denied until explicitly added with `wecom-agent-bridge allow-user <userid>`.
- **Group Chat & `@mention` Control (`allow_group_chat`, `require_mention_in_group`, `bot_mention_names`)**: Group chats are disabled by default (`false`). Enable safely with:
  ```bash
  wecom-agent-bridge configure --allow-group-chat --require-mention --mention-name CodeBot
  ```
  Even in enabled group chats, only users in `allowed_userids` are authorized.
- **Streaming & Timeouts**: `heartbeat_interval_sec` (`30`), `stream_flush_interval_sec` (`1.5`), `stream_progress_interval_sec` (`15`), `agent_timeout_sec` (`300`), `confirm_ttl_sec` (`300`).
- **Per-Backend Overrides (`backends.<name>`)**: Customize `binary`, `default_model`, `extra_args`, `env`, `readonly_args`, `edit_args` (for `custom` with `{prompt}`, `{mode}`, `{model}`, `{session_id}`, `{workspace}`), and `allow_permissions` (for `agy`, validated against `^[a-z_]+\(.+\)$`).

---

## Security Model

Security is enforced by architecture, not convention. See [`SECURITY.md`](SECURITY.md) for the full threat model and disclosure policy.

1. **Fail-Closed Access Control**: Empty `allowed_userids` rejects all users. Group chats are ignored unless explicitly enabled and `@mention`ed.
2. **Two-Phase Mutation Gate**: Everyday messages run in `readonly` mode. Edit execution requires `/exec` followed by a single-use, 6-character code verified with `secrets.compare_digest()`, bound to `(backend, workspace, prompt)`, expiring after `confirm_ttl_sec`, and consumed before execution starts.
3. **Hard-Blocked Dangerous Flags**: `validate_command_safety()` inspects every generated CLI `argv` before spawning (no `shell=True` anywhere) and raises `SecurityPolicyError` if `--dangerously-skip-permissions`, `--dangerously-bypass-approvals-and-sandbox`, `--yolo`, `danger-full-access`, or equivalent option pairs appear in config or templates.
4. **0600 Atomic Storage**: `credentials.json`, `config.json`, and `state.json` are written atomically (`mkstemp` + `fsync` + `chmod 0600` + `os.replace`) inside a `0700` home directory. `doctor` fails if `credentials.json` has permissions broader than `0600`.
5. **Output & Log Redaction (`SecretScrubber`)**: Redacts literal `bot_id`/`secret`, PEM private keys, WeCom bot IDs, `scode` and `extra_identity_context` parameters, Anthropic (`sk-ant-`), OpenAI (`sk-`), GitHub (`ghp_`, `github_pat_`), Google (`AIza`), AWS (`AKIA`), and Slack (`xoxb-`) tokens from stream previews, final replies, and error logs.
6. **Zero Kick-Loops (`disconnected_event`)**: When WeCom sends `disconnected_event` (another client connected with the same bot credentials), the bridge exits cleanly with status **`0`** so `launchd` (`KeepAlive.SuccessfulExit=False`) and `systemd` (`Restart=on-failure`) do **not** fight over the connection. Consecutive auth failures stop after 3 attempts with exit code **`2`**.

---

## Troubleshooting

| Symptom | Likely Cause | Fix |
| :--- | :--- | :--- |
| **`Authentication failure (3/3)` / exit code `2`** | Invalid `bot_id` or `secret`, or Smart Bot is not configured for WebSocket Long Connection mode. | Re-run `wecom-agent-bridge init` with the Smart Bot's Long Connection credentials, then verify with `wecom-agent-bridge probe`. |
| **`Access denied: your user ID is not authorized`** | Fail-closed allowlist is empty or does not include your WeCom `userid`. | Run `wecom-agent-bridge allow-user <your_userid>` and verify with `wecom-agent-bridge list-users`. |
| **Bridge stops immediately with `disconnected_event` / `CONFLICT_KICKED`** | Another instance of `wecom-agent-bridge` (or another tool) is connected with the same Smart Bot credentials. | Stop the other client, run `wecom-agent-bridge probe` to confirm `COEXIST_OK`, then restart your daemon. |
| **`BINARY_NOT_FOUND` or `doctor` warns backend not on `PATH`** | Target CLI (`claude`, `codex`, `gemini`, `opencode`, `agy`) is not installed or outside the daemon `PATH`. | Install the CLI or set an explicit `backends.<name>.binary` path in `config.json`, then run `wecom-agent-bridge doctor`. |
| **Daemon fails `doctor` with insecure permissions error** | `credentials.json` has mode broader than `0600`. | Run `chmod 600 ~/.wecom-agent-bridge/credentials.json` and re-run `wecom-agent-bridge doctor`. |
| **Bot ignores messages in a group chat** | `allow_group_chat` is `false` or `@mention` name does not match `bot_mention_names`. | Run `wecom-agent-bridge configure --allow-group-chat --require-mention --mention-name <BotName>` and ensure the sender is in `allowed_userids`. |

---

## Contributing & License

Contributions are welcome! Please read [`CONTRIBUTING.md`](CONTRIBUTING.md) for local development setup, adding a new `AgentAdapter`, running the test suite, and using `scripts/pre_commit_guard.py`.

Released under the [MIT License](LICENSE).
