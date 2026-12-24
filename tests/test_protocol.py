from __future__ import annotations

import re
import unittest

from wecom_agent_bridge.protocol import (
    WsCmd,
    build_ping_frame,
    build_send_markdown_frame,
    build_stream_reply_frame,
    build_subscribe_frame,
    is_ack_frame,
    is_disconnected_event,
    parse_ack_frame,
    parse_inbound_message,
    split_markdown_chunks,
    strip_bot_mention,
)


def _assert_balanced_fences(chunk: str) -> None:
    open_ticks: str | None = None
    open_re = re.compile(r"^\s{0,3}(`{3,})(.*)$")
    for line in chunk.splitlines():
        if open_ticks is None:
            match = open_re.match(line)
            if match:
                open_ticks = match.group(1)
        else:
            close_re = re.compile(rf"^\s{{0,3}}`{{{len(open_ticks)},}}\s*$")
            if close_re.match(line):
                open_ticks = None
    if open_ticks is not None:
        raise AssertionError(f"Unbalanced code fence ({open_ticks}) in chunk:\n{chunk}")


class TestOutboundAndControlFrames(unittest.TestCase):
    def test_outbound_schemas(self) -> None:
        sub = build_subscribe_frame("bot_1", "test_secret_placeholder", req_id="req_sub_1")
        self.assertEqual(sub["cmd"], WsCmd.SUBSCRIBE)
        self.assertEqual(sub["headers"]["req_id"], "req_sub_1")
        self.assertEqual(sub["body"], {"bot_id": "bot_1", "secret": "test_secret_placeholder"})

        ping = build_ping_frame(req_id="req_ping_1")
        self.assertEqual(ping, {"cmd": WsCmd.HEARTBEAT, "headers": {"req_id": "req_ping_1"}})

        stream = build_stream_reply_frame("cb_1", "stream_1", "hello", finish=False)
        self.assertEqual(stream["cmd"], WsCmd.RESPONSE)
        self.assertEqual(stream["headers"]["req_id"], "cb_1")
        self.assertEqual(
            stream["body"],
            {
                "msgtype": "stream",
                "stream": {"id": "stream_1", "finish": False, "content": "hello"},
            },
        )

        send = build_send_markdown_frame("chat_42", "part 2", req_id="send_1")
        self.assertEqual(send["cmd"], WsCmd.SEND_MSG)
        self.assertEqual(send["headers"]["req_id"], "send_1")
        self.assertEqual(
            send["body"],
            {
                "chatid": "chat_42",
                "msgtype": "markdown",
                "markdown": {"content": "part 2"},
            },
        )

    def test_ack_and_disconnected_detection(self) -> None:
        ok_frame = {"headers": {"req_id": "r1"}, "errcode": 0, "errmsg": "ok"}
        self.assertTrue(is_ack_frame(ok_frame))
        ack = parse_ack_frame(ok_frame)
        self.assertIsNotNone(ack)
        assert ack is not None
        self.assertTrue(ack.ok)
        self.assertEqual(ack.req_id, "r1")

        err_frame = {"headers": {"req_id": "r2"}, "errcode": 40001, "errmsg": "invalid secret"}
        ack_err = parse_ack_frame(err_frame)
        self.assertIsNotNone(ack_err)
        assert ack_err is not None
        self.assertFalse(ack_err.ok)
        self.assertEqual(ack_err.errcode, 40001)

        non_ack = {"cmd": WsCmd.CALLBACK, "errcode": 0}
        self.assertFalse(is_ack_frame(non_ack))
        self.assertIsNone(parse_ack_frame(non_ack))

        disc_nested = {
            "cmd": WsCmd.EVENT_CALLBACK,
            "body": {"event": {"eventtype": "disconnected_event"}},
        }
        disc_flat = {
            "cmd": WsCmd.EVENT_CALLBACK,
            "body": {"eventtype": "disconnected_event"},
        }
        other_ev = {
            "cmd": WsCmd.EVENT_CALLBACK,
            "body": {"event": {"eventtype": "enter_chat"}},
        }
        self.assertTrue(is_disconnected_event(disc_nested))
        self.assertTrue(is_disconnected_event(disc_flat))
        self.assertFalse(is_disconnected_event(other_ev))


class TestInboundMessageParsing(unittest.TestCase):
    def _callback(self, body: dict, req_id: str = "cb_1") -> dict:
        return {
            "cmd": WsCmd.CALLBACK,
            "headers": {"req_id": req_id},
            "body": body,
        }

    def test_text_and_voice_messages(self) -> None:
        frame = self._callback(
            {
                "msgid": "m1",
                "aibotid": "botA",
                "from": {"userid": "alice"},
                "chattype": "single",
                "msgtype": "text",
                "text": {"content": "  hello world  "},
            }
        )
        msg = parse_inbound_message(frame)
        self.assertIsNotNone(msg)
        assert msg is not None
        self.assertEqual(msg.userid, "alice")
        self.assertEqual(msg.chatid, "alice")
        self.assertEqual(msg.text, "hello world")
        self.assertEqual(msg.unsupported_reason, "")

        voice_frame = self._callback(
            {
                "msgid": "m2",
                "from": {"userid": "alice"},
                "msgtype": "voice",
                "voice": {"content": "check build status"},
            }
        )
        vmsg = parse_inbound_message(voice_frame)
        assert vmsg is not None
        self.assertEqual(vmsg.text, "check build status")
        self.assertEqual(vmsg.unsupported_reason, "")

    def test_mixed_and_quote_messages(self) -> None:
        mixed_frame = self._callback(
            {
                "msgid": "m3",
                "from": {"userid": "alice"},
                "msgtype": "mixed",
                "mixed": {
                    "msg_item": [
                        {"msgtype": "text", "text": {"content": "See screenshot"}},
                        {"msgtype": "image", "image": {"url": "https://example.invalid/1.png"}},
                    ]
                },
                "quote": {
                    "msgtype": "text",
                    "text": {"content": "previous context"},
                },
            }
        )
        msg = parse_inbound_message(mixed_frame)
        assert msg is not None
        self.assertIn("[Quoted message]\nprevious context", msg.text)
        self.assertIn("See screenshot", msg.text)
        self.assertIn("1 attached image(s) not processed", msg.text)
        self.assertEqual(msg.unsupported_reason, "")

        image_only_mixed = self._callback(
            {
                "msgid": "m4",
                "from": {"userid": "alice"},
                "msgtype": "mixed",
                "mixed": {"msg_item": [{"msgtype": "image"}]},
            }
        )
        img_mixed_msg = parse_inbound_message(image_only_mixed)
        assert img_mixed_msg is not None
        self.assertIn("image", img_mixed_msg.unsupported_reason.lower())

    def test_unsupported_media_types(self) -> None:
        for mtype in ("image", "file", "video"):
            with self.subTest(msgtype=mtype):
                frame = self._callback(
                    {
                        "msgid": f"u_{mtype}",
                        "from": {"userid": "alice"},
                        "msgtype": mtype,
                    }
                )
                msg = parse_inbound_message(frame)
                assert msg is not None
                self.assertIn(mtype, msg.unsupported_reason)

    def test_group_mention_stripping(self) -> None:
        mentioned, stripped = strip_bot_mention(
            "@CodeBot Pro  /status",
            mention_names=["CodeBot", "CodeBot Pro"],
        )
        self.assertTrue(mentioned)
        self.assertEqual(stripped, "/status")

        frame = self._callback(
            {
                "msgid": "g1",
                "from": {"userid": "bob"},
                "chattype": "group",
                "chatid": "grp_99",
                "msgtype": "text",
                "text": {"content": "@codebot\u2005summarize changes"},
            }
        )
        msg = parse_inbound_message(frame, bot_mention_names=["CodeBot"])
        assert msg is not None
        self.assertTrue(msg.is_mentioned)
        self.assertEqual(msg.chatid, "grp_99")
        self.assertEqual(msg.text, "summarize changes")

        unmentioned_frame = self._callback(
            {
                "msgid": "g2",
                "from": {"userid": "bob"},
                "chattype": "group",
                "chatid": "grp_99",
                "msgtype": "text",
                "text": {"content": "hello team"},
            }
        )
        umsg = parse_inbound_message(unmentioned_frame, bot_mention_names=["CodeBot"])
        assert umsg is not None
        self.assertFalse(umsg.is_mentioned)


class TestMarkdownChunkSplitting(unittest.TestCase):
    def test_utf8_multibyte_safety(self) -> None:
        # Mix 3-byte CJK chars and 4-byte emoji without spaces.
        text = ("中文测试🚀" * 120) + "\n\n" + ("日志输出🔥" * 120)
        max_bytes = 200
        chunks = split_markdown_chunks(text, max_bytes=max_bytes)
        self.assertGreater(len(chunks), 3)
        for chunk in chunks:
            encoded = chunk.encode("utf-8")
            self.assertLessEqual(len(encoded), max_bytes)
            # Roundtrip decode verifies no split UTF-8 codepoint.
            self.assertEqual(encoded.decode("utf-8"), chunk)

    def test_fenced_code_block_balancing(self) -> None:
        code_lines = [f"print('line {i}: 中文输出')" for i in range(60)]
        markdown = "Intro paragraph.\n\n```python\n" + "\n".join(code_lines) + "\n```\n\nDone."
        max_bytes = 240
        chunks = split_markdown_chunks(markdown, max_bytes=max_bytes)
        self.assertGreater(len(chunks), 4)

        for idx, chunk in enumerate(chunks):
            with self.subTest(chunk_index=idx):
                self.assertLessEqual(len(chunk.encode("utf-8")), max_bytes)
                _assert_balanced_fences(chunk)

        # Ensure reopened chunks preserve the language tag ```python
        reopened_python = sum(1 for c in chunks if "```python" in c)
        self.assertGreaterEqual(reopened_python, 2)


if __name__ == "__main__":
    unittest.main()
