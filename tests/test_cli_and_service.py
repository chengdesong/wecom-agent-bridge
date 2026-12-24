from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wecom_agent_bridge import cli
from wecom_agent_bridge.config import (
    BridgeConfig,
    BridgeCredentials,
    load_config,
    save_config,
    save_credentials,
)
from wecom_agent_bridge.service import (
    LAUNCHD_LABEL,
    UnsupportedPlatformError,
    build_launchd_plist,
    build_systemd_unit,
    install_service,
    service_status,
    uninstall_service,
)


def _run_cli(argv: list[str], env_home: Path) -> tuple[int, str, str]:
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with patch.dict(os.environ, {"WECOM_AGENT_BRIDGE_HOME": str(env_home)}):
        with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
            code = cli.main(argv)
    return code, stdout_buf.getvalue(), stderr_buf.getvalue()


class TestServiceBuilders(unittest.TestCase):
    def test_build_launchd_plist(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "bridge_home"
            plist = build_launchd_plist(
                home=home,
                executable="/usr/local/bin/wecom-agent-bridge",
                path_env="/custom/bin:/usr/bin",
            )
            self.assertEqual(plist["Label"], LAUNCHD_LABEL)
            self.assertEqual(plist["ProgramArguments"], ["/usr/local/bin/wecom-agent-bridge", "start"])
            self.assertTrue(plist["RunAtLoad"])
            self.assertEqual(plist["KeepAlive"], {"SuccessfulExit": False})

            env_vars = plist["EnvironmentVariables"]
            self.assertEqual(env_vars["WECOM_AGENT_BRIDGE_HOME"], str(home.resolve()))
            self.assertEqual(env_vars["PYTHONUNBUFFERED"], "1")
            path_parts = env_vars["PATH"].split(os.pathsep)
            self.assertIn("/custom/bin", path_parts)
            self.assertIn("/opt/homebrew/bin", path_parts)
            self.assertIn("/usr/local/bin", path_parts)
            self.assertIn("/usr/bin", path_parts)
            self.assertIn("/bin", path_parts)

            # Verify source code of service.py has no hardcoded personal home paths.
            service_src = Path(__file__).resolve().parents[1] / "src" / "wecom_agent_bridge" / "service.py"
            src_text = service_src.read_text(encoding="utf-8")
            self.assertNotIn("/Users/", src_text)
            self.assertNotIn("/home/", src_text)

    def test_build_systemd_unit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "bridge_home"
            unit = build_systemd_unit(
                home=home,
                executable="/usr/bin/python3",
                path_env="/opt/custom/bin",
            )
            self.assertIn("Restart=on-failure", unit)
            self.assertIn("RestartSec=5", unit)
            self.assertIn("ExecStart=/usr/bin/python3 -m wecom_agent_bridge.cli start", unit)
            self.assertIn(f'Environment="WECOM_AGENT_BRIDGE_HOME={home.resolve()}"', unit)
            self.assertIn('Environment="PATH=/opt/custom/bin', unit)
            self.assertIn("/usr/local/bin", unit)
            self.assertIn("WantedBy=default.target", unit)

    def test_unsupported_platform_clean_errors(self) -> None:
        with patch("wecom_agent_bridge.service.sys.platform", "win32"):
            with self.assertRaises(UnsupportedPlatformError):
                install_service()
            with self.assertRaises(UnsupportedPlatformError):
                uninstall_service()
            status = service_status()
            self.assertFalse(status["supported"])
            self.assertEqual(status["manager"], "unsupported")


class TestCLI(unittest.TestCase):
    def test_config_example_json_validates(self) -> None:
        example_path = Path(__file__).resolve().parents[1] / "config.example.json"
        self.assertTrue(example_path.is_file())
        raw = json.loads(example_path.read_text(encoding="utf-8"))
        cfg = BridgeConfig.from_dict(raw)
        cfg.validate()
        self.assertEqual(cfg.default_backend, "claude")
        self.assertIn("default", cfg.workspaces)
        self.assertIn("custom", cfg.backends)

    def test_user_allowlist_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "home"
            code, out, _ = _run_cli(["allow-user", "alice"], home)
            self.assertEqual(code, 0)
            self.assertIn("alice", out)

            code, out, _ = _run_cli(["allow-user", "bob"], home)
            self.assertEqual(code, 0)

            code, out, _ = _run_cli(["list-users", "--json"], home)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out), {"allowed_userids": ["alice", "bob"]})

            code, _, _ = _run_cli(["remove-user", "alice"], home)
            self.assertEqual(code, 0)

            code, out, _ = _run_cli(["list-users", "--json"], home)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out), {"allowed_userids": ["bob"]})

            # Removing a non-existent user fails cleanly.
            code, _, err = _run_cli(["remove-user", "nobody"], home)
            self.assertEqual(code, 1)
            self.assertIn("not in allowed_userids", err)

    def test_configure_workspaces_backends_and_group_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "home"
            ws_a = Path(tmpdir) / "repo_a"
            ws_b = Path(tmpdir) / "repo_b"
            ws_a.mkdir()
            ws_b.mkdir()

            code, _, err = _run_cli(
                [
                    "configure",
                    "--backend",
                    "codex",
                    "--allow-backend",
                    "claude",
                    "--allow-backend",
                    "codex",
                    "--model",
                    "o3",
                    "--add-workspace",
                    f"api={ws_a}",
                    "--add-workspace",
                    f"web={ws_b}",
                    "--default-workspace",
                    "api",
                    "--default-mode",
                    "readonly",
                    "--confirmed-mode",
                    "edit",
                    "--scope-prompt",
                    "Be concise.",
                    "--allow-group-chat",
                    "--no-require-mention",
                    "--mention-name",
                    "CodeBot",
                    "--stream-flush-interval",
                    "2.5",
                ],
                home,
            )
            self.assertEqual(code, 0, msg=err)

            cfg = load_config(home=home)
            self.assertEqual(cfg.default_backend, "codex")
            self.assertEqual(cfg.allowed_backends, ["claude", "codex"])
            self.assertEqual(cfg.backends["codex"].default_model, "o3")
            self.assertEqual(cfg.default_workspace, "api")
            self.assertEqual(cfg.workspaces["api"], str(ws_a))
            self.assertEqual(cfg.workspaces["web"], str(ws_b))
            self.assertTrue(cfg.allow_group_chat)
            self.assertFalse(cfg.require_mention_in_group)
            self.assertEqual(cfg.bot_mention_names, ["CodeBot"])
            self.assertEqual(cfg.stream_flush_interval_sec, 2.5)
            self.assertEqual(cfg.scope_prompt, "Be concise.")

            # Test --clear-allowed-backends, --remove-workspace, --no-group-chat, --require-mention, --workspace.
            code, _, err = _run_cli(
                [
                    "configure",
                    "--clear-allowed-backends",
                    "--remove-workspace",
                    "web",
                    "--workspace",
                    str(ws_b),
                    "--no-group-chat",
                    "--require-mention",
                ],
                home,
            )
            self.assertEqual(code, 0, msg=err)
            cfg2 = load_config(home=home)
            self.assertEqual(cfg2.allowed_backends, [])
            self.assertNotIn("web", cfg2.workspaces)
            self.assertEqual(cfg2.workspaces["api"], str(ws_b))
            self.assertFalse(cfg2.allow_group_chat)
            self.assertTrue(cfg2.require_mention_in_group)

    def test_backends_doctor_and_status_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "home"
            ws = Path(tmpdir) / "ws"
            ws.mkdir()

            # 1. backends --json
            code, out, _ = _run_cli(["backends", "--json"], home)
            self.assertEqual(code, 0)
            adapters = json.loads(out)
            self.assertEqual(len(adapters), 6)
            self.assertEqual(
                [a["name"] for a in adapters],
                ["claude", "codex", "gemini", "opencode", "agy", "custom"],
            )

            # 2. doctor --json fails before config/credentials exist
            code, out, _ = _run_cli(["doctor", "--json"], home)
            self.assertEqual(code, 1)
            report_fail = json.loads(out)
            self.assertFalse(report_fail["ok"])
            self.assertGreaterEqual(report_fail["errors"], 2)

            # Save valid config & credentials (empty allowed_userids -> warning only, still exit 0)
            save_config(
                BridgeConfig(workspaces={"default": str(ws)}, default_workspace="default"),
                home=home,
            )
            save_credentials(
                BridgeCredentials(
                    bot_id="test_bot_id_hidden",
                    secret="test_secret_must_never_leak",
                ),
                home=home,
            )
            code, out, _ = _run_cli(["doctor", "--json"], home)
            self.assertEqual(code, 0)
            report_ok = json.loads(out)
            self.assertTrue(report_ok["ok"])
            self.assertEqual(report_ok["errors"], 0)
            self.assertGreaterEqual(report_ok["warnings"], 1)  # empty allowed_userids warning

            # Broad permissions on credentials file -> doctor error (exit 1)
            creds_file = home / "credentials.json"
            os.chmod(creds_file, 0o644)
            code, out, _ = _run_cli(["doctor", "--json"], home)
            self.assertEqual(code, 1)
            report_perm = json.loads(out)
            self.assertFalse(report_perm["ok"])
            os.chmod(creds_file, 0o600)

            # 3. status --json (must NOT leak bot_id or secret)
            code, out, _ = _run_cli(["status", "--json"], home)
            self.assertEqual(code, 0)
            self.assertNotIn("test_secret_must_never_leak", out)
            self.assertNotIn("test_bot_id_hidden", out)
            status_data = json.loads(out)
            self.assertTrue(status_data["config_exists"])
            self.assertTrue(status_data["credentials_exists"])
            self.assertEqual(status_data["session_users_count"], 0)
            self.assertIn("service", status_data)
            self.assertEqual(status_data["config"]["default_backend"], "claude")


if __name__ == "__main__":
    unittest.main()
