from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from websockets.asyncio.server import serve as ws_serve

from wecom_agent_bridge.adapters.base import (
    AgentAdapter,
    AgentRunRequest,
    AgentRunResult,
    StreamEvent,
)
from wecom_agent_bridge.bridge_ws import WeComBridgeClient, run_coexistence_probe
from wecom_agent_bridge.config import BridgeConfig, BridgeCredentials
from wecom_agent_bridge.policy_gate import PolicyGate
from wecom_agent_bridge.protocol import WsCmd


class _StreamingFakeAdapter(AgentAdapter):
    name = "claude"
    display_name = "Fake Claude"
    default_binary = "fake"
    vendor = "Test"

    def __init__(
        self,
        *,
        response_text: str = "Final answer",
        session_id: str = "sid_persisted_1",
        delay_sec: float = 0.25,
        emit_events: bool = True,
    ) -> None:
        self.response_text = response_text
        self.session_id = session_id
        self.delay_sec = delay_sec
        self.emit_events = emit_events
        self.call_count = 0
        self.cancelled = False
        self.started_event = asyncio.Event()

    def build_command(self, req: AgentRunRequest) -> list[str]:
        return ["fake"]

    def parse_stream_line(self, line: str, state: dict) -> list[StreamEvent]:
        return []

    def parse_final_output(self, stdout: str, stderr: str, returncode: int, state: dict) -> AgentRunResult:
        return AgentRunResult(ok=True, status="OK", session_id=self.session_id, response=self.response_text, duration_seconds=0.1)

    async def run(self, req: AgentRunRequest, scrubber=None, on_event=None, logger=None) -> AgentRunResult:
        self.call_count += 1
        self.started_event.set()
        try:
            if self.emit_events and on_event is not None:
                on_event(StreamEvent(kind="tool", tool_name="Read", tool_summary="Read: main.py"))
                on_event(StreamEvent(kind="delta", text="Working on it..."))
            await asyncio.sleep(self.delay_sec)
            return AgentRunResult(
                ok=True,
                status="OK",
                session_id=self.session_id,
                response=self.response_text,
                duration_seconds=0.1,
            )
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def _make_callback_frame(req_id: str, msgid: str, userid: str, text: str) -> dict:
    return {
        "cmd": WsCmd.CALLBACK,
        "headers": {"req_id": req_id},
        "body": {
            "msgid": msgid,
            "aibotid": "test_bot_id",
            "from": {"userid": userid},
            "chattype": "single",
            "msgtype": "text",
            "text": {"content": text},
        },
    }


class TestWeComBridgeWS(unittest.IsolatedAsyncioTestCase):
    async def test_subscribe_streaming_final_reply_session_and_dedup(self) -> None:
        received_frames: list[dict] = []
        done_event = asyncio.Event()

        async def handler(ws):
            raw = await ws.recv()
            sub = json.loads(raw)
            received_frames.append(sub)
            await ws.send(json.dumps({"headers": {"req_id": sub["headers"]["req_id"]}, "errcode": 0, "errmsg": "ok"}))

            # Send a message and a duplicate of the same msgid.
            cb = _make_callback_frame("cb_req_1", "dup_msg_1", "alice", "analyze repo")
            await ws.send(json.dumps(cb))
            await ws.send(json.dumps(cb))

            async for raw_msg in ws:
                frame = json.loads(raw_msg)
                received_frames.append(frame)
                await ws.send(json.dumps({"headers": {"req_id": frame["headers"]["req_id"]}, "errcode": 0, "errmsg": "ok"}))
                if (
                    frame.get("cmd") == WsCmd.RESPONSE
                    and frame.get("body", {}).get("stream", {}).get("finish") is True
                ):
                    done_event.set()

        with tempfile.TemporaryDirectory() as tmpdir:
            async with ws_serve(handler, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                cfg = BridgeConfig(
                    ws_url=f"ws://127.0.0.1:{port}",
                    default_backend="claude",
                    workspaces={"default": tmpdir},
                    allowed_userids=["alice"],
                    stream_flush_interval_sec=0.06,
                    stream_progress_interval_sec=1,
                )
                creds = BridgeCredentials(bot_id="test_bot_id", secret="test_secret_placeholder")
                gate = PolicyGate(cfg, Path(tmpdir) / "state.json")
                fake_adapter = _StreamingFakeAdapter(
                    response_text="All checks green.",
                    session_id="claude_sid_777",
                    delay_sec=0.22,
                )
                client = WeComBridgeClient(
                    cfg, creds, gate, adapter_resolver=lambda _: fake_adapter
                )
                run_task = asyncio.create_task(client.run_forever())
                try:
                    await asyncio.wait_for(done_event.wait(), timeout=5.0)
                    await asyncio.sleep(0.05)
                finally:
                    client.request_stop()
                    exit_code = await asyncio.wait_for(run_task, timeout=5.0)

            self.assertEqual(exit_code, 0)
            self.assertEqual(fake_adapter.call_count, 1)  # Duplicate msgid ignored!

            stream_frames = [f for f in received_frames if f.get("cmd") == WsCmd.RESPONSE]
            non_final = [f for f in stream_frames if not f["body"]["stream"]["finish"]]
            final_frames = [f for f in stream_frames if f["body"]["stream"]["finish"]]
            self.assertGreaterEqual(len(non_final), 2)  # Initial thinking + throttled live update
            self.assertTrue(any("Read: main.py" in f["body"]["stream"]["content"] for f in non_final))
            self.assertEqual(len(final_frames), 1)
            self.assertEqual(final_frames[0]["body"]["stream"]["content"], "All checks green.")

            # Verify session_id persisted per backend.
            reloaded_gate = PolicyGate(cfg, Path(tmpdir) / "state.json")
            self.assertEqual(
                reloaded_gate.get_user_state("alice").backends["claude"].session_id,
                "claude_sid_777",
            )

    async def test_oversized_final_reply_splits_across_respond_and_send(self) -> None:
        received_frames: list[dict] = []
        followup_received = asyncio.Event()

        async def handler(ws):
            sub = json.loads(await ws.recv())
            await ws.send(json.dumps({"headers": {"req_id": sub["headers"]["req_id"]}, "errcode": 0, "errmsg": "ok"}))
            await ws.send(json.dumps(_make_callback_frame("cb_big", "msg_big", "alice", "dump report")))
            async for raw_msg in ws:
                frame = json.loads(raw_msg)
                received_frames.append(frame)
                await ws.send(json.dumps({"headers": {"req_id": frame["headers"]["req_id"]}, "errcode": 0, "errmsg": "ok"}))
                if frame.get("cmd") == WsCmd.SEND_MSG:
                    followup_received.set()

        big_reply = ("Line of report output with details.\n" * 800).strip()
        self.assertGreater(len(big_reply.encode("utf-8")), 18000)

        with tempfile.TemporaryDirectory() as tmpdir:
            async with ws_serve(handler, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                cfg = BridgeConfig(
                    ws_url=f"ws://127.0.0.1:{port}",
                    workspaces={"default": tmpdir},
                    allowed_userids=["alice"],
                    stream_flush_interval_sec=1.0,
                )
                creds = BridgeCredentials(bot_id="test_bot_id", secret="test_secret_placeholder")
                gate = PolicyGate(cfg, Path(tmpdir) / "state.json")
                fake_adapter = _StreamingFakeAdapter(
                    response_text=big_reply,
                    delay_sec=0.02,
                    emit_events=False,
                )
                client = WeComBridgeClient(cfg, creds, gate, adapter_resolver=lambda _: fake_adapter)
                run_task = asyncio.create_task(client.run_forever())
                try:
                    await asyncio.wait_for(followup_received.wait(), timeout=5.0)
                    await asyncio.sleep(0.05)
                finally:
                    client.request_stop()
                    await asyncio.wait_for(run_task, timeout=5.0)

        finish_frames = [
            f for f in received_frames
            if f.get("cmd") == WsCmd.RESPONSE and f["body"]["stream"]["finish"] is True
        ]
        send_frames = [f for f in received_frames if f.get("cmd") == WsCmd.SEND_MSG]
        self.assertEqual(len(finish_frames), 1)
        self.assertGreaterEqual(len(send_frames), 1)
        self.assertLessEqual(len(finish_frames[0]["body"]["stream"]["content"].encode("utf-8")), 18000)
        for sf in send_frames:
            self.assertEqual(sf["body"]["chatid"], "alice")
            self.assertLessEqual(len(sf["body"]["markdown"]["content"].encode("utf-8")), 18000)

    async def test_cancel_mid_stream_terminates_running_task(self) -> None:
        received_frames: list[dict] = []
        cancel_reply_seen = asyncio.Event()
        fake_adapter = _StreamingFakeAdapter(delay_sec=10.0)

        async def handler(ws):
            sub = json.loads(await ws.recv())
            await ws.send(json.dumps({"headers": {"req_id": sub["headers"]["req_id"]}, "errcode": 0, "errmsg": "ok"}))
            await ws.send(json.dumps(_make_callback_frame("cb_long", "msg_long", "alice", "long task")))

            async def send_cancel():
                await asyncio.wait_for(fake_adapter.started_event.wait(), timeout=3.0)
                await ws.send(json.dumps(_make_callback_frame("cb_cancel", "msg_cancel", "alice", "/cancel")))

            cancel_sender = asyncio.create_task(send_cancel())
            try:
                async for raw_msg in ws:
                    frame = json.loads(raw_msg)
                    received_frames.append(frame)
                    await ws.send(json.dumps({"headers": {"req_id": frame["headers"]["req_id"]}, "errcode": 0, "errmsg": "ok"}))
                    if (
                        frame.get("cmd") == WsCmd.RESPONSE
                        and frame.get("headers", {}).get("req_id") == "cb_cancel"
                        and frame["body"]["stream"]["finish"] is True
                    ):
                        cancel_reply_seen.set()
            finally:
                cancel_sender.cancel()

        with tempfile.TemporaryDirectory() as tmpdir:
            async with ws_serve(handler, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                cfg = BridgeConfig(
                    ws_url=f"ws://127.0.0.1:{port}",
                    workspaces={"default": tmpdir},
                    allowed_userids=["alice"],
                )
                creds = BridgeCredentials(bot_id="test_bot_id", secret="test_secret_placeholder")
                gate = PolicyGate(cfg, Path(tmpdir) / "state.json")
                client = WeComBridgeClient(cfg, creds, gate, adapter_resolver=lambda _: fake_adapter)
                run_task = asyncio.create_task(client.run_forever())
                try:
                    await asyncio.wait_for(cancel_reply_seen.wait(), timeout=5.0)
                    await asyncio.sleep(0.08)
                finally:
                    client.request_stop()
                    await asyncio.wait_for(run_task, timeout=5.0)

        self.assertTrue(fake_adapter.cancelled)
        cancel_frames = [
            f for f in received_frames
            if f.get("headers", {}).get("req_id") == "cb_cancel" and f["body"]["stream"]["finish"] is True
        ]
        self.assertEqual(len(cancel_frames), 1)
        self.assertIn("cancelled", cancel_frames[0]["body"]["stream"]["content"].lower())

    async def test_disconnected_event_exits_cleanly_with_code_0(self) -> None:
        async def handler(ws):
            sub = json.loads(await ws.recv())
            await ws.send(json.dumps({"headers": {"req_id": sub["headers"]["req_id"]}, "errcode": 0, "errmsg": "ok"}))
            await ws.send(
                json.dumps(
                    {
                        "cmd": WsCmd.EVENT_CALLBACK,
                        "body": {"event": {"eventtype": "disconnected_event"}},
                    }
                )
            )
            await ws.wait_closed()

        with tempfile.TemporaryDirectory() as tmpdir:
            async with ws_serve(handler, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                cfg = BridgeConfig(ws_url=f"ws://127.0.0.1:{port}", workspaces={"default": tmpdir})
                creds = BridgeCredentials(bot_id="test_bot_id", secret="test_secret_placeholder")
                gate = PolicyGate(cfg, Path(tmpdir) / "state.json")
                client = WeComBridgeClient(cfg, creds, gate)
                exit_code = await asyncio.wait_for(client.run_forever(), timeout=5.0)

        self.assertEqual(exit_code, 0)
        self.assertTrue(client.kicked_by_new_connection)

    async def test_repeated_auth_failure_exits_with_code_2(self) -> None:
        auth_attempts = 0

        async def handler(ws):
            nonlocal auth_attempts
            sub = json.loads(await ws.recv())
            auth_attempts += 1
            await ws.send(
                json.dumps(
                    {
                        "headers": {"req_id": sub["headers"]["req_id"]},
                        "errcode": 40001,
                        "errmsg": "invalid credentials",
                    }
                )
            )
            await ws.wait_closed()

        with tempfile.TemporaryDirectory() as tmpdir:
            async with ws_serve(handler, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                cfg = BridgeConfig(ws_url=f"ws://127.0.0.1:{port}", workspaces={"default": tmpdir})
                creds = BridgeCredentials(bot_id="test_bot_id", secret="test_secret_placeholder")
                gate = PolicyGate(cfg, Path(tmpdir) / "state.json")
                client = WeComBridgeClient(cfg, creds, gate)

                real_wait_for = asyncio.wait_for

                async def _fast_backoff(coro, timeout):
                    if timeout in (2.0, 4.0, 8.0):
                        return await real_wait_for(coro, timeout=0.02)
                    return await real_wait_for(coro, timeout=timeout)

                with patch("wecom_agent_bridge.bridge_ws.asyncio.wait_for", side_effect=_fast_backoff):
                    exit_code = await real_wait_for(client.run_forever(), timeout=5.0)

        self.assertEqual(exit_code, 2)
        self.assertEqual(auth_attempts, 3)

    async def test_coexistence_probe_verdicts(self) -> None:
        creds = BridgeCredentials(bot_id="test_bot_id", secret="test_secret_placeholder")

        # 1. COEXIST_OK
        async def ok_handler(ws):
            async for raw in ws:
                frame = json.loads(raw)
                await ws.send(json.dumps({"headers": {"req_id": frame["headers"]["req_id"]}, "errcode": 0, "errmsg": "ok"}))

        async with ws_serve(ok_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = BridgeConfig(ws_url=f"ws://127.0.0.1:{port}")
            res = await run_coexistence_probe(cfg, creds, duration_sec=0.15)
            self.assertEqual(res["verdict"], "COEXIST_OK")
            self.assertTrue(res["ok"])

        # 2. CONFLICT_KICKED
        async def kick_handler(ws):
            sub = json.loads(await ws.recv())
            await ws.send(json.dumps({"headers": {"req_id": sub["headers"]["req_id"]}, "errcode": 0, "errmsg": "ok"}))
            await asyncio.sleep(0.03)
            await ws.send(
                json.dumps(
                    {
                        "cmd": WsCmd.EVENT_CALLBACK,
                        "body": {"event": {"eventtype": "disconnected_event"}},
                    }
                )
            )
            await ws.wait_closed()

        async with ws_serve(kick_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = BridgeConfig(ws_url=f"ws://127.0.0.1:{port}")
            res = await run_coexistence_probe(cfg, creds, duration_sec=0.5)
            self.assertEqual(res["verdict"], "CONFLICT_KICKED")
            self.assertFalse(res["ok"])

        # 3. AUTH_FAILED
        async def auth_fail_handler(ws):
            sub = json.loads(await ws.recv())
            await ws.send(
                json.dumps(
                    {
                        "headers": {"req_id": sub["headers"]["req_id"]},
                        "errcode": 40001,
                        "errmsg": "bad secret",
                    }
                )
            )
            await ws.wait_closed()

        async with ws_serve(auth_fail_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            cfg = BridgeConfig(ws_url=f"ws://127.0.0.1:{port}")
            res = await run_coexistence_probe(cfg, creds, duration_sec=0.2)
            self.assertEqual(res["verdict"], "AUTH_FAILED")
            self.assertFalse(res["ok"])


if __name__ == "__main__":
    unittest.main()
