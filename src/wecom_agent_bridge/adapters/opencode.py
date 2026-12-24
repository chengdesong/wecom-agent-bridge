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


class OpenCodeAdapter(AgentAdapter):
    """Adapter for OpenCode CLI (``opencode``)."""

    name = "opencode"
    display_name = "OpenCode"
    default_binary = "opencode"
    vendor = "OpenCode"
    supports_streaming = True
    model_aliases: dict[str, str] = {}
    extra_forbidden_flags: tuple[str, ...] = ()

    def build_command(self, req: AgentRunRequest) -> list[str]:
        binary = req.backend_config.binary.strip() or self.default_binary
        if req.mode == "readonly":
            cmd: list[str] = [
                binary,
                "run",
                "--format",
                "json",
                "--agent",
                req.agent or "plan",
                "--archived",
            ]
        else:
            cmd = [
                binary,
                "run",
                "--format",
                "json",
                "--auto",
                "--archived",
            ]
            if req.agent:
                cmd.extend(["--agent", req.agent])

        model = req.model or req.backend_config.default_model
        if model:
            cmd.extend(["-m", model])
        if req.session_id:
            cmd.extend(["-s", req.session_id])
        if req.backend_config.extra_args:
            cmd.extend(req.backend_config.extra_args)
        cmd.append(req.prompt)
        return cmd

    def prompt_arg_indices(
        self,
        cmd: list[str],
        req: AgentRunRequest | None = None,
    ) -> frozenset[int]:
        if len(cmd) >= 2:
            return frozenset({len(cmd) - 1})
        return frozenset()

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
        sid_candidate = str(data.get("sessionID") or data.get("session_id") or "")
        if sid_candidate and sid_candidate != state.get("session_id"):
            state["session_id"] = sid_candidate
            events.append(StreamEvent(kind="session", session_id=sid_candidate))

        sid = str(state.get("session_id", ""))
        ev_type = str(data.get("type", ""))
        part = data.get("part") if isinstance(data.get("part"), dict) else {}

        if ev_type == "text":
            text = str(part.get("text") or data.get("text") or "")
            if text:
                state.setdefault("text_parts", []).append(text)
                events.append(StreamEvent(kind="delta", text=text, session_id=sid))
            return events

        if ev_type == "tool_use":
            tool_name = str(part.get("tool") or part.get("name") or "tool")
            tstate = part.get("state") if isinstance(part.get("state"), dict) else {}
            title = str(tstate.get("title") or "").strip()
            tool_input = tstate.get("input")
            if title:
                summary = summarize_tool_call(tool_name, title)
            else:
                summary = summarize_tool_call(tool_name, tool_input)
            events.append(
                StreamEvent(
                    kind="tool",
                    tool_name=tool_name,
                    tool_summary=summary,
                    session_id=sid,
                )
            )
            return events

        if ev_type == "error":
            err_obj = data.get("error")
            if isinstance(err_obj, dict):
                err_data = err_obj.get("data")
                nested_msg = (
                    str(err_data.get("message", ""))
                    if isinstance(err_data, dict)
                    else ""
                )
                err_msg = (
                    nested_msg
                    or str(err_obj.get("message") or err_obj.get("name") or "OpenCode error")
                )
            else:
                err_msg = str(err_obj or data.get("message") or "OpenCode error")
            state["error"] = err_msg
            events.append(
                StreamEvent(kind="error", text=err_msg, session_id=sid, is_error=True)
            )
            return events

        if ev_type == "step_finish":
            state["step_finished"] = True
            combined = "".join(str(p) for p in state.get("text_parts", [])).strip()
            events.append(StreamEvent(kind="final", text=combined, session_id=sid))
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
        response = "".join(str(p) for p in text_parts).strip()
        recorded_error = str(state.get("error", "") or "").strip()

        if returncode != 0 or recorded_error:
            err_msg = (
                recorded_error
                or strip_ansi(stderr).strip()
                or f"OpenCode exited with code {returncode}"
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
