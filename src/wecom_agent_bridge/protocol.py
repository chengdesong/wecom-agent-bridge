from __future__ import annotations

from dataclasses import dataclass
import re
import secrets
import time
from typing import Any

_FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,})(.*)$")
_BOUNDARY_AFTER_MENTION = r"(?=[\s\u2005\u00a0,.:;!?，。：；！？]|$)"


class WsCmd:
    """WeCom Smart Bot WebSocket command names."""

    SUBSCRIBE = "aibot_subscribe"
    HEARTBEAT = "ping"
    RESPONSE = "aibot_respond_msg"
    SEND_MSG = "aibot_send_msg"
    CALLBACK = "aibot_msg_callback"
    EVENT_CALLBACK = "aibot_event_callback"


def generate_req_id(prefix: str) -> str:
    """Generate a unique request ID with a readable prefix."""
    clean_prefix = prefix.strip() or "req"
    ts_ms = int(time.time() * 1000)
    return f"{clean_prefix}_{ts_ms}_{secrets.token_hex(4)}"


def build_subscribe_frame(
    bot_id: str,
    secret: str,
    req_id: str | None = None,
) -> dict[str, Any]:
    return {
        "cmd": WsCmd.SUBSCRIBE,
        "headers": {"req_id": req_id or generate_req_id("sub")},
        "body": {
            "bot_id": bot_id,
            "secret": secret,
        },
    }


def build_ping_frame(req_id: str | None = None) -> dict[str, Any]:
    return {
        "cmd": WsCmd.HEARTBEAT,
        "headers": {"req_id": req_id or generate_req_id("ping")},
    }


def build_stream_reply_frame(
    callback_req_id: str,
    stream_id: str,
    content: str,
    finish: bool,
) -> dict[str, Any]:
    return {
        "cmd": WsCmd.RESPONSE,
        "headers": {"req_id": callback_req_id},
        "body": {
            "msgtype": "stream",
            "stream": {
                "id": stream_id,
                "finish": bool(finish),
                "content": content,
            },
        },
    }


def build_send_markdown_frame(
    chatid: str,
    content: str,
    req_id: str | None = None,
) -> dict[str, Any]:
    return {
        "cmd": WsCmd.SEND_MSG,
        "headers": {"req_id": req_id or generate_req_id("send")},
        "body": {
            "chatid": chatid,
            "msgtype": "markdown",
            "markdown": {
                "content": content,
            },
        },
    }


@dataclass(slots=True)
class AckFrame:
    """Acknowledgement frame returned by WeCom Smart Bot WebSocket."""

    req_id: str
    errcode: int
    errmsg: str

    @property
    def ok(self) -> bool:
        return self.errcode == 0


def is_ack_frame(frame: dict[str, Any]) -> bool:
    if not isinstance(frame, dict):
        return False
    if frame.get("cmd"):
        return False
    return "errcode" in frame


def parse_ack_frame(frame: dict[str, Any]) -> AckFrame | None:
    if not is_ack_frame(frame):
        return None
    headers = frame.get("headers")
    req_id = ""
    if isinstance(headers, dict):
        req_id = str(headers.get("req_id", ""))
    try:
        errcode = int(frame.get("errcode", -1))
    except (TypeError, ValueError):
        errcode = -1
    errmsg = str(frame.get("errmsg", ""))
    return AckFrame(req_id=req_id, errcode=errcode, errmsg=errmsg)


def is_disconnected_event(frame: dict[str, Any]) -> bool:
    if not isinstance(frame, dict):
        return False
    if frame.get("cmd") != WsCmd.EVENT_CALLBACK:
        return False
    body = frame.get("body")
    if not isinstance(body, dict):
        return False
    event = body.get("event")
    if isinstance(event, dict) and event.get("eventtype") == "disconnected_event":
        return True
    return body.get("eventtype") == "disconnected_event"


@dataclass(slots=True)
class InboundMessage:
    """Normalized inbound WeCom callback message."""

    req_id: str
    msgid: str
    aibotid: str
    userid: str
    chattype: str
    chatid: str
    msgtype: str
    text: str
    raw_text: str = ""
    is_mentioned: bool = False
    unsupported_reason: str = ""


def strip_bot_mention(
    text: str,
    mention_names: list[str] | None = None,
) -> tuple[bool, str]:
    """Detect and strip @Name bot mentions (case-insensitive) from text."""
    if not text:
        return False, ""

    names = [n.strip() for n in (mention_names or []) if isinstance(n, str) and n.strip()]
    if not names:
        names = ["bot"]

    # Sort longest-first so overlapping names like "MyBot Pro" match before "MyBot".
    names.sort(key=len, reverse=True)
    escaped = "|".join(re.escape(name) for name in names)
    pattern = re.compile(
        rf"(?<![A-Za-z0-9_])@(?:{escaped}){_BOUNDARY_AFTER_MENTION}",
        flags=re.IGNORECASE,
    )

    mentioned = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal mentioned
        mentioned = True
        return ""

    stripped = pattern.sub(_replace, text)
    if not mentioned:
        return False, text

    # Clean up redundant horizontal spaces left behind while preserving newlines.
    cleaned_lines = [
        re.sub(r"[ \t\u2005\u00a0]{2,}", " ", line).strip(" \t\u2005\u00a0")
        for line in stripped.splitlines()
    ]
    cleaned = "\n".join(cleaned_lines).strip()
    return True, cleaned


def _extract_mixed_content(mixed: Any) -> tuple[str, int]:
    if not isinstance(mixed, dict):
        return "", 0
    items = mixed.get("msg_item")
    if not isinstance(items, list):
        return "", 0

    text_parts: list[str] = []
    image_count = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("msgtype", ""))
        if item_type == "text":
            text_obj = item.get("text")
            if isinstance(text_obj, dict):
                content = str(text_obj.get("content", "")).strip()
                if content:
                    text_parts.append(content)
        elif item_type == "image":
            image_count += 1
    return "\n".join(text_parts), image_count


def _extract_quote_text(quote: Any) -> str:
    if not isinstance(quote, dict):
        return ""
    qtype = str(quote.get("msgtype", ""))
    if qtype == "text":
        text_obj = quote.get("text")
        if isinstance(text_obj, dict):
            return str(text_obj.get("content", "")).strip()
    elif qtype == "voice":
        voice_obj = quote.get("voice")
        if isinstance(voice_obj, dict):
            return str(voice_obj.get("content", "")).strip()
    elif qtype == "mixed":
        mixed_text, _ = _extract_mixed_content(quote.get("mixed"))
        return mixed_text.strip()
    return ""


def _unsupported_notice(msgtype: str) -> str:
    label = msgtype or "unknown"
    return (
        f"Unsupported message type '{label}': inbound media/file content is not "
        f"processed in v0.1.0. Please send text or voice messages instead. "
        f"(暂不支持 '{label}' 类型消息，请发送文本或语音消息。)"
    )


def parse_inbound_message(
    frame: dict[str, Any],
    bot_mention_names: list[str] | None = None,
) -> InboundMessage | None:
    """Parse a WeCom aibot_msg_callback frame into an InboundMessage."""
    if not isinstance(frame, dict) or frame.get("cmd") != WsCmd.CALLBACK:
        return None

    headers = frame.get("headers") if isinstance(frame.get("headers"), dict) else {}
    body = frame.get("body") if isinstance(frame.get("body"), dict) else {}

    req_id = str(headers.get("req_id", ""))
    msgid = str(body.get("msgid", ""))
    aibotid = str(body.get("aibotid", ""))

    from_obj = body.get("from") if isinstance(body.get("from"), dict) else {}
    userid = str(from_obj.get("userid", ""))
    chattype = str(body.get("chattype", "single") or "single")
    chatid = str(body.get("chatid", "") or userid)
    msgtype = str(body.get("msgtype", ""))

    extracted_text = ""
    unsupported_reason = ""

    if msgtype == "text":
        text_obj = body.get("text")
        if isinstance(text_obj, dict):
            extracted_text = str(text_obj.get("content", ""))
    elif msgtype == "voice":
        voice_obj = body.get("voice")
        if isinstance(voice_obj, dict):
            extracted_text = str(voice_obj.get("content", ""))
    elif msgtype == "mixed":
        mixed_text, image_count = _extract_mixed_content(body.get("mixed"))
        if mixed_text and image_count > 0:
            extracted_text = (
                f"{mixed_text}\n"
                f"[Note: {image_count} attached image(s) not processed in v0.1.0]"
            )
        elif mixed_text:
            extracted_text = mixed_text
        elif image_count > 0:
            unsupported_reason = _unsupported_notice("image")
        else:
            unsupported_reason = _unsupported_notice("mixed")
    elif msgtype in {"image", "file", "video"}:
        unsupported_reason = _unsupported_notice(msgtype)
    else:
        unsupported_reason = _unsupported_notice(msgtype)

    raw_text = extracted_text
    is_mentioned = False

    if chattype == "group":
        mentioned_by_text, cleaned_text = strip_bot_mention(
            extracted_text, bot_mention_names
        )
        mentions_meta = body.get("mentions")
        mentioned_by_meta = bool(body.get("is_mentioned")) or (
            isinstance(mentions_meta, list) and len(mentions_meta) > 0
        )
        is_mentioned = mentioned_by_text or mentioned_by_meta
        extracted_text = cleaned_text

    quote_text = _extract_quote_text(body.get("quote"))
    final_text = extracted_text.strip()
    if quote_text:
        if final_text:
            final_text = f"[Quoted message]\n{quote_text}\n\n{final_text}"
        else:
            final_text = f"[Quoted message]\n{quote_text}"

    return InboundMessage(
        req_id=req_id,
        msgid=msgid,
        aibotid=aibotid,
        userid=userid,
        chattype=chattype,
        chatid=chatid,
        msgtype=msgtype,
        text=final_text,
        raw_text=raw_text,
        is_mentioned=is_mentioned,
        unsupported_reason=unsupported_reason,
    )


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _max_prefix_len_for_bytes(text: str, max_bytes: int) -> int:
    """Return the largest char index idx where len(text[:idx].encode('utf-8')) <= max_bytes."""
    if max_bytes <= 0 or not text:
        return 0
    if _utf8_len(text) <= max_bytes:
        return len(text)

    lo = 0
    hi = len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _utf8_len(text[:mid]) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _open_fence_state(text: str) -> tuple[str, str] | None:
    """Return (fence_ticks, opening_line) if text ends inside a fenced code block."""
    open_ticks: str | None = None
    open_header: str = ""
    for line in text.splitlines():
        if open_ticks is None:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                open_ticks = match.group(1)
                open_header = line.rstrip()
        else:
            close_re = re.compile(rf"^\s{{0,3}}`{{{len(open_ticks)},}}\s*$")
            if close_re.match(line):
                open_ticks = None
                open_header = ""
    if open_ticks is not None:
        return open_ticks, open_header
    return None


def _choose_cut_index(text: str, limit_idx: int, min_idx: int) -> tuple[int, int]:
    """Choose (cut_idx, consume_sep_len) preferring paragraph, then newline, then hard cut."""
    if limit_idx <= min_idx:
        return limit_idx, 0

    window = text[:limit_idx]
    para_idx = window.rfind("\n\n", min_idx)
    if para_idx > min_idx:
        return para_idx, 2

    nl_idx = window.rfind("\n", min_idx)
    if nl_idx > min_idx:
        return nl_idx, 1

    return limit_idx, 0


def split_markdown_chunks(text: str, max_bytes: int = 18000) -> list[str]:
    """Split markdown into UTF-8 byte-safe chunks while keeping code fences balanced."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be > 0")
    if _utf8_len(text) <= max_bytes:
        return [text]

    chunks: list[str] = []
    remaining = text
    reopen_header = ""

    while remaining:
        working = f"{reopen_header}\n{remaining}" if reopen_header else remaining
        prefix_len = len(reopen_header) + 1 if reopen_header else 0

        if _utf8_len(working) <= max_bytes:
            chunks.append(working)
            break

        limit_idx = _max_prefix_len_for_bytes(working, max_bytes)
        if limit_idx <= prefix_len:
            # Extremely small max_bytes cannot fit the reopened fence header plus content;
            # fall back to plain chunking on remaining to guarantee forward progress.
            reopen_header = ""
            working = remaining
            prefix_len = 0
            limit_idx = max(1, _max_prefix_len_for_bytes(working, max_bytes))

        cut_idx, sep_len = _choose_cut_index(working, limit_idx, prefix_len)
        candidate = working[:cut_idx]
        fence = _open_fence_state(candidate)

        if fence is not None:
            ticks, header = fence
            closing = ticks if candidate.endswith("\n") else f"\n{ticks}"
            closing_bytes = _utf8_len(closing)
            if _utf8_len(candidate) + closing_bytes > max_bytes:
                budget = max_bytes - closing_bytes
                adj_limit = _max_prefix_len_for_bytes(working, budget)
                if adj_limit > prefix_len:
                    cut_idx, sep_len = _choose_cut_index(working, adj_limit, prefix_len)
                    candidate = working[:cut_idx]
                    fence = _open_fence_state(candidate)
                else:
                    # Cannot fit closing fence within max_bytes; emit without reopening.
                    fence = None

        if fence is not None:
            ticks, header = fence
            closing = ticks if candidate.endswith("\n") else f"\n{ticks}"
            if _utf8_len(candidate) + _utf8_len(closing) <= max_bytes:
                chunk = candidate + closing
                next_reopen = header
            else:
                chunk = candidate
                next_reopen = ""
        else:
            chunk = candidate
            next_reopen = ""

        chunks.append(chunk)
        next_start = cut_idx + sep_len
        remaining = working[next_start:]
        if not remaining:
            break
        reopen_header = next_reopen

    return chunks
