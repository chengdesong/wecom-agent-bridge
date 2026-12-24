from __future__ import annotations

from wecom_agent_bridge.adapters.agy import AgyAdapter
from wecom_agent_bridge.adapters.base import (
    ANSI_ESCAPE_RE,
    FORBIDDEN_FLAGS,
    AgentAdapter,
    AgentRunRequest,
    AgentRunResult,
    ExecutionMode,
    SecurityPolicyError,
    StreamEvent,
    extract_last_json_object,
    validate_command_safety,
)
from wecom_agent_bridge.adapters.claude import ClaudeAdapter
from wecom_agent_bridge.adapters.codex import CodexAdapter
from wecom_agent_bridge.adapters.custom import CustomAdapter
from wecom_agent_bridge.adapters.gemini import GeminiAdapter
from wecom_agent_bridge.adapters.opencode import OpenCodeAdapter
from wecom_agent_bridge.adapters.registry import (
    detect_installed_adapters,
    get_adapter,
    list_adapters,
    resolve_model_for_backend,
)

__all__ = [
    "ANSI_ESCAPE_RE",
    "FORBIDDEN_FLAGS",
    "AgentAdapter",
    "AgentRunRequest",
    "AgentRunResult",
    "AgyAdapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "CustomAdapter",
    "ExecutionMode",
    "GeminiAdapter",
    "OpenCodeAdapter",
    "SecurityPolicyError",
    "StreamEvent",
    "detect_installed_adapters",
    "extract_last_json_object",
    "get_adapter",
    "list_adapters",
    "resolve_model_for_backend",
    "validate_command_safety",
]
