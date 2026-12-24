from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

from wecom_agent_bridge.adapters import (
    AgyAdapter,
    AgentRunRequest,
    ClaudeAdapter,
    CodexAdapter,
    CustomAdapter,
    GeminiAdapter,
    OpenCodeAdapter,
    SecurityPolicyError,
    StreamEvent,
    get_adapter,
    validate_command_safety,
)
from wecom_agent_bridge.config import BackendConfig


def _write_exec_py_script(directory: Path, name: str, body: str) -> Path:
    script = directory / name
    script.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    os.chmod(script, stat.S_IRWXU)
    return script


class TestAdapterCommandsAndSafety(unittest.TestCase):
    def test_command_construction_all_six_adapters(self) -> None:
        ws = Path("/tmp")

        # 1. Claude
        claude = ClaudeAdapter()
        req_c_ro = AgentRunRequest(prompt="inspect", mode="readonly", workspace_dir=ws, model="sonnet", session_id="s1")
        cmd_c_ro = claude.build_command(req_c_ro)
        self.assertEqual(cmd_c_ro[:8], ["claude", "-p", "inspect", "--permission-mode", "plan", "--output-format", "stream-json", "--verbose"])
        self.assertIn("--model", cmd_c_ro)
        self.assertIn("--resume", cmd_c_ro)
        req_c_ed = AgentRunRequest(prompt="edit", mode="edit", workspace_dir=ws)
        self.assertIn("acceptEdits", claude.build_command(req_c_ed))

        # 2. Codex (fresh vs resume)
        codex = CodexAdapter()
        req_x_new = AgentRunRequest(prompt="explain", mode="readonly", workspace_dir=ws, model="o3")
        cmd_x_new = codex.build_command(req_x_new)
        self.assertEqual(cmd_x_new[:5], ["codex", "exec", "--json", "--sandbox", "read-only"])
        self.assertIn("-m", cmd_x_new)

        req_x_res = AgentRunRequest(prompt="continue", mode="edit", workspace_dir=ws, session_id="thread_42")
        cmd_x_res = codex.build_command(req_x_res)
        self.assertEqual(cmd_x_res[:3], ["codex", "exec", "resume"])
        self.assertNotIn("-s", cmd_x_res)
        self.assertNotIn("--sandbox", cmd_x_res)
        self.assertIn("-c", cmd_x_res)
        self.assertIn('sandbox_mode="workspace-write"', cmd_x_res)
        self.assertEqual(cmd_x_res[-2:], ["thread_42", "continue"])

        # 3. Gemini
        gemini = GeminiAdapter()
        cmd_g_ro = gemini.build_command(AgentRunRequest(prompt="hi", mode="readonly", workspace_dir=ws))
        self.assertIn("--approval-mode", cmd_g_ro)
        self.assertIn("plan", cmd_g_ro)
        cmd_g_ed = gemini.build_command(AgentRunRequest(prompt="fix", mode="edit", workspace_dir=ws, session_id="g1"))
        self.assertIn("auto_edit", cmd_g_ed)
        self.assertIn("--resume", cmd_g_ed)

        # 4. OpenCode
        oc = OpenCodeAdapter()
        cmd_oc_ro = oc.build_command(AgentRunRequest(prompt="audit", mode="readonly", workspace_dir=ws))
        self.assertIn("--agent", cmd_oc_ro)
        self.assertIn("plan", cmd_oc_ro)
        self.assertNotIn("--auto", cmd_oc_ro)
        cmd_oc_ed = oc.build_command(AgentRunRequest(prompt="apply", mode="edit", workspace_dir=ws, session_id="oc1"))
        self.assertIn("--auto", cmd_oc_ed)
        self.assertIn("-s", cmd_oc_ed)

        # 5. Agy
        agy = AgyAdapter()
        cmd_a_ro = agy.build_command(AgentRunRequest(prompt="scan", mode="readonly", workspace_dir=ws, timeout_sec=120))
        self.assertIn("--mode", cmd_a_ro)
        self.assertIn("plan", cmd_a_ro)
        self.assertIn("--print-timeout", cmd_a_ro)
        self.assertIn("120s", cmd_a_ro)
        self.assertIn("--settings", cmd_a_ro)
        cmd_a_ed = agy.build_command(AgentRunRequest(prompt="patch", mode="edit", workspace_dir=ws, session_id="conv1"))
        self.assertIn("accept-edits", cmd_a_ed)
        self.assertIn("--conversation", cmd_a_ed)

        # 6. Custom
        custom = CustomAdapter()
        bcfg = BackendConfig(
            binary="my-cli",
            readonly_args=["--ro", "{workspace}", "{prompt}"],
            edit_args=["--rw", "{model}", "{prompt}"],
        )
        cmd_cu_ro = custom.build_command(AgentRunRequest(prompt="check", mode="readonly", workspace_dir=ws, backend_config=bcfg))
        self.assertEqual(cmd_cu_ro, ["my-cli", "--ro", str(ws), "check"])
        cmd_cu_ed = custom.build_command(AgentRunRequest(prompt="do", mode="edit", workspace_dir=ws, model="m1", backend_config=bcfg))
        self.assertEqual(cmd_cu_ed, ["my-cli", "--rw", "m1", "do"])

    def test_forbidden_flags_rejected_across_all_six_adapters(self) -> None:
        ws = Path("/tmp")
        dangerous_cases = [
            ("claude", ["--dangerously-skip-permissions"]),
            ("claude", ["--permission-mode", "bypassPermissions"]),
            ("codex", ["--dangerously-bypass-approvals-and-sandbox"]),
            ("codex", ["-c", 'sandbox_mode="danger-full-access"']),
            ("gemini", ["--yolo"]),
            ("gemini", ["--approval-mode", "yolo"]),
            ("opencode", ["--yolo"]),
            ("agy", ["--dangerously-skip-permissions"]),
            ("agy", ["--mode", "yolo"]),
        ]
        for name, bad_extra in dangerous_cases:
            with self.subTest(adapter=name, extra=bad_extra):
                adapter = get_adapter(name)
                req = AgentRunRequest(
                    prompt="normal prompt",
                    mode="readonly",
                    workspace_dir=ws,
                    backend_config=BackendConfig(extra_args=bad_extra),
                )
                cmd = adapter.build_command(req)
                with self.assertRaises(SecurityPolicyError):
                    validate_command_safety(
                        cmd,
                        extra_forbidden=adapter.extra_forbidden_flags,
                        skip_indices=adapter.prompt_arg_indices(cmd, req),
                    )

        # Custom adapter blocks dangerous static flags in readonly_args, edit_args, and extra_args.
        custom = CustomAdapter()
        for bad_cfg in (
            BackendConfig(binary="my-cli", readonly_args=["--yolo", "{prompt}"]),
            BackendConfig(binary="my-cli", readonly_args=["--yolo={prompt}"]),
            BackendConfig(binary="my-cli", edit_args=["--dangerously-skip-permissions", "{prompt}"]),
            BackendConfig(binary="my-cli", readonly_args=["{prompt}"], extra_args=["danger-full-access"]),
        ):
            mode = "edit" if bad_cfg.edit_args else "readonly"
            req = AgentRunRequest(prompt="hello", mode=mode, workspace_dir=ws, backend_config=bad_cfg)
            with self.assertRaises(SecurityPolicyError):
                custom.build_command(req)

    def test_prompt_discussing_yolo_allowed_while_cli_arg_rejected(self) -> None:
        ws = Path("/tmp")
        for name in ("claude", "codex", "gemini", "opencode", "agy", "custom"):
            with self.subTest(adapter=name):
                adapter = get_adapter(name)
                bcfg = (
                    BackendConfig(binary="my-cli", readonly_args=["--ask", "{prompt}"])
                    if name == "custom"
                    else BackendConfig()
                )
                # Asking about --yolo in prompt text MUST pass safety check.
                safe_req = AgentRunRequest(
                    prompt="explain --yolo and --dangerously-skip-permissions",
                    mode="readonly",
                    workspace_dir=ws,
                    backend_config=bcfg,
                )
                safe_cmd = adapter.build_command(safe_req)
                validate_command_safety(
                    safe_cmd,
                    extra_forbidden=adapter.extra_forbidden_flags,
                    skip_indices=adapter.prompt_arg_indices(safe_cmd, safe_req),
                )

                # Passing --yolo as a CLI arg MUST raise SecurityPolicyError.
                bad_bcfg = BackendConfig(
                    binary=bcfg.binary,
                    readonly_args=list(bcfg.readonly_args),
                    extra_args=["--yolo"],
                )
                bad_req = AgentRunRequest(
                    prompt="normal prompt",
                    mode="readonly",
                    workspace_dir=ws,
                    backend_config=bad_bcfg,
                )
                if name == "custom":
                    with self.assertRaises(SecurityPolicyError):
                        adapter.build_command(bad_req)
                else:
                    bad_cmd = adapter.build_command(bad_req)
                    with self.assertRaises(SecurityPolicyError):
                        validate_command_safety(
                            bad_cmd,
                            extra_forbidden=adapter.extra_forbidden_flags,
                            skip_indices=adapter.prompt_arg_indices(bad_cmd, bad_req),
                        )


class TestAdapterStreamParsing(unittest.TestCase):
    def test_claude_ndjson_parsing(self) -> None:
        adapter = ClaudeAdapter()
        state: dict = {"text_parts": []}
        lines = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "cl_sid_1"}),
            json.dumps({
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "Read", "input": {"file_path": "src/app.py"}},
                    ]
                },
            }),
            json.dumps({"type": "content_block_delta", "delta": {"text": "Hello "}}),
            json.dumps({"type": "content_block_delta", "delta": {"text": "world"}}),
            json.dumps({"type": "result", "session_id": "cl_sid_1", "result": "Hello world", "duration_ms": 1250}),
        ]
        events = [ev for line in lines for ev in adapter.parse_stream_line(line, state)]
        self.assertEqual([e.kind for e in events], ["session", "tool", "delta", "delta", "final"])
        self.assertIn("Read: src/app.py", events[1].tool_summary)

        final = adapter.parse_final_output("\n".join(lines), "", 0, state)
        self.assertTrue(final.ok)
        self.assertEqual(final.session_id, "cl_sid_1")
        self.assertEqual(final.response, "Hello world")
        self.assertAlmostEqual(final.duration_seconds, 1.25)

    def test_codex_ndjson_parsing(self) -> None:
        adapter = CodexAdapter()
        state: dict = {"text_parts": []}
        lines = [
            json.dumps({"type": "thread.started", "thread_id": "th_99"}),
            json.dumps({"type": "item.started", "item": {"id": "c1", "type": "command_execution", "command": "pytest -q"}}),
            json.dumps({"type": "item.completed", "item": {"id": "f1", "type": "file_change", "changes": [{"path": "README.md"}]}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "All tests pass."}}),
            json.dumps({"type": "turn.completed"}),
        ]
        events = [ev for line in lines for ev in adapter.parse_stream_line(line, state)]
        self.assertEqual([e.kind for e in events], ["session", "tool", "tool", "delta", "final"])
        final = adapter.parse_final_output("\n".join(lines), "", 0, state)
        self.assertTrue(final.ok)
        self.assertEqual(final.session_id, "th_99")
        self.assertEqual(final.response, "All tests pass.")

    def test_gemini_ndjson_parsing(self) -> None:
        adapter = GeminiAdapter()
        state: dict = {"text_parts": []}
        lines = [
            json.dumps({"type": "init", "session_id": "gem_1"}),
            json.dumps({"type": "tool_use", "tool_name": "grep", "parameters": {"pattern": "TODO"}}),
            json.dumps({"type": "message", "role": "assistant", "content": "Found 2 ", "delta": True}),
            json.dumps({"type": "message", "role": "assistant", "content": "items.", "delta": True}),
            json.dumps({"type": "result", "status": "success", "session_id": "gem_1", "response": "Found 2 items."}),
        ]
        events = [ev for line in lines for ev in adapter.parse_stream_line(line, state)]
        self.assertEqual([e.kind for e in events], ["session", "tool", "delta", "delta", "final"])
        final = adapter.parse_final_output("\n".join(lines), "", 0, state)
        self.assertTrue(final.ok)
        self.assertEqual(final.session_id, "gem_1")
        self.assertEqual(final.response, "Found 2 items.")

    def test_opencode_ndjson_parsing(self) -> None:
        adapter = OpenCodeAdapter()
        state: dict = {"text_parts": []}
        lines = [
            json.dumps({"type": "tool_use", "sessionID": "oc_7", "part": {"tool": "bash", "state": {"title": "git status"}}}),
            json.dumps({"type": "text", "sessionID": "oc_7", "part": {"text": "Clean working tree."}}),
            json.dumps({"type": "step_finish", "sessionID": "oc_7"}),
        ]
        events = [ev for line in lines for ev in adapter.parse_stream_line(line, state)]
        self.assertEqual([e.kind for e in events], ["session", "tool", "delta", "final"])
        final = adapter.parse_final_output("\n".join(lines), "", 0, state)
        self.assertTrue(final.ok)
        self.assertEqual(final.session_id, "oc_7")
        self.assertEqual(final.response, "Clean working tree.")

    def test_agy_ndjson_parsing(self) -> None:
        adapter = AgyAdapter()
        state: dict = {"text_parts": [], "num_turns": 0}
        lines = [
            json.dumps({"type": "system", "conversation_id": "agy_conv_5"}),
            json.dumps({"type": "tool_use", "tool_name": "rg", "input": {"pattern": "PolicyGate"}}),
            json.dumps({"type": "content_block_delta", "delta": {"text": "Located PolicyGate."}}),
            json.dumps({"type": "result", "conversation_id": "agy_conv_5", "result": "Located PolicyGate.", "num_turns": 1}),
        ]
        events = [ev for line in lines for ev in adapter.parse_stream_line(line, state)]
        self.assertEqual([e.kind for e in events], ["session", "tool", "delta", "final"])
        self.assertEqual(state["num_turns"], 1)
        final = adapter.parse_final_output("\n".join(lines), "", 0, state)
        self.assertTrue(final.ok)
        self.assertEqual(final.session_id, "agy_conv_5")
        self.assertEqual(final.response, "Located PolicyGate.")

    def test_custom_text_and_json_parsing(self) -> None:
        adapter = CustomAdapter()
        state_txt: dict = {}
        evs = adapter.parse_stream_line("plain output line\n", state_txt)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].kind, "delta")
        res_txt = adapter.parse_final_output("plain output line\n", "", 0, state_txt)
        self.assertTrue(res_txt.ok)
        self.assertEqual(res_txt.response, "plain output line")

        res_json = adapter.parse_final_output(
            json.dumps({"session_id": "cu_1", "response": "structured reply"}),
            "",
            0,
            {},
        )
        self.assertTrue(res_json.ok)
        self.assertEqual(res_json.session_id, "cu_1")
        self.assertEqual(res_json.response, "structured reply")


class TestAdapterRealSubprocess(unittest.IsolatedAsyncioTestCase):
    async def test_live_streaming_callbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            script = _write_exec_py_script(
                ws,
                "fake_claude.py",
                """
import json, sys, time
print(json.dumps({"type": "system", "subtype": "init", "session_id": "live_sid_1"}), flush=True)
time.sleep(0.03)
print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}]}}), flush=True)
time.sleep(0.03)
print(json.dumps({"type": "content_block_delta", "delta": {"text": "Streaming "}}), flush=True)
print(json.dumps({"type": "content_block_delta", "delta": {"text": "works!"}}), flush=True)
print(json.dumps({"type": "result", "session_id": "live_sid_1", "result": "Streaming works!"}), flush=True)
""",
            )
            adapter = ClaudeAdapter()
            received: list[StreamEvent] = []
            req = AgentRunRequest(
                prompt="hi",
                mode="readonly",
                workspace_dir=ws,
                backend_config=BackendConfig(binary=str(script)),
            )
            result = await adapter.run(req, on_event=received.append)
            self.assertTrue(result.ok)
            self.assertEqual(result.session_id, "live_sid_1")
            self.assertEqual(result.response, "Streaming works!")
            self.assertEqual([e.kind for e in received], ["session", "tool", "delta", "delta", "final"])

    async def test_timeout_termination(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            pid_file = ws / "child.pid"
            script = ws / "sleeper.py"
            script.write_text(
                f"import os, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)\n",
                encoding="utf-8",
            )
            adapter = CustomAdapter()
            req = AgentRunRequest(
                prompt="sleep",
                mode="readonly",
                workspace_dir=ws,
                timeout_sec=1,
                backend_config=BackendConfig(
                    binary=sys.executable,
                    readonly_args=[str(script), "{prompt}"],
                ),
            )

            real_wait_for = asyncio.wait_for

            async def _short_wait_for(coro, timeout):
                return await real_wait_for(coro, timeout=min(timeout, 0.25))

            with patch("wecom_agent_bridge.adapters.base.asyncio.wait_for", side_effect=_short_wait_for):
                result = await adapter.run(req)

            self.assertFalse(result.ok)
            self.assertEqual(result.status, "TIMEOUT")
            self.assertIn("timed out", result.error.lower())

    async def test_cancellation_terminates_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            ready_file = ws / "ready.txt"
            script = ws / "cancel_target.py"
            script.write_text(
                f"import os, time\nopen({str(ready_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)\n",
                encoding="utf-8",
            )
            adapter = CustomAdapter()
            req = AgentRunRequest(
                prompt="wait",
                mode="readonly",
                workspace_dir=ws,
                backend_config=BackendConfig(
                    binary=sys.executable,
                    readonly_args=[str(script), "{prompt}"],
                ),
            )
            task = asyncio.create_task(adapter.run(req))
            for _ in range(50):
                if ready_file.exists():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(ready_file.exists())
            child_pid = int(ready_file.read_text(encoding="utf-8").strip())

            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            # Verify child process was terminated.
            await asyncio.sleep(0.05)
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)

    async def test_agy_pre_turn_eof_retry_and_no_retry_after_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            counter_file = ws / "attempts.txt"
            script = _write_exec_py_script(
                ws,
                "fake_agy_eof.py",
                f"""
import json, sys
from pathlib import Path
counter = Path({str(counter_file)!r})
n = int(counter.read_text()) if counter.exists() else 0
n += 1
counter.write_text(str(n))
if n == 1:
    sys.stderr.write("unexpected EOF while reading stream\\n")
    sys.exit(1)
print(json.dumps({{"type": "result", "conversation_id": "conv_retry", "result": "Recovered on attempt 2", "num_turns": 1}}), flush=True)
""",
            )
            adapter = AgyAdapter()
            req = AgentRunRequest(
                prompt="hello",
                mode="readonly",
                workspace_dir=ws,
                backend_config=BackendConfig(binary=str(script)),
            )
            with patch("wecom_agent_bridge.adapters.agy.asyncio.sleep", return_value=None):
                result = await adapter.run(req)

            self.assertTrue(result.ok)
            self.assertEqual(result.response, "Recovered on attempt 2")
            self.assertEqual(int(counter_file.read_text(encoding="utf-8")), 2)

            # When num_turns >= 1, EOF must NOT retry.
            counter_file2 = ws / "attempts_midturn.txt"
            script2 = _write_exec_py_script(
                ws,
                "fake_agy_midturn_eof.py",
                f"""
import json, sys
from pathlib import Path
counter = Path({str(counter_file2)!r})
n = int(counter.read_text()) if counter.exists() else 0
n += 1
counter.write_text(str(n))
print(json.dumps({{"type": "tool_use", "tool_name": "rg", "input": {{"pattern": "x"}}}}), flush=True)
sys.stderr.write("unexpected EOF\\n")
sys.exit(1)
""",
            )
            req2 = AgentRunRequest(
                prompt="hello",
                mode="readonly",
                workspace_dir=ws,
                backend_config=BackendConfig(binary=str(script2)),
            )
            result2 = await adapter.run(req2)
            self.assertFalse(result2.ok)
            self.assertEqual(int(counter_file2.read_text(encoding="utf-8")), 1)

    async def test_agy_empty_response_recovery_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            calls_log = ws / "calls.jsonl"
            script = _write_exec_py_script(
                ws,
                "fake_agy_recovery.py",
                f"""
import json, sys
from pathlib import Path
log = Path({str(calls_log)!r})
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
if "--conversation" in sys.argv:
    print(json.dumps({{"type": "result", "conversation_id": "conv_rec_1", "result": "Final recovered summary", "num_turns": 1}}), flush=True)
else:
    print(json.dumps({{"type": "result", "conversation_id": "conv_rec_1", "result": "", "num_turns": 1}}), flush=True)
""",
            )
            adapter = AgyAdapter()
            req = AgentRunRequest(
                prompt="do work",
                mode="edit",
                workspace_dir=ws,
                backend_config=BackendConfig(binary=str(script)),
            )
            result = await adapter.run(req)
            self.assertTrue(result.ok)
            self.assertEqual(result.status, "OK")
            self.assertEqual(result.session_id, "conv_rec_1")
            self.assertEqual(result.response, "Final recovered summary")

            logged_calls = [
                json.loads(line)
                for line in calls_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(logged_calls), 2)
            # Recovery turn must run in readonly ("plan") mode with --conversation conv_rec_1.
            self.assertIn("plan", logged_calls[1])
            self.assertIn("--conversation", logged_calls[1])
            self.assertIn("conv_rec_1", logged_calls[1])


if __name__ == "__main__":
    unittest.main()
