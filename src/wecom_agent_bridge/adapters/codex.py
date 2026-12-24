from __future__ import annotations

import json
from typing import Any

from wecom_agent_bridge.adapters.base import (
    AgentAdapter,
    AgentRunRequest,
    AgentRunResult,
    StreamEvent,
    strip_ansi,
    summarize_tool_call,
)


class CodexAdapter(AgentAdapter):
    """Adapter for OpenAI Codex CLI (``codex``)."""

    name = "codex"
    display_name = "OpenAI Codex CLI"
    default_binary = "codex"
    vendor = "OpenAI"
    supports_streaming = True
    model_aliases: dict[str, str] = {}
    extra_forbidden_flags: tuple[str, ...] = (
        "--dangerously-bypass-approvals-and-sandbox",
        "--dangerously-bypass-hook-trust",
        "danger-full-access",
    )

    def build_command(self, req: AgentRunRequest) -> list[str]:
        binary = req.backend_config.binary.strip() or self.default_binary
        sandbox = "read-only" if req.mode == "readonly" else "workspace-write"
        model = req.model or req.backend_config.default_model
        extra_model = ["-m", model] if model else []
        extra_args = list(req.backend_config.extra_args)

        if req.session_id:
            # ``codex exec resume`` does not accept ``-s/--sandbox``; pass via ``-c``.
            return [
                binary,
                "exec",
                "resume",
                "--json",
                "--skip-git-repo-check",
                "-c",
                f'sandbox_mode="{sandbox}"',
                *extra_model,
                *extra_args,
                req.session_id,
                req.prompt,
            ]

        return [
            binary,
            "exec",
            "--json",
            "--sandbox",
            sandbox,
            "--skip-git-repo-check",
            *extra_model,
            *extra_args,
            req.prompt,
        ]

    def prompt_arg_indices(
        self,
        cmd: list[str],
        req: AgentRunRequest | None = None,
    ) -> frozenset[int]:
        if len(cmd) >= 2:
            return frozenset({len(cmd) - 1})
        return frozenset()

    @staticmethod
    def _extract_item_text(item: dict[str, Any]) -> str:
        text = item.get("text")
        if isinstance(text, str) and text:
            return text
        content = item.get("content")
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, dict):
                    val = block.get("text")
                    if isinstance(val, str) and val:
                        parts.append(val)
            return "".join(parts)
        return ""

    @staticmethod
    def _summarize_file_change(item: dict[str, Any]) -> str:
        changes = item.get("changes")
        if isinstance(changes, list) and changes:
            paths: list[str] = []
            for entry in changes[:3]:
                if isinstance(entry, dict):
                    path = entry.get("path")
                    if isinstance(path, str) and path:
                        paths.append(path)
            if paths:
                suffix = f" (+{len(changes) - len(paths)})" if len(changes) > len(paths) else ""
                return summarize_tool_call("file_change", ", ".join(paths) + suffix)
        return summarize_tool_call("file_change", item.get("path"))

    def parse_stream_line(
        self,
        line: str,
        state: dict[str, Any],
    ) -> list[StreamEvent]:
        raw = strip_ansi(line).strip()
        if not raw or not raw.startswith("{"):
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(data, dict):
            return []

        events: list[StreamEvent] = []
        ev_type = str(data.get("type", ""))
        sid = str(state.get("session_id", ""))

        if ev_type == "thread.started":
            tid = str(data.get("thread_id", "") or "")
            if tid:
                state["session_id"] = tid
                events.append(StreamEvent(kind="session", session_id=tid))
            return events

        if ev_type in {"item.started", "item.completed"}:
            item = data.get("item")
            if not isinstance(item, dict):
                return events
            item_type = str(item.get("type", ""))

            if item_type == "agent_message":
                text = self._extract_item_text(item)
                if text and ev_type == "item.completed":
                    state.setdefault("text_parts", []).append(text)
                    events.append(
                        StreamEvent(kind="delta", text=text, session_id=sid)
                    )
            elif item_type == "command_execution":
                if ev_type == "item.started" or not state.get("seen_cmd_ids"):
                    cmd_str = str(item.get("command", "") or "")
                    item_id = str(item.get("id", ""))
                    seen: set[str] = state.setdefault("seen_cmd_ids", set())
                    if not item_id or item_id not in seen:
                        if item_id:
                            seen.add(item_id)
                        events.append(
                            StreamEvent(
                                kind="tool",
                                tool_name="command_execution",
                                tool_summary=summarize_tool_call(
                                    "shell", {"command": cmd_str}
                                ),
                                session_id=sid,
                            )
                        )
            elif item_type == "file_change":
                if ev_type == "item.completed":
                    events.append(
                        StreamEvent(
                            kind="tool",
                            tool_name="file_change",
                            tool_summary=self._summarize_file_change(item),
                            session_id=sid,
                        )
                    )
            elif item_type == "mcp_tool_call":
                tool_name = str(item.get("tool") or item.get("name") or "mcp")
                item_id = str(item.get("id", ""))
                seen_mcp: set[str] = state.setdefault("seen_mcp_ids", set())
                if ev_type == "item.started" or (item_id and item_id not in seen_mcp):
                    if item_id:
                        seen_mcp.add(item_id)
                    events.append(
                        StreamEvent(
                            kind="tool",
                            tool_name=tool_name,
                            tool_summary=summarize_tool_call(
                                tool_name, item.get("arguments")
                            ),
                            session_id=sid,
                        )
                    )
            return events

        if ev_type == "turn.completed":
            state["turn_completed"] = True
            combined = "\n".join(str(p) for p in state.get("text_parts", []) if p).strip()
            events.append(StreamEvent(kind="final", text=combined, session_id=sid))
            return events

        if ev_type == "turn.failed":
            err_obj = data.get("error")
            if isinstance(err_obj, dict):
                err_msg = str(err_obj.get("message") or err_obj)
            else:
                err_msg = str(err_obj or data.get("message") or "Codex turn failed")
            state["error"] = err_msg
            events.append(
                StreamEvent(kind="error", text=err_msg, session_id=sid, is_error=True)
            )
            return events

        if ev_type == "error":
            err_msg = str(data.get("message") or data.get("error") or "Codex error")
            state["error"] = err_msg
            events.append(
                StreamEvent(kind="error", text=err_msg, session_id=sid, is_error=True)
            )
            return events

        return events

    def parse_final_output(
        self,
        stdout: str,
        stderr: str,
        returncode: int,
        state: dict[str, Any],
    ) -> AgentRunResult:
        session_id = str(state.get("session_id", ""))
        text_parts = state.get("text_parts", [])
        response = "\n".join(str(p) for p in text_parts if p).strip()
        recorded_error = str(state.get("error", "") or "").strip()

        if returncode != 0 or recorded_error:
            err_msg = (
                recorded_error
                or strip_ansi(stderr).strip()
                or f"Codex exited with code {returncode}"
            )
            return AgentRunResult(
                ok=False,
                status="ERROR",
                session_id=session_id,
                response=response,
                duration_seconds=0.0,
                error=err_msg,
            )

        status = "OK" if response else "EMPTY_RESPONSE"
        return AgentRunResult(
            ok=True,
            status=status,
            session_id=session_id,
            response=response,
            duration_seconds=0.0,
            error="",
        )
