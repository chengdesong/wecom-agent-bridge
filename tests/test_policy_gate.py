from __future__ import annotations

from pathlib import Path
import re
import tempfile
import unittest

from wecom_agent_bridge.config import BackendConfig, BridgeConfig
from wecom_agent_bridge.policy_gate import PolicyGate, detect_write_intent


class FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestPolicyGate(unittest.TestCase):
    def _make_gate(
        self,
        tmpdir: str,
        *,
        allowed_userids: list[str] | None = None,
        allow_group_chat: bool = False,
        require_mention_in_group: bool = True,
        scope_prompt: str = "",
        confirm_ttl_sec: int = 300,
        clock: FakeClock | None = None,
        model_resolver=None,
    ) -> tuple[PolicyGate, BridgeConfig, Path]:
        ws_a = Path(tmpdir) / "ws_a"
        ws_b = Path(tmpdir) / "ws_b"
        ws_a.mkdir(exist_ok=True)
        ws_b.mkdir(exist_ok=True)

        cfg = BridgeConfig(
            default_backend="claude",
            allowed_backends=["claude", "codex", "gemini"],
            workspaces={"default": str(ws_a), "api": str(ws_b)},
            default_workspace="default",
            allowed_userids=list(allowed_userids) if allowed_userids is not None else ["alice"],
            allow_group_chat=allow_group_chat,
            require_mention_in_group=require_mention_in_group,
            scope_prompt=scope_prompt,
            confirm_ttl_sec=confirm_ttl_sec,
            backends={
                "claude": BackendConfig(default_model="sonnet"),
                "codex": BackendConfig(default_model="gpt-5"),
            },
        )
        state_path = Path(tmpdir) / "state.json"
        gate = PolicyGate(
            cfg,
            state_path,
            model_resolver=model_resolver,
            clock=clock or FakeClock(),
        )
        return gate, cfg, state_path

    def test_fail_closed_whitelist(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            gate, _, _ = self._make_gate(tmpdir, allowed_userids=[])
            dec = gate.evaluate("alice", "hello")
            self.assertEqual(dec.kind, "reply")
            self.assertIn("Access denied", dec.reply_text)

            gate2, _, _ = self._make_gate(tmpdir, allowed_userids=["alice"])
            self.assertEqual(gate2.authorize("bob"), "deny")
            self.assertEqual(gate2.authorize("alice"), "allow")

    def test_group_chat_and_mention_gating(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            gate_off, _, _ = self._make_gate(tmpdir, allow_group_chat=False)
            self.assertEqual(
                gate_off.evaluate("alice", "hi", chattype="group", is_mentioned=True).kind,
                "ignore",
            )

            gate_mention, _, _ = self._make_gate(
                tmpdir, allow_group_chat=True, require_mention_in_group=True
            )
            self.assertEqual(
                gate_mention.evaluate("alice", "hi", chattype="group", is_mentioned=False).kind,
                "ignore",
            )
            self.assertEqual(
                gate_mention.evaluate("alice", "hi", chattype="group", is_mentioned=True).kind,
                "run_agent",
            )
            # Unauthorized user in allowed group gets deny reply.
            denied = gate_mention.evaluate("mallory", "hi", chattype="group", is_mentioned=True)
            self.assertEqual(denied.kind, "reply")
            self.assertIn("Access denied", denied.reply_text)

            gate_any, _, _ = self._make_gate(
                tmpdir, allow_group_chat=True, require_mention_in_group=False
            )
            self.assertEqual(
                gate_any.evaluate("alice", "hi", chattype="group", is_mentioned=False).kind,
                "run_agent",
            )

    def test_per_backend_session_and_model_isolation_and_new(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            gate, _, state_path = self._make_gate(tmpdir)
            gate.set_session_id("alice", "claude", "sid_claude_1")
            gate.set_session_id("alice", "codex", "sid_codex_1")

            # Set model on claude, switch to codex, set model on codex.
            r1 = gate.evaluate("alice", "/model opus")
            self.assertEqual(r1.kind, "reply")
            self.assertIn("opus", r1.reply_text)

            sw = gate.evaluate("alice", "/backend codex")
            self.assertEqual(sw.kind, "reply")
            self.assertIn("sid_codex_1", sw.reply_text)

            r2 = gate.evaluate("alice", "/model o3")
            self.assertEqual(r2.kind, "reply")
            self.assertIn("o3", r2.reply_text)

            codex_run = gate.evaluate("alice", "analyze")
            self.assertEqual(codex_run.kind, "run_agent")
            self.assertEqual(codex_run.backend, "codex")
            self.assertEqual(codex_run.session_id, "sid_codex_1")
            self.assertEqual(codex_run.model, "o3")

            # Switch back to claude; verify claude session_id & model untouched.
            gate.evaluate("alice", "/backend claude")
            claude_run = gate.evaluate("alice", "analyze")
            self.assertEqual(claude_run.backend, "claude")
            self.assertEqual(claude_run.session_id, "sid_claude_1")
            self.assertEqual(claude_run.model, "opus")

            # `/new` clears only active backend (claude), leaving codex intact.
            gate.evaluate("alice", "/new")
            self.assertEqual(gate.evaluate("alice", "next").session_id, "")
            gate.evaluate("alice", "/backend codex")
            self.assertEqual(gate.evaluate("alice", "next").session_id, "sid_codex_1")

            # `/new all` clears all backends.
            gate.set_session_id("alice", "claude", "sid_claude_2")
            gate.evaluate("alice", "/new all")
            self.assertEqual(gate.evaluate("alice", "check").session_id, "")
            gate.evaluate("alice", "/backend claude")
            self.assertEqual(gate.evaluate("alice", "check").session_id, "")

            # Reload from disk preserves model overrides.
            reloaded = PolicyGate(gate.config, state_path)
            self.assertEqual(reloaded.evaluate("alice", "check").model, "opus")

    def test_workspace_switching_and_path_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            gate, cfg, _ = self._make_gate(tmpdir)
            ok_sw = gate.evaluate("alice", "/workspace api")
            self.assertEqual(ok_sw.kind, "reply")
            self.assertIn("api", ok_sw.reply_text)

            run = gate.evaluate("alice", "inspect")
            self.assertEqual(run.workspace_alias, "api")
            self.assertEqual(run.workspace_path, str(cfg.resolved_workspace_path("api")))

            for bad_ws in ("/etc", "../", "../../etc/passwd", "nonexistent"):
                with self.subTest(bad_ws=bad_ws):
                    rej = gate.evaluate("alice", f"/workspace {bad_ws}")
                    self.assertEqual(rej.kind, "reply")
                    self.assertIn("not registered", rej.reply_text)
                    # Active workspace remains unchanged.
                    self.assertEqual(gate.evaluate("alice", "check").workspace_alias, "api")

    def test_exec_confirm_binding_single_use_mismatch_ttl_and_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            clock = FakeClock(5000.0)
            gate, cfg, _ = self._make_gate(
                tmpdir,
                confirm_ttl_sec=60,
                scope_prompt="[SCOPE: test repo]",
                clock=clock,
            )

            # Prepare /exec while active backend=claude, workspace=default.
            prep = gate.evaluate("alice", "/exec fix typo in README")
            self.assertEqual(prep.kind, "reply")
            match = re.search(r"/confirm ([A-Z0-9]{6})", prep.reply_text)
            self.assertIsNotNone(match)
            assert match is not None
            code = match.group(1)

            # Wrong code is rejected and does not consume pending confirm.
            bad_code = "ZZZZZZ" if code != "ZZZZZZ" else "YYYYYY"
            wrong = gate.evaluate("alice", f"/confirm {bad_code}")
            self.assertEqual(wrong.kind, "reply")
            self.assertIn("Invalid confirmation code", wrong.reply_text)

            # Switch backend AND workspace BEFORE confirming!
            gate.evaluate("alice", "/backend codex")
            gate.evaluate("alice", "/workspace api")

            # Confirm must still run on originally bound (claude, default), with scope_prompt.
            confirmed = gate.evaluate("alice", f"/confirm {code.lower()}")
            self.assertEqual(confirmed.kind, "run_agent")
            self.assertEqual(confirmed.mode, "edit")
            self.assertEqual(confirmed.backend, "claude")
            self.assertEqual(confirmed.workspace_alias, "default")
            self.assertEqual(
                confirmed.workspace_path,
                str(cfg.resolved_workspace_path("default")),
            )
            self.assertEqual(confirmed.prompt, "[SCOPE: test repo]\n\nfix typo in README")

            # Single-use: repeating /confirm with same code must fail.
            replay = gate.evaluate("alice", f"/confirm {code}")
            self.assertEqual(replay.kind, "reply")
            self.assertIn("No pending", replay.reply_text)

            # TTL expiration test (using /run alias).
            prep2 = gate.evaluate("alice", "/run update tests")
            code2 = re.search(r"/confirm ([A-Z0-9]{6})", prep2.reply_text).group(1)  # type: ignore[union-attr]
            clock.advance(61.0)
            expired = gate.evaluate("alice", f"/confirm {code2}")
            self.assertEqual(expired.kind, "reply")
            self.assertIn("expired", expired.reply_text.lower())

            # /cancel clears pending confirmation and bypasses busy check.
            prep3 = gate.evaluate("alice", "/exec format code")
            code3 = re.search(r"/confirm ([A-Z0-9]{6})", prep3.reply_text).group(1)  # type: ignore[union-attr]
            cancel = gate.evaluate("alice", "/cancel", is_busy=True)
            self.assertEqual(cancel.kind, "cancel")
            self.assertTrue(cancel.is_bypass_busy)
            after_cancel = gate.evaluate("alice", f"/confirm {code3}")
            self.assertEqual(after_cancel.kind, "reply")
            self.assertIn("No pending", after_cancel.reply_text)

    def test_write_intent_hint_and_scope_prompt(self) -> None:
        self.assertTrue(detect_write_intent("Please refactor this module"))
        self.assertTrue(detect_write_intent("帮我修改文件并提交"))
        self.assertFalse(detect_write_intent("Explain how authentication works"))
        self.assertFalse(detect_write_intent("解释一下这段代码的逻辑"))

        with tempfile.TemporaryDirectory() as tmpdir:
            gate, _, _ = self._make_gate(tmpdir, scope_prompt="Only inspect src/.")
            dec_write = gate.evaluate("alice", "Please create file foo.py")
            self.assertEqual(dec_write.kind, "run_agent")
            self.assertEqual(dec_write.mode, "readonly")
            self.assertTrue(dec_write.write_intent_hint)
            self.assertEqual(dec_write.prompt, "Only inspect src/.\n\nPlease create file foo.py")

            dec_read = gate.evaluate("alice", "Explain architecture")
            self.assertFalse(dec_read.write_intent_hint)


if __name__ == "__main__":
    unittest.main()
