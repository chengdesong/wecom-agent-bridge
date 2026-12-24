# Changelog

All notable changes to `wecom-agent-bridge` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-25

### Added

- **Zero-Public-IP WeCom Smart Bot WebSocket Client (`bridge_ws.py`, `protocol.py`)**:
  - Connects outbound over TLS to `wss://openws.work.weixin.qq.com` using `aibot_subscribe`, heartbeat `ping` monitoring, exponential backoff reconnect, and `msgid` LRU deduplication (500 entries).
  - Real-time `StreamThrottler` pushing throttled WeCom stream reply cards (`aibot_respond_msg`) with elapsed timer, recent tool activity, and UTF-8 byte-safe tail previews.
  - Markdown code-fence-preserving chunking (`split_markdown_chunks`) with `aibot_send_msg` follow-up frames for long replies.
  - Clean exit code `0` on `disconnected_event` to prevent daemon kick-loops, and exit code `2` after 3 consecutive auth failures.
  - Built-in WeCom coexistence probe (`wecom-agent-bridge probe`) returning structured verdicts (`COEXIST_OK`, `CONFLICT_KICKED`, `AUTH_FAILED`, `CLI_FAILED`, `WS_ERROR`).
- **Multi-Agent Adapter System (`adapters/`)**:
  - First-class adapters for **Claude Code (`claude`)**, **OpenAI Codex CLI (`codex`)**, **Google Gemini CLI (`gemini`)**, **OpenCode (`opencode`)**, **Antigravity CLI (`agy`)**, and **Custom CLI (`custom`)**.
  - Per-backend session resume, live JSONL streaming, model alias resolution, and automatic local CLI detection (`wecom-agent-bridge backends`).
  - Hard-blocked dangerous flag enforcement (`validate_command_safety` / `SecurityPolicyError`) across all adapters and custom templates, with zero `shell=True` subprocess execution.
- **Security-First Policy Gate (`policy_gate.py`, `config.py`)**:
  - Fail-closed `allowed_userids` whitelist, group chat opt-in (`allow_group_chat`) with `@mention` detection, and validated workspace alias allowlist.
  - Two-phase mutation gate: `readonly` default execution, write-intent bilingual hints, and `/exec` (alias `/run`) → 6-character single-use `/confirm <CODE>` gate with constant-time verification and configurable TTL.
  - Slash commands: `/help`, `/status`, `/backend`, `/model`, `/workspace`, `/new [all]`, `/exec`, `/confirm`, `/cancel`.
  - Atomic `0600` JSON storage (`credentials.json`, `config.json`, `state.json`) inside `0700` home directory (`WECOM_AGENT_BRIDGE_HOME` supported) and comprehensive `SecretScrubber` redaction.
- **CLI & User-Level Daemon Management (`cli.py`, `service.py`)**:
  - Entry points `wecom-agent-bridge` and `wab` with subcommands: `init`, `doctor`, `backends`, `probe`, `allow-user`, `remove-user`, `list-users`, `configure`, `start`, `status`, and `service {install,uninstall,status}`.
  - User-level daemon installation for macOS (`launchd` with `KeepAlive.SuccessfulExit=False`) and Linux (`systemd --user` with `Restart=on-failure`).
- **Repository Guardrails & CI**:
  - Pre-commit secret and local-file scanner (`scripts/pre_commit_guard.py`) with built-in `--self-test`.
  - GitHub Actions CI matrix across Python 3.10–3.13.
