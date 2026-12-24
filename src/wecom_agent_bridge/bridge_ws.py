from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
import json
import logging
from pathlib import Path
import time
from typing import Any, cast

from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

from wecom_agent_bridge.adapters.base import (
    AgentAdapter,
    AgentRunRequest,
    ExecutionMode,
    SecurityPolicyError,
    StreamEvent,
)
from wecom_agent_bridge.adapters.registry import get_adapter
from wecom_agent_bridge.config import BridgeConfig, BridgeCredentials, SecretScrubber
from wecom_agent_bridge.policy_gate import GateDecision, PolicyGate
from wecom_agent_bridge.protocol import (
    AckFrame,
    InboundMessage,
    WsCmd,
    build_ping_frame,
    build_send_markdown_frame,
    build_stream_reply_frame,
    build_subscribe_frame,
    generate_req_id,
    is_ack_frame,
    is_disconnected_event,
    parse_ack_frame,
    parse_inbound_message,
    split_markdown_chunks,
)

MAX_DEDUP_MSGIDS = 500
MAX_AUTH_FAILURES = 3
MAX_BACKOFF_SEC = 60.0
ACK_TIMEOUT_SEC = 10.0
MAX_PROGRESS_WINDOW_SEC = 300.0
STREAM_CHUNK_MAX_BYTES = 18000

_PREVIEW_SAFETY_MARGIN_BYTES = 1024
_WRITE_INTENT_HINT = (
    "\n\n---\n"
    "💡 *Read-only mode active. To apply edits or run write commands, send "
    "`/exec <instruction>` followed by `/confirm <CODE>`.*\n"
    "*（当前为只读模式。如需修改文件或执行写操作，请发送 `/exec <指令>` 并使用 `/confirm <验证码>` 确认。）*"
)


class BridgeAuthError(RuntimeError):
    """Raised when WeCom Smart Bot WebSocket authentication fails."""


class BridgeSendError(RuntimeError):
    """Raised when sending a WebSocket frame or receiving its ACK fails."""


def _truncate_tail_utf8(text: str, max_bytes: int) -> str:
    """Keep the UTF-8 safe tail of ``text`` within ``max_bytes``, prefixed with ``...\\n``."""
    if max_bytes <= 0 or not text:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text

    prefix = "...\n"
    prefix_bytes = len(prefix.encode("utf-8"))
    budget = max_bytes - prefix_bytes
    if budget <= 0:
        return ""

    tail_bytes = encoded[-budget:]
    # Skip any UTF-8 continuation bytes (10xxxxxx) at the start of the slice.
    idx = 0
    while idx < len(tail_bytes) and (tail_bytes[idx] & 0xC0) == 0x80:
        idx += 1
    decoded_tail = tail_bytes[idx:].decode("utf-8", errors="ignore")
    return f"{prefix}{decoded_tail}"


class StreamThrottler:
    """Buffers streaming tool/text events and pushes throttled WeCom stream card updates."""

    def __init__(
        self,
        send_update: Callable[[str], Awaitable[None]] | None = None,
        *,
        mode_label: str = "readonly",
        backend_label: str = "",
        flush_interval_sec: float = 1.5,
        progress_interval_sec: float = 15.0,
        max_progress_window_sec: float = MAX_PROGRESS_WINDOW_SEC,
        scrubber: SecretScrubber | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._send_update = send_update
        self.mode_label = mode_label
        self.backend_label = backend_label
        self.flush_interval_sec = max(0.05, float(flush_interval_sec))
        self.progress_interval_sec = max(1.0, float(progress_interval_sec))
        self.max_progress_window_sec = max(1.0, float(max_progress_window_sec))
        self._scrubber = scrubber
        self._logger = logger or logging.getLogger(__name__)

        self._recent_tools: deque[str] = deque(maxlen=3)
        self._text_parts: list[str] = []
        self._dirty = False
        self._last_sent = ""
        self._start_ts = time.monotonic()
        self._last_flush_ts = self._start_ts
        self._stopped = False
        self._task: asyncio.Task[None] | None = None

    def _scrub(self, text: str) -> str:
        return self._scrubber.scrub(text) if self._scrubber is not None else text

    def on_event(self, event: StreamEvent) -> None:
        """Record a normalized StreamEvent into the throttler buffer."""
        if event.kind == "tool":
            summary = (event.tool_summary or event.tool_name).strip()
            if summary:
                self._recent_tools.append(summary)
                self._dirty = True
        elif event.kind == "delta" and event.text:
            self._text_parts.append(event.text)
            self._dirty = True
        elif event.kind == "error" and event.text:
            short_err = " ".join(event.text.strip().split())[:100]
            if short_err:
                self._recent_tools.append(f"Error: {short_err}")
                self._dirty = True

    def render_snapshot(self, elapsed_sec: float, mode_label: str) -> str:
        """Render a compact, byte-bounded WeCom markdown snapshot of current progress."""
        secs = max(0, int(elapsed_sec))
        meta = f"{self.backend_label} · {mode_label}" if self.backend_label else mode_label
        sections: list[str] = [f"⏳ Running ({meta} · {secs}s)..."]

        if self._recent_tools:
            tool_lines = ["**Recent activity:**"]
            for entry in self._recent_tools:
                safe_entry = self._scrub(entry).replace("`", "'")
                tool_lines.append(f"- `{safe_entry}`")
            sections.append("\n".join(tool_lines))

        header_block = "\n\n".join(sections)
        accumulated = self._scrub("".join(self._text_parts)).strip()

        if accumulated:
            max_total = STREAM_CHUNK_MAX_BYTES - _PREVIEW_SAFETY_MARGIN_BYTES
            header_bytes = len(header_block.encode("utf-8")) + 2
            remaining_budget = max(256, max_total - header_bytes)
            preview = _truncate_tail_utf8(accumulated, remaining_budget)
            rendered = f"{header_block}\n\n{preview}"
        else:
            rendered = header_block

        return self._scrub(rendered)

    def start(self) -> None:
        """Start the background flush/heartbeat loop."""
        if self._send_update is None or self._task is not None:
            return
        self._start_ts = time.monotonic()
        self._last_flush_ts = self._start_ts
        self._stopped = False
        self._task = asyncio.create_task(self._flush_loop())

    async def stop(self) -> None:
        """Stop the background flush loop and wait for cleanup."""
        self._stopped = True
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _push_snapshot(self, now: float) -> None:
        if self._send_update is None:
            return
        snapshot = self.render_snapshot(now - self._start_ts, self.mode_label)
        if snapshot == self._last_sent:
            self._dirty = False
            return
        try:
            await self._send_update(snapshot)
            self._last_sent = snapshot
            self._last_flush_ts = now
            self._dirty = False
        except Exception as exc:
            self._logger.debug("StreamThrottler update failed: %s", exc)

    async def _flush_loop(self) -> None:
        poll_interval = min(self.flush_interval_sec, 0.5)
        while not self._stopped:
            await asyncio.sleep(poll_interval)
            if self._stopped:
                break
            now = time.monotonic()
            elapsed = now - self._start_ts
            if elapsed > self.max_progress_window_sec:
                break

            since_last = now - self._last_flush_ts
            if self._dirty and since_last >= self.flush_interval_sec:
                await self._push_snapshot(now)
            elif since_last >= self.progress_interval_sec:
                await self._push_snapshot(now)


class WeComBridgeClient:
    """Async WebSocket client bridging WeCom Smart Bot callbacks to local AgentAdapters."""

    def __init__(
        self,
        config: BridgeConfig,
        credentials: BridgeCredentials,
        policy_gate: PolicyGate,
        adapter_resolver: Callable[[str], AgentAdapter] | None = None,
        scrubber: SecretScrubber | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.credentials = credentials
        self.policy_gate = policy_gate
        self.adapter_resolver: Callable[[str], AgentAdapter] = (
            adapter_resolver or get_adapter
        )
        self.scrubber = scrubber or SecretScrubber(
            bot_id=credentials.bot_id,
            secret=credentials.secret,
        )
        self.logger = logger or logging.getLogger(__name__)

        self._ws: Any = None
        self._stop_event = asyncio.Event()
        self._pending_acks: dict[str, asyncio.Future[AckFrame]] = {}
        self._req_locks: dict[str, asyncio.Lock] = {}
        self._dedup_msgids: OrderedDict[str, None] = OrderedDict()
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._callback_tasks: set[asyncio.Task[None]] = set()

        self.kicked_by_new_connection = False
        self._consecutive_auth_failures = 0
        self._exit_code = 0

    def request_stop(self) -> None:
        """Signal the bridge client to stop cleanly."""
        self._stop_event.set()

    def _is_duplicate_msgid(self, msgid: str) -> bool:
        if not msgid:
            return False
        if msgid in self._dedup_msgids:
            self._dedup_msgids.move_to_end(msgid)
            return True
        self._dedup_msgids[msgid] = None
        while len(self._dedup_msgids) > MAX_DEDUP_MSGIDS:
            self._dedup_msgids.popitem(last=False)
        return False

    def _fail_all_pending_acks(self, exc: Exception) -> None:
        pending = list(self._pending_acks.values())
        self._pending_acks.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    async def send_frame_and_wait_ack(
        self,
        frame: dict[str, Any],
        timeout: float = ACK_TIMEOUT_SEC,
    ) -> AckFrame:
        """Send a JSON frame and wait for its matching req_id ACK, serialized per req_id."""
        headers = frame.get("headers")
        if not isinstance(headers, dict) or not headers.get("req_id"):
            raise BridgeSendError("Frame missing headers.req_id")
        req_id = str(headers["req_id"])

        lock = self._req_locks.setdefault(req_id, asyncio.Lock())
        async with lock:
            ws = self._ws
            if ws is None:
                raise BridgeSendError("WebSocket is not connected")

            loop = asyncio.get_running_loop()
            fut: asyncio.Future[AckFrame] = loop.create_future()
            self._pending_acks[req_id] = fut
            try:
                payload = json.dumps(frame, ensure_ascii=False)
                await ws.send(payload)
                return await asyncio.wait_for(fut, timeout=timeout)
            except asyncio.TimeoutError as exc:
                raise BridgeSendError(
                    f"Timed out waiting for ACK (req_id={req_id})"
                ) from exc
            except BridgeSendError:
                raise
            except Exception as exc:
                raise BridgeSendError(
                    f"Failed sending frame (req_id={req_id}): {exc}"
                ) from exc
            finally:
                self._pending_acks.pop(req_id, None)

    async def _send_stream_reply(
        self,
        callback_req_id: str,
        stream_id: str,
        content: str,
        *,
        finish: bool,
    ) -> None:
        scrubbed = self.scrubber.scrub(content)
        frame = build_stream_reply_frame(
            callback_req_id=callback_req_id,
            stream_id=stream_id,
            content=scrubbed,
            finish=finish,
        )
        ack = await self.send_frame_and_wait_ack(frame)
        if not ack.ok:
            raise BridgeSendError(
                f"aibot_respond_msg failed: errcode={ack.errcode} errmsg={ack.errmsg}"
            )

    async def _send_markdown_followup(self, chatid: str, content: str) -> None:
        scrubbed = self.scrubber.scrub(content)
        frame = build_send_markdown_frame(chatid=chatid, content=scrubbed)
        ack = await self.send_frame_and_wait_ack(frame)
        if not ack.ok:
            raise BridgeSendError(
                f"aibot_send_msg failed: errcode={ack.errcode} errmsg={ack.errmsg}"
            )

    async def _send_final_reply(
        self,
        msg: InboundMessage,
        stream_id: str,
        content: str,
    ) -> None:
        scrubbed = self.scrubber.scrub(content)
        chunks = split_markdown_chunks(scrubbed, max_bytes=STREAM_CHUNK_MAX_BYTES)
        if not chunks:
            chunks = ["(Empty response)"]

        await self._send_stream_reply(
            msg.req_id,
            stream_id,
            chunks[0],
            finish=True,
        )
        for chunk in chunks[1:]:
            await self._send_markdown_followup(msg.chatid, chunk)

    async def _handle_callback(self, frame: dict[str, Any]) -> None:
        msg = parse_inbound_message(
            frame,
            bot_mention_names=self.config.bot_mention_names,
        )
        if msg is None:
            return
        if self._is_duplicate_msgid(msg.msgid):
            self.logger.debug("Ignoring duplicate msgid=%s", msg.msgid)
            return

        if msg.unsupported_reason:
            auth = self.policy_gate.authorize(
                msg.userid,
                chattype=msg.chattype,
                is_mentioned=msg.is_mentioned,
            )
            if auth == "ignore":
                return
            reply_text = (
                "Access denied: your user ID is not authorized to use this bridge."
                if auth == "deny"
                else msg.unsupported_reason
            )
            try:
                await self._send_final_reply(msg, generate_req_id("stream"), reply_text)
            except BridgeSendError as exc:
                self.logger.warning("Failed sending unsupported notice: %s", exc)
            finally:
                self._req_locks.pop(msg.req_id, None)
            return

        active_task = self._active_tasks.get(msg.userid)
        is_busy = active_task is not None and not active_task.done()

        decision = self.policy_gate.evaluate(
            userid=msg.userid,
            text=msg.text,
            chattype=msg.chattype,
            is_mentioned=msg.is_mentioned,
            is_busy=is_busy,
        )

        if decision.kind == "ignore":
            return

        if decision.kind == "reply":
            try:
                await self._send_final_reply(
                    msg,
                    generate_req_id("stream"),
                    decision.reply_text,
                )
            except BridgeSendError as exc:
                self.logger.warning("Failed sending reply frame: %s", exc)
            finally:
                self._req_locks.pop(msg.req_id, None)
            return

        if decision.kind == "cancel":
            was_running = False
            if active_task is not None and not active_task.done():
                was_running = True
                active_task.cancel()
            reply_text = (
                "🛑 Task cancelled."
                if was_running
                else decision.reply_text
            )
            try:
                await self._send_final_reply(
                    msg,
                    generate_req_id("stream"),
                    reply_text,
                )
            except BridgeSendError as exc:
                self.logger.warning("Failed sending cancel ack frame: %s", exc)
            finally:
                self._req_locks.pop(msg.req_id, None)
            return

        if decision.kind == "run_agent":
            if is_busy:
                busy_msg = (
                    "⏳ A task is already running for your account. "
                    "Send `/status` to check progress or `/cancel` to abort it."
                )
                try:
                    await self._send_final_reply(msg, generate_req_id("stream"), busy_msg)
                except BridgeSendError as exc:
                    self.logger.warning("Failed sending busy notice: %s", exc)
                finally:
                    self._req_locks.pop(msg.req_id, None)
                return

            task = asyncio.create_task(self._execute_agent_task(msg, decision))
            self._active_tasks[msg.userid] = task

    async def _execute_agent_task(
        self,
        msg: InboundMessage,
        decision: GateDecision,
    ) -> None:
        stream_id = generate_req_id("stream")
        throttler: StreamThrottler | None = None
        current_task = asyncio.current_task()

        try:
            try:
                await self._send_stream_reply(
                    msg.req_id,
                    stream_id,
                    f"⏳ Running ({decision.backend} · {decision.mode})...",
                    finish=False,
                )
            except BridgeSendError as exc:
                self.logger.warning("Failed sending initial thinking frame: %s", exc)

            adapter = self.adapter_resolver(decision.backend)

            async def _push_update(snapshot: str) -> None:
                await self._send_stream_reply(
                    msg.req_id,
                    stream_id,
                    snapshot,
                    finish=False,
                )

            throttler = StreamThrottler(
                send_update=_push_update,
                mode_label=decision.mode,
                backend_label=decision.backend,
                flush_interval_sec=self.config.stream_flush_interval_sec,
                progress_interval_sec=float(self.config.stream_progress_interval_sec),
                scrubber=self.scrubber,
                logger=self.logger,
            )
            throttler.start()

            req = AgentRunRequest(
                prompt=decision.prompt,
                mode=cast(ExecutionMode, decision.mode),
                workspace_dir=Path(decision.workspace_path),
                model=decision.model,
                agent=decision.agent,
                session_id=decision.session_id,
                timeout_sec=self.config.agent_timeout_sec,
                backend_config=self.config.get_backend_config(decision.backend),
            )

            result = await adapter.run(
                req,
                scrubber=self.scrubber,
                on_event=throttler.on_event,
                logger=self.logger,
            )

            await throttler.stop()
            throttler = None

            if result.session_id:
                self.policy_gate.set_session_id(
                    msg.userid,
                    decision.backend,
                    result.session_id,
                )

            if result.ok:
                reply = result.response.strip() or "(No output returned by agent.)"
            else:
                err_detail = result.error.strip() or result.status
                err_banner = f"❌ Agent error ({result.status}): {err_detail}"
                reply = (
                    f"{result.response.strip()}\n\n{err_banner}"
                    if result.response.strip()
                    else err_banner
                )

            if decision.write_intent_hint and decision.mode == "readonly":
                reply = f"{reply}{_WRITE_INTENT_HINT}"

            await self._send_final_reply(msg, stream_id, reply)

        except asyncio.CancelledError:
            if throttler is not None:
                await throttler.stop()
                throttler = None
            try:
                await self._send_final_reply(msg, stream_id, "🛑 Task cancelled.")
            except Exception as exc:
                self.logger.debug("Failed sending cancellation frame: %s", exc)
            return

        except SecurityPolicyError as exc:
            if throttler is not None:
                await throttler.stop()
                throttler = None
            try:
                await self._send_final_reply(
                    msg,
                    stream_id,
                    f"🛡️ Blocked by security policy: {exc}",
                )
            except Exception as send_exc:
                self.logger.warning("Failed sending policy error frame: %s", send_exc)

        except Exception as exc:
            if throttler is not None:
                await throttler.stop()
                throttler = None
            self.logger.exception("Unhandled error running backend %s", decision.backend)
            try:
                await self._send_final_reply(
                    msg,
                    stream_id,
                    f"❌ Bridge internal error: {exc}",
                )
            except Exception as send_exc:
                self.logger.warning("Failed sending internal error frame: %s", send_exc)

        finally:
            if throttler is not None:
                await throttler.stop()
            if self._active_tasks.get(msg.userid) is current_task:
                self._active_tasks.pop(msg.userid, None)
            self._req_locks.pop(msg.req_id, None)

    async def _heartbeat_loop(self, ws: Any) -> None:
        missed = 0
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=float(self.config.heartbeat_interval_sec),
                )
                return
            except asyncio.TimeoutError:
                pass

            if self._stop_event.is_set():
                return

            try:
                ack = await self.send_frame_and_wait_ack(build_ping_frame())
                if ack.ok:
                    missed = 0
                else:
                    missed += 1
                    self.logger.warning(
                        "Heartbeat ACK returned error (missed=%d): errcode=%s errmsg=%s",
                        missed,
                        ack.errcode,
                        ack.errmsg,
                    )
            except BridgeSendError as exc:
                missed += 1
                self.logger.warning("Heartbeat failed (missed=%d): %s", missed, exc)

            if missed >= 2:
                self.logger.warning(
                    "Missed 2 consecutive heartbeats; closing WebSocket to reconnect."
                )
                try:
                    await ws.close()
                except Exception:
                    pass
                return

    async def _recv_loop(self, ws: Any) -> None:
        async for raw_message in ws:
            if isinstance(raw_message, bytes):
                raw_text = raw_message.decode("utf-8", errors="replace")
            else:
                raw_text = str(raw_message)

            try:
                frame = json.loads(raw_text)
            except json.JSONDecodeError:
                self.logger.warning("Ignoring non-JSON WebSocket frame")
                continue

            if not isinstance(frame, dict):
                continue

            if is_ack_frame(frame):
                ack = parse_ack_frame(frame)
                if ack is not None and ack.req_id:
                    fut = self._pending_acks.get(ack.req_id)
                    if fut is not None and not fut.done():
                        fut.set_result(ack)
                continue

            if is_disconnected_event(frame):
                self.logger.warning(
                    "Received disconnected_event (kicked by another connection); stopping cleanly."
                )
                self.kicked_by_new_connection = True
                self._exit_code = 0
                self._stop_event.set()
                self._fail_all_pending_acks(
                    BridgeSendError("Disconnected by server (disconnected_event)")
                )
                try:
                    await ws.close()
                except Exception:
                    pass
                return

            if frame.get("cmd") == WsCmd.CALLBACK:
                cb_task = asyncio.create_task(self._handle_callback(frame))
                self._callback_tasks.add(cb_task)
                cb_task.add_done_callback(self._callback_tasks.discard)

    async def _run_session(self) -> bool:
        """Connect, subscribe, and pump frames until closed or stopped.

        Returns True if authentication succeeded during this session.
        """
        subscribed = False
        async with ws_connect(self.config.ws_url, ping_interval=None) as ws:
            self._ws = ws
            recv_task = asyncio.create_task(self._recv_loop(ws))
            heartbeat_task: asyncio.Task[None] | None = None
            stop_wait_task: asyncio.Task[bool] | None = None
            try:
                sub_frame = build_subscribe_frame(
                    bot_id=self.credentials.bot_id,
                    secret=self.credentials.secret,
                )
                ack = await self.send_frame_and_wait_ack(sub_frame)
                if not ack.ok:
                    raise BridgeAuthError(
                        f"aibot_subscribe failed: errcode={ack.errcode} errmsg={ack.errmsg}"
                    )

                subscribed = True
                self._consecutive_auth_failures = 0
                self.logger.info("Connected and subscribed to WeCom WebSocket.")

                heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))
                stop_wait_task = asyncio.create_task(self._stop_event.wait())

                done, _ = await asyncio.wait(
                    {recv_task, stop_wait_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if stop_wait_task in done and not recv_task.done():
                    try:
                        await ws.close()
                    except Exception:
                        pass
                if recv_task in done:
                    # Surface unexpected exceptions other than normal ConnectionClosed.
                    exc = recv_task.exception()
                    if exc is not None and not isinstance(exc, ConnectionClosed):
                        raise exc
            finally:
                self._ws = None
                self._fail_all_pending_acks(BridgeSendError("WebSocket connection closed"))
                for task in (heartbeat_task, stop_wait_task, recv_task):
                    if task is not None and not task.done():
                        task.cancel()
                        try:
                            await task
                        except (asyncio.CancelledError, ConnectionClosed, Exception):
                            pass
        return subscribed

    async def _cancel_all_active_tasks(self) -> None:
        tasks = [t for t in self._active_tasks.values() if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._active_tasks.clear()

        cb_tasks = [t for t in self._callback_tasks if not t.done()]
        for task in cb_tasks:
            task.cancel()
        if cb_tasks:
            await asyncio.gather(*cb_tasks, return_exceptions=True)
        self._callback_tasks.clear()

    async def run_forever(self) -> int:
        """Run the bridge with exponential backoff reconnect until stopped or fatal auth failure."""
        backoff = 2.0
        try:
            while not self._stop_event.is_set():
                try:
                    subscribed = await self._run_session()
                    if subscribed:
                        backoff = 2.0
                except BridgeAuthError as exc:
                    self._consecutive_auth_failures += 1
                    self.logger.error(
                        "Authentication failure (%d/%d): %s",
                        self._consecutive_auth_failures,
                        MAX_AUTH_FAILURES,
                        self.scrubber.scrub(str(exc)),
                    )
                    if self._consecutive_auth_failures >= MAX_AUTH_FAILURES:
                        self._exit_code = 2
                        return 2
                except asyncio.CancelledError:
                    self._stop_event.set()
                    break
                except Exception as exc:
                    self.logger.warning(
                        "WebSocket session ended with error: %s",
                        self.scrubber.scrub(str(exc)),
                    )

                if self.kicked_by_new_connection or self._stop_event.is_set():
                    break

                self.logger.info("Reconnecting in %.1fs...", backoff)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                    break
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2.0, MAX_BACKOFF_SEC)
        finally:
            await self._cancel_all_active_tasks()

        return self._exit_code


async def run_coexistence_probe(
    config: BridgeConfig,
    credentials: BridgeCredentials,
    duration_sec: float = 10.0,
    concurrent_cmd: list[str] | None = None,
) -> dict[str, Any]:
    """Probe whether the WeCom WS session stays alive alongside an optional CLI command.

    Returns a dict with ``verdict`` in:
    ``COEXIST_OK`` | ``CONFLICT_KICKED`` | ``AUTH_FAILED`` | ``CLI_FAILED`` | ``WS_ERROR``.
    """
    scrubber = SecretScrubber(bot_id=credentials.bot_id, secret=credentials.secret)
    start_ts = time.monotonic()
    pending_acks: dict[str, asyncio.Future[AckFrame]] = {}
    kicked_event = asyncio.Event()
    cli_returncode: int | None = None
    cli_error = ""

    async def _send_ack(ws: Any, frame: dict[str, Any]) -> AckFrame:
        req_id = str(frame["headers"]["req_id"])
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[AckFrame] = loop.create_future()
        pending_acks[req_id] = fut
        try:
            await ws.send(json.dumps(frame, ensure_ascii=False))
            return await asyncio.wait_for(fut, timeout=ACK_TIMEOUT_SEC)
        finally:
            pending_acks.pop(req_id, None)

    async def _reader(ws: Any) -> None:
        async for raw_message in ws:
            raw_text = (
                raw_message.decode("utf-8", errors="replace")
                if isinstance(raw_message, bytes)
                else str(raw_message)
            )
            try:
                frame = json.loads(raw_text)
            except json.JSONDecodeError:
                continue
            if not isinstance(frame, dict):
                continue
            if is_ack_frame(frame):
                ack = parse_ack_frame(frame)
                if ack is not None and ack.req_id:
                    fut = pending_acks.get(ack.req_id)
                    if fut is not None and not fut.done():
                        fut.set_result(ack)
            elif is_disconnected_event(frame):
                kicked_event.set()
                for fut in list(pending_acks.values()):
                    if not fut.done():
                        fut.set_exception(BridgeSendError("disconnected_event"))
                return

    try:
        async with ws_connect(config.ws_url, ping_interval=None) as ws:
            reader_task = asyncio.create_task(_reader(ws))
            try:
                sub_ack = await _send_ack(
                    ws,
                    build_subscribe_frame(credentials.bot_id, credentials.secret),
                )
                if not sub_ack.ok:
                    return {
                        "verdict": "AUTH_FAILED",
                        "ok": False,
                        "errcode": sub_ack.errcode,
                        "errmsg": scrubber.scrub(sub_ack.errmsg),
                        "duration_seconds": round(time.monotonic() - start_ts, 3),
                    }

                if concurrent_cmd:
                    try:
                        proc = await asyncio.create_subprocess_exec(
                            *concurrent_cmd,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        _, stderr_bytes = await asyncio.wait_for(
                            proc.communicate(),
                            timeout=max(duration_sec, 30.0),
                        )
                        cli_returncode = proc.returncode
                        if cli_returncode != 0:
                            cli_error = scrubber.scrub(
                                stderr_bytes.decode("utf-8", errors="replace").strip()
                            )
                    except Exception as exc:
                        cli_returncode = -1
                        cli_error = scrubber.scrub(str(exc))

                if kicked_event.is_set():
                    return {
                        "verdict": "CONFLICT_KICKED",
                        "ok": False,
                        "cli_returncode": cli_returncode,
                        "duration_seconds": round(time.monotonic() - start_ts, 3),
                    }

                try:
                    ping_ack = await _send_ack(ws, build_ping_frame())
                except BridgeSendError:
                    if kicked_event.is_set():
                        return {
                            "verdict": "CONFLICT_KICKED",
                            "ok": False,
                            "cli_returncode": cli_returncode,
                            "duration_seconds": round(time.monotonic() - start_ts, 3),
                        }
                    raise

                if not ping_ack.ok:
                    return {
                        "verdict": "WS_ERROR",
                        "ok": False,
                        "error": scrubber.scrub(
                            f"Post-command ping failed: errcode={ping_ack.errcode} errmsg={ping_ack.errmsg}"
                        ),
                        "duration_seconds": round(time.monotonic() - start_ts, 3),
                    }

                remaining = max(0.0, duration_sec - (time.monotonic() - start_ts))
                if remaining > 0 and not kicked_event.is_set():
                    try:
                        await asyncio.wait_for(kicked_event.wait(), timeout=remaining)
                    except asyncio.TimeoutError:
                        pass

                if kicked_event.is_set():
                    return {
                        "verdict": "CONFLICT_KICKED",
                        "ok": False,
                        "cli_returncode": cli_returncode,
                        "duration_seconds": round(time.monotonic() - start_ts, 3),
                    }

                if cli_returncode is not None and cli_returncode != 0:
                    return {
                        "verdict": "CLI_FAILED",
                        "ok": False,
                        "cli_returncode": cli_returncode,
                        "error": cli_error or f"Concurrent command exited with code {cli_returncode}",
                        "duration_seconds": round(time.monotonic() - start_ts, 3),
                    }

                return {
                    "verdict": "COEXIST_OK",
                    "ok": True,
                    "cli_returncode": cli_returncode,
                    "duration_seconds": round(time.monotonic() - start_ts, 3),
                }
            finally:
                if not reader_task.done():
                    reader_task.cancel()
                    try:
                        await reader_task
                    except (asyncio.CancelledError, ConnectionClosed, Exception):
                        pass
    except Exception as exc:
        if kicked_event.is_set():
            return {
                "verdict": "CONFLICT_KICKED",
                "ok": False,
                "cli_returncode": cli_returncode,
                "duration_seconds": round(time.monotonic() - start_ts, 3),
            }
        return {
            "verdict": "WS_ERROR",
            "ok": False,
            "error": scrubber.scrub(str(exc)),
            "duration_seconds": round(time.monotonic() - start_ts, 3),
        }
