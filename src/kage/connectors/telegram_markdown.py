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
