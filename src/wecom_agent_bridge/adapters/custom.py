from __future__ import annotations

from typing import Any

from wecom_agent_bridge.adapters.base import (
    AgentAdapter,
    AgentRunRequest,
    AgentRunResult,
    StreamEvent,
    extract_last_json_object,
    strip_ansi,
    validate_command_safety,
)

_PROMPT_SENTINEL = "__WECOM_BRIDGE_PROMPT__"


class CustomAdapter(AgentAdapter):
    """Adapter for user-defined local CLI templates configured under ``backends.custom``."""

    name = "custom"
    display_name = "Custom CLI"
    default_binary = ""
    vendor = "User-defined"
    supports_streaming = False
    model_aliases: dict[str, str] = {}
    extra_forbidden_flags: tuple[str, ...] = ()

    @staticmethod
    def _template_args(req: AgentRunRequest) -> list[str]:
        mode_args = (
            req.backend_config.readonly_args
            if req.mode == "readonly"
            else req.backend_config.edit_args
        )
        return [*mode_args, *req.backend_config.extra_args]

    @staticmethod
    def _substitute_arg(template: str, req: AgentRunRequest, *, prompt_value: str) -> str:
        model = req.model or req.backend_config.default_model
        return (
            template.replace("{prompt}", prompt_value)
            .replace("{mode}", req.mode)
            .replace("{model}", model)
            .replace("{session_id}", req.session_id)
            .replace("{workspace}", str(req.workspace_dir))
        )

    def build_command(self, req: AgentRunRequest) -> list[str]:
        binary = req.backend_config.binary.strip()
        if not binary:
            raise ValueError(
                "Custom backend requires backends.custom.binary to be configured."
            )

        templates = self._template_args(req)

        # Validate the template with a harmless prompt sentinel first so dangerous
        # static flags (even combined like ``--yolo={prompt}``) are strictly rejected.
        sentinel_cmd = [binary] + [
            self._substitute_arg(arg, req, prompt_value=_PROMPT_SENTINEL)
            for arg in templates
        ]
        validate_command_safety(
            sentinel_cmd,
            extra_forbidden=self.extra_forbidden_flags,
        )

        return [binary] + [
            self._substitute_arg(arg, req, prompt_value=req.prompt)
            for arg in templates
        ]

    def prompt_arg_indices(
        self,
        cmd: list[str],
        req: AgentRunRequest | None = None,
    ) -> frozenset[int]:
        if req is None:
            return frozenset()
        templates = self._template_args(req)
        indices = {
            idx + 1
            for idx, tmpl in enumerate(templates)
            if "{prompt}" in tmpl and (idx + 1) < len(cmd)
        }
        return frozenset(indices)

    def parse_stream_line(
        self,
        line: str,
        state: dict[str, Any],
    ) -> list[StreamEvent]:
        clean = strip_ansi(line).rstrip("\r\n")
        if not clean:
            return []
        state.setdefault("text_parts", []).append(clean)
        return [
            StreamEvent(
                kind="delta",
                text=f"{clean}\n",
                session_id=str(state.get("session_id", "")),
            )
        ]

    def parse_final_output(
        self,
        stdout: str,
        stderr: str,
        returncode: int,
        state: dict[str, Any],
    ) -> AgentRunResult:
        clean_stdout = strip_ansi(stdout).strip()
        clean_stderr = strip_ansi(stderr).strip()
        session_id = str(state.get("session_id", ""))
        response = clean_stdout

        parsed = extract_last_json_object(clean_stdout)
        if parsed:
            if isinstance(parsed.get("session_id"), str) and parsed["session_id"]:
                session_id = parsed["session_id"]
            if isinstance(parsed.get("response"), str):
                response = parsed["response"].strip()
            elif isinstance(parsed.get("text"), str):
                response = parsed["text"].strip()

        if returncode != 0:
            err_msg = clean_stderr or f"Custom CLI exited with code {returncode}"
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
