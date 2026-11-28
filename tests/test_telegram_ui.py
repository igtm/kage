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
