# Contributing to `wecom-agent-bridge`

Thank you for your interest in contributing to `wecom-agent-bridge`! We welcome bug reports, documentation improvements, new `AgentAdapter` implementations, and security hardening PRs.

## Development Setup

### Requirements

- Python 3.10+ (CI tests Python 3.10, 3.11, 3.12, and 3.13)
- Git

### 1. Clone and Install Editable

```bash
git clone https://github.com/chengdesong/wecom-agent-bridge.git
cd wecom-agent-bridge
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

The project intentionally keeps a single runtime dependency (`websockets>=14.0`) and uses Python's standard library (`unittest`, `argparse`, `asyncio`, `dataclasses`) for everything else.

### 2. Enable the Pre-Commit Security Guard

`scripts/pre_commit_guard.py` prevents accidental commits of local runtime files (`config.json`, `state.json`, `credentials.json`, `.env*`, `logs/`, `.wecom-agent-bridge/`) and real API keys or bot credentials.

Run its self-test:

```bash
python scripts/pre_commit_guard.py --self-test
```

Install it as a local Git pre-commit hook:

```bash
cat <<'EOF' > .git/hooks/pre-commit
#!/bin/sh
exec python3 scripts/pre_commit_guard.py
EOF
chmod +x .git/hooks/pre-commit
```

## Running Tests

Run the full test suite with `unittest`:

```bash
python -m unittest discover -s tests -v
```

Run a targeted test module while iterating:

```bash
python -m unittest tests/test_adapters.py -v
python -m unittest tests/test_policy_gate.py -v
python -m unittest tests/test_bridge_ws.py -v
```

## Adding a New `AgentAdapter`

Adapters live under `src/wecom_agent_bridge/adapters/` and subclass `AgentAdapter` from `src/wecom_agent_bridge/adapters/base.py`.

### Step-by-Step Checklist

1. **Create the adapter module** at `src/wecom_agent_bridge/adapters/<name>.py` and subclass `AgentAdapter`:
   - Set class metadata: `name`, `display_name`, `default_binary`, `vendor`, `supports_streaming`, `model_aliases`, and `extra_forbidden_flags`.
   - Implement `build_command(self, req: AgentRunRequest) -> list[str]`:
     - Map `req.mode == "readonly"` to the CLI's safest read-only / plan flag, and `req.mode == "edit"` to its workspace-scoped edit flag. **Never** emit `--yolo`, `--dangerously-skip-permissions`, or unrestricted sandbox flags.
     - Honor `req.backend_config.binary`, `req.model` / `req.backend_config.default_model`, `req.session_id`, and `req.backend_config.extra_args`.
   - Implement `prompt_arg_indices(self, cmd: list[str], req: AgentRunRequest | None = None) -> frozenset[int]` so `validate_command_safety()` skips raw user prompt text while strictly checking all config and adapter flags.
   - Implement `parse_stream_line(self, line: str, state: dict[str, Any]) -> list[StreamEvent]` to emit normalized `"session"`, `"tool"`, `"delta"`, `"final"`, and `"error"` events.
   - Implement `parse_final_output(self, stdout: str, stderr: str, returncode: int, state: dict[str, Any]) -> AgentRunResult`.
2. **Register the backend name**:
   - Add `<name>` to `REGISTERED_BACKENDS` in `src/wecom_agent_bridge/config.py`.
   - Instantiate and add the adapter to `_ADAPTER_LIST` in `src/wecom_agent_bridge/adapters/registry.py`.
3. **Add unit tests** in `tests/test_adapters.py` covering:
   - `readonly` vs `edit` command construction and session resume flags.
   - Rejection of dangerous flags in `extra_args` via `SecurityPolicyError` (and confirmation that mentioning those strings inside user prompt text does *not* false-positive).
   - Streaming JSONL / stdout parsing and final output extraction (success, error, empty output).
4. **Update documentation**:
   - Add the new backend row to the **Supported AI Agents** matrix in both `README.md` and `README.zh-CN.md`.

## Pull Request Guidelines

- Keep changes focused, well-typed (`from __future__ import annotations`), and aligned with existing module style.
- Do not add unnecessary third-party runtime dependencies.
- Never commit personal paths, real WeCom `bot_id`/`secret` values, or private endpoints.
- Ensure both commands pass before opening a PR:
  ```bash
  python scripts/pre_commit_guard.py --self-test
  python -m unittest discover -s tests -v
  ```
