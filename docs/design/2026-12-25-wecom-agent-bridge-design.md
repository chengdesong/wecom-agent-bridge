# `wecom-agent-bridge` Architecture Design (v0.1.0)

## 1. Intent & Differentiation

Developers who use WeCom (企业微信) for daily work often rely on overseas AI coding agents—**Claude Code**, **OpenAI Codex CLI**, **Google Gemini CLI**, **OpenCode**, **Antigravity (`agy`)**, or custom local CLIs—that do not natively connect to WeCom (unlike WorkBuddy).

`wecom-agent-bridge` provides a **zero-public-IP, security-first, local WebSocket bridge** using WeCom's official Smart Bot WebSocket endpoint (`wss://openws.work.weixin.qq.com`):

- **Zero public IP / zero relay server**: Pure outbound WebSocket long connection from the developer's machine. Code, sessions, and credentials never leave the local host.
- **One bridge, 6 backends, hot-switching**: Switch between `claude`, `codex`, `gemini`, `opencode`, `agy`, and `custom` inside chat with `/backend`, preserving isolated session context per `(userid, backend)`.
- **Security-first by default**: Fail-closed user whitelist, `0600` atomic credential storage, output secret scrubbing, **default `readonly` mode**, and a **6-digit single-use `/exec` -> `/confirm` gate** for write operations. Dangerous bypass flags (`--dangerously-skip-permissions`, `--yolo`, `--dangerously-bypass-approvals-and-sandbox`, `danger-full-access`) are hard-blocked in code.
- **Real-time streaming to WeCom**: Parses backend NDJSON / `stream-json` events and pushes throttled live updates (recent tool activity + incremental response text) to WeCom stream cards.

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- Minimal runtime footprint: Python 3.10+, single runtime dependency (`websockets>=14.0`).
- Clean `pyproject.toml` packaging with `wecom-agent-bridge` and short alias `wab`.
- Pluggable `AgentAdapter` matrix covering Claude Code, Codex CLI, Gemini CLI, OpenCode, Antigravity, and custom CLI templates.
- Cross-platform daemon management (macOS `launchd` and Linux `systemd --user`) with clean exit code `0` on `disconnected_event` to prevent kick-wars.
- Bilingual high-conversion documentation (`README.md` + `README.zh-CN.md`), CI matrix (Python 3.10–3.13), and pre-commit secret guard.

### Non-Goals (v0.1.0)
- Multi-IM gateway (no Feishu / DingTalk / Telegram).
- Web admin console.
- Inbound image/file AES decryption relay (returns friendly unsupported notice with clean extension points).

### Anti-Goals
- Never expose YOLO / permission-bypass execution modes.
- Never allow chat commands to switch to arbitrary filesystem paths outside pre-registered `workspaces` aliases.
- Never persist or echo credentials, bot secrets, or private tokens in logs or replies.

## 3. Repository Layout

```text
wecom-agent-bridge/
├── pyproject.toml
├── README.md
├── README.zh-CN.md
├── LICENSE
├── SECURITY.md
├── CONTRIBUTING.md
├── CHANGELOG.md
├── config.example.json
├── .github/workflows/ci.yml
├── docs/design/2026-12-25-wecom-agent-bridge-design.md
├── scripts/pre_commit_guard.py
├── src/wecom_agent_bridge/
│   ├── __init__.py
│   ├── config.py
│   ├── protocol.py
│   ├── policy_gate.py
│   ├── adapters/
│   │   ├── __init__.py
│   │   ├── base.py
│   │   ├── claude.py
│   │   ├── codex.py
│   │   ├── gemini.py
│   │   ├── opencode.py
│   │   ├── agy.py
│   │   ├── custom.py
│   │   └── registry.py
│   ├── bridge_ws.py
│   ├── service.py
│   └── cli.py
└── tests/
    ├── test_config_and_scrubber.py
    ├── test_protocol.py
    ├── test_policy_gate.py
    ├── test_adapters.py
    ├── test_bridge_ws.py
    └── test_cli_and_service.py
```

## 4. Key Architectural Decisions

1. **Package & CLI naming**: `wecom-agent-bridge` (alias `wab`), MIT license.
2. **State & credential storage**: `~/.wecom-agent-bridge/` (override via `WECOM_AGENT_BRIDGE_HOME`), directory `0700`, files `0600` written atomically (`mkstemp` + `fsync` + `chmod` + `os.replace`).
3. **Per-`(userid, backend)` session isolation**: Switching backends retains each backend's own `session_id`, `model`, and `agent` overrides.
4. **Workspace allowlist aliases**: `/workspace <alias>` switches only among aliases declared in `config.json`.
5. **Single-use `/confirm` binding**: `/exec <prompt>` binds a 6-character code (excluding ambiguous `0/O/1/I`, 5-minute TTL) to `(prompt, backend, workspace_alias)` and consumes the code before spawning the subprocess.
6. **Stream throttling**: `StreamThrottler` buffers the last 3 tool activity lines plus accumulated text and pushes `aibot_respond_msg(finish=False)` at most every `stream_flush_interval_sec` (default `1.5s`), falling back to elapsed progress heartbeats if silent.
7. **Server kick protection**: On `disconnected_event`, exit cleanly with code `0`; `launchd` (`KeepAlive.SuccessfulExit: false`) and `systemd` (`Restart=on-failure`) restart only on unexpected crashes.
8. **Zero external test dependencies**: Full offline suite runs with standard-library `unittest` + `IsolatedAsyncioTestCase` and a real loopback `websockets` server.

## 5. Approaches Considered

- **Approach A (Basic generic port)**: Multi-backend without real-time NDJSON streaming. Faster, but weaker UX differentiation on GitHub.
- **Approach B (Selected — Security-First multi-agent streaming bridge)**: All 6 adapters, live throttled stream cards, strict hard-blocked unsafe flags, cross-platform service manager, bilingual OSS polish. Best Star-worthiness and sharpest positioning.
- **Approach C (Heavy multi-IM + media gateway)**: Competes head-on with broad gateways like `cc-connect`, diluting focus and multiplying maintenance cost.
