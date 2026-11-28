"""Validated, transport-independent widgets in a Telegram model reply."""

import json
import re
import sqlite3
import time
import unicodedata
import zlib
from contextlib import closing
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)
from pydantic import model_validator

from .telegram_markdown import markdown_blocks, markdown_inline

TELEGRAM_SYSTEM_PROMPT = """
You are replying in Telegram. Use native Telegram rich UI by default. Include
at least one useful ```telegram-ui block in every substantive reply, even when
the user gives no formatting instruction. Keep the main answer visible and
choose the widget that helps the user scan or act:

- Compare two or more options, plans, or products on shared criteria with a native
  table. Use a table whenever the user asks to compare, rank, or summarize structured
  data. Put the recommendation or takeaway in ordinary text.
- When the user's next step is to choose among a few concrete options, use reply
  buttons for those choices. Turn an actual choice or next action you would otherwise
  list in prose into buttons. Do not add generic follow-up options to a finished answer.
- When there is a real, relevant URL the user is likely to open, make it a link
  button. Use a copy button for a short value the user actually needs to copy.
- For multiple product photos or other images, keep each original image as a
  separate JPEG/PNG file in KAGE_ARTIFACT_DIR. Telegram groups them into an
  album automatically. Use a collage or slideshow block to place the photos
  within your reply or give each image a caption. Reference the exact saved
  filenames. Do not generate or combine images just to make a grid.
- For explanations, keep the takeaway visible and use a details block for useful
  reasoning, steps, or examples. Use a quote block for a real excerpt when relevant.
- Use plain text for a greeting, acknowledgement, or one-sentence factual answer.
  If the user requests a specific format, follow that preference.

Place each widget between paragraphs as a standalone fenced ```telegram-ui block
containing one JSON object. Do not put a control block inside an example or other
fence.

Supported examples:
```telegram-ui
{"type":"buttons","text":"次に進む操作","rows":[[{"kind":"reply","label":"詳細を表示","style":"primary"},{"kind":"link","label":"公式ページ","value":"https://example.com/docs"}]]}
```
```telegram-ui
{"type":"table","headers":["候補","価格"],"rows":[["A","3万円"],["B","4万円"]]}
```
```telegram-ui
{"type":"details","summary":"根拠を表示","text":"確認した内容。"}
```
```telegram-ui
{"type":"quote","text":"引用する本文","credit":"出典"}
```
```telegram-ui
{"type":"collage","caption":"商品画像","images":[{"file":"product-a.jpg","caption":"A"},{"file":"product-b.jpg","caption":"B"}]}
```
Use "slideshow" instead of "collage" for swipe-through photos. Each layout accepts
2–10 uploads. A gallery entry may set "kind":"video" for an uploaded MP4;
the default is "photo". Put a single file in the body with
{"type":"media","kind":"video","file":"demo.mp4","caption":"実演"}.
Other media kinds: "photo" (JPEG/PNG), "animation" (GIF or silent MP4),
"audio" (MP3/M4A), "voice_note" (OGG/Opus, MP3 or M4A) and "document".
Use Markdown for headings, lists, emphasis, links, dividers and fenced code.
Additional telegram-ui objects:
{"type":"map","latitude":35.6812,"longitude":139.7671,"zoom":15,"caption":"東京駅"}
{"type":"math","expression":"E=mc^2"}
{"type":"anchor","name":"sources"}
Then link to that location with [Sources](#sources).
{"type":"checklist","title":"準備","items":["予約を確認","持ち物を確認"]}
{"type":"widget","caption":"比較ツール","fallback":"比較結果の要約","html":"<!doctype html><details><summary>詳細</summary><p>比較の条件</p></details>"}
Use widgets in private chats for self-contained, touch-operated interactive content.
Telegram runs the HTML, CSS and JavaScript locally without network access or keyboard
input. Keep the HTML small and include a useful fallback. Use ordinary reply buttons
for actions that must send an instruction back to the assistant.
Keep unreferenced deliverables in the same artifact directory.

Reply buttons send the visible label as the next user input. Use natural-language
labels. A button can also use kind "copy" with the text to copy (up to 256
characters), or kind "web_app" with the public HTTPS URL of an existing Mini App.
A web_app opens within Telegram in private Bot chats; in other chats it is a link.
Use real URLs from the conversation or verified sources. Use 1-4 rows of 1-4
buttons, and compact tables of up to 6 columns and 12 data rows. Use the user's
language for user-facing text.
"""

_FENCE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})([^\r\n]*)$")
_SHORT = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
]
_TEXT = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3000)
]
_CELL = Annotated[str, StringConstraints(max_length=160)]
CALLBACK_PREFIX = "kage1:"
CALLBACK_LIFETIME = 7 * 24 * 60 * 60


class _WidgetModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Button(_WidgetModel):
    kind: Literal["reply", "link", "web_app", "copy"]
    label: _SHORT
    value: str | None = Field(default=None, max_length=2048)
    style: Literal["primary", "success", "danger"] | None = None

    @model_validator(mode="after")
    def _validate_value(self) -> "Button":
        if any(unicodedata.category(char) in {"Cc", "Cf"} for char in self.label):
            raise ValueError("Button label must be visible on a single line")
        if self.kind == "reply":
            if self.value is not None:
                raise ValueError("Reply buttons use the visible label as input")
            return self
        if not self.value or not self.value.strip():
            raise ValueError("Button value is required")
        if self.kind == "copy":
            if len(self.value) > 256:
                raise ValueError("Copy text exceeds Telegram's limit")
            return self
        if any(char.isspace() or ord(char) < 32 or char == "\\" for char in self.value):
            raise ValueError("Invalid button URL")
        url = urlsplit(self.value)
        schemes = {"https"} if self.kind == "web_app" else {"http", "https"}
        if url.scheme not in schemes or not url.hostname or url.username is not None:
            raise ValueError("Invalid button URL")
        return self


class Buttons(_WidgetModel):
    type: Literal["buttons"]
    text: _SHORT
    rows: list[Annotated[list[Button], Field(min_length=1, max_length=4)]] = Field(
        min_length=1, max_length=4
    )


class Table(_WidgetModel):
    type: Literal["table"]
    headers: list[_SHORT] = Field(min_length=1, max_length=6)
    rows: list[Annotated[list[_CELL], Field(min_length=1, max_length=6)]] = Field(
        min_length=1, max_length=12
    )

    @model_validator(mode="after")
    def _validate_columns(self) -> "Table":
        if any(len(row) != len(self.headers) for row in self.rows):
            raise ValueError("Table rows must match the headers")
        return self


class Details(_WidgetModel):
    type: Literal["details"]
    summary: _SHORT
    text: _TEXT


class Quote(_WidgetModel):
    type: Literal["quote"]
    text: _TEXT
    credit: _SHORT | None = None


class AttachmentReference(_WidgetModel):
    file: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    caption: _SHORT | None = None

    @model_validator(mode="after")
    def _validate_filename(self) -> "AttachmentReference":
        if (
            self.file in {".", ".."}
            or "/" in self.file
            or "\\" in self.file
            or any(unicodedata.category(char) == "Cc" for char in self.file)
        ):
            raise ValueError("Use the filename of an outgoing attachment")
        return self


class ImageReference(AttachmentReference):
    kind: Literal["photo", "video"] = "photo"


MediaKind = Literal["photo", "video", "animation", "audio", "voice_note", "document"]


class Media(AttachmentReference):
    type: Literal["media"]
    kind: MediaKind


class Map(_WidgetModel):
    type: Literal["map"]
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    zoom: int | None = Field(default=None, ge=0, le=24)
    caption: _SHORT | None = None


class Math(_WidgetModel):
    type: Literal["math"]
    expression: _TEXT


class Anchor(_WidgetModel):
    type: Literal["anchor"]
    name: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class Checklist(_WidgetModel):
    type: Literal["checklist"]
    title: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
    ]
    items: list[
        Annotated[
            str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
        ]
    ] = Field(min_length=1, max_length=30)


class HtmlWidget(_WidgetModel):
    type: Literal["widget"]
    html: Annotated[str, StringConstraints(min_length=1, max_length=32768)]
    caption: _SHORT | None = None
    fallback: _TEXT
    height: int | None = Field(default=None, ge=50, le=600)

    @model_validator(mode="after")
    def _validate_html_size(self) -> "HtmlWidget":
        if not widget_html_fits(self.html):
            raise ValueError("Widget HTML exceeds Telegram's size limits")
        return self


def widget_html_fits(html: str) -> bool:
    encoded = html.encode()
    return (
        bool(html.strip())
        and len(encoded) <= 32768
        and len(zlib.compress(encoded, level=9)) <= 4096
    )


def checklist_html(checklist: Checklist) -> str:
    items = "".join(
        f'<button type="button" role="checkbox" aria-checked="false">'
        f'<span aria-hidden="true">☐</span> {escape(item)}</button>'
        for item in checklist.items
    )
    return (
        "<!doctype html><meta charset=utf-8>"
        "<style>button{display:block;text-align:left;width:100%;"
        "padding:.5em;margin:.2em 0;color:inherit;font:inherit;"
        "background:transparent;border:1px solid currentColor;border-radius:.4em}"
        "button[aria-checked=true]{text-decoration:line-through}</style>"
        f"<h3>{escape(checklist.title)}</h3>{items}"
        "<script>for(const [i,b] of [...document.querySelectorAll('button')].entries()){"
        "const draw=v=>{b.setAttribute('aria-checked',v);"
        "b.firstElementChild.textContent=v==='true'?'☑':'☐'};"
        "try{draw(localStorage.getItem('check-'+i)||'false')}catch{}"
        "b.addEventListener('click',()=>{"
        "const v=b.getAttribute('aria-checked')==='true'?'false':'true';draw(v);"
        "try{localStorage.setItem('check-'+i,v)}catch{}})}</script>"
    )


class ImageLayout(_WidgetModel):
    type: Literal["collage", "slideshow"]
    caption: _SHORT | None = None
    images: list[ImageReference] = Field(min_length=2, max_length=10)


Widget = (
    Buttons
    | Table
    | Details
    | Quote
    | ImageLayout
    | Media
    | Map
    | Math
    | Anchor
    | Checklist
    | HtmlWidget
)
_WIDGET = TypeAdapter(Annotated[Widget, Field(discriminator="type")])
Part = str | Widget


def plain_text(part: Part) -> str:
    if isinstance(part, str):
        return part
    if isinstance(part, Buttons):
        items = [part.text]
        for row in part.rows:
            for button in row:
                if button.value is None:
                    items.append(f"• {button.label}")
                else:
                    items.append(f"• {button.label}: {button.value}")
        return "\n".join(items)
    if isinstance(part, Table):
        return "\n".join(" | ".join(row) for row in [part.headers, *part.rows])
    if isinstance(part, Details):
        return f"{part.summary}\n{part.text}"
    if isinstance(part, ImageLayout):
        labels = [image.caption or image.file for image in part.images]
        return "\n".join(filter(None, [part.caption, *labels]))
    if isinstance(part, Media):
        return part.caption or part.file
    if isinstance(part, Map):
        label = part.caption or "地図"
        return f"{label} https://www.openstreetmap.org/?mlat={part.latitude}&mlon={part.longitude}"
    if isinstance(part, Math):
        return part.expression
    if isinstance(part, Anchor):
        return ""
    if isinstance(part, Checklist):
        return "\n".join([part.title, *(f"☐ {item}" for item in part.items)])
    if isinstance(part, HtmlWidget):
        return part.fallback
    return f"{part.text}\n— {part.credit}" if part.credit else part.text


def rich_blocks(part: Part) -> list[dict]:
    """Convert all non-interactive parts and button captions to native blocks."""
    if isinstance(part, str):
        return markdown_blocks(part)
    if isinstance(part, Buttons):
        return [{"type": "paragraph", "text": markdown_inline(part.text)}]
    if isinstance(part, (ImageLayout, Media, Checklist, HtmlWidget)):
        return []
    if isinstance(part, Map):
        block = {
            "type": "map",
            "location": {"latitude": part.latitude, "longitude": part.longitude},
        }
        if part.zoom is not None:
            block["zoom"] = part.zoom
        if part.caption:
            block["caption"] = {"text": markdown_inline(part.caption)}
        return [block]
    if isinstance(part, Math):
        return [{"type": "mathematical_expression", "expression": part.expression}]
    if isinstance(part, Anchor):
        return [{"type": "anchor", "name": part.name}]
    if isinstance(part, Table):
        return [
            {
                "type": "table",
                "is_bordered": True,
                "cells": [
                    [
                        {
                            "text": markdown_inline(header),
                            "is_header": True,
                            "align": "left",
                            "valign": "top",
                        }
                        for header in part.headers
                    ],
                    *[
                        [
                            {
                                "text": markdown_inline(cell),
                                "align": "left",
                                "valign": "top",
                            }
                            for cell in row
                        ]
                        for row in part.rows
                    ],
                ],
            }
        ]
    if isinstance(part, Details):
        return [
            {
                "type": "details",
                "summary": markdown_inline(part.summary),
                "blocks": markdown_blocks(part.text),
            }
        ]
    block = {"type": "blockquote", "blocks": markdown_blocks(part.text)}
    if part.credit:
        block["credit"] = part.credit
    return [block]


def parse_ui(text: str, *, partial: bool = False) -> list[Part] | None:
    """Keep surrounding text in order and ignore UI examples inside other fences."""
    if "`telegram-ui" not in text:
        return None
    parts: list[Part] = []
    buffer: list[str] = []
    document: list[str] = []
    fence = ""
    is_widget = False
    seen_widget = False
    widget_count = 0

    def flush_text() -> None:
        if prose := "".join(buffer).strip():
            parts.append(prose)
        buffer.clear()

    for line in text.splitlines(keepends=True):
        match = _FENCE.fullmatch(line.rstrip("\r\n"))
        if not fence and match:
            fence, info = match.groups()
            is_widget = fence.startswith("`") and info.strip() == "telegram-ui"
            if is_widget:
                seen_widget = True
                flush_text()
                document.clear()
            else:
                buffer.append(line)
            continue
        if (
            fence
            and match
            and match[1][0] == fence[0]
            and len(match[1]) >= len(fence)
            and not match[2].strip()
        ):
            fence = ""
            if is_widget:
                widget_count += 1
                data = "".join(document)
                if widget_count <= 12 and len(data) <= 80000:
                    try:
                        parts.append(_WIDGET.validate_json(data))
                    except (ValidationError, RecursionError):
                        # Salvage a caption of a well-formed but unsupported widget.
                        try:
                            payload = json.loads(data)
                        except (ValueError, RecursionError):
                            payload = None
                        if isinstance(payload, dict):
                            caption = (
                                payload.get("text")
                                or payload.get("summary")
                                or payload.get("fallback")
                                or payload.get("caption")
                            )
                            if isinstance(caption, str) and caption.strip():
                                parts.append(caption[:3000])
                is_widget = False
            else:
                buffer.append(line)
            continue
        if is_widget:
            document.append(line)
        else:
            buffer.append(line)

    flush_text()
    if not seen_widget:
        return None
    if partial:
        return parts
    return parts or ["Some Telegram elements could not be displayed."]


@dataclass(frozen=True)
class ButtonAction:
    token: str
    label: str
    context: str

    @classmethod
    def create(cls, label: str, context: str) -> "ButtonAction":
        return cls(CALLBACK_PREFIX + uuid4().hex, label, context[:1500])


class ButtonActions:
    """Expiring, single-use actions bound to an owner and delivered message."""

    def __init__(self, path: Path):
        self.path = path

    def store(self, scope: str, message_id: str, actions: list[ButtonAction]) -> None:
        if not actions:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS button_actions (
                    token TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    context TEXT NOT NULL,
                    expires REAL NOT NULL
                )
            """)
            db.execute("DELETE FROM button_actions WHERE expires <= ?", (now,))
            db.executemany(
                "INSERT INTO button_actions VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        action.token,
                        scope,
                        message_id,
                        action.label,
                        action.context,
                        now + CALLBACK_LIFETIME,
                    )
                    for action in actions
                ],
            )

    def claim(self, token: str, scope: str, message_id: str) -> tuple[str, str] | None:
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute(
                """DELETE FROM button_actions
                   WHERE token = ? AND scope = ? AND message_id = ? AND expires > ?
                   RETURNING label, context""",
                (token, scope, message_id, time.time()),
            ).fetchone()
        return (row[0], row[1]) if row is not None else None


@dataclass(frozen=True)
class ReplyTarget:
    agent_name: str
    user_id: str | None
    thread_id: int | None
    is_private: bool


def button_rows(
    panel: Buttons, *, is_private: bool, allow_replies: bool, styles: bool
) -> tuple[list[list[dict]], list[ButtonAction]]:
    rows = []
    actions = []
    context = plain_text(panel)
    for row in panel.rows:
        buttons = []
        for button in row:
            item = {"text": button.label}
            if styles and button.style:
                item["style"] = button.style
            if button.kind == "reply":
                if not allow_replies:
                    continue
                action = ButtonAction.create(button.label, context)
                actions.append(action)
                item["callback_data"] = action.token
            elif button.kind == "copy":
                item["copy_text"] = {"text": button.value}
            elif button.kind == "web_app" and is_private:
                item["web_app"] = {"url": button.value}
            else:
                item["url"] = button.value
            buttons.append(item)
        if buttons:
            rows.append(buttons)
    return rows, actions
