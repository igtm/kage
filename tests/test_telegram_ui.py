import io
import json
import time
import urllib.error
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

from kage.config import TelegramConnectorConfig
from kage.connectors.telegram import TelegramConnector
from kage.connectors.telegram_ui import ButtonAction, ReplyTarget, parse_ui, plain_text

PANEL = """```telegram-ui
{"type":"buttons","text":"選択してください","rows":[[
  {"kind":"reply","label":"詳細を表示","style":"primary"},
  {"kind":"web_app","label":"アプリ","value":"https://example.com/app"}
],[{"kind":"copy","label":"コピー","value":"ref-123"},
   {"kind":"link","label":"詳細ページ","value":"https://example.com/info"}]]}
```"""
TABLE = """```telegram-ui
{"type":"table","headers":["候補","価格"],"rows":[["A","¥100"],["B","¥200"]]}
```"""
DETAILS = """```telegram-ui
{"type":"details","summary":"調査内容","text":"確認結果"}
```"""
QUOTE = """```telegram-ui
{"type":"quote","text":"引用する本文","credit":"出典"}
```"""


@pytest.fixture
def connector(tmp_path, monkeypatch):
    item = TelegramConnector(
        "my_telegram",
        TelegramConnectorConfig(poll=True, bot_token="test", chat_id="123"),
    )
    item.state_file = tmp_path / "state.json"
    item.history_file = tmp_path / "history.jsonl"
    monkeypatch.setattr("kage.runs.KAGE_LOGS_DIR", tmp_path / "logs")
    return item


def test_parse_only_directives_and_preserve_prose():
    literal = f"````markdown\n{PANEL}\n````"
    assert parse_ui(literal) is None
    unsupported = """```telegram-ui
{"type":"buttons","text":"危険なリンクは表示しない","rows":[[{"kind":"web_app","label":"開く","value":"javascript:alert(1)"}]]}
```"""
    parts = parse_ui(f"{literal}\n\n{unsupported}\n\n{TABLE}\n\n後ろ")
    assert parts[0] == literal
    assert parts[1] == "危険なリンクは表示しない"
    assert plain_text(parts[2]) == "候補 | 価格\nA | ¥100\nB | ¥200"
    assert parts[3] == "後ろ"


def test_send_native_ui_in_document_order(connector, monkeypatch):
    post = MagicMock(return_value={"ok": True, "result": {"message_id": 11}})
    monkeypatch.setattr(connector, "_post_ui_json", post)
    target = ReplyTarget("agent", "123", 4, True)
    result = connector._post_reply(
        f"はじめ\n\n{TABLE}\n\n{PANEL}\n\n{DETAILS}\n\n{QUOTE}\n\nおわり",
        target=target,
    )
    assert result.posted_message_id == "11"
    post.assert_called_once()
    method, payload = post.call_args.args
    assert method == "sendRichMessage"
    assert payload["message_thread_id"] == 4
    blocks = payload["rich_message"]["blocks"]
    assert [block["type"] for block in blocks] == [
        "paragraph",
        "table",
        "paragraph",
        "buttons",
        "buttons",
        "details",
        "blockquote",
        "paragraph",
    ]
    assert blocks[0]["text"] == "はじめ" and blocks[-1]["text"] == "おわり"
    first_buttons = blocks[3]["buttons"]
    assert first_buttons[0]["style"] == "primary"
    assert first_buttons[1]["web_app"] == {"url": "https://example.com/app"}
    assert blocks[4]["buttons"][0]["copy_text"] == {"text": "ref-123"}
    assert blocks[4]["buttons"][1]["url"] == "https://example.com/info"
    token = first_buttons[0]["callback_data"]
    assert 1 <= len(token.encode()) <= 64
    assert (
        connector._button_store().claim(token, connector._button_scope(target), "11")[0]
        == "詳細を表示"
    )
    history = connector.history_file.read_text()
    assert "telegram-ui" not in history and token not in history


def test_definite_rich_rejection_falls_back_to_inline_keyboard(connector, monkeypatch):
    post = MagicMock(
        side_effect=[{"ok": False}, {"ok": True, "result": {"message_id": 6}}]
    )
    monkeypatch.setattr(connector, "_post_ui_json", post)
    plain = MagicMock(side_effect=["5", "7"])
    monkeypatch.setattr(connector, "_send_text_chunk", plain)
    result = connector._post_reply(
        f"前\n{PANEL}\n後", target=ReplyTarget("agent", "123", None, False)
    )
    assert result.posted_message_id == "7"
    assert result.errors == []
    assert plain.call_args_list[0].args == ("前",)
    assert plain.call_args_list[1].args == ("後",)
    method, payload = post.call_args_list[1].args
    assert method == "sendMessage"
    rows = payload["reply_markup"]["inline_keyboard"]
    assert rows[0][1] == {"text": "アプリ", "url": "https://example.com/app"}
    assert "style" not in rows[0][0]


def test_timeout_does_not_duplicate_possible_delivery(connector, monkeypatch):
    native = MagicMock(return_value=None)
    plain = MagicMock()
    monkeypatch.setattr(connector, "_post_ui_json", native)
    monkeypatch.setattr(connector, "_send_text_chunk", plain)
    result = connector._post_reply(
        TABLE, target=ReplyTarget("agent", "123", None, True)
    )
    assert result.errors
    plain.assert_not_called()
    native.assert_called_once()


def test_actual_rich_http_error_falls_back(connector, monkeypatch):
    def open_request(request, **kwargs):
        if request.full_url.endswith("/sendRichMessage"):
            raise urllib.error.HTTPError(
                request.full_url, 400, "unsupported rich input", {}, io.BytesIO(b"{}")
            )
        assert request.full_url.endswith("/sendMessage")
        assert json.loads(request.data)["text"] == "候補 | 価格\nA | ¥100\nB | ¥200"
        return io.BytesIO(b'{"ok":true,"result":{"message_id":12}}')

    monkeypatch.setattr("kage.connectors.telegram.urllib.request.urlopen", open_request)
    result = connector._post_reply(
        TABLE, target=ReplyTarget("agent", "123", None, True)
    )
    assert result.posted_message_id == "12"
    assert result.errors == []


def test_callback_from_real_poll_feeds_ai_once(connector, monkeypatch):
    calls = []
    input_texts = []
    selected = None
    chat = {"id": 123, "type": "private"}

    def open_request(request, **kwargs):
        nonlocal selected
        url = urlsplit(request.full_url)
        endpoint = url.path.rsplit("/", 1)[-1]
        calls.append(endpoint)
        if endpoint == "getUpdates":
            params = parse_qs(url.query)
            assert json.loads(params["allowed_updates"][0]) == [
                "message",
                "callback_query",
            ]
            if selected is None:
                result = [
                    {
                        "update_id": 100,
                        "message": {
                            "message_id": 20,
                            "chat": chat,
                            "from": {"id": 123},
                            "date": int(time.time()),
                            "text": "メニューを表示",
                        },
                    }
                ]
            else:
                result = [
                    {
                        "update_id": 101,
                        "callback_query": {
                            "id": "callback-1",
                            "data": selected,
                            "from": {"id": 123},
                            "message": {"message_id": 21, "chat": chat},
                        },
                    }
                ]
            return io.BytesIO(json.dumps({"ok": True, "result": result}).encode())
        if endpoint == "sendRichMessage":
            blocks = json.loads(request.data)["rich_message"]["blocks"]
            selected = blocks[2]["buttons"][0]["callback_data"]
            return io.BytesIO(b'{"ok":true,"result":{"message_id":21}}')
        if endpoint == "answerCallbackQuery":
            data = json.loads(request.data)
            assert data["callback_query_id"] == "callback-1"
            return io.BytesIO(b'{"ok":true,"result":true}')
        assert endpoint == "sendMessage"
        return io.BytesIO(b'{"ok":true,"result":{"message_id":22}}')

    def generate(prompt, **kwargs):
        assert "[Telegram System Prompt]" in kwargs["system_prompt"]
        assert "Use native Telegram rich UI by default" in kwargs["system_prompt"]
        input_texts.append(prompt)
        if len(input_texts) == 1:
            return {
                "stdout": f"はじめ\n{PANEL}",
                "returncode": 0,
                "run_id": "run-first",
            }
        assert calls[-1] == "answerCallbackQuery"
        assert kwargs["metadata"]["connector"]["source_callback_id"] == "callback-1"
        return {"stdout": "こちらが詳細です。", "returncode": 0, "run_id": "run-click"}

    monkeypatch.setattr(connector, "_get_bot_identity", lambda: ("999", "bot"))
    monkeypatch.setattr(connector, "_trigger_typing", lambda _thread: True)
    monkeypatch.setattr("kage.connectors.telegram.urllib.request.urlopen", open_request)
    monkeypatch.setattr("kage.connectors.telegram.generate_logged_chat_reply", generate)

    connector.poll_and_reply()
    connector.poll_and_reply()
    connector.poll_and_reply()

    assert len(input_texts) == 2
    assert "The user selected this button: 詳細を表示" in input_texts[1]
    assert "User: メニューを表示" in input_texts[1]
    assert calls.count("answerCallbackQuery") == 2
    assert "User (button): 詳細を表示" in connector._build_recent_history(
        connector._resolve_agent_name(), {"message_id": 23}, [], 10
    )


def test_callback_is_bound_to_sender_message_and_expiry(connector, monkeypatch):
    target = ReplyTarget(connector._resolve_agent_name(), "123", 4, True)
    action = ButtonAction.create("元のラベル", "メニュー")
    connector._button_store().store(connector._button_scope(target), "21", [action])
    post = MagicMock(return_value={"ok": True})
    monkeypatch.setattr(connector, "_post_ui_json", post)
    query = {
        "id": "cb",
        "data": action.token,
        "from": {"id": 123},
        "message": {"message_id": 21, "chat": {"id": 123}, "message_thread_id": 4},
    }
    assert connector._read_button_callback(query | {"from": {"id": 456}}) is None
    assert (
        connector._read_button_callback(
            query | {"message": query["message"] | {"message_id": 22}}
        )
        is None
    )
    assert (
        connector._read_button_callback(
            query | {"message": query["message"] | {"message_thread_id": 5}}
        )
        is None
    )
    future = time.time() + 8 * 24 * 60 * 60
    monkeypatch.setattr("kage.connectors.telegram_ui.time.time", lambda: future)
    assert connector._read_button_callback(query) is None


def _image(tmp_path, filename):
    from kage.connector_payload import ConnectorAttachment

    path = tmp_path / filename
    path.write_bytes(filename.encode())
    return ConnectorAttachment.from_path(path)


def _multipart_values(request):
    from email import policy
    from email.parser import BytesParser

    headers = f"Content-Type: {request.get_header('Content-type')}\r\nMIME-Version: 1.0\r\n\r\n"
    message = BytesParser(policy=policy.default).parsebytes(
        headers.encode() + request.data
    )
    return {
        part.get_param("name", header="Content-Disposition"): part.get_payload(
            decode=True
        )
        for part in message.iter_parts()
    }


@pytest.mark.parametrize("layout", ["collage", "slideshow"])
def test_native_layout_uses_outgoing_files_in_widget_order(
    connector, tmp_path, monkeypatch, layout
):
    from kage.connector_payload import ConnectorMessage

    first = _image(tmp_path, "first.jpg")
    second = _image(tmp_path, "second.png")
    other = _image(tmp_path, "notes.pdf")
    widget = json.dumps(
        {
            "type": layout,
            "caption": "商品画像",
            "images": [
                {"file": "second.png", "caption": "B"},
                {"file": "first.jpg", "caption": "A"},
            ],
        }
    )
    requests = []

    def open_request(request, **kwargs):
        method = request.full_url.rsplit("/", 1)[-1]
        requests.append(method)
        fields = _multipart_values(request)
        assert fields["message_thread_id"] == b"4"
        if method == "sendRichMessage":
            blocks = json.loads(fields["rich_message"])["blocks"]
            assert [block["type"] for block in blocks] == [
                "paragraph",
                layout,
                "paragraph",
            ]
            assert blocks[1]["caption"] == {"text": "商品画像"}
            photos = blocks[1]["blocks"]
            assert [photo["caption"]["text"] for photo in photos] == ["B", "A"]
            assert photos[0]["photo"]["media"] == "attach://image_0"
            assert fields["image_0"] == b"second.png"
            assert fields["image_1"] == b"first.jpg"
        else:
            assert method == "sendDocument"
            assert fields["document"] == b"notes.pdf"
        return io.BytesIO(b'{"ok":true,"result":{"message_id":11}}')

    monkeypatch.setattr("kage.connectors.telegram.urllib.request.urlopen", open_request)
    message = ConnectorMessage(
        text=f"前\n```telegram-ui\n{widget}\n```\n後",
        attachments=[first, second, other],
    )
    result = connector._post_reply(message, target=ReplyTarget("agent", "123", 4, True))
    assert result.errors == []
    assert result.uploaded_attachments == [second, first, other]
    assert requests == ["sendRichMessage", "sendDocument"]


def test_album_preserves_photo_order_and_keeps_documents_separate(
    connector, tmp_path, monkeypatch
):
    from kage.connector_payload import ConnectorMessage

    photos = [_image(tmp_path, f"photo-{i:02}.jpg") for i in range(11)]
    document = _image(tmp_path, "spec.pdf")
    messages = []

    def open_request(request, **kwargs):
        method = request.full_url.rsplit("/", 1)[-1]
        fields = _multipart_values(request)
        messages.append(method)
        if method == "sendMediaGroup":
            media = json.loads(fields["media"])
            assert len(media) == 10
            assert [
                fields[item["media"].split("://")[1]].decode() for item in media
            ] == [photo.name for photo in photos[:10]]
            result = [{"message_id": i} for i in range(1, 11)]
        else:
            result = {"message_id": 12}
        return io.BytesIO(json.dumps({"ok": True, "result": result}).encode())

    monkeypatch.setattr("kage.connectors.telegram.urllib.request.urlopen", open_request)
    result = connector.send_message(ConnectorMessage(attachments=[*photos, document]))
    assert result.uploaded_attachments == [*photos, document]
    assert result.errors == []
    assert messages == ["sendMediaGroup", "sendPhoto", "sendDocument"]


def test_rejected_inline_layout_falls_back_to_album_in_place(
    connector, tmp_path, monkeypatch
):
    from kage.connector_payload import ConnectorMessage

    first = _image(tmp_path, "first.jpg")
    second = _image(tmp_path, "second.jpg")
    widget = '{"type":"collage","caption":"商品","images":[{"file":"first.jpg"},{"file":"second.jpg"}]}'
    completed = []

    def open_request(request, **kwargs):
        method = request.full_url.rsplit("/", 1)[-1]
        if method == "sendRichMessage":
            completed.append(method)
            raise urllib.error.HTTPError(
                request.full_url, 400, "unsupported rich input", {}, io.BytesIO(b"{}")
            )
        if method == "sendMediaGroup":
            completed.append(method)
            payload = [{"message_id": 10}, {"message_id": 11}]
        else:
            completed.append(json.loads(request.data)["text"])
            payload = {"message_id": 12}
        return io.BytesIO(json.dumps({"ok": True, "result": payload}).encode())

    monkeypatch.setattr("kage.connectors.telegram.urllib.request.urlopen", open_request)
    message = ConnectorMessage(
        text=f"前\n```telegram-ui\n{widget}\n```\n後", attachments=[first, second]
    )
    result = connector._post_reply(message)
    assert result.uploaded_attachments == [first, second]
    assert result.errors == []
    assert completed == ["sendRichMessage", "前", "商品", "sendMediaGroup", "後"]


def test_album_does_not_retry_after_uncertain_delivery(
    connector, tmp_path, monkeypatch
):
    from kage.connector_payload import ConnectorMessage

    photos = [_image(tmp_path, "a.jpg"), _image(tmp_path, "b.jpg")]
    post = MagicMock(side_effect=TimeoutError)
    monkeypatch.setattr("kage.connectors.telegram.urllib.request.urlopen", post)
    result = connector.send_message(ConnectorMessage(attachments=photos))
    assert result.skipped_attachments == photos
    assert result.errors
    post.assert_called_once()


def test_layout_cannot_load_files_outside_outgoing_attachments(
    connector, tmp_path, monkeypatch
):
    from kage.connector_payload import ConnectorMessage

    available = _image(tmp_path, "allowed.jpg")
    _image(tmp_path, "unlisted.jpg")
    widget = (
        '{"type":"slideshow","images":[{"file":"unlisted.jpg"},{"file":"allowed.jpg"}]}'
    )
    requests = []

    def open_request(request, **kwargs):
        requests.append(request)
        fields = _multipart_values(request)
        assert fields["image_0"] == b"allowed.jpg"
        assert "image_1" not in fields
        return io.BytesIO(b'{"ok":true,"result":{"message_id":1}}')

    monkeypatch.setattr("kage.connectors.telegram.urllib.request.urlopen", open_request)
    message = ConnectorMessage(
        text=f"```telegram-ui\n{widget}\n```", attachments=[available]
    )
    result = connector._post_reply(message)
    assert result.uploaded_attachments == [available]
    assert len(requests) == 1
    assert parse_ui(
        '```telegram-ui\n{"type":"collage","images":[{"file":"../unlisted.jpg"},{"file":"allowed.jpg"}]}\n```'
    ) == ["Some Telegram elements could not be displayed."]


def _ui(**payload):
    return f"```telegram-ui\n{json.dumps(payload, ensure_ascii=False)}\n```"


def test_rich_markdown_maps_math_and_anchors(connector, monkeypatch):
    post = MagicMock(return_value={"ok": True, "result": {"message_id": 32}})
    monkeypatch.setattr(connector, "_post_ui_json", post)
    text = "\n\n".join(
        [
            "## おでかけ",
            "**東京駅**で集合。[地図へ](#station)",
            "3. 新幹線\n4. 徒歩",
            "```python\nprint(1)\n```",
            "---",
            _ui(type="anchor", name="station"),
            _ui(
                type="map", latitude=35.68, longitude=139.76, zoom=15, caption="東京駅"
            ),
            _ui(type="math", expression="x^2"),
        ]
    )

    result = connector._post_reply(text)
    method, payload = post.call_args.args
    blocks = payload["rich_message"]["blocks"]
    assert result.posted_message_id == "32"
    assert method == "sendRichMessage"
    assert [block["type"] for block in blocks] == [
        "heading",
        "paragraph",
        "list",
        "pre",
        "divider",
        "anchor",
        "map",
        "mathematical_expression",
    ]
    assert blocks[1]["text"][0] == {"type": "bold", "text": "東京駅"}
    assert blocks[1]["text"][2]["anchor_name"] == "station"
    assert blocks[2]["items"][0]["value"] == 3
    assert blocks[3]["language"] == "python"
    assert blocks[6]["location"] == {"latitude": 35.68, "longitude": 139.76}


def test_media_and_video_gallery_upload_each_attachment_once(
    connector, tmp_path, monkeypatch
):
    from kage.connector_payload import ConnectorMessage

    attachments = [
        _image(tmp_path, name)
        for name in (
            "clip.mp4",
            "photo.jpg",
            "sound.mp3",
            "note.ogg",
            "anim.gif",
            "notes.pdf",
        )
    ]
    media = _ui(
        type="slideshow",
        images=[{"file": "photo.jpg"}, {"file": "clip.mp4", "kind": "video"}],
    )
    rest = [
        _ui(type="media", kind=kind, file=file, caption="説明")
        for kind, file in (
            ("audio", "sound.mp3"),
            ("voice_note", "note.ogg"),
            ("animation", "anim.gif"),
            ("document", "notes.pdf"),
        )
    ]

    def post(request, **kwargs):
        fields = _multipart_values(request)
        assert request.full_url.endswith("/sendRichMessage")
        blocks = json.loads(fields["rich_message"])["blocks"]
        assert [block["type"] for block in blocks] == [
            "slideshow",
            "audio",
            "voice_note",
            "animation",
            "document",
        ]
        assert [item["type"] for item in blocks[0]["blocks"]] == ["photo", "video"]
        uploaded = set()
        for block in [*blocks[0]["blocks"], *blocks[1:]]:
            source = block[block["type"]]["media"].removeprefix("attach://")
            uploaded.add(fields[source])
        assert uploaded == {attachment.name.encode() for attachment in attachments}
        return io.BytesIO(b'{"ok":true,"result":{"message_id":10}}')

    monkeypatch.setattr("kage.connectors.telegram.urllib.request.urlopen", post)
    result = connector._post_reply(
        ConnectorMessage("\n".join([media, *rest]), attachments)
    )
    assert set(result.uploaded_attachments) == set(attachments)
    assert result.errors == []


def test_rejected_video_block_falls_back_to_native_video(
    connector, tmp_path, monkeypatch
):
    from kage.connector_payload import ConnectorMessage

    attachment = _image(tmp_path, "film.mp4")
    post = MagicMock(
        side_effect=[{"ok": False}, {"ok": True, "result": {"message_id": 41}}]
    )
    monkeypatch.setattr(connector, "_post_ui_files", post)
    result = connector._post_reply(
        ConnectorMessage(
            _ui(type="media", kind="video", file="film.mp4", caption="動画"),
            [attachment],
        ),
        target=ReplyTarget("agent", "123", 101, True),
    )
    assert [call.args[0] for call in post.call_args_list] == [
        "sendRichMessage",
        "sendVideo",
    ]
    assert post.call_args.args[1]["message_thread_id"] == 101
    assert post.call_args.args[2] == {"video": attachment}
    assert result.uploaded_attachments == [attachment]


def test_widget_and_checklist_remain_in_order(connector, monkeypatch):
    connector.config.business_connection_id = "business-id"
    post = MagicMock(return_value={"ok": True, "result": {"message_id": 10}})
    monkeypatch.setattr(connector, "_post_ui_json", post)
    widget = _ui(type="widget", html="<strong>要点</strong>", fallback="要点")
    checklist = _ui(type="checklist", title="準備", items=["予約", "持ち物"])
    result = connector._post_reply(f"前\n{widget}\n{checklist}\n後")
    assert result.errors == []
    assert [call.args[0] for call in post.call_args_list] == [
        "sendRichMessage",
        "sendWidget",
        "sendChecklist",
        "sendRichMessage",
    ]
    assert post.call_args_list[1].args[1]["caption"] == "要点"
    business = post.call_args_list[2].args[1]
    assert business["business_connection_id"] == "business-id"
    assert business["checklist"]["tasks"] == [
        {"id": 1, "text": "予約"},
        {"id": 2, "text": "持ち物"},
    ]
    assert business["checklist"]["others_can_mark_tasks_as_done"] is True


def test_private_checklist_uses_html_and_group_widget_falls_back(
    connector, monkeypatch
):
    post = MagicMock(return_value={"ok": True, "result": {"message_id": 10}})
    monkeypatch.setattr(connector, "_post_ui_json", post)
    plain = MagicMock(return_value="20")
    monkeypatch.setattr(connector, "_send_text_chunk", plain)
    checklist = _ui(type="checklist", title="準備", items=["<確認>"])
    assert connector._post_reply(checklist).posted_message_id == "10"
    body = post.call_args.args[1]
    assert post.call_args.args[0] == "sendWidget"
    assert "&lt;確認&gt;" in body["html"] and "localStorage" in body["html"]
    widget = _ui(type="widget", html="<p>要点</p>", fallback="要点")
    assert (
        connector._post_reply(
            widget, target=ReplyTarget("agent", "123", None, False)
        ).posted_message_id
        == "20"
    )
    plain.assert_called_once_with("要点")


def test_rich_drafts_publish_only_marked_answer_and_reuse_the_id(monkeypatch):
    import queue

    from kage.connectors.telegram_draft import (
        ReplyDraft,
        preview_blocks,
        strip_preview_markers,
    )

    messages = queue.Queue()

    def send(body):
        messages.put(body)
        return {"ok": True, "result": True}

    monkeypatch.setattr("kage.connectors.telegram_draft.DRAFT_INTERVAL", 0.01)
    draft = ReplyDraft(send)
    draft.start()
    try:
        draft.feed("<think>internal\n<telegram-preview>\nsecret\n</think>\n")
        draft.feed("<telegram-prev")
        draft.feed("iew>\n## 結果\n\n")
        first = messages.get(timeout=2)
        draft.feed('確認済みです。\n```telegram-ui\n{"html":')
        second = messages.get(timeout=2)
    finally:
        draft.close()

    assert first["draft_id"] == second["draft_id"]
    assert first["rich_message"]["blocks"] == [
        {"type": "heading", "text": "結果", "size": 2}
    ]
    assert second["rich_message"]["blocks"][-1] == {
        "type": "paragraph",
        "text": "確認済みです。",
    }
    assert (
        preview_blocks("tool output before markers\n<telegram-preview>\ninternal") == []
    )
    assert (
        strip_preview_markers("<telegram-preview>\n最終結果\n</telegram-preview>")
        == "最終結果"
    )


def test_native_rich_reply_formats_markdown_in_prose_and_widget_caption(
    connector, monkeypatch
):
    post = MagicMock(return_value={"ok": True, "result": {"message_id": 73}})
    monkeypatch.setattr(connector, "_post_ui_json", post)
    panel = _ui(
        type="buttons", text="**次の操作**", rows=[[{"kind": "reply", "label": "続く"}]]
    )
    connector._post_reply("🐈 **重要**な `kage`\n" + panel)

    blocks = post.call_args.args[1]["rich_message"]["blocks"]
    assert blocks[0]["text"] == [
        "🐈 ",
        {"type": "bold", "text": "重要"},
        "な ",
        {"type": "code", "text": "kage"},
    ]
    assert blocks[1]["text"] == [{"type": "bold", "text": "次の操作"}]


def test_rich_rejection_preserves_bold_and_code_in_message_entities(
    connector, monkeypatch
):
    post = MagicMock(
        side_effect=[{"ok": False}, {"ok": True, "result": {"message_id": 73}}]
    )
    monkeypatch.setattr(connector, "_post_ui_json", post)
    result = connector._post_reply(
        "🐈 **重要**な `kage`", target=ReplyTarget("agent", "123", 42, True)
    )

    assert result.posted_message_id == "73"
    assert post.call_args.args == (
        "sendMessage",
        {
            "chat_id": "123",
            "message_thread_id": 42,
            "text": "🐈 重要な kage",
            "entities": [
                {"type": "bold", "offset": 3, "length": 2},
                {"type": "code", "offset": 7, "length": 4},
            ],
        },
    )


def test_when_telegram_rejects_entities_fallback_removes_markup(connector, monkeypatch):
    post = MagicMock(return_value={"ok": False})
    monkeypatch.setattr(connector, "_post_ui_json", post)
    plain = MagicMock(return_value="73")
    monkeypatch.setattr(connector, "_send_text_chunk", plain)

    result = connector._post_reply("**見出し**と `code`")
    assert result.errors == []
    assert [call.args[0] for call in post.call_args_list] == [
        "sendRichMessage",
        "sendMessage",
    ]
    plain.assert_called_once_with("見出しと code")


def test_long_formatted_text_keeps_emoji_and_rebases_entities():
    from kage.connectors.telegram_markdown import formatted_messages

    chunks = formatted_messages("A **" + "🐈" * 2200 + "**")
    assert chunks == [
        {
            "text": "A " + "🐈" * 1999,
            "entities": [{"type": "bold", "offset": 2, "length": 3998}],
        },
        {
            "text": "🐈" * 201,
            "entities": [{"type": "bold", "offset": 0, "length": 402}],
        },
    ]
