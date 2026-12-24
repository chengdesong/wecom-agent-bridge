# Security Policy

## Supported Versions

| Version | Supported |
| :--- | :---: |
| `0.1.x` | Yes |

## Security Invariants

`wecom-agent-bridge` is designed around non-negotiable local-first security invariants enforced in code:

1. **Zero Public Inbound Attack Surface**: All WeCom traffic uses an outbound TLS WebSocket (`wss://openws.work.weixin.qq.com`). No listening sockets or public webhooks are opened.
2. **Fail-Closed User Authorization**: `allowed_userids` starts empty and denies all callers until explicitly configured via `wecom-agent-bridge allow-user <userid>`. Group chats are disabled by default (`allow_group_chat: false`) and require `@mention` when enabled (`require_mention_in_group: true`).
3. **Workspace Alias Allowlist**: Chat commands (`/workspace <alias>`) can only select pre-registered workspace aliases matching `^[a-zA-Z0-9_-]{1,32}$`. Arbitrary filesystem paths or traversal sequences from chat are never accepted.
4. **Two-Phase Mutation Gate (`/exec` → `/confirm`)**:
   - Normal prompts execute in `readonly` mode (`default_mode: "readonly"`).
   - Write tasks (`confirmed_mode: "edit"`) require `/exec <instruction>` followed by `/confirm <CODE>` using a cryptographically random 6-character code (`secrets.choice` over an unambiguous 32-character alphabet).
   - Codes expire after `confirm_ttl_sec` (default `300`s), are verified in constant time with `secrets.compare_digest()`, are bound to the staged `(backend, workspace, prompt)`, and are consumed before the agent runs.
5. **Hard-Blocked Unsafe CLI Flags & Zero `shell=True`**:
   - Every agent CLI subprocess is launched via `asyncio.create_subprocess_exec` (never a shell).
   - `validate_command_safety()` rejects `--dangerously-skip-permissions`, `--dangerously-bypass-approvals-and-sandbox`, `--yolo`, `danger-full-access`, adapter-specific unsafe flags (such as `-y` on Gemini CLI or `--dangerously-bypass-hook-trust` on Codex), and dangerous option pairs (`--sandbox danger-full-access`, `--approval-mode yolo`, `--permission-mode bypassPermissions`, `--mode yolo`).
   - For `custom` templates, safety validation runs on a sentinel-substituted command *before* inserting user prompt text so static dangerous flags cannot be smuggled in.
6. **Least-Privilege Atomic File Storage**:
   - `~/.wecom-agent-bridge/` is created with `0700` permissions; `credentials.json`, `config.json`, and `state.json` are written atomically (`mkstemp` + `fsync` + `chmod 0600` + `os.replace`).
   - `wecom-agent-bridge doctor` fails with an error if `credentials.json` has permissions broader than `0600`.
7. **Secret Scrubbing (`SecretScrubber`)**:
   - Outbound stream previews, final responses, probe outputs, and error logs scrub literal `bot_id`/`secret` values plus PEM private keys, WeCom bot IDs, `scode` and `extra_identity_context` parameters, Anthropic (`sk-ant-`), OpenAI (`sk-`), GitHub (`ghp_`, `github_pat_`), Google (`AIza`), AWS (`AKIA`), and Slack (`xoxb-`) tokens.
8. **Clean Shutdown on Session Conflict**:
   - Receiving WeCom `disconnected_event` exits cleanly with status `0` to prevent `launchd`/`systemd` restart kick-loops.
   - Consecutive authentication failures halt after 3 attempts with exit status `2`.

## Reporting a Vulnerability

If you discover a security vulnerability in `wecom-agent-bridge`, please **do not** open a public GitHub issue with exploit details.

Instead, report it privately via **GitHub Security Advisories** ("Report a vulnerability" under the repository's **Security** tab) at:

`https://github.com/chengdesong/wecom-agent-bridge/security/advisories/new`

Please include:

- A clear description of the vulnerability and its potential impact.
- Minimal reproduction steps or a proof-of-concept test case.
- The version of `wecom-agent-bridge`, Python version, OS, and agent CLI involved.

We aim to acknowledge reports within 72 hours and coordinate a fix and advisory disclosure timeline with you.

## Safe Local Configuration Checklist

Before running `wecom-agent-bridge` as a background daemon, verify:

- [ ] Run `wecom-agent-bridge doctor` and confirm `0 error(s)` and `0 warning(s)`.
- [ ] Keep `credentials.json`, `config.json`, and `state.json` outside any Git repository (default `~/.wecom-agent-bridge/`, mode `0600`).
- [ ] Populate `allowed_userids` with only trusted WeCom `userid`s (`wecom-agent-bridge list-users`).
- [ ] Register only dedicated project directories under `workspaces` instead of `/` or your entire home directory when enabling write operations.
- [ ] Keep `default_mode` set to `"readonly"` and `confirmed_mode` set to `"edit"`.
- [ ] Leave `allow_group_chat` set to `false` unless needed; if enabled, keep `require_mention_in_group: true` and set explicit `bot_mention_names`.
- [ ] Restrict `allowed_backends` if you only want specific local agent CLIs reachable from WeCom.
- [ ] Run `wecom-agent-bridge probe` before installing a daemon to confirm `COEXIST_OK` and ensure no other client shares the same Smart Bot credentials.
