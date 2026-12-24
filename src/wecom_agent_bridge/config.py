from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

VALID_MODES: frozenset[str] = frozenset({"readonly", "edit"})
REGISTERED_BACKENDS: tuple[str, ...] = (
    "claude",
    "codex",
    "gemini",
    "opencode",
    "agy",
    "custom",
)
WORKSPACE_ALIAS_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
PERMISSION_RULE_RE = re.compile(r"^[a-z_]+\(.+\)$")

_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_SCRUB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (_PEM_PRIVATE_KEY_RE, "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_])aib(?!ot_)[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    (re.compile(r"\bscode=[A-Za-z0-9_-]+"), "scode=[REDACTED]"),
    (
        re.compile(r"\bextra_identity_context=[^\s&\"']+"),
        "extra_identity_context=[REDACTED]",
    ),
    (re.compile(r"(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{30,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{30,}"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9_-])xoxb-[0-9A-Za-z-]{16,}"), "[REDACTED]"),
)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def get_bridge_home() -> Path:
    """Return the bridge home directory, respecting WECOM_AGENT_BRIDGE_HOME."""
    env_home = os.environ.get("WECOM_AGENT_BRIDGE_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".wecom-agent-bridge"


def get_credentials_path(home: Path | None = None) -> Path:
    """Return the path to credentials.json."""
    return (home if home is not None else get_bridge_home()) / "credentials.json"


def get_config_path(home: Path | None = None) -> Path:
    """Return the path to config.json."""
    return (home if home is not None else get_bridge_home()) / "config.json"


def get_state_path(home: Path | None = None) -> Path:
    """Return the path to state.json."""
    return (home if home is not None else get_bridge_home()) / "state.json"


def get_logs_dir(home: Path | None = None) -> Path:
    """Return the path to the logs directory."""
    return (home if home is not None else get_bridge_home()) / "logs"


def atomic_write_json(path: Path, data: dict[str, Any], mode: int = 0o600) -> None:
    """Atomically write JSON data to path with secure permissions."""
    target = Path(path)
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(parent),
    )
    tmp_path = Path(tmp_name)
    fd_closed = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd_closed = True
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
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


@dataclass(slots=True)
class BridgeCredentials:
    """WeCom Smart Bot credentials."""

    bot_id: str
    secret: str

    def validate(self) -> None:
        if not isinstance(self.bot_id, str) or not self.bot_id.strip():
            raise ValueError("bot_id must be a non-empty string")
        if not isinstance(self.secret, str) or not self.secret.strip():
            raise ValueError("secret must be a non-empty string")

    def to_dict(self) -> dict[str, str]:
        return {
            "bot_id": self.bot_id,
            "secret": self.secret,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BridgeCredentials:
        if not isinstance(data, dict):
            raise ValueError("credentials payload must be a JSON object")
        return cls(
            bot_id=data.get("bot_id", ""),
            secret=data.get("secret", ""),
        )


@dataclass(slots=True)
class BackendConfig:
    """Per-backend CLI configuration."""

    binary: str = ""
    default_model: str = ""
    extra_args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    readonly_args: list[str] = field(default_factory=list)
    edit_args: list[str] = field(default_factory=list)
    allow_permissions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "binary": self.binary,
            "default_model": self.default_model,
            "extra_args": list(self.extra_args),
            "env": dict(self.env),
            "readonly_args": list(self.readonly_args),
            "edit_args": list(self.edit_args),
            "allow_permissions": list(self.allow_permissions),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BackendConfig:
        if not isinstance(data, dict):
            raise ValueError("backend config must be a JSON object")
        return cls(
            binary=data.get("binary", ""),
            default_model=data.get("default_model", ""),
            extra_args=list(data.get("extra_args", []))
            if isinstance(data.get("extra_args", []), list)
            else data["extra_args"],
            env=dict(data.get("env", {}))
            if isinstance(data.get("env", {}), dict)
            else data["env"],
            readonly_args=list(data.get("readonly_args", []))
            if isinstance(data.get("readonly_args", []), list)
            else data["readonly_args"],
            edit_args=list(data.get("edit_args", []))
            if isinstance(data.get("edit_args", []), list)
            else data["edit_args"],
            allow_permissions=list(data.get("allow_permissions", []))
            if isinstance(data.get("allow_permissions", []), list)
            else data["allow_permissions"],
        )

    def validate(self, backend_name: str) -> None:
        if not isinstance(self.binary, str):
            raise ValueError(f"backends.{backend_name}.binary must be a string")
        if not isinstance(self.default_model, str):
            raise ValueError(f"backends.{backend_name}.default_model must be a string")

        for field_name in ("extra_args", "readonly_args", "edit_args", "allow_permissions"):
            val = getattr(self, field_name)
            if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
                raise ValueError(
                    f"backends.{backend_name}.{field_name} must be a list of strings"
                )

        if not isinstance(self.env, dict):
            raise ValueError(f"backends.{backend_name}.env must be a dict of string pairs")
        for key, value in self.env.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError(
                    f"backends.{backend_name}.env keys must be non-empty strings"
                )
            if not isinstance(value, str):
                raise ValueError(
                    f"backends.{backend_name}.env[{key!r}] must be a string"
                )

        for rule in self.allow_permissions:
            if not PERMISSION_RULE_RE.match(rule):
                raise ValueError(
                    f"backends.{backend_name}.allow_permissions contains invalid rule: {rule!r}"
                )


@dataclass(slots=True)
class BridgeConfig:
    """Top-level bridge configuration."""

    ws_url: str = "wss://openws.work.weixin.qq.com"
    default_backend: str = "claude"
    allowed_backends: list[str] = field(default_factory=list)
    workspaces: dict[str, str] = field(default_factory=lambda: {"default": "~"})
    default_workspace: str = "default"
    allowed_userids: list[str] = field(default_factory=list)
    allow_group_chat: bool = False
    require_mention_in_group: bool = True
    bot_mention_names: list[str] = field(default_factory=list)
    default_mode: str = "readonly"
    confirmed_mode: str = "edit"
    scope_prompt: str = ""
    heartbeat_interval_sec: int = 30
    stream_flush_interval_sec: float = 1.5
    stream_progress_interval_sec: int = 15
    agent_timeout_sec: int = 300
    confirm_ttl_sec: int = 300
    backends: dict[str, BackendConfig] = field(default_factory=dict)

    def validate(self) -> None:
        if not isinstance(self.ws_url, str) or not (
            self.ws_url.startswith("wss://") or self.ws_url.startswith("ws://")
        ):
            raise ValueError("ws_url must start with wss:// or ws://")

        if self.default_backend not in REGISTERED_BACKENDS:
            raise ValueError(
                f"default_backend must be one of {REGISTERED_BACKENDS}, got {self.default_backend!r}"
            )

        if not isinstance(self.allowed_backends, list) or not all(
            isinstance(item, str) for item in self.allowed_backends
        ):
            raise ValueError("allowed_backends must be a list of strings")

        for name in self.allowed_backends:
            if name not in REGISTERED_BACKENDS:
                raise ValueError(
                    f"allowed_backends contains unregistered backend: {name!r}"
                )

        if self.allowed_backends and self.default_backend not in self.allowed_backends:
            raise ValueError(
                f"default_backend {self.default_backend!r} must be listed in allowed_backends"
            )

        if not isinstance(self.workspaces, dict) or not self.workspaces:
            raise ValueError("workspaces must be a non-empty dict")

        for alias, raw_path in self.workspaces.items():
            if not isinstance(alias, str) or not WORKSPACE_ALIAS_RE.match(alias):
                raise ValueError(
                    f"workspace alias {alias!r} must match {WORKSPACE_ALIAS_RE.pattern}"
                )
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise ValueError(
                    f"workspace path for alias {alias!r} must be a non-empty string"
                )

        if self.default_workspace not in self.workspaces:
            raise ValueError(
                f"default_workspace {self.default_workspace!r} must exist in workspaces"
            )

        if not isinstance(self.allowed_userids, list) or not all(
            isinstance(uid, str) and bool(uid.strip()) for uid in self.allowed_userids
        ):
            raise ValueError("allowed_userids must be a list of non-empty strings")

        if not isinstance(self.allow_group_chat, bool):
            raise ValueError("allow_group_chat must be a boolean")
        if not isinstance(self.require_mention_in_group, bool):
            raise ValueError("require_mention_in_group must be a boolean")

        if not isinstance(self.bot_mention_names, list) or not all(
            isinstance(name, str) for name in self.bot_mention_names
        ):
            raise ValueError("bot_mention_names must be a list of strings")

        if self.default_mode not in VALID_MODES:
            raise ValueError(
                f"default_mode must be one of {sorted(VALID_MODES)}, got {self.default_mode!r}"
            )
        if self.confirmed_mode not in VALID_MODES:
            raise ValueError(
                f"confirmed_mode must be one of {sorted(VALID_MODES)}, got {self.confirmed_mode!r}"
            )
        if not isinstance(self.scope_prompt, str):
            raise ValueError("scope_prompt must be a string")

        if not _is_int(self.heartbeat_interval_sec) or self.heartbeat_interval_sec < 1:
            raise ValueError("heartbeat_interval_sec must be an integer >= 1")
        if not _is_number(self.stream_flush_interval_sec) or self.stream_flush_interval_sec <= 0:
            raise ValueError("stream_flush_interval_sec must be > 0")
        if (
            not _is_int(self.stream_progress_interval_sec)
            or self.stream_progress_interval_sec < 1
        ):
            raise ValueError("stream_progress_interval_sec must be an integer >= 1")
        if not _is_int(self.agent_timeout_sec) or self.agent_timeout_sec < 1:
            raise ValueError("agent_timeout_sec must be an integer >= 1")
        if not _is_int(self.confirm_ttl_sec) or self.confirm_ttl_sec < 1:
            raise ValueError("confirm_ttl_sec must be an integer >= 1")

        if not isinstance(self.backends, dict):
            raise ValueError("backends must be a dict")
        for backend_name, backend_cfg in self.backends.items():
            if backend_name not in REGISTERED_BACKENDS:
                raise ValueError(
                    f"backends contains unregistered backend: {backend_name!r}"
                )
            if not isinstance(backend_cfg, BackendConfig):
                raise ValueError(
                    f"backends.{backend_name} must be a BackendConfig instance"
                )
            backend_cfg.validate(backend_name)

    def resolved_workspace_path(self, alias: str | None = None) -> Path:
        target = self.default_workspace if alias is None else alias
        if target not in self.workspaces:
            raise ValueError(f"Unknown workspace alias: {target!r}")
        return Path(self.workspaces[target]).expanduser().resolve()

    def effective_allowed_backends(self) -> list[str]:
        if self.allowed_backends:
            return list(self.allowed_backends)
        return list(REGISTERED_BACKENDS)

    def get_backend_config(self, name: str) -> BackendConfig:
        return self.backends.get(name) or BackendConfig()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ws_url": self.ws_url,
            "default_backend": self.default_backend,
            "allowed_backends": list(self.allowed_backends),
            "workspaces": dict(self.workspaces),
            "default_workspace": self.default_workspace,
            "allowed_userids": list(self.allowed_userids),
            "allow_group_chat": self.allow_group_chat,
            "require_mention_in_group": self.require_mention_in_group,
            "bot_mention_names": list(self.bot_mention_names),
            "default_mode": self.default_mode,
            "confirmed_mode": self.confirmed_mode,
            "scope_prompt": self.scope_prompt,
            "heartbeat_interval_sec": self.heartbeat_interval_sec,
            "stream_flush_interval_sec": self.stream_flush_interval_sec,
            "stream_progress_interval_sec": self.stream_progress_interval_sec,
            "agent_timeout_sec": self.agent_timeout_sec,
            "confirm_ttl_sec": self.confirm_ttl_sec,
            "backends": {
                name: cfg.to_dict() for name, cfg in self.backends.items()
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BridgeConfig:
        if not isinstance(data, dict):
            raise ValueError("config payload must be a JSON object")

        raw_backends = data.get("backends", {})
        parsed_backends: dict[str, BackendConfig] | Any
        if isinstance(raw_backends, dict):
            parsed_backends = {}
            for name, raw_cfg in raw_backends.items():
                if isinstance(raw_cfg, BackendConfig):
                    parsed_backends[name] = raw_cfg
                else:
                    parsed_backends[name] = BackendConfig.from_dict(raw_cfg)
        else:
            parsed_backends = raw_backends

        raw_workspaces = data.get("workspaces", {"default": "~"})
        workspaces = (
            dict(raw_workspaces) if isinstance(raw_workspaces, dict) else raw_workspaces
        )

        return cls(
            ws_url=data.get("ws_url", "wss://openws.work.weixin.qq.com"),
            default_backend=data.get("default_backend", "claude"),
            allowed_backends=list(data.get("allowed_backends", []))
            if isinstance(data.get("allowed_backends", []), list)
            else data["allowed_backends"],
            workspaces=workspaces,
            default_workspace=data.get("default_workspace", "default"),
            allowed_userids=list(data.get("allowed_userids", []))
            if isinstance(data.get("allowed_userids", []), list)
            else data["allowed_userids"],
            allow_group_chat=data.get("allow_group_chat", False),
            require_mention_in_group=data.get("require_mention_in_group", True),
            bot_mention_names=list(data.get("bot_mention_names", []))
            if isinstance(data.get("bot_mention_names", []), list)
            else data["bot_mention_names"],
            default_mode=data.get("default_mode", "readonly"),
            confirmed_mode=data.get("confirmed_mode", "edit"),
            scope_prompt=data.get("scope_prompt", ""),
            heartbeat_interval_sec=data.get("heartbeat_interval_sec", 30),
            stream_flush_interval_sec=data.get("stream_flush_interval_sec", 1.5),
            stream_progress_interval_sec=data.get("stream_progress_interval_sec", 15),
            agent_timeout_sec=data.get("agent_timeout_sec", 300),
            confirm_ttl_sec=data.get("confirm_ttl_sec", 300),
            backends=parsed_backends,
        )


def save_credentials(
    credentials: BridgeCredentials,
    path: Path | None = None,
    *,
    home: Path | None = None,
) -> Path:
    """Validate and atomically save credentials with 0600 permissions."""
    credentials.validate()
    target = path if path is not None else get_credentials_path(home)
    atomic_write_json(target, credentials.to_dict(), mode=0o600)
    return target


def load_credentials(
    path: Path | None = None,
    *,
    home: Path | None = None,
) -> BridgeCredentials:
    """Load and validate credentials from disk."""
    target = path if path is not None else get_credentials_path(home)
    with Path(target).open("r", encoding="utf-8") as fh:
        raw = json.load(fh)
    creds = BridgeCredentials.from_dict(raw)
    creds.validate()
    return creds


def save_config(
    config: BridgeConfig,
    path: Path | None = None,
    *,
    home: Path | None = None,
) -> Path:
    """Validate and atomically save bridge config with 0600 permissions."""
    config.validate()
    target = path if path is not None else get_config_path(home)
    atomic_write_json(target, config.to_dict(), mode=0o600)
    return target


def load_config(
    path: Path | None = None,
    *,
    home: Path | None = None,
) -> BridgeConfig:
    """Load and validate bridge config from disk."""
    target = path if path is not None else get_config_path(home)
    with Path(target).open("r", encoding="utf-8") as fh:
        raw = json.load(fh)
    config = BridgeConfig.from_dict(raw)
    config.validate()
    return config


class SecretScrubber:
    """Redacts known secrets and sensitive token patterns from text."""

    def __init__(
        self,
        bot_id: str = "",
        secret: str = "",
        extra_secrets: tuple[str, ...] = (),
    ) -> None:
        candidates: list[str] = [bot_id, secret, *extra_secrets]
        unique = {
            val for val in candidates if isinstance(val, str) and len(val) >= 4
        }
        self._literals: tuple[str, ...] = tuple(
            sorted(unique, key=len, reverse=True)
        )

    def scrub(self, text: str) -> str:
        if not text:
            return text
        result = text
        for literal in self._literals:
            if literal in result:
                result = result.replace(literal, "[REDACTED]")
        for pattern, replacement in _SCRUB_PATTERNS:
            result = pattern.sub(replacement, result)
        return result
