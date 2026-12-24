from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

from wecom_agent_bridge.config import (
    BackendConfig,
    BridgeConfig,
    BridgeCredentials,
    SecretScrubber,
    atomic_write_json,
    load_config,
    load_credentials,
    save_config,
    save_credentials,
)


class TestConfigAndCredentials(unittest.TestCase):
    def test_atomic_write_json_sets_0600_and_parent_0700(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bridge_dir = Path(tmpdir) / "bridge_home"
            target = bridge_dir / "config.json"
            atomic_write_json(target, {"hello": "world"}, mode=0o600)

            self.assertTrue(target.is_file())
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(bridge_dir.stat().st_mode), 0o700)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"hello": "world"})

    def test_config_roundtrip_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "home"
            cfg = BridgeConfig(
                ws_url="ws://127.0.0.1:8765",
                default_backend="codex",
                allowed_backends=["claude", "codex", "gemini"],
                workspaces={"default": tmpdir, "repo-1": tmpdir},
                default_workspace="repo-1",
                allowed_userids=["user_alpha", "user_beta"],
                allow_group_chat=True,
                require_mention_in_group=False,
                bot_mention_names=["BridgeBot", "Helper"],
                default_mode="readonly",
                confirmed_mode="edit",
                scope_prompt="Stay strictly inside the repo.",
                heartbeat_interval_sec=20,
                stream_flush_interval_sec=0.75,
                stream_progress_interval_sec=10,
                agent_timeout_sec=180,
                confirm_ttl_sec=120,
                backends={
                    "codex": BackendConfig(
                        binary="/usr/local/bin/codex",
                        default_model="o3",
                        extra_args=["--color", "never"],
                        env={"FOO": "bar"},
                        allow_permissions=["command(rg)"],
                    )
                },
            )
            saved_path = save_config(cfg, home=home)
            self.assertEqual(stat.S_IMODE(saved_path.stat().st_mode), 0o600)

            loaded = load_config(home=home)
            self.assertEqual(loaded, cfg)
            self.assertEqual(loaded.resolved_workspace_path("repo-1"), Path(tmpdir).resolve())

    def test_credentials_roundtrip_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "home"
            creds = BridgeCredentials(
                bot_id="test_bot_id_example",
                secret="test_secret_placeholder",
            )
            path = save_credentials(creds, home=home)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(load_credentials(home=home), creds)

            with self.assertRaises(ValueError):
                BridgeCredentials(bot_id="", secret="test_secret_placeholder").validate()
            with self.assertRaises(ValueError):
                BridgeCredentials(bot_id="test_bot_id", secret="   ").validate()

    def test_invalid_ws_url_rejected(self) -> None:
        cfg = BridgeConfig(ws_url="https://example.invalid/ws")
        with self.assertRaises(ValueError):
            cfg.validate()

    def test_invalid_backends_rejected(self) -> None:
        with self.assertRaises(ValueError):
            BridgeConfig(default_backend="nonexistent").validate()

        with self.assertRaises(ValueError):
            BridgeConfig(allowed_backends=["claude", "unknown"]).validate()

        with self.assertRaises(ValueError):
            BridgeConfig(
                default_backend="codex",
                allowed_backends=["claude", "gemini"],
            ).validate()

        with self.assertRaises(ValueError):
            BridgeConfig(
                backends={"unknown": BackendConfig()},
            ).validate()

    def test_invalid_workspace_aliases_and_defaults_rejected(self) -> None:
        for bad_alias in ("../etc", "/etc", "bad alias", "a" * 33, ""):
            with self.subTest(bad_alias=bad_alias):
                cfg = BridgeConfig(
                    workspaces={bad_alias: "/tmp"},
                    default_workspace=bad_alias,
                )
                with self.assertRaises(ValueError):
                    cfg.validate()

        with self.assertRaises(ValueError):
            BridgeConfig(workspaces={}, default_workspace="default").validate()

        with self.assertRaises(ValueError):
            BridgeConfig(
                workspaces={"default": "~"},
                default_workspace="missing",
            ).validate()

        with self.assertRaises(ValueError):
            BridgeConfig(
                workspaces={"default": "   "},
                default_workspace="default",
            ).validate()

    def test_invalid_timing_and_modes_rejected(self) -> None:
        bad_cases = [
            {"heartbeat_interval_sec": 0},
            {"heartbeat_interval_sec": True},
            {"stream_flush_interval_sec": 0},
            {"stream_flush_interval_sec": -1.5},
            {"stream_progress_interval_sec": 0},
            {"agent_timeout_sec": 0},
            {"confirm_ttl_sec": 0},
            {"default_mode": "yolo"},
            {"confirmed_mode": "admin"},
        ]
        for kwargs in bad_cases:
            with self.subTest(kwargs=kwargs):
                cfg = BridgeConfig(**kwargs)
                with self.assertRaises(ValueError):
                    cfg.validate()

    def test_invalid_permission_rules_rejected(self) -> None:
        for bad_rule in ("rm -rf /", "COMMAND(ls)", "command()", "invalid_rule"):
            with self.subTest(bad_rule=bad_rule):
                cfg = BridgeConfig(
                    backends={"agy": BackendConfig(allow_permissions=[bad_rule])}
                )
                with self.assertRaises(ValueError):
                    cfg.validate()

        valid_cfg = BridgeConfig(
            backends={"agy": BackendConfig(allow_permissions=["command(git)", "file_read(*)"])}
        )
        valid_cfg.validate()


class TestSecretScrubber(unittest.TestCase):
    def test_scrubs_active_literals_and_all_token_patterns(self) -> None:
        bot_id_lit = "custom_bot_literal_99"
        secret_lit = "test_secret_literal_value"
        extra_lit = "extra_dummy_token_88"

        scrubber = SecretScrubber(
            bot_id=bot_id_lit,
            secret=secret_lit,
            extra_secrets=(extra_lit,),
        )

        # Construct synthetic test tokens via concatenation to avoid raw secret literals.
        pem_block = (
            "-----BEGIN " + "RSA PRIVATE KEY-----\n"
            "MIIEowIBAAKCAQEAtokenbody\n"
            "-----END " + "RSA PRIVATE KEY-----"
        )
        wecom_bot = "aib" + "9xK2mPqR7tVwYz1234"
        anthropic_key = "sk-ant-" + "dummy12345678901234"
        openai_key = "sk-" + "dummy123456789012345678"
        gh_classic = "ghp_" + "dummy1234567890123456789012345678"
        gh_fine = "github_pat_" + "dummy1234567890_abcdefghij"
        google_key = "AIza" + "SyDummy1234567890abcdefghijklmno12"
        aws_key = "AKIA" + "IOSFODNN7EXAMPLE"
        slack_key = "xoxb-" + "1234567890-dummy1234567890"

        sample = "\n".join(
            [
                f"bot={bot_id_lit} sec={secret_lit} extra={extra_lit}",
                f"cmd=aibot_subscribe real_bot={wecom_bot}",
                "url=https://example.invalid/?scode=" + "dummyCode999&extra_identity_context=" + "dummyCtx888",
                f"ant={anthropic_key}",
                f"oai={openai_key}",
                f"ghc={gh_classic}",
                f"ghf={gh_fine}",
                f"goo={google_key}",
                f"aws={aws_key}",
                f"slk={slack_key}",
                pem_block,
            ]
        )

        scrubbed = scrubber.scrub(sample)

        # Protocol command names starting with aibot_ must NOT be mangled.
        self.assertIn("cmd=aibot_subscribe", scrubbed)
        self.assertIn("scode=[REDACTED]", scrubbed)
        self.assertIn("extra_identity_context=[REDACTED]", scrubbed)

        for secret_val in (
            bot_id_lit,
            secret_lit,
            extra_lit,
            wecom_bot,
            anthropic_key,
            openai_key,
            gh_classic,
            gh_fine,
            google_key,
            aws_key,
            slack_key,
            "MIIEowIBAAKCAQEAtokenbody",
            "dummyCode999",
            "dummyCtx888",
        ):
            self.assertNotIn(secret_val, scrubbed)

    def test_empty_and_short_literals_safe(self) -> None:
        scrubber = SecretScrubber(bot_id="abc", secret="")
        self.assertEqual(scrubber.scrub(""), "")
        self.assertEqual(scrubber.scrub("abc stays intact"), "abc stays intact")


if __name__ == "__main__":
    unittest.main()
