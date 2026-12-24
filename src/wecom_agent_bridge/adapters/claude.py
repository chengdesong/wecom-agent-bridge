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


class ClaudeAdapter(AgentAdapter):
    """Adapter for Anthropic Claude Code CLI (``claude``)."""

    name = "claude"
    display_name = "Claude Code"
    default_binary = "claude"
    vendor = "Anthropic"
    supports_streaming = True
    model_aliases: dict[str, str] = {
        "sonnet": "sonnet",
        "opus": "opus",
        "haiku": "haiku",
    }
    extra_forbidden_flags: tuple[str, ...] = ("--dangerously-skip-permissions",)

    def build_command(self, req: AgentRunRequest) -> list[str]:
        binary = req.backend_config.binary.strip() or self.default_binary
        perm = "plan" if req.mode == "readonly" else "acceptEdits"
        cmd: list[str] = [
            binary,
            "-p",
            req.prompt,
            "--permission-mode",
            perm,
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        model = req.model or req.backend_config.default_model
        if model:
            cmd.extend(["--model", model])
        if req.agent:
            cmd.extend(["--agent", req.agent])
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
        msg_type = str(data.get("type", ""))

        top_sid = str(data.get("session_id", "") or "")
        if top_sid:
            state["session_id"] = top_sid

        if msg_type == "system":
            if data.get("subtype") == "init" or top_sid:
                if top_sid:
                    events.append(StreamEvent(kind="session", session_id=top_sid))
            return events

        if msg_type == "content_block_delta":
            delta = data.get("delta")
            if isinstance(delta, dict):
                text = str(delta.get("text", "") or "")
                if text:
                    state["has_deltas"] = True
                    state.setdefault("text_parts", []).append(text)
                    events.append(
                        StreamEvent(
                            kind="delta",
                            text=text,
                            session_id=str(state.get("session_id", "")),
                        )
                    )
            return events

        if msg_type == "stream_event":
            inner = data.get("event")
            if isinstance(inner, dict) and inner.get("type") == "content_block_delta":
                delta = inner.get("delta")
                if isinstance(delta, dict):
                    text = str(delta.get("text", "") or "")
                    if text:
                        state["has_deltas"] = True
                        state.setdefault("text_parts", []).append(text)
                        events.append(
                            StreamEvent(
                                kind="delta",
                                text=text,
                                session_id=str(state.get("session_id", "")),
                            )
                        )
            return events

        if msg_type == "assistant":
            message = data.get("message")
            content = message.get("content", []) if isinstance(message, dict) else []
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = str(block.get("type", ""))
                    if btype == "text":
                        text = str(block.get("text", "") or "")
                        if text:
                            state.setdefault("assistant_texts", []).append(text)
                            if not state.get("has_deltas"):
                                state.setdefault("text_parts", []).append(text)
                                events.append(
                                    StreamEvent(
                                        kind="delta",
                                        text=text,
                                        session_id=str(state.get("session_id", "")),
                                    )
                                )
                    elif btype == "tool_use":
                        tool_name = str(block.get("name", "tool") or "tool")
                        summary = summarize_tool_call(tool_name, block.get("input"))
                        events.append(
                            StreamEvent(
                                kind="tool",
                                tool_name=tool_name,
                                tool_summary=summary,
                                session_id=str(state.get("session_id", "")),
                            )
                        )
            return events

        if msg_type == "result":
            state["result_obj"] = data
            sid = top_sid or str(state.get("session_id", ""))
            is_error = bool(data.get("is_error", False))
            result_text = str(data.get("result", "") or "")
            events.append(
                StreamEvent(
                    kind="error" if is_error else "final",
                    text=result_text,
                    session_id=sid,
                    is_error=is_error,
                )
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
            if fallback.get("type") == "result" or "result" in fallback:
                result_obj = fallback
            else:
                result_obj = {}

        session_id = str(
            result_obj.get("session_id") or state.get("session_id") or ""
        )
        is_error = bool(result_obj.get("is_error", False))

        duration_seconds = 0.0
        duration_ms = result_obj.get("duration_ms")
        if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool):
            duration_seconds = round(float(duration_ms) / 1000.0, 3)

        response = str(result_obj.get("result", "") or "").strip()
        if not response:
            text_parts = state.get("text_parts", [])
            if isinstance(text_parts, list) and text_parts:
                response = "".join(str(p) for p in text_parts).strip()
        if not response:
            assistant_texts = state.get("assistant_texts", [])
            if isinstance(assistant_texts, list) and assistant_texts:
                response = "\n".join(str(p) for p in assistant_texts).strip()

        ok = returncode == 0 and not is_error
        if not ok:
            error_msg = (
                (response if is_error and response else "")
                or str(result_obj.get("error", "") or "").strip()
                or strip_ansi(stderr).strip()
                or f"Claude Code exited with code {returncode}"
            )
            return AgentRunResult(
                ok=False,
                status="ERROR",
                session_id=session_id,
                response="" if is_error else response,
                duration_seconds=duration_seconds,
                error=error_msg,
            )

        status = "OK" if response else "EMPTY_RESPONSE"
        return AgentRunResult(
            ok=True,
            status=status,
            session_id=session_id,
            response=response,
            duration_seconds=duration_seconds,
            error="",
        )
