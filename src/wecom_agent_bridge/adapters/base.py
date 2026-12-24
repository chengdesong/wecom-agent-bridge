from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import inspect
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Literal

from wecom_agent_bridge.config import BackendConfig, SecretScrubber

ExecutionMode = Literal["readonly", "edit"]

FORBIDDEN_FLAGS: tuple[str, ...] = (
    "--dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox",
    "--yolo",
    "danger-full-access",
)

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_SAFE_MODEL_RE = re.compile(r"^[a-zA-Z0-9 ._()/:-]{1,80}$")

_MAX_STDERR_BYTES = 256 * 1024
_MAX_STDOUT_BYTES = 8 * 1024 * 1024
_SUBPROCESS_STREAM_LIMIT = 4 * 1024 * 1024

_DANGEROUS_OPTION_VALUES: dict[str, frozenset[str]] = {
    "--sandbox": frozenset({"danger-full-access"}),
    "-s": frozenset({"danger-full-access"}),
    "sandbox_mode": frozenset({"danger-full-access"}),
    "--approval-mode": frozenset({"yolo"}),
    "--approval": frozenset({"yolo"}),
    "approval_mode": frozenset({"yolo"}),
    "--permission-mode": frozenset(
        {"bypasspermissions", "dangerously-skip-permissions", "yolo"}
    ),
    "--mode": frozenset(
        {"bypasspermissions", "dangerously-skip-permissions", "yolo"}
    ),
}


class SecurityPolicyError(ValueError):
    """Raised when a command attempts to use a hard-blocked unsafe flag or mode."""


def _strip_quotes(value: str) -> str:
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in {"'", '"'}:
        return stripped[1:-1].strip()
    return stripped


def validate_command_safety(
    cmd: list[str],
    extra_forbidden: tuple[str, ...] = (),
    *,
    skip_indices: frozenset[int] = frozenset(),
) -> None:
    """Validate CLI argv tokens against hard-blocked dangerous flags and modes.

    Indices in ``skip_indices`` (typically positional or ``-p`` user prompt text)
    are excluded so normal user prompts discussing flags do not false-positive,
    while flags injected via config or adapter arguments are strictly rejected.
    """
    forbidden_lower = {
        flag.strip().lower()
        for flag in (*FORBIDDEN_FLAGS, *extra_forbidden)
        if isinstance(flag, str) and flag.strip()
    }

    for idx, raw_token in enumerate(cmd):
        if idx in skip_indices:
            continue

        token = raw_token.strip()
        lower_token = token.lower()

        if lower_token in forbidden_lower:
            raise SecurityPolicyError(
                f"Security policy blocked forbidden flag/value: {raw_token!r}"
            )

        if "=" in token:
            flag_part, raw_val = token.split("=", 1)
            flag_lower = flag_part.strip().lower()
            val_lower = _strip_quotes(raw_val).lower()

            if flag_lower in forbidden_lower:
                raise SecurityPolicyError(
                    f"Security policy blocked forbidden flag: {raw_token!r}"
                )
            if val_lower in forbidden_lower:
                raise SecurityPolicyError(
                    f"Security policy blocked forbidden option value: {raw_token!r}"
                )
            blocked_vals = _DANGEROUS_OPTION_VALUES.get(flag_lower)
            if blocked_vals and val_lower in blocked_vals:
                raise SecurityPolicyError(
                    f"Security policy blocked dangerous option: {raw_token!r}"
                )

        if idx + 1 < len(cmd) and (idx + 1) not in skip_indices:
            next_raw = cmd[idx + 1]
            next_val = _strip_quotes(next_raw).lower()
            blocked_vals = _DANGEROUS_OPTION_VALUES.get(lower_token)
            if blocked_vals and next_val in blocked_vals:
                raise SecurityPolicyError(
                    f"Security policy blocked dangerous flag pair: {raw_token!r} {next_raw!r}"
                )


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI escape sequences from text."""
    if not text:
        return text
    return ANSI_ESCAPE_RE.sub("", text)


def extract_last_json_object(text: str) -> dict[str, Any]:
    """Extract the last valid JSON object (dict) from text, or return an empty dict."""
    cleaned = strip_ansi(text).strip()
    if not cleaned:
        return {}

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    for line in reversed(cleaned.splitlines()):
        candidate = line.strip()
        if not candidate or not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    decoder = json.JSONDecoder()
    last_obj: dict[str, Any] = {}
    pos = 0
    length = len(cleaned)
    while pos < length:
        brace = cleaned.find("{", pos)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, brace)
            if isinstance(obj, dict):
                last_obj = obj
            pos = end
        except json.JSONDecodeError:
            pos = brace + 1
    return last_obj


def summarize_tool_call(
    tool_name: str,
    payload: Any = None,
    *,
    max_len: int = 80,
) -> str:
    """Build a short human-readable status summary for a tool invocation."""
    name = (tool_name or "tool").strip()
    detail = ""
    if isinstance(payload, dict):
        for key in (
            "command",
            "cmd",
            "file_path",
            "path",
            "file",
            "pattern",
            "query",
            "url",
            "title",
            "description",
        ):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                detail = " ".join(val.strip().split())
                break
    elif isinstance(payload, str) and payload.strip():
        detail = " ".join(payload.strip().split())

    summary = f"{name}: {detail}" if detail else name
    if len(summary) > max_len:
        return f"{summary[: max_len - 3]}..."
    return summary


@dataclass(slots=True)
class StreamEvent:
    """Normalized streaming event emitted by an AgentAdapter."""

    kind: str  # "session" | "tool" | "delta" | "final" | "error"
    text: str = ""
    session_id: str = ""
    tool_name: str = ""
    tool_summary: str = ""
    is_error: bool = False


@dataclass(slots=True)
class AgentRunRequest:
    """Parameters for invoking a local coding agent backend."""

    prompt: str
    mode: ExecutionMode
    workspace_dir: Path
    model: str = ""
    agent: str = ""
    session_id: str = ""
    timeout_sec: int = 300
    backend_config: BackendConfig = field(default_factory=BackendConfig)


@dataclass(slots=True)
class AgentRunResult:
    """Structured outcome of an agent run."""

    ok: bool
    status: str
    session_id: str
    response: str
    duration_seconds: float
    error: str = ""


class AgentAdapter(ABC):
    """Base interface for local AI coding agent CLI adapters."""

    name: str = ""
    display_name: str = ""
    default_binary: str = ""
    vendor: str = ""
    supports_streaming: bool = True
    model_aliases: dict[str, str] = {}
    extra_forbidden_flags: tuple[str, ...] = ()

    def resolve_model(self, raw: str) -> str | None:
        """Resolve a model alias or validate a safe raw model identifier."""
        cleaned = raw.strip()
        if not cleaned:
            return None
        alias_map = {k.lower(): v for k, v in self.model_aliases.items()}
        if cleaned.lower() in alias_map:
            return alias_map[cleaned.lower()]
        if _SAFE_MODEL_RE.match(cleaned):
            return cleaned
        return None

    def detect_binary(self, override: str = "") -> str | None:
        """Locate the executable path for this adapter, honoring an explicit override."""
        candidate = override.strip() if isinstance(override, str) else ""
        if candidate:
            expanded = os.path.expanduser(candidate)
            if os.sep in expanded or "/" in expanded:
                path = Path(expanded)
                if path.is_file() and os.access(path, os.X_OK):
                    return str(path)
                return None
            return shutil.which(expanded)
        if not self.default_binary:
            return None
        return shutil.which(self.default_binary)

    def detect_version(self, binary: str) -> str:
        """Return the first non-empty stripped line from ``<binary> --version``."""
        if not binary:
            return ""
        try:
            proc = subprocess.run(
                [binary, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ""

        raw_output = proc.stdout or proc.stderr or ""
        for line in strip_ansi(raw_output).splitlines():
            stripped = line.strip()
            if stripped:
                return stripped[:80]
        return ""

    @abstractmethod
    def build_command(self, req: AgentRunRequest) -> list[str]:
        """Build the subprocess argv list for the given request."""

    def prompt_arg_indices(
        self,
        cmd: list[str],
        req: AgentRunRequest | None = None,
    ) -> frozenset[int]:
        """Return argv indices holding raw user prompt text to skip in flag checks."""
        return frozenset()

    @abstractmethod
    def parse_stream_line(
        self,
        line: str,
        state: dict[str, Any],
    ) -> list[StreamEvent]:
        """Parse one stdout line and return any normalized StreamEvents."""

    @abstractmethod
    def parse_final_output(
        self,
        stdout: str,
        stderr: str,
        returncode: int,
        state: dict[str, Any],
    ) -> AgentRunResult:
        """Assemble the final AgentRunResult once the subprocess finishes."""

    async def terminate_process(self, proc: asyncio.subprocess.Process) -> None:
        """Gracefully terminate a subprocess, escalating to SIGKILL if needed."""
        if proc.returncode is not None:
            return
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        except OSError:
            pass

        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
            return
        except asyncio.TimeoutError:
            pass

        if proc.returncode is not None:
            return
        try:
            proc.kill()
        except ProcessLookupError:
            return
        except OSError:
            pass

        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass

    async def _dispatch_event(
        self,
        event: StreamEvent,
        on_event: Callable[[StreamEvent], Any] | None,
        logger: logging.Logger | None,
    ) -> None:
        if on_event is None:
            return
        try:
            outcome = on_event(event)
            if inspect.isawaitable(outcome):
                await outcome
        except Exception as exc:
            if logger is not None:
                logger.warning("Adapter %s on_event callback failed: %s", self.name, exc)

    @staticmethod
    async def _drain_stream_bounded(
        stream: asyncio.StreamReader | None,
        max_bytes: int,
    ) -> str:
        if stream is None:
            return ""
        chunks: list[bytes] = []
        total = 0
        while True:
            data = await stream.read(4096)
            if not data:
                break
            if total < max_bytes:
                remaining = max_bytes - total
                chunks.append(data[:remaining])
                total += min(len(data), remaining)
        return b"".join(chunks).decode("utf-8", errors="replace")

    async def _run_once(
        self,
        req: AgentRunRequest,
        cmd: list[str],
        scrubber: SecretScrubber | None = None,
        on_event: Callable[[StreamEvent], Any] | None = None,
        logger: logging.Logger | None = None,
    ) -> tuple[AgentRunResult, dict[str, Any]]:
        """Execute a validated command once with live stdout streaming."""
        start_ts = time.monotonic()
        state: dict[str, Any] = {
            "session_id": req.session_id,
            "text_parts": [],
            "num_turns": 0,
        }

        workspace_dir = Path(req.workspace_dir)
        if not workspace_dir.is_dir():
            err_msg = f"Workspace directory does not exist: {workspace_dir}"
            if scrubber is not None:
                err_msg = scrubber.scrub(err_msg)
            return (
                AgentRunResult(
                    ok=False,
                    status="WORKSPACE_MISSING",
                    session_id=req.session_id,
                    response="",
                    duration_seconds=round(time.monotonic() - start_ts, 3),
                    error=err_msg,
                ),
                state,
            )

        skip_indices = self.prompt_arg_indices(cmd, req)
        validate_command_safety(
            cmd,
            extra_forbidden=self.extra_forbidden_flags,
            skip_indices=skip_indices,
        )

        env = dict(os.environ)
        if req.backend_config.env:
            env.update(req.backend_config.env)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(workspace_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                limit=_SUBPROCESS_STREAM_LIMIT,
            )
        except (FileNotFoundError, PermissionError, OSError) as exc:
            err_msg = f"Failed to start {self.display_name or self.name} ({cmd[0]}): {exc}"
            if scrubber is not None:
                err_msg = scrubber.scrub(err_msg)
            return (
                AgentRunResult(
                    ok=False,
                    status="BINARY_NOT_FOUND",
                    session_id=req.session_id,
                    response="",
                    duration_seconds=round(time.monotonic() - start_ts, 3),
                    error=err_msg,
                ),
                state,
            )

        stdout_chunks: list[str] = []
        stdout_bytes = 0
        stderr_task = asyncio.create_task(
            self._drain_stream_bounded(proc.stderr, _MAX_STDERR_BYTES)
        )

        async def _stream_stdout_and_wait() -> tuple[int, str]:
            nonlocal stdout_bytes
            assert proc.stdout is not None
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                decoded = raw_line.decode("utf-8", errors="replace")
                if stdout_bytes < _MAX_STDOUT_BYTES:
                    stdout_chunks.append(decoded)
                    stdout_bytes += len(raw_line)

                events = self.parse_stream_line(decoded, state)
                for ev in events:
                    if ev.session_id:
                        state["session_id"] = ev.session_id
                    await self._dispatch_event(ev, on_event, logger)

            returncode = await proc.wait()
            stderr_text = await stderr_task
            return returncode, stderr_text

        outer_timeout = max(1, req.timeout_sec) + 15
        try:
            returncode, stderr_text = await asyncio.wait_for(
                _stream_stdout_and_wait(),
                timeout=outer_timeout,
            )
        except asyncio.TimeoutError:
            await self.terminate_process(proc)
            stderr_task.cancel()
            try:
                await stderr_task
            except (asyncio.CancelledError, Exception):
                pass
            err_msg = f"Agent execution timed out after {req.timeout_sec}s."
            if scrubber is not None:
                err_msg = scrubber.scrub(err_msg)
            return (
                AgentRunResult(
                    ok=False,
                    status="TIMEOUT",
                    session_id=str(state.get("session_id") or req.session_id),
                    response="",
                    duration_seconds=round(time.monotonic() - start_ts, 3),
                    error=err_msg,
                ),
                state,
            )
        except asyncio.CancelledError:
            await self.terminate_process(proc)
            stderr_task.cancel()
            try:
                await stderr_task
            except (asyncio.CancelledError, Exception):
                pass
            raise

        stdout_text = "".join(stdout_chunks)
        result = self.parse_final_output(stdout_text, stderr_text, returncode, state)
        if result.duration_seconds <= 0:
            result.duration_seconds = round(time.monotonic() - start_ts, 3)
        if not result.session_id and state.get("session_id"):
            result.session_id = str(state["session_id"])

        if scrubber is not None:
            result.response = scrubber.scrub(result.response)
            result.error = scrubber.scrub(result.error)

        return result, state

    async def run(
        self,
        req: AgentRunRequest,
        scrubber: SecretScrubber | None = None,
        on_event: Callable[[StreamEvent], Any] | None = None,
        logger: logging.Logger | None = None,
    ) -> AgentRunResult:
        """Build the command and execute the agent request."""
        cmd = self.build_command(req)
        result, _ = await self._run_once(
            req,
            cmd,
            scrubber=scrubber,
            on_event=on_event,
            logger=logger,
        )
        return result
