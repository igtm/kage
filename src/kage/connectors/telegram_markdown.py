"""Translate ordinary Markdown to Telegram blocks without passing through HTML."""

from urllib.parse import urlsplit

from markdown_it import MarkdownIt
from markdown_it.tree import SyntaxTreeNode

_parser = MarkdownIt("commonmark", {"html": False}).enable("strikethrough")
_inline_styles = {
    "strong": "bold",
    "em": "italic",
    "s": "strikethrough",
    "code_inline": "code",
}


def _inline(nodes: list[SyntaxTreeNode]):
    result = []
    for node in nodes:
        if node.type in {"text", "text_special", "image"}:
            if node.content:
                result.append(node.content)
        elif node.type in {"softbreak", "hardbreak"}:
            result.append("\n")
        elif node.type in _inline_styles:
            result.append(
                {
                    "type": _inline_styles[node.type],
                    "text": node.content
                    if node.type == "code_inline"
                    else _inline(node.children),
                }
            )
        elif node.type == "link":
            href = node.attrGet("href") or ""
            text = _inline(node.children)
            if href.startswith("#"):
                result.append(
                    {"type": "anchor_link", "text": text, "anchor_name": href[1:]}
                )
            elif urlsplit(href).scheme in {"http", "https"}:
                result.append({"type": "url", "text": text, "url": href})
            else:
                result.append(text)
    if all(isinstance(item, str) for item in result):
        return "".join(result)
    return result


def _blocks(nodes: list[SyntaxTreeNode]) -> list[dict]:
    blocks = []
    for node in nodes:
        if node.type in {"paragraph", "heading"}:
            text = _inline(node.children[0].children)
            if node.type == "heading":
                blocks.append(
                    {"type": "heading", "text": text, "size": int(node.tag[1])}
                )
            else:
                blocks.append({"type": "paragraph", "text": text})
        elif node.type in {"fence", "code_block"}:
            block = {"type": "pre", "text": node.content}
            if language := node.info.split()[:1]:
                block["language"] = language[0][:32]
            blocks.append(block)
        elif node.type == "hr":
            blocks.append({"type": "divider"})
        elif node.type == "blockquote":
            blocks.append({"type": "blockquote", "blocks": _blocks(node.children)})
        elif node.type in {"bullet_list", "ordered_list"}:
            start = int(node.attrGet("start") or 1)
            ordered = node.type == "ordered_list"
            items = [
                {
                    "blocks": _blocks(item.children),
                    **({"value": start + index, "type": "1"} if ordered else {}),
                }
                for index, item in enumerate(node.children)
            ]
            blocks.append({"type": "list", "items": items})
    return blocks


def markdown_blocks(text: str) -> list[dict]:
    if len(text) <= 24000:
        try:
            if blocks := _blocks(SyntaxTreeNode(_parser.parse(text)).children):
                return blocks
        except (ValueError, IndexError, RecursionError):
            pass
    return [{"type": "paragraph", "text": text}]


def markdown_inline(text: str):
    try:
        return _inline(SyntaxTreeNode(_parser.parseInline(text)).children[0].children)
    except (ValueError, IndexError, RecursionError):
        return text


def _utf16_size(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


class _MessageText:
    def __init__(self):
        self.fragments: list[str] = []
        self.entities: list[dict] = []
        self.offset = 0

    def append(self, text: str) -> None:
        self.fragments.append(text)
        self.offset += _utf16_size(text)

    def inline(self, value) -> None:
        if isinstance(value, str):
            self.append(value)
        elif isinstance(value, list):
            for item in value:
                self.inline(item)
        elif isinstance(value, dict):
            start = self.offset
            before = len(self.entities)
            self.inline(value.get("text", ""))
            style = value["type"]
            if any(entity["type"] == "code" for entity in self.entities[before:]):
                # Telegram's ordinary message entities cannot overlap inline code.
                return
            if style == "url":
                self.add_entity("text_link", start, url=value["url"])
            elif style in _inline_styles.values():
                self.add_entity(style, start)

    def add_entity(self, style: str, start: int, **options) -> None:
        if self.offset > start:
            self.entities.append(
                {
                    "type": style,
                    "offset": start,
                    "length": self.offset - start,
                    **options,
                }
            )

    def blocks(self, blocks: list[dict]) -> None:
        for index, block in enumerate(blocks):
            if index:
                self.append("\n\n")
            kind = block["type"]
            if kind == "list":
                for number, item in enumerate(block["items"]):
                    if number:
                        self.append("\n")
                    value = item.get("value")
                    self.append(f"{value}. " if value is not None else "• ")
                    self.blocks(item["blocks"])
            elif kind == "blockquote":
                self.blocks(block["blocks"])
            elif kind == "divider":
                self.append("────────")
            else:
                start = self.offset
                before = len(self.entities)
                self.inline(block["text"])
                if kind == "heading" and not self.entities[before:]:
                    self.add_entity("bold", start)
                elif kind == "pre":
                    language = block.get("language")
                    self.add_entity(
                        "pre", start, **({"language": language} if language else {})
                    )

    def payloads(self, max_units: int = 4000) -> list[dict]:
        # Telegram counts entity offsets in UTF-16 units. Split on Python string
        # boundaries so emoji surrogate pairs stay whole on both sides.
        payloads = []
        text = "".join(self.fragments)
        entities = sorted(
            self.entities, key=lambda item: (item["offset"], -item["length"])
        )
        start = 0
        offset = 0
        for index, char in enumerate(text):
            width = 2 if ord(char) > 0xFFFF else 1
            if offset + width > start + max_units:
                end_index = index
                payloads.append((end_index, offset))
                start = offset
            offset += width
        if text:
            payloads.append((len(text), offset))

        messages = []
        start_index = start = 0
        for end_index, end in payloads:
            chunk = {"text": text[start_index:end_index]}
            spans = []
            for entity in entities:
                span_start = max(start, entity["offset"])
                span_end = min(end, entity["offset"] + entity["length"])
                if span_start < span_end:
                    spans.append(
                        {
                            **entity,
                            "offset": span_start - start,
                            "length": span_end - span_start,
                        }
                    )
            if spans:
                chunk["entities"] = spans[:100]
            messages.append(chunk)
            start_index, start = end_index, end
        return messages


def formatted_messages(text: str, *, inline: bool = False) -> list[dict] | None:
    """Return Telegram sendMessage payloads when Markdown changes the text."""
    rendered = _MessageText()
    if inline:
        rendered.inline(markdown_inline(text))
    else:
        blocks = markdown_blocks(text)
        if blocks == [{"type": "paragraph", "text": text}]:
            return None
        rendered.blocks(blocks)
    if "".join(rendered.fragments) == text and not rendered.entities:
        return None
    return rendered.payloads() or None
