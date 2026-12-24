from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
from pathlib import Path
import signal
import stat
import sys
from typing import Any

from wecom_agent_bridge import __version__
from wecom_agent_bridge.adapters.registry import (
    detect_installed_adapters,
    resolve_model_for_backend,
)
from wecom_agent_bridge.bridge_ws import WeComBridgeClient, run_coexistence_probe
from wecom_agent_bridge.config import (
    REGISTERED_BACKENDS,
    VALID_MODES,
    BackendConfig,
    BridgeConfig,
    BridgeCredentials,
    get_bridge_home,
    get_config_path,
    get_credentials_path,
    get_state_path,
    load_config,
    load_credentials,
    save_config,
    save_credentials,
)
from wecom_agent_bridge.policy_gate import PolicyGate
from wecom_agent_bridge.service import (
    ServiceError,
    install_service,
    service_status,
    uninstall_service,
)


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _load_or_default_config(home: Path) -> BridgeConfig:
    cfg_path = get_config_path(home)
    if cfg_path.exists():
        return load_config(home=home)
    return BridgeConfig()


def _dedupe_extend(target: list[str], additions: list[str]) -> list[str]:
    result = list(target)
    seen = set(result)
    for item in additions:
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _file_mode_octal(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _is_mode_secure_0600(mode: int) -> bool:
    return (mode & 0o077) == 0


def _cmd_init(args: argparse.Namespace) -> int:
    home = get_bridge_home()
    print(f"WeCom Agent Bridge v{__version__} — Interactive Setup")
    print(f"Bridge home: {home}\n")

    detected = detect_installed_adapters()
    installed_names = [item["name"] for item in detected if item["installed"]]
    print("Detected local agent CLIs:")
    for item in detected:
        status_label = f"installed ({item['version'] or item['binary_path']})" if item["installed"] else "not found"
        print(f"  - {item['name']:<10} ({item['display_name']}): {status_label}")
    print()

    existing_cfg = _load_or_default_config(home)
    suggested_backend = (
        installed_names[0]
        if installed_names and existing_cfg.default_backend not in installed_names
        else existing_cfg.default_backend
    )

    try:
        raw_backend = input(
            f"Default backend [{'/'.join(REGISTERED_BACKENDS)}] (default: {suggested_backend}): "
        ).strip()
        backend = (raw_backend or suggested_backend).lower()
        if backend not in REGISTERED_BACKENDS:
            print(
                f"Error: unknown backend {backend!r}. Choose from {', '.join(REGISTERED_BACKENDS)}.",
                file=sys.stderr,
            )
            return 1

        bot_id = input("WeCom Smart Bot ID: ").strip()
        if not bot_id:
            print("Error: Bot ID cannot be empty.", file=sys.stderr)
            return 1

        secret = getpass.getpass("WeCom Smart Bot Secret (hidden): ").strip()
        if not secret:
            print("Error: Bot Secret cannot be empty.", file=sys.stderr)
            return 1

        raw_user = input(
            "Initial allowed WeCom userid (leave blank to configure later): "
        ).strip()

        default_ws_suggestion = existing_cfg.workspaces.get(
            existing_cfg.default_workspace,
            str(Path.cwd()),
        )
        raw_workspace = input(
            f"Default workspace path (default: {default_ws_suggestion}): "
        ).strip()
        workspace_path = raw_workspace or default_ws_suggestion
    except (EOFError, KeyboardInterrupt):
        print("\nSetup cancelled.", file=sys.stderr)
        return 1

    creds = BridgeCredentials(bot_id=bot_id, secret=secret)
    config = existing_cfg
    config.default_backend = backend
    if config.allowed_backends and backend not in config.allowed_backends:
        config.allowed_backends.append(backend)
    config.workspaces[config.default_workspace] = workspace_path
    if raw_user:
        initial_users = [u.strip() for u in raw_user.split(",") if u.strip()]
        config.allowed_userids = _dedupe_extend(config.allowed_userids, initial_users)

    try:
        creds_path = save_credentials(creds, home=home)
        cfg_path = save_config(config, home=home)
    except ValueError as exc:
        print(f"Validation error: {exc}", file=sys.stderr)
        return 1

    print("\nSetup complete (files saved with 0600 permissions):")
    print(f"  Credentials: {creds_path}")
    print(f"  Config:      {cfg_path}")
    print(f"  Backend:     {config.default_backend}")
    print(f"  Workspace:   {config.default_workspace} -> {config.workspaces[config.default_workspace]}")
    print(f"  Allowed users: {len(config.allowed_userids)}")
    print("\nNext steps:")
    print("  1. Run 'wecom-agent-bridge doctor' to verify your setup.")
    print("  2. Run 'wecom-agent-bridge start' to connect in the foreground.")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    home = get_bridge_home()
    checks: list[dict[str, Any]] = []

    def add_check(name: str, status: str, detail: str, **extra: Any) -> None:
        entry: dict[str, Any] = {"name": name, "status": status, "detail": detail}
        entry.update(extra)
        checks.append(entry)

    # 1. Python version >= 3.10
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 10):
        add_check("python_version", "ok", f"Python {py_ver} (>= 3.10)")
    else:
        add_check("python_version", "error", f"Python {py_ver} is below required 3.10")

    # 2. websockets import & version
    try:
        import websockets

        ws_ver = getattr(websockets, "__version__", "unknown")
        add_check("websockets", "ok", f"websockets {ws_ver}")
    except Exception as exc:
        add_check("websockets", "error", f"Failed to import websockets: {exc}")

    # 3. Config file exists, permissions, and validation
    cfg_path = get_config_path(home)
    loaded_config: BridgeConfig | None = None
    if not cfg_path.is_file():
        add_check("config_file", "error", f"Missing config file: {cfg_path}")
    else:
        try:
            mode = _file_mode_octal(cfg_path)
            loaded_config = load_config(home=home)
            if _is_mode_secure_0600(mode):
                add_check(
                    "config_file",
                    "ok",
                    f"Valid config at {cfg_path} (mode {oct(mode)})",
                )
            else:
                add_check(
                    "config_file",
                    "warning",
                    f"Config permissions {oct(mode)} are broader than 0600: {cfg_path}",
                )
        except Exception as exc:
            add_check("config_file", "error", f"Invalid config file ({cfg_path}): {exc}")

    # 4. Credentials file exists, permissions <= 0600, and valid
    creds_path = get_credentials_path(home)
    if not creds_path.is_file():
        add_check("credentials_file", "error", f"Missing credentials file: {creds_path}")
    else:
        try:
            mode = _file_mode_octal(creds_path)
            load_credentials(home=home)
            if _is_mode_secure_0600(mode):
                add_check(
                    "credentials_file",
                    "ok",
                    f"Valid credentials at {creds_path} (mode {oct(mode)})",
                )
            else:
                add_check(
                    "credentials_file",
                    "error",
                    f"Insecure credentials permissions {oct(mode)} (must be <= 0600): {creds_path}",
                )
        except Exception as exc:
            add_check(
                "credentials_file",
                "error",
                f"Invalid credentials file ({creds_path}): {exc}",
            )

    # 5. Detected backends & versions
    detected = detect_installed_adapters(loaded_config)
    installed = [item for item in detected if item["installed"]]
    if loaded_config is not None:
        default_name = loaded_config.default_backend
        default_item = next((i for i in detected if i["name"] == default_name), None)
        if default_item and default_item["installed"]:
            ver = default_item["version"] or default_item["binary_path"]
            add_check(
                "backends",
                "ok",
                f"Default backend '{default_name}' detected ({ver}); {len(installed)}/{len(detected)} total installed",
                installed_backends=[i["name"] for i in installed],
            )
        else:
            add_check(
                "backends",
                "warning",
                f"Default backend '{default_name}' binary not found on PATH ({len(installed)}/{len(detected)} backends installed)",
                installed_backends=[i["name"] for i in installed],
            )
    else:
        if installed:
            add_check(
                "backends",
                "ok",
                f"{len(installed)}/{len(detected)} backends detected: {', '.join(i['name'] for i in installed)}",
                installed_backends=[i["name"] for i in installed],
            )
        else:
            add_check(
                "backends",
                "warning",
                "No local agent CLI binaries detected on PATH",
                installed_backends=[],
            )

    # 6. Default workspace directory exists
    if loaded_config is not None:
        try:
            ws_dir = loaded_config.resolved_workspace_path()
            if ws_dir.is_dir():
                add_check(
                    "default_workspace",
                    "ok",
                    f"Workspace '{loaded_config.default_workspace}' exists: {ws_dir}",
                )
            else:
                add_check(
                    "default_workspace",
                    "error",
                    f"Default workspace directory does not exist: {ws_dir}",
                )
        except Exception as exc:
            add_check("default_workspace", "error", f"Workspace resolution failed: {exc}")
    else:
        add_check(
            "default_workspace",
            "warning",
            "Skipped workspace check because config is unavailable",
        )

    # 7. allowed_userids non-empty warning
    if loaded_config is not None:
        if loaded_config.allowed_userids:
            add_check(
                "allowed_userids",
                "ok",
                f"{len(loaded_config.allowed_userids)} authorized user(s) configured",
            )
        else:
            add_check(
                "allowed_userids",
                "warning",
                "allowed_userids is empty; bridge will deny all users until you run 'allow-user <userid>'",
            )
    else:
        add_check(
            "allowed_userids",
            "warning",
            "Skipped allowlist check because config is unavailable",
        )

    error_count = sum(1 for c in checks if c["status"] == "error")
    warning_count = sum(1 for c in checks if c["status"] == "warning")
    ok = error_count == 0

    payload = {
        "ok": ok,
        "errors": error_count,
        "warnings": warning_count,
        "checks": checks,
    }
    if args.json:
        _print_json(payload)
    else:
        print(f"WeCom Agent Bridge Doctor (home: {home})")
        for check in checks:
            tag = check["status"].upper()
            print(f"  [{tag:<7}] {check['name']}: {check['detail']}")
        print(f"\nSummary: {'OK' if ok else 'FAILED'} ({error_count} error(s), {warning_count} warning(s))")

    return 0 if ok else 1


def _cmd_backends(args: argparse.Namespace) -> int:
    home = get_bridge_home()
    config: BridgeConfig | None = None
    if get_config_path(home).is_file():
        try:
            config = load_config(home=home)
        except Exception:
            config = None

    items = detect_installed_adapters(config)
    if args.json:
        _print_json(items)
        return 0

    headers = ("NAME", "VENDOR", "INSTALLED", "STREAMING", "BINARY", "VERSION")
    rows = [
        (
            item["name"],
            item["vendor"],
            "yes" if item["installed"] else "no",
            "yes" if item["supports_streaming"] else "no",
            item["binary_path"] or "-",
            item["version"] or "-",
        )
        for item in items
    ]
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in rows))
        for i in range(len(headers))
    ]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    print(fmt.format(*("-" * w for w in widths)))
    for row in rows:
        print(fmt.format(*row))
    return 0


def _cmd_probe(args: argparse.Namespace) -> int:
    home = get_bridge_home()
    try:
        config = load_config(home=home)
        creds = load_credentials(home=home)
    except Exception as exc:
        print(f"Error loading config/credentials: {exc}", file=sys.stderr)
        return 1

    result = asyncio.run(
        run_coexistence_probe(
            config,
            creds,
            duration_sec=args.duration,
            concurrent_cmd=args.concurrent_cmd,
        )
    )
    if args.json:
        _print_json(result)
    else:
        print(f"Probe verdict: {result.get('verdict')} (ok={result.get('ok')})")
        print(f"Duration: {result.get('duration_seconds')}s")
        if result.get("error"):
            print(f"Error: {result['error']}")
        if result.get("errmsg"):
            print(f"Message: {result['errmsg']}")
    return 0 if result.get("ok") else 1


def _cmd_allow_user(args: argparse.Namespace) -> int:
    userid = args.userid.strip()
    if not userid:
        print("Error: userid cannot be empty.", file=sys.stderr)
        return 1

    home = get_bridge_home()
    try:
        config = _load_or_default_config(home)
        if userid not in config.allowed_userids:
            config.allowed_userids.append(userid)
        save_config(config, home=home)
    except Exception as exc:
        print(f"Error updating allowed users: {exc}", file=sys.stderr)
        return 1

    print(f"Authorized user '{userid}' (total allowed: {len(config.allowed_userids)}).")
    return 0


def _cmd_remove_user(args: argparse.Namespace) -> int:
    userid = args.userid.strip()
    home = get_bridge_home()
    if not get_config_path(home).is_file():
        print(f"User '{userid}' not found (no config file yet).", file=sys.stderr)
        return 1

    try:
        config = load_config(home=home)
    except Exception as exc:
        print(f"Error loading config: {exc}", file=sys.stderr)
        return 1

    if userid not in config.allowed_userids:
        print(f"User '{userid}' is not in allowed_userids.", file=sys.stderr)
        return 1

    config.allowed_userids = [u for u in config.allowed_userids if u != userid]
    save_config(config, home=home)
    print(f"Removed user '{userid}' (total allowed: {len(config.allowed_userids)}).")
    return 0


def _cmd_list_users(args: argparse.Namespace) -> int:
    home = get_bridge_home()
    users: list[str] = []
    if get_config_path(home).is_file():
        try:
            config = load_config(home=home)
            users = list(config.allowed_userids)
        except Exception as exc:
            print(f"Error loading config: {exc}", file=sys.stderr)
            return 1

    if args.json:
        _print_json({"allowed_userids": users})
        return 0

    if not users:
        print("No authorized users configured (fail-closed whitelist).")
        return 0

    print("Authorized users:")
    for uid in users:
        print(f"  - {uid}")
    return 0


def _cmd_configure(args: argparse.Namespace) -> int:
    home = get_bridge_home()
    try:
        config = _load_or_default_config(home)
    except Exception as exc:
        print(f"Error loading config: {exc}", file=sys.stderr)
        return 1

    if args.allow_group_chat and args.no_group_chat:
        print("Error: cannot specify both --allow-group-chat and --no-group-chat.", file=sys.stderr)
        return 1
    if args.require_mention and args.no_require_mention:
        print("Error: cannot specify both --require-mention and --no-require-mention.", file=sys.stderr)
        return 1

    if args.clear_allowed_backends:
        config.allowed_backends = []

    if args.allow_backend:
        additions = [name.strip().lower() for name in args.allow_backend]
        config.allowed_backends = _dedupe_extend(config.allowed_backends, additions)

    if args.backend is not None:
        backend_name = args.backend.strip().lower()
        config.default_backend = backend_name
        if config.allowed_backends and not args.allow_backend and backend_name not in config.allowed_backends:
            config.allowed_backends.append(backend_name)

    if args.model is not None:
        target_backend = (args.backend.strip().lower() if args.backend else config.default_backend)
        bcfg = config.backends.get(target_backend) or BackendConfig()
        bcfg.default_model = args.model.strip()
        config.backends[target_backend] = bcfg

    if args.add_workspace:
        for spec in args.add_workspace:
            if "=" not in spec:
                print(
                    f"Error: --add-workspace expects ALIAS=PATH, got {spec!r}.",
                    file=sys.stderr,
                )
                return 1
            alias, raw_path = spec.split("=", 1)
            alias = alias.strip()
            raw_path = raw_path.strip()
            config.workspaces[alias] = raw_path

    if args.remove_workspace:
        for alias in args.remove_workspace:
            if alias not in config.workspaces:
                print(f"Error: workspace alias {alias!r} not found.", file=sys.stderr)
                return 1
            del config.workspaces[alias]

    if args.default_workspace is not None:
        config.default_workspace = args.default_workspace.strip()

    if args.workspace is not None:
        config.workspaces[config.default_workspace] = args.workspace.strip()

    if args.default_mode is not None:
        config.default_mode = args.default_mode

    if args.confirmed_mode is not None:
        config.confirmed_mode = args.confirmed_mode

    if args.scope_prompt is not None:
        config.scope_prompt = args.scope_prompt

    if args.allow_group_chat:
        config.allow_group_chat = True
    elif args.no_group_chat:
        config.allow_group_chat = False

    if args.require_mention:
        config.require_mention_in_group = True
    elif args.no_require_mention:
        config.require_mention_in_group = False

    if args.mention_name:
        config.bot_mention_names = _dedupe_extend(
            config.bot_mention_names,
            list(args.mention_name),
        )

    if args.stream_flush_interval is not None:
        config.stream_flush_interval_sec = args.stream_flush_interval

    try:
        cfg_path = save_config(config, home=home)
    except ValueError as exc:
        print(f"Configuration validation error: {exc}", file=sys.stderr)
        return 1

    print(f"Configuration updated: {cfg_path}")
    return 0


async def _run_bridge_foreground(
    config: BridgeConfig,
    creds: BridgeCredentials,
    home: Path,
) -> int:
    gate = PolicyGate(
        config=config,
        state_path=get_state_path(home),
        model_resolver=resolve_model_for_backend,
    )
    client = WeComBridgeClient(
        config=config,
        credentials=creds,
        policy_gate=gate,
    )

    loop = asyncio.get_running_loop()
    installed_signals: list[int] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, client.request_stop)
            installed_signals.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
            pass

    try:
        return await client.run_forever()
    finally:
        for sig in installed_signals:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass


def _cmd_start(args: argparse.Namespace) -> int:
    home = get_bridge_home()
    try:
        config = load_config(home=home)
        creds = load_credentials(home=home)
    except Exception as exc:
        print(f"Error loading bridge config/credentials: {exc}", file=sys.stderr)
        return 1

    if args.backend:
        override_backend = args.backend.strip().lower()
        if override_backend not in REGISTERED_BACKENDS:
            print(
                f"Error: unknown backend {override_backend!r}. "
                f"Choose from {', '.join(REGISTERED_BACKENDS)}.",
                file=sys.stderr,
            )
            return 1
        if config.allowed_backends and override_backend not in config.allowed_backends:
            print(
                f"Error: backend {override_backend!r} is not in allowed_backends "
                f"({', '.join(config.allowed_backends)}).",
                file=sys.stderr,
            )
            return 1
        config.default_backend = override_backend

    if args.workspace:
        override_ws = args.workspace.strip()
        if override_ws not in config.workspaces:
            print(
                f"Error: unknown workspace alias {override_ws!r}. "
                f"Configured aliases: {', '.join(config.workspaces.keys())}.",
                file=sys.stderr,
            )
            return 1
        config.default_workspace = override_ws

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    try:
        return asyncio.run(_run_bridge_foreground(config, creds, home))
    except KeyboardInterrupt:
        return 0


def _count_state_users(state_path: Path) -> int:
    if not state_path.is_file():
        return 0
    try:
        with state_path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict) and isinstance(raw.get("users"), dict):
            return len(raw["users"])
    except Exception:
        return 0
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    home = get_bridge_home()
    cfg_path = get_config_path(home)
    creds_path = get_credentials_path(home)
    state_path = get_state_path(home)

    config: BridgeConfig | None = None
    config_error = ""
    if cfg_path.is_file():
        try:
            config = load_config(home=home)
        except Exception as exc:
            config_error = str(exc)

    default_backend_info: dict[str, Any] = {}
    config_summary: dict[str, Any] | None = None
    if config is not None:
        detected = detect_installed_adapters(config)
        match = next(
            (item for item in detected if item["name"] == config.default_backend),
            None,
        )
        if match is not None:
            default_backend_info = {
                "name": match["name"],
                "display_name": match["display_name"],
                "installed": match["installed"],
                "binary_path": match["binary_path"],
                "version": match["version"],
            }
        config_summary = {
            "ws_url": config.ws_url,
            "default_backend": config.default_backend,
            "allowed_backends": list(config.allowed_backends),
            "default_workspace": config.default_workspace,
            "workspaces": dict(config.workspaces),
            "allowed_userids_count": len(config.allowed_userids),
            "allow_group_chat": config.allow_group_chat,
            "require_mention_in_group": config.require_mention_in_group,
            "default_mode": config.default_mode,
            "confirmed_mode": config.confirmed_mode,
            "stream_flush_interval_sec": config.stream_flush_interval_sec,
        }

    svc_status = service_status()
    session_users = _count_state_users(state_path)

    payload: dict[str, Any] = {
        "version": __version__,
        "home": str(home),
        "config_exists": cfg_path.is_file(),
        "credentials_exists": creds_path.is_file(),
        "config_error": config_error,
        "config": config_summary,
        "default_backend_detected": default_backend_info,
        "session_users_count": session_users,
        "service": svc_status,
    }

    if args.json:
        _print_json(payload)
        return 0

    print(f"WeCom Agent Bridge v{__version__}")
    print(f"  Home:        {home}")
    print(f"  Config:      {'present' if payload['config_exists'] else 'missing'}")
    print(f"  Credentials: {'present' if payload['credentials_exists'] else 'missing'}")
    if config_error:
        print(f"  Config err:  {config_error}")
    if config_summary is not None:
        backend_status = (
            f"installed ({default_backend_info.get('version') or default_backend_info.get('binary_path')})"
            if default_backend_info.get("installed")
            else "not found"
        )
        print(f"  Backend:     {config_summary['default_backend']} [{backend_status}]")
        print(f"  Workspace:   {config_summary['default_workspace']} ({config_summary['workspaces'].get(config_summary['default_workspace'], '')})")
        print(f"  Modes:       default={config_summary['default_mode']}, confirmed={config_summary['confirmed_mode']}")
        print(f"  Allowlist:   {config_summary['allowed_userids_count']} user(s)")
        print(f"  Group chat:  {'enabled' if config_summary['allow_group_chat'] else 'disabled'}")
    print(f"  Sessions:    {session_users} user(s)")
    print(
        f"  Service:     {svc_status.get('manager')} — "
        f"installed={svc_status.get('installed')}, running={svc_status.get('running')} "
        f"({svc_status.get('detail')})"
    )
    return 0


def _cmd_service(args: argparse.Namespace) -> int:
    action = args.service_action
    home = get_bridge_home()

    if action == "status":
        status = service_status()
        if args.json:
            _print_json(status)
        else:
            print(f"Service manager: {status['manager']} ({status['platform']})")
            print(f"  Supported: {status['supported']}")
            if status.get("label"):
                print(f"  Label:     {status['label']}")
            if status.get("path"):
                print(f"  Unit path: {status['path']}")
            print(f"  Installed: {status['installed']}")
            print(f"  Running:   {status['running']}")
            if status.get("pid"):
                print(f"  PID:       {status['pid']}")
            print(f"  Detail:    {status['detail']}")
        return 0

    try:
        if action == "install":
            res = install_service(home=home)
            print(
                f"Installed {res['manager']} service '{res['label']}' at {res['path']}."
            )
            return 0
        if action == "uninstall":
            res = uninstall_service()
            print(
                f"Uninstalled {res['manager']} service '{res['label']}' (removed={res['removed']})."
            )
            return 0
    except ServiceError as exc:
        print(f"Service error: {exc}", file=sys.stderr)
        return 1

    print(f"Unknown service action: {action}", file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wecom-agent-bridge",
        description="Security-first local WebSocket bridge from WeCom Smart Bots to AI coding agents.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = subparsers.add_parser("init", help="Interactive setup wizard.")
    p_init.set_defaults(func=_cmd_init)

    # doctor
    p_doctor = subparsers.add_parser("doctor", help="Run configuration and environment health checks.")
    p_doctor.add_argument("--json", action="store_true", help="Output checks as JSON.")
    p_doctor.set_defaults(func=_cmd_doctor)

    # backends
    p_backends = subparsers.add_parser("backends", help="List supported local agent backends and detection status.")
    p_backends.add_argument("--json", action="store_true", help="Output backend table as JSON.")
    p_backends.set_defaults(func=_cmd_backends)

    # probe
    p_probe = subparsers.add_parser("probe", help="Run WeCom WebSocket coexistence probe.")
    p_probe.add_argument(
        "--duration",
        type=float,
        default=10.0,
        help="Observation duration in seconds (default: 10).",
    )
    p_probe.add_argument(
        "--concurrent-cmd",
        nargs="+",
        default=None,
        metavar="CMD",
        help="Optional command to execute concurrently while connected.",
    )
    p_probe.add_argument("--json", action="store_true", help="Output probe result as JSON.")
    p_probe.set_defaults(func=_cmd_probe)

    # allow-user / remove-user / list-users
    p_allow = subparsers.add_parser("allow-user", help="Add a WeCom userid to the allowlist.")
    p_allow.add_argument("userid", help="WeCom userid to authorize.")
    p_allow.set_defaults(func=_cmd_allow_user)

    p_remove = subparsers.add_parser("remove-user", help="Remove a WeCom userid from the allowlist.")
    p_remove.add_argument("userid", help="WeCom userid to remove.")
    p_remove.set_defaults(func=_cmd_remove_user)

    p_list_users = subparsers.add_parser("list-users", help="List authorized WeCom userids.")
    p_list_users.add_argument("--json", action="store_true", help="Output user list as JSON.")
    p_list_users.set_defaults(func=_cmd_list_users)

    # configure
    p_cfg = subparsers.add_parser("configure", help="Update bridge configuration flags.")
    p_cfg.add_argument("--backend", help="Set default_backend.")
    p_cfg.add_argument(
        "--allow-backend",
        action="append",
        help="Add a backend to allowed_backends (repeatable).",
    )
    p_cfg.add_argument(
        "--clear-allowed-backends",
        action="store_true",
        help="Clear allowed_backends (allows all registered backends).",
    )
    p_cfg.add_argument(
        "--model",
        help="Set default_model for --backend or active default_backend.",
    )
    p_cfg.add_argument(
        "--workspace",
        help="Set filesystem path of the active default workspace.",
    )
    p_cfg.add_argument(
        "--default-workspace",
        help="Set default_workspace alias.",
    )
    p_cfg.add_argument(
        "--add-workspace",
        action="append",
        metavar="ALIAS=PATH",
        help="Register or update a workspace alias (repeatable).",
    )
    p_cfg.add_argument(
        "--remove-workspace",
        action="append",
        metavar="ALIAS",
        help="Remove a registered workspace alias (repeatable).",
    )
    p_cfg.add_argument(
        "--default-mode",
        choices=sorted(VALID_MODES),
        help="Set default execution mode for normal prompts.",
    )
    p_cfg.add_argument(
        "--confirmed-mode",
        choices=sorted(VALID_MODES),
        help="Set execution mode for /exec -> /confirm tasks.",
    )
    p_cfg.add_argument(
        "--scope-prompt",
        help="Set optional system/scope instruction prepended to prompts.",
    )
    p_cfg.add_argument(
        "--allow-group-chat",
        action="store_true",
        help="Enable responses in group chats.",
    )
    p_cfg.add_argument(
        "--no-group-chat",
        action="store_true",
        help="Disable responses in group chats.",
    )
    p_cfg.add_argument(
        "--require-mention",
        action="store_true",
        help="Require @mention in group chats.",
    )
    p_cfg.add_argument(
        "--no-require-mention",
        action="store_true",
        help="Do not require @mention in group chats.",
    )
    p_cfg.add_argument(
        "--mention-name",
        action="append",
        help="Add a bot @mention display name (repeatable).",
    )
    p_cfg.add_argument(
        "--stream-flush-interval",
        type=float,
        help="Set stream_flush_interval_sec (seconds).",
    )
    p_cfg.set_defaults(func=_cmd_configure)

    # start
    p_start = subparsers.add_parser("start", help="Run the WeCom bridge in the foreground.")
    p_start.add_argument("--backend", help="Temporarily override default_backend for this run.")
    p_start.add_argument("--workspace", help="Temporarily override default_workspace alias for this run.")
    p_start.set_defaults(func=_cmd_start)

    # status
    p_status = subparsers.add_parser("status", help="Show non-secret bridge and service status.")
    p_status.add_argument("--json", action="store_true", help="Output status as JSON.")
    p_status.set_defaults(func=_cmd_status)

    # service
    p_service = subparsers.add_parser("service", help="Manage user-level background daemon.")
    p_service.add_argument(
        "service_action",
        choices=("install", "uninstall", "status"),
        help="Daemon action to perform.",
    )
    p_service.add_argument(
        "--json",
        action="store_true",
        help="Output service status as JSON (for 'service status').",
    )
    p_service.set_defaults(func=_cmd_service)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
