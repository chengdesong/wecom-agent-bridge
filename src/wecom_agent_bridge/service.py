from __future__ import annotations

import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any

from wecom_agent_bridge.config import get_bridge_home, get_logs_dir

LAUNCHD_LABEL = "com.wecom-agent-bridge.daemon"
SYSTEMD_UNIT_NAME = "wecom-agent-bridge.service"


class ServiceError(RuntimeError):
    """Base error raised when managing the background bridge service fails."""


class UnsupportedPlatformError(ServiceError):
    """Raised when the current operating system is not supported for daemon management."""


def _default_standard_path_dirs() -> tuple[str, ...]:
    local_bin = str(Path.home() / ".local" / "bin")
    return (
        "/opt/homebrew/bin",
        "/usr/local/bin",
        local_bin,
        "/usr/bin",
        "/bin",
    )


def build_service_path_env(path_env: str | None = None) -> str:
    """Merge the provided or current PATH with standard CLI binary directories."""
    raw_path = os.environ.get("PATH", "") if path_env is None else path_env
    entries: list[str] = []
    seen: set[str] = set()

    for segment in raw_path.split(os.pathsep):
        cleaned = segment.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            entries.append(cleaned)

    for std_dir in _default_standard_path_dirs():
        if std_dir and std_dir not in seen:
            seen.add(std_dir)
            entries.append(std_dir)

    return os.pathsep.join(entries)


def _resolve_bridge_args(
    executable: str,
    bridge_args: list[str] | tuple[str, ...] | None,
) -> list[str]:
    if bridge_args is not None:
        return [str(arg) for arg in bridge_args]
    exe_name = Path(executable).name.lower()
    if exe_name.startswith("python"):
        return ["-m", "wecom_agent_bridge.cli", "start"]
    return ["start"]


def _resolve_default_executable() -> tuple[str, list[str]]:
    cli_bin = shutil.which("wecom-agent-bridge")
    if cli_bin:
        return cli_bin, ["start"]
    return sys.executable, ["-m", "wecom_agent_bridge.cli", "start"]


def get_launchd_plist_path() -> Path:
    """Return the macOS LaunchAgent plist path for the current user."""
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def get_systemd_unit_path() -> Path:
    """Return the Linux systemd user unit path for the current user."""
    return Path.home() / ".config" / "systemd" / "user" / SYSTEMD_UNIT_NAME


def build_launchd_plist(
    home: Path | str,
    executable: str,
    bridge_args: list[str] | tuple[str, ...] | None = None,
    path_env: str | None = None,
) -> dict[str, Any]:
    """Build a macOS launchd LaunchAgent plist dictionary."""
    home_path = Path(home).expanduser().resolve()
    logs_dir = get_logs_dir(home_path)
    args = _resolve_bridge_args(executable, bridge_args)
    merged_path = build_service_path_env(path_env)

    return {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [str(executable), *args],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "WorkingDirectory": str(home_path),
        "StandardOutPath": str(logs_dir / "bridge.out.log"),
        "StandardErrorPath": str(logs_dir / "bridge.err.log"),
        "EnvironmentVariables": {
            "PATH": merged_path,
            "WECOM_AGENT_BRIDGE_HOME": str(home_path),
            "PYTHONUNBUFFERED": "1",
        },
    }


def _systemd_escape_env_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def build_systemd_unit(
    home: Path | str,
    executable: str,
    bridge_args: list[str] | tuple[str, ...] | None = None,
    path_env: str | None = None,
) -> str:
    """Build a Linux systemd --user service unit file string."""
    home_path = Path(home).expanduser().resolve()
    args = _resolve_bridge_args(executable, bridge_args)
    merged_path = build_service_path_env(path_env)

    exec_start = shlex.join([str(executable), *args])
    env_path = _systemd_escape_env_value(merged_path)
    env_home = _systemd_escape_env_value(str(home_path))

    lines = [
        "[Unit]",
        "Description=WeCom Agent Bridge Daemon",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={home_path}",
        f"ExecStart={exec_start}",
        "Restart=on-failure",
        "RestartSec=5",
        f'Environment="PATH={env_path}"',
        f'Environment="WECOM_AGENT_BRIDGE_HOME={env_home}"',
        'Environment="PYTHONUNBUFFERED=1"',
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def _atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    target = Path(path)
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(parent),
    )
    tmp_path = Path(tmp_name)
    fd_closed = False
    try:
        with os.fdopen(fd, "wb") as fh:
            fd_closed = True
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except Exception:
        if not fd_closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _run_cmd(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ServiceError(f"Required command not found: {cmd[0]}") from exc
    except OSError as exc:
        raise ServiceError(f"Failed executing {' '.join(cmd)}: {exc}") from exc


def _ensure_logs_dir(home: Path) -> Path:
    logs_dir = get_logs_dir(home)
    logs_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(logs_dir, 0o700)
    except OSError:
        pass
    return logs_dir


def _install_launchd(home: Path) -> dict[str, Any]:
    _ensure_logs_dir(home)
    executable, bridge_args = _resolve_default_executable()
    plist_data = build_launchd_plist(home, executable, bridge_args=bridge_args)
    plist_path = get_launchd_plist_path()
    _atomic_write_bytes(plist_path, plistlib.dumps(plist_data), mode=0o600)

    uid = os.getuid()
    domain = f"gui/{uid}"
    service_target = f"{domain}/{LAUNCHD_LABEL}"

    # Unload any prior instance cleanly before bootstrapping the updated plist.
    _run_cmd(["launchctl", "bootout", domain, str(plist_path)])

    boot = _run_cmd(["launchctl", "bootstrap", domain, str(plist_path)])
    if boot.returncode != 0:
        fallback = _run_cmd(["launchctl", "load", "-w", str(plist_path)])
        if fallback.returncode != 0:
            detail = (boot.stderr or boot.stdout or fallback.stderr or fallback.stdout).strip()
            raise ServiceError(f"launchctl bootstrap failed: {detail}")

    _run_cmd(["launchctl", "kickstart", "-k", service_target])
    return {
        "platform": "darwin",
        "manager": "launchd",
        "label": LAUNCHD_LABEL,
        "path": str(plist_path),
        "installed": True,
    }


def _uninstall_launchd() -> dict[str, Any]:
    plist_path = get_launchd_plist_path()
    uid = os.getuid()
    domain = f"gui/{uid}"

    if shutil.which("launchctl"):
        _run_cmd(["launchctl", "bootout", domain, str(plist_path)])

    removed = False
    if plist_path.exists():
        plist_path.unlink()
        removed = True

    return {
        "platform": "darwin",
        "manager": "launchd",
        "label": LAUNCHD_LABEL,
        "path": str(plist_path),
        "removed": removed,
    }


def _status_launchd() -> dict[str, Any]:
    plist_path = get_launchd_plist_path()
    installed = plist_path.is_file()
    running = False
    pid: int | None = None
    detail = "not installed"

    if installed and shutil.which("launchctl"):
        uid = os.getuid()
        service_target = f"gui/{uid}/{LAUNCHD_LABEL}"
        proc = _run_cmd(["launchctl", "print", service_target])
        if proc.returncode == 0:
            out = proc.stdout
            pid_match = re.search(r"\bpid\s*=\s*(\d+)", out)
            if pid_match:
                pid = int(pid_match.group(1))
            if re.search(r"\bstate\s*=\s*running\b", out) or (pid is not None and pid > 0):
                running = True
                detail = "running"
            else:
                detail = "loaded (not running)"
        else:
            detail = "installed (not loaded)"
    elif installed:
        detail = "installed (launchctl unavailable)"

    return {
        "platform": "darwin",
        "manager": "launchd",
        "supported": True,
        "label": LAUNCHD_LABEL,
        "path": str(plist_path),
        "installed": installed,
        "running": running,
        "pid": pid,
        "detail": detail,
    }


def _install_systemd(home: Path) -> dict[str, Any]:
    _ensure_logs_dir(home)
    executable, bridge_args = _resolve_default_executable()
    unit_text = build_systemd_unit(home, executable, bridge_args=bridge_args)
    unit_path = get_systemd_unit_path()
    _atomic_write_bytes(unit_path, unit_text.encode("utf-8"), mode=0o600)

    reload_proc = _run_cmd(["systemctl", "--user", "daemon-reload"])
    if reload_proc.returncode != 0:
        detail = (reload_proc.stderr or reload_proc.stdout).strip()
        raise ServiceError(f"systemctl --user daemon-reload failed: {detail}")

    enable_proc = _run_cmd(["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT_NAME])
    if enable_proc.returncode != 0:
        detail = (enable_proc.stderr or enable_proc.stdout).strip()
        raise ServiceError(f"systemctl --user enable --now failed: {detail}")

    return {
        "platform": "linux",
        "manager": "systemd",
        "label": SYSTEMD_UNIT_NAME,
        "path": str(unit_path),
        "installed": True,
    }


def _uninstall_systemd() -> dict[str, Any]:
    unit_path = get_systemd_unit_path()
    if shutil.which("systemctl"):
        _run_cmd(["systemctl", "--user", "disable", "--now", SYSTEMD_UNIT_NAME])

    removed = False
    if unit_path.exists():
        unit_path.unlink()
        removed = True

    if shutil.which("systemctl"):
        _run_cmd(["systemctl", "--user", "daemon-reload"])

    return {
        "platform": "linux",
        "manager": "systemd",
        "label": SYSTEMD_UNIT_NAME,
        "path": str(unit_path),
        "removed": removed,
    }


def _status_systemd() -> dict[str, Any]:
    unit_path = get_systemd_unit_path()
    installed = unit_path.is_file()
    running = False
    pid: int | None = None
    detail = "not installed"

    if installed and shutil.which("systemctl"):
        active_proc = _run_cmd(["systemctl", "--user", "is-active", SYSTEMD_UNIT_NAME])
        state_str = (active_proc.stdout or active_proc.stderr).strip() or "unknown"
        running = active_proc.returncode == 0 and state_str == "active"
        detail = state_str

        pid_proc = _run_cmd(
            ["systemctl", "--user", "show", "-p", "MainPID", "--value", SYSTEMD_UNIT_NAME]
        )
        if pid_proc.returncode == 0:
            raw_pid = pid_proc.stdout.strip()
            if raw_pid.isdigit() and int(raw_pid) > 0:
                pid = int(raw_pid)
    elif installed:
        detail = "installed (systemctl unavailable)"

    return {
        "platform": "linux",
        "manager": "systemd",
        "supported": True,
        "label": SYSTEMD_UNIT_NAME,
        "path": str(unit_path),
        "installed": installed,
        "running": running,
        "pid": pid,
        "detail": detail,
    }


def install_service(home: Path | None = None) -> dict[str, Any]:
    """Install and start the user-level background bridge daemon."""
    bridge_home = (home if home is not None else get_bridge_home()).expanduser().resolve()
    if sys.platform == "darwin":
        return _install_launchd(bridge_home)
    if sys.platform.startswith("linux"):
        return _install_systemd(bridge_home)
    raise UnsupportedPlatformError(
        f"Background service management is not supported on platform {sys.platform!r}. "
        "Run 'wecom-agent-bridge start' in the foreground instead."
    )


def uninstall_service() -> dict[str, Any]:
    """Stop and remove the user-level background bridge daemon."""
    if sys.platform == "darwin":
        return _uninstall_launchd()
    if sys.platform.startswith("linux"):
        return _uninstall_systemd()
    raise UnsupportedPlatformError(
        f"Background service management is not supported on platform {sys.platform!r}."
    )


def service_status() -> dict[str, Any]:
    """Return a structured status dictionary for the user-level bridge daemon."""
    if sys.platform == "darwin":
        return _status_launchd()
    if sys.platform.startswith("linux"):
        return _status_systemd()
    return {
        "platform": sys.platform,
        "manager": "unsupported",
        "supported": False,
        "label": "",
        "path": "",
        "installed": False,
        "running": False,
        "pid": None,
        "detail": f"Background service management is not supported on {sys.platform!r}.",
    }
