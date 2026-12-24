from __future__ import annotations

import json
from typing import Any

from wecom_agent_bridge.adapters.base import (
    AgentAdapter,
    AgentRunRequest,
    AgentRunResult,
    StreamEvent,
    extract_last_json_object,
    strip_ansi,
    summarize_tool_call,
)


class GeminiAdapter(AgentAdapter):
    """Adapter for Google Gemini CLI (``gemini``)."""

    name = "gemini"
    display_name = "Google Gemini CLI"
    default_binary = "gemini"
    vendor = "Google"
    supports_streaming = True
    model_aliases: dict[str, str] = {}
    extra_forbidden_flags: tuple[str, ...] = ("--yolo", "-y", "yolo")

    def build_command(self, req: AgentRunRequest) -> list[str]:
        binary = req.backend_config.binary.strip() or self.default_binary
        approval = "plan" if req.mode == "readonly" else "auto_edit"
        cmd: list[str] = [
            binary,
            "-p",
            req.prompt,
            "-o",
            "stream-json",
            "--approval-mode",
            approval,
        ]
        model = req.model or req.backend_config.default_model
        if model:
            cmd.extend(["-m", model])
        if req.session_id:
            cmd.extend(["--resume", req.session_id])
        if req.backend_config.extra_args:
            cmd.extend(req.backend_config.extra_args)
        return cmd

    def prompt_arg_indices(
        self,
        cmd: list[str],
        req: AgentRunRequest | None = None,
    ) -> frozenset[int]:
        if len(cmd) > 2 and cmd[1] == "-p":
            return frozenset({2})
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
        ev_type = str(data.get("type", ""))
        top_sid = str(data.get("session_id", "") or "")
        if top_sid:
            state["session_id"] = top_sid
        sid = str(state.get("session_id", ""))

        if ev_type == "init":
            if top_sid:
                events.append(StreamEvent(kind="session", session_id=top_sid))
            return events

        if ev_type == "message":
            if str(data.get("role", "")) == "assistant":
                content = str(data.get("content", "") or "")
                is_delta = bool(data.get("delta", False))
                if content:
                    if is_delta:
                        state["has_deltas"] = True
                        state.setdefault("text_parts", []).append(content)
                        events.append(
                            StreamEvent(kind="delta", text=content, session_id=sid)
                        )
                    else:
                        state["last_assistant_message"] = content
                        if not state.get("has_deltas"):
                            state.setdefault("text_parts", []).append(content)
                            events.append(
                                StreamEvent(kind="delta", text=content, session_id=sid)
                            )
            return events

        if ev_type == "tool_use":
            tool_name = str(data.get("tool_name") or data.get("name") or "tool")
            summary = summarize_tool_call(tool_name, data.get("parameters"))
            events.append(
                StreamEvent(
                    kind="tool",
                    tool_name=tool_name,
                    tool_summary=summary,
                    session_id=sid,
                )
            )
            return events

        if ev_type == "tool_result":
            status_val = str(data.get("status", "")).lower()
            if status_val == "error":
                err_text = str(data.get("error") or data.get("output") or "Tool error")
                events.append(
                    StreamEvent(
                        kind="tool",
                        tool_name=str(data.get("tool_name") or "tool"),
                        tool_summary=summarize_tool_call("tool_error", err_text),
                        session_id=sid,
                        is_error=True,
                    )
                )
            return events

        if ev_type == "result":
            state["result_obj"] = data
            status_val = str(data.get("status", "")).lower()
            is_err = status_val in {"error", "failed"}
            response = str(data.get("response", "") or "")
            events.append(
                StreamEvent(
                    kind="error" if is_err else "final",
                    text=response,
                    session_id=sid,
                    is_error=is_err,
                )
            )
            return events

        if ev_type == "error":
            err_msg = str(data.get("message") or data.get("error") or "Gemini CLI error")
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
        result_obj = state.get("result_obj")
        if not isinstance(result_obj, dict):
            fallback = extract_last_json_object(stdout)
            result_obj = fallback if fallback.get("type") == "result" or "response" in fallback else {}

        session_id = str(
            result_obj.get("session_id") or state.get("session_id") or ""
        )
        status_val = str(result_obj.get("status", "")).lower()
        result_is_error = status_val in {"error", "failed"}
        recorded_error = str(state.get("error", "") or "").strip()

        response = str(result_obj.get("response", "") or "").strip()
        if not response:
            text_parts = state.get("text_parts", [])
            if isinstance(text_parts, list) and text_parts:
                response = "".join(str(p) for p in text_parts).strip()
        if not response:
            response = str(state.get("last_assistant_message", "") or "").strip()

        ok = returncode == 0 and not result_is_error and not recorded_error
        if not ok:
            err_msg = (
                recorded_error
                or str(result_obj.get("error", "") or "").strip()
                or strip_ansi(stderr).strip()
                or f"Gemini CLI exited with code {returncode}"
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
