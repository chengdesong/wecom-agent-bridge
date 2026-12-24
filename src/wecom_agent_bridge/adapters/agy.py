from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import logging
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
from wecom_agent_bridge.config import SecretScrubber

DEFAULT_SAFE_ALLOW_PERMISSIONS: tuple[str, ...] = (
    "command(grep)",
    "command(rg)",
    "command(ls)",
    "command(head)",
    "command(tail)",
    "command(wc)",
    "command(cat)",
    "command(pwd)",
)

_TRANSIENT_EOF_MARKERS: tuple[str, ...] = (
    "unexpected eof",
    "eof",
    "connection reset",
    "broken pipe",
    "connection closed",
    "stream closed",
    "tls handshake",
    "network is unreachable",
    "temporary failure",
)

_MAX_PRE_TURN_EOF_RETRIES = 2
_RECOVERY_PROMPT = (
    "Please summarize your findings so far and provide a concise final answer "
    "without requesting further restricted operations."
)


class AgyAdapter(AgentAdapter):
    """Adapter for Antigravity CLI (``agy``)."""

    name = "agy"
    display_name = "Antigravity CLI"
    default_binary = "agy"
    vendor = "Google"
    supports_streaming = True
    model_aliases: dict[str, str] = {
        "helium-low": "Gemini Helium (Low)",
        "helium": "Gemini Helium (High)",
        "neon": "Gemini Neon (High)",
        "sonnet": "Claude Sonnet 5.5 (High)",
        "opus": "Claude Opus 5.5 (High)",
    }
    extra_forbidden_flags: tuple[str, ...] = ("--dangerously-skip-permissions",)

    def _effective_allow_permissions(self, req: AgentRunRequest) -> list[str]:
        merged: list[str] = []
        seen: set[str] = set()
        for rule in (*DEFAULT_SAFE_ALLOW_PERMISSIONS, *req.backend_config.allow_permissions):
            if rule and rule not in seen:
                seen.add(rule)
                merged.append(rule)
        return merged

    def build_command(self, req: AgentRunRequest) -> list[str]:
        binary = req.backend_config.binary.strip() or self.default_binary
        agy_mode = "plan" if req.mode == "readonly" else "accept-edits"
        cmd: list[str] = [
            binary,
            "-p",
            req.prompt,
            "--mode",
            agy_mode,
            "--output-format",
            "stream-json",
            "--print-timeout",
            f"{req.timeout_sec}s",
        ]
        model = req.model or req.backend_config.default_model
        if model:
            cmd.extend(["--model", model])
        if req.agent:
            cmd.extend(["--agent", req.agent])
        if req.session_id:
            cmd.extend(["--conversation", req.session_id])

        allow_permissions = self._effective_allow_permissions(req)
        if allow_permissions:
            settings_json = json.dumps(
                {"allow_permissions": allow_permissions},
                separators=(",", ":"),
            )
            cmd.extend(["--settings", settings_json])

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

    @staticmethod
    def _extract_session_id(data: dict[str, Any]) -> str:
        return str(
            data.get("session_id")
            or data.get("conversation_id")
            or data.get("conversation")
            or ""
        )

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

        sid_found = self._extract_session_id(data)
        if sid_found:
            prev_sid = state.get("session_id")
            state["session_id"] = sid_found
            if sid_found != prev_sid:
                events.append(StreamEvent(kind="session", session_id=sid_found))

        num_turns = data.get("num_turns")
        if isinstance(num_turns, int) and not isinstance(num_turns, bool):
            state["num_turns"] = max(int(state.get("num_turns", 0)), num_turns)

        sid = str(state.get("session_id", ""))
        ev_type = str(data.get("type", ""))

        if ev_type in {"system", "init"}:
            return events

        if ev_type == "content_block_delta":
            delta = data.get("delta")
            if isinstance(delta, dict):
                text = str(delta.get("text", "") or "")
                if text:
                    state["has_deltas"] = True
                    state.setdefault("text_parts", []).append(text)
                    events.append(StreamEvent(kind="delta", text=text, session_id=sid))
            return events

        if ev_type == "assistant":
            state["num_turns"] = max(int(state.get("num_turns", 0)), 1)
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
                                    StreamEvent(kind="delta", text=text, session_id=sid)
                                )
                    elif btype == "tool_use":
                        tool_name = str(block.get("name") or "tool")
                        summary = summarize_tool_call(tool_name, block.get("input"))
                        events.append(
                            StreamEvent(
                                kind="tool",
                                tool_name=tool_name,
                                tool_summary=summary,
                                session_id=sid,
                            )
                        )
            return events

        if ev_type == "tool_use":
            state["num_turns"] = max(int(state.get("num_turns", 0)), 1)
            tool_name = str(data.get("tool_name") or data.get("name") or "tool")
            summary = summarize_tool_call(
                tool_name, data.get("input") or data.get("parameters")
            )
            events.append(
                StreamEvent(
                    kind="tool",
                    tool_name=tool_name,
                    tool_summary=summary,
                    session_id=sid,
                )
            )
            return events

        if ev_type == "result" or (
            not ev_type and any(k in data for k in ("result", "response", "status"))
        ):
            state["result_obj"] = data
            is_error = bool(data.get("is_error", False))
            text = str(data.get("result") or data.get("response") or "")
            events.append(
                StreamEvent(
                    kind="error" if is_error else "final",
                    text=text,
                    session_id=sid,
                    is_error=is_error,
                )
            )
            return events

        if ev_type == "error":
            err_msg = str(data.get("message") or data.get("error") or "Antigravity error")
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
            result_obj = extract_last_json_object(stdout)

        if isinstance(result_obj, dict):
            num_turns = result_obj.get("num_turns")
            if isinstance(num_turns, int) and not isinstance(num_turns, bool):
                state["num_turns"] = max(int(state.get("num_turns", 0)), num_turns)

        session_id = (
            self._extract_session_id(result_obj)
            if isinstance(result_obj, dict)
            else ""
        ) or str(state.get("session_id", ""))

        duration_seconds = 0.0
        if isinstance(result_obj, dict):
            duration_ms = result_obj.get("duration_ms")
            if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool):
                duration_seconds = round(float(duration_ms) / 1000.0, 3)

        response = ""
        if isinstance(result_obj, dict):
            response = str(
                result_obj.get("result") or result_obj.get("response") or ""
            ).strip()
        if not response:
            text_parts = state.get("text_parts", [])
            if isinstance(text_parts, list) and text_parts:
                response = "".join(str(p) for p in text_parts).strip()
        if not response:
            assistant_texts = state.get("assistant_texts", [])
            if isinstance(assistant_texts, list) and assistant_texts:
                response = "\n".join(str(p) for p in assistant_texts).strip()

        raw_status = (
            str(result_obj.get("status", "") or "").upper()
            if isinstance(result_obj, dict)
            else ""
        )
        is_error = bool(result_obj.get("is_error", False)) if isinstance(result_obj, dict) else False
        recorded_error = str(state.get("error", "") or "").strip()
        err_text = (
            recorded_error
            or (str(result_obj.get("error", "") or "").strip() if isinstance(result_obj, dict) else "")
            or strip_ansi(stderr).strip()
        )

        if raw_status == "PERMISSION_DENIED" or "permission denied" in err_text.lower():
            return AgentRunResult(
                ok=False,
                status="PERMISSION_DENIED",
                session_id=session_id,
                response=response,
                duration_seconds=duration_seconds,
                error=err_text or "Permission denied by Antigravity policy.",
            )

        if returncode != 0 or is_error or recorded_error or raw_status in {"ERROR", "FAILED"}:
            return AgentRunResult(
                ok=False,
                status=raw_status if raw_status in {"ERROR", "FAILED", "TIMEOUT"} else "ERROR",
                session_id=session_id,
                response="" if is_error else response,
                duration_seconds=duration_seconds,
                error=err_text or (response if is_error else "") or f"Antigravity exited with code {returncode}",
            )

        if not response:
            return AgentRunResult(
                ok=True,
                status="EMPTY_RESPONSE",
                session_id=session_id,
                response="",
                duration_seconds=duration_seconds,
                error="",
            )

        return AgentRunResult(
            ok=True,
            status="OK",
            session_id=session_id,
            response=response,
            duration_seconds=duration_seconds,
            error="",
        )

    @staticmethod
    def _is_transient_pre_turn_eof(result: AgentRunResult, state: dict[str, Any]) -> bool:
        if result.ok or result.response.strip():
            return False
        if int(state.get("num_turns", 0)) != 0:
            return False
        err_lower = result.error.lower()
        return any(marker in err_lower for marker in _TRANSIENT_EOF_MARKERS)

    async def run(
        self,
        req: AgentRunRequest,
        scrubber: SecretScrubber | None = None,
        on_event: Callable[[StreamEvent], Any] | None = None,
        logger: logging.Logger | None = None,
    ) -> AgentRunResult:
        cmd = self.build_command(req)
        total_duration = 0.0
        result: AgentRunResult | None = None
        state: dict[str, Any] = {}

        for attempt in range(_MAX_PRE_TURN_EOF_RETRIES + 1):
            result, state = await self._run_once(
                req,
                cmd,
                scrubber=scrubber,
                on_event=on_event,
                logger=logger,
            )
            total_duration += result.duration_seconds
            if attempt < _MAX_PRE_TURN_EOF_RETRIES and self._is_transient_pre_turn_eof(
                result, state
            ):
                if logger is not None:
                    logger.warning(
                        "Agy pre-turn transient EOF (attempt %d/%d), retrying: %s",
                        attempt + 1,
                        _MAX_PRE_TURN_EOF_RETRIES + 1,
                        result.error,
                    )
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            break

        assert result is not None
        result.duration_seconds = round(total_duration, 3)

        if result.status in {"EMPTY_RESPONSE", "PERMISSION_DENIED"} and result.session_id:
            if logger is not None:
                logger.info(
                    "Agy returned %s with session %s; running single recovery turn",
                    result.status,
                    result.session_id,
                )
            recovery_req = AgentRunRequest(
                prompt=_RECOVERY_PROMPT,
                mode="readonly",
                workspace_dir=req.workspace_dir,
                model=req.model,
                agent=req.agent,
                session_id=result.session_id,
                timeout_sec=min(req.timeout_sec, 120),
                backend_config=req.backend_config,
            )
            recovery_cmd = self.build_command(recovery_req)
            recovery_result, _ = await self._run_once(
                recovery_req,
                recovery_cmd,
                scrubber=scrubber,
                on_event=on_event,
                logger=logger,
            )
            recovery_result.duration_seconds = round(
                total_duration + recovery_result.duration_seconds, 3
            )
            if recovery_result.response.strip():
                return recovery_result
            return result

        return result
