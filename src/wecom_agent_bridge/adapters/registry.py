from __future__ import annotations

from typing import Any

from wecom_agent_bridge.adapters.agy import AgyAdapter
from wecom_agent_bridge.adapters.base import AgentAdapter
from wecom_agent_bridge.adapters.claude import ClaudeAdapter
from wecom_agent_bridge.adapters.codex import CodexAdapter
from wecom_agent_bridge.adapters.custom import CustomAdapter
from wecom_agent_bridge.adapters.gemini import GeminiAdapter
from wecom_agent_bridge.adapters.opencode import OpenCodeAdapter
from wecom_agent_bridge.config import BridgeConfig

_ADAPTER_LIST: tuple[AgentAdapter, ...] = (
    ClaudeAdapter(),
    CodexAdapter(),
    GeminiAdapter(),
    OpenCodeAdapter(),
    AgyAdapter(),
    CustomAdapter(),
)

_ADAPTER_MAP: dict[str, AgentAdapter] = {
    adapter.name: adapter for adapter in _ADAPTER_LIST
}


def get_adapter(name: str) -> AgentAdapter:
    """Return the registered AgentAdapter instance by name."""
    key = name.strip().lower() if isinstance(name, str) else ""
    adapter = _ADAPTER_MAP.get(key)
    if adapter is None:
        valid = ", ".join(_ADAPTER_MAP.keys())
        raise KeyError(f"Unknown adapter {name!r}. Registered adapters: {valid}")
    return adapter


def list_adapters() -> list[AgentAdapter]:
    """Return all registered AgentAdapter instances in canonical order."""
    return list(_ADAPTER_LIST)


def resolve_model_for_backend(backend: str, raw: str) -> str | None:
    """Resolve and validate a model alias/name for the given backend."""
    key = backend.strip().lower() if isinstance(backend, str) else ""
    adapter = _ADAPTER_MAP.get(key)
    if adapter is None:
        return None
    return adapter.resolve_model(raw)


def detect_installed_adapters(
    config: BridgeConfig | None = None,
) -> list[dict[str, Any]]:
    """Probe local PATH (and optional config overrides) for all registered adapters."""
    results: list[dict[str, Any]] = []
    for adapter in _ADAPTER_LIST:
        override = (
            config.get_backend_config(adapter.name).binary
            if config is not None
            else ""
        )
        binary_path = adapter.detect_binary(override)
        version = adapter.detect_version(binary_path) if binary_path else ""
        results.append(
            {
                "name": adapter.name,
                "display_name": adapter.display_name,
                "vendor": adapter.vendor,
                "default_binary": adapter.default_binary,
                "installed": bool(binary_path),
                "binary_path": binary_path or "",
                "version": version,
                "supports_streaming": adapter.supports_streaming,
            }
        )
    return results
