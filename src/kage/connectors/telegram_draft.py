"""Publish partial, explicitly marked user-facing output in Telegram private chats."""

import re
import threading
from collections.abc import Callable
from secrets import randbelow

from ..ai.chat import clean_ai_reply
from .telegram_ui import parse_ui, rich_blocks

DRAFT_INSTRUCTIONS = """
[Telegram Reply Preview]
For a reply of multiple paragraphs, put <telegram-preview> on its own line
immediately before the user-facing answer and </telegram-preview> on its own
line after the answer. Write the finished answer progressively between these
markers. Use the same Markdown and telegram-ui syntax as usual. Never put tool
output, reasoning, notes, or narration inside the markers. For a short reply,
plain text without markers is fine.
""".strip()

_OPEN = re.compile(r"^<telegram-preview>[ \t]*\r?\n")
_CLOSE = re.compile(r"(?m)^</telegram-preview>(?:[ \t]*\r?$|[ \t]*\r?\n)")
_MARKERS = re.compile(r"(?m)^</?telegram-preview>[ \t]*(?:\r?\n|$)")
_MAX_BUFFER = 24000
DRAFT_INTERVAL = 2.0


def strip_preview_markers(text: str) -> str:
    if match := _OPEN.match(text):
        answer = text[match.end() :]
        if closing := _CLOSE.search(answer):
            return answer[: closing.start()].strip()
        return _MARKERS.sub("", answer).strip()
    return text


def preview_blocks(text: str) -> list[dict]:
    text = clean_ai_reply(text)
    if not (start := _OPEN.match(text)):
        return []
    text = text[start.end() :]
    if end := _CLOSE.search(text):
        text = text[: end.start()]
    else:
        # A transport chunk can end in the middle of the closing marker.
        last = text.rsplit("\n", 1)[-1]
        if last and "</telegram-preview>".startswith(last):
            text = text[: -len(last)]
    if not text.strip():
        return []
    text = text[:3000]
    parts = parse_ui(text, partial=True)
    blocks = [
        block
        for part in ([text] if parts is None else parts)
        for block in rich_blocks(part)
    ][:32]
    return blocks


class ReplyDraft:
    def __init__(self, send: Callable[[dict], dict | None]):
        self._send = send
        self._draft_id = randbelow(2**31 - 1) + 1
        self._text = ""
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._publish, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def feed(self, chunk: str | None) -> None:
        with self._lock:
            if chunk is None:
                self._text = ""
            elif len(self._text) < _MAX_BUFFER:
                self._text += chunk[: _MAX_BUFFER - len(self._text)]

    def _publish(self) -> None:
        previous = []
        while not self._stop.wait(DRAFT_INTERVAL):
            with self._lock:
                text = self._text
            blocks = preview_blocks(text)
            if not blocks or blocks == previous or self._stop.is_set():
                continue
            response = self._send(
                {"draft_id": self._draft_id, "rich_message": {"blocks": blocks}}
            )
            if response is None or response.get("ok") is not True:
                return
            previous = blocks

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.5)
