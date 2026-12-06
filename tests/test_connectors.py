import json
import os
import time
import urllib.error
from threading import Event
from unittest.mock import MagicMock, patch

import pytest

from kage.config import (
    DiscordConnectorConfig,
    SlackConnectorConfig,
    TelegramConnectorConfig,
)
from kage.connectors.base import (
    ConnectorAttachment,
    ConnectorMessage,
)
from kage.connectors.discord import DiscordConnector
from kage.connectors.slack import SlackConnector
from kage.connectors.telegram import TelegramConnector


@patch("kage.connectors.base.BaseConnector._write_delivery_metadata")
@patch("kage.connectors.discord.urllib.request.urlopen")
@patch("kage.connectors.discord.generate_logged_chat_reply")
@patch("kage.connectors.discord.write_run_metadata")
def test_discord_connector_poll_and_reply(
    mock_write_metadata, mock_chat, mock_urlopen, mock_write_delivery, tmp_path
):
    config = DiscordConnectorConfig(active=True, bot_token="token", channel_id="123")
    connector = DiscordConnector("test_discord", config)
    connector.state_file = tmp_path / "discord_state.json"
    connector.history_file = tmp_path / "discord_history.jsonl"

    # Recent timestamp so the message passes max_age_seconds filter
    from datetime import datetime, timezone

    recent_ts = datetime.now(timezone.utc).isoformat()

    # Mock API: _get_bot_identity call
    mock_identity_response = MagicMock()
    mock_identity_response.__enter__.return_value = mock_identity_response
    mock_identity_response.read.return_value = json.dumps(
        {"id": "999", "username": "kage"}
    ).encode("utf-8")

    # Mock API: GET messages
    mock_get_response = MagicMock()
    mock_get_response.__enter__.return_value = mock_get_response
    mock_get_response.read.return_value = json.dumps(
        [
            {
                "id": "1",
                "content": "hello kage",
                "author": {"bot": False},
                "timestamp": recent_ts,
            }
        ]
    ).encode("utf-8")

    # Mock API: POST reply (returns message id "2")
    mock_post_response = MagicMock()
    mock_post_response.__enter__.return_value = mock_post_response
    mock_post_response.read.return_value = json.dumps({"id": "2"}).encode("utf-8")

    # urlopen calls: GET messages, _get_bot_identity, POST reply
    mock_urlopen.side_effect = [
        mock_get_response,
        mock_identity_response,
        mock_post_response,
    ]

    # Mock AI reply
    mock_chat.return_value = {
        "stdout": "hello human",
        "stderr": "",
        "returncode": 0,
        "run_id": "run-discord-1",
    }

    connector.poll_and_reply()

    # Check state file updated to bot's reply ID
    assert connector.state_file.exists()
    state = json.loads(connector.state_file.read_text())
    assert state["last_message_id"] == "2"

    # AI Chat triggered correctly
    mock_chat.assert_called_once()
    actual_prompt = mock_chat.call_args[0][0]
    assert "[Recent Chat History]" in actual_prompt
    assert "[Current Instruction]\nhello kage" in actual_prompt

    history = [
        json.loads(line)
        for line in connector.history_file.read_text(encoding="utf-8").splitlines()
    ]
    assert [entry["role"] for entry in history] == ["User", "Assistant"]
    assert all(entry["run_id"] == "run-discord-1" for entry in history)
    mock_write_delivery.assert_called_once()
    mock_write_metadata.assert_called_once()


@patch("kage.connectors.base.BaseConnector._write_delivery_metadata")
@patch("kage.connectors.discord.urllib.request.urlopen")
@patch("kage.connectors.discord.generate_logged_chat_reply")
@patch("kage.connectors.discord.write_run_metadata")
def test_discord_connector_poll_and_reply_attachment_only(
    mock_write_metadata, mock_chat, mock_urlopen, mock_write_delivery, tmp_path
):
    config = DiscordConnectorConfig(active=True, bot_token="token", channel_id="123")
    connector = DiscordConnector("test_discord", config)
    connector.state_file = tmp_path / "discord_state.json"
    connector.history_file = tmp_path / "discord_history.jsonl"

    from datetime import datetime, timezone

    recent_ts = datetime.now(timezone.utc).isoformat()

    mock_identity_response = MagicMock()
    mock_identity_response.__enter__.return_value = mock_identity_response
    mock_identity_response.read.return_value = json.dumps(
        {"id": "999", "username": "kage"}
    ).encode("utf-8")

    mock_get_response = MagicMock()
    mock_get_response.__enter__.return_value = mock_get_response
    mock_get_response.read.return_value = json.dumps(
        [
            {
                "id": "1",
                "content": "",
                "attachments": [
                    {
                        "filename": "spec.txt",
                        "url": "https://cdn.discord.test/spec.txt",
                    }
                ],
                "author": {"bot": False},
                "timestamp": recent_ts,
            }
        ]
    ).encode("utf-8")

    mock_post_response = MagicMock()
    mock_post_response.__enter__.return_value = mock_post_response
    mock_post_response.read.return_value = json.dumps({"id": "2"}).encode("utf-8")

    mock_urlopen.side_effect = [
        mock_get_response,
        mock_identity_response,
        mock_post_response,
    ]
    mock_chat.return_value = {
        "stdout": "attachment handled",
        "stderr": "",
        "returncode": 0,
        "run_id": "run-discord-attachment",
    }

    connector.poll_and_reply()

    actual_prompt = mock_chat.call_args[0][0]
    assert "attachments without any text" in actual_prompt
    assert "incoming_attachment_preparer" in mock_chat.call_args.kwargs
    history = [
        json.loads(line)
        for line in connector.history_file.read_text(encoding="utf-8").splitlines()
    ]
    assert "spec.txt" in history[0]["content"]
    mock_write_delivery.assert_called_once()
    mock_write_metadata.assert_called_once()


@patch("kage.connectors.discord.urllib.request.urlopen")
def test_discord_connector_ignores_bot_messages(mock_urlopen, tmp_path):
    config = DiscordConnectorConfig(active=True, bot_token="token", channel_id="123")
    connector = DiscordConnector("test_discord", config)
    connector.state_file = tmp_path / "discord_state.json"

    # Mock API fetch response
    mock_response = MagicMock()
    mock_response.__enter__.return_value = mock_response
    mock_response.read.return_value = json.dumps(
        [{"id": "2", "content": "i am bot", "author": {"bot": True}}]
    ).encode("utf-8")

    mock_urlopen.side_effect = [mock_response]

    connector.poll_and_reply()

    # Chat logic should not be triggered, but state should skip to msg ID 2
    assert connector.state_file.exists()
    state = json.loads(connector.state_file.read_text())
    assert state["last_message_id"] == "2"


@patch("kage.connectors.discord.urllib.request.urlopen")
def test_discord_send_message_uploads_attachments(mock_urlopen, tmp_path):
    config = DiscordConnectorConfig(bot_token="token", channel_id="123")
    connector = DiscordConnector("test_discord", config)
    connector.history_file = tmp_path / "discord_history.jsonl"

    attachment_path = tmp_path / "report.txt"
    attachment_path.write_text("artifact payload", encoding="utf-8")
    attachment = ConnectorAttachment.from_path(attachment_path)

    mock_response = MagicMock()
    mock_response.__enter__.return_value = mock_response
    mock_response.read.return_value = json.dumps({"id": "55"}).encode("utf-8")
    mock_urlopen.return_value = mock_response

    connector.send_message(
        ConnectorMessage(text="artifact ready", attachments=[attachment])
    )

    request = mock_urlopen.call_args.args[0]
    assert request.get_method() == "POST"
    content_type = request.headers["Content-type"]
    assert content_type.startswith("multipart/form-data; boundary=")
    assert b'Content-Disposition: form-data; name="payload_json"' in request.data
    assert (
        b'Content-Disposition: form-data; name="files[0]"; filename="report.txt"'
        in request.data
    )
    assert b"artifact payload" in request.data


@patch("kage.connectors.discord.urllib.request.urlopen")
def test_discord_send_message_falls_back_to_text_when_upload_fails(
    mock_urlopen, tmp_path
):
    config = DiscordConnectorConfig(bot_token="token", channel_id="123")
    connector = DiscordConnector("test_discord", config)
    connector.history_file = tmp_path / "discord_history.jsonl"

    attachment_path = tmp_path / "report.txt"
    attachment_path.write_text("artifact payload", encoding="utf-8")
    attachment = ConnectorAttachment.from_path(attachment_path)

    mock_text_response = MagicMock()
    mock_text_response.__enter__.return_value = mock_text_response
    mock_text_response.read.return_value = json.dumps({"id": "77"}).encode("utf-8")

    mock_urlopen.side_effect = [Exception("upload failed"), mock_text_response]

    delivery = connector._post_reply(
        ConnectorMessage(text="artifact ready", attachments=[attachment])
    )

    assert delivery.posted_message_id == "77"
    assert [item.name for item in delivery.uploaded_attachments] == []
    assert [item.name for item in delivery.skipped_attachments] == ["report.txt"]
    assert any("upload failed" in err for err in delivery.errors)
    fallback_request = mock_urlopen.call_args.args[0]
    assert fallback_request.headers["Content-type"] == "application/json"


@patch("kage.connectors.base.urllib.request.urlopen")
def test_discord_prepare_incoming_attachments_downloads_files(mock_urlopen, tmp_path):
    config = DiscordConnectorConfig(bot_token="token", channel_id="123")
    connector = DiscordConnector("test_discord", config)

    download_response = MagicMock()
    download_response.__enter__.return_value = download_response
    download_response.read.return_value = b"discord attachment"
    mock_urlopen.return_value = download_response

    preparation = connector._prepare_incoming_attachments(
        tmp_path / "artifacts",
        {
            "attachments": [
                {
                    "filename": "spec.txt",
                    "url": "https://cdn.discord.test/spec.txt",
                }
            ]
        },
        has_text=True,
    )

    assert [item.name for item in preparation.attachments] == ["spec.txt"]
    assert preparation.errors == []
    assert preparation.skip_execution is False
    assert preparation.attachments[0].path.read_text(encoding="utf-8") == (
        "discord attachment"
    )


@patch("kage.connectors.base.urllib.request.urlopen")
def test_discord_prepare_incoming_attachments_marks_skip_for_attachment_only_failure(
    mock_urlopen, tmp_path
):
    config = DiscordConnectorConfig(bot_token="token", channel_id="123")
    connector = DiscordConnector("test_discord", config)
    mock_urlopen.side_effect = Exception("download failed")

    preparation = connector._prepare_incoming_attachments(
        tmp_path / "artifacts",
        {
            "attachments": [
                {
                    "filename": "spec.txt",
                    "url": "https://cdn.discord.test/spec.txt",
                }
            ]
        },
        has_text=False,
    )

    assert preparation.attachments == []
    assert preparation.skip_execution is True
    assert "skipped this run" in (preparation.skip_reason or "")


# === Telegram Connector Tests ===


@pytest.mark.parametrize("typing_fails", [False, True])
@patch("kage.connectors.base.BaseConnector._write_delivery_metadata")
@patch("kage.connectors.telegram.urllib.request.urlopen")
@patch("kage.connectors.telegram.generate_logged_chat_reply")
@patch("kage.connectors.telegram.write_run_metadata")
def test_telegram_connector_poll_and_reply(
    mock_write_metadata,
    mock_chat,
    mock_urlopen,
    mock_write_delivery,
    tmp_path,
    typing_fails,
):
    import time

    config = TelegramConnectorConfig(poll=True, bot_token="123456:ABC", chat_id="789")
    connector = TelegramConnector("test_telegram", config)
    connector.state_file = tmp_path / "telegram_state.json"
    connector.history_file = tmp_path / "telegram_history.jsonl"

    now_unix = int(time.time())

    # Mock API: getUpdates
    mock_updates_response = MagicMock()
    mock_updates_response.__enter__.return_value = mock_updates_response
    mock_updates_response.read.return_value = json.dumps(
        {
            "ok": True,
            "result": [
                {
                    "update_id": 100,
                    "message": {
                        "message_id": 1,
                        "from": {"id": 42, "is_bot": False, "first_name": "User"},
                        "chat": {"id": 789},
                        "date": now_unix,
                        "text": "hello kage",
                    },
                }
            ],
        }
    ).encode("utf-8")

    # Mock API: getMe
    mock_me_response = MagicMock()
    mock_me_response.__enter__.return_value = mock_me_response
    mock_me_response.read.return_value = json.dumps(
        {"ok": True, "result": {"id": 999, "is_bot": True, "username": "kage_bot"}}
    ).encode("utf-8")

    # Mock API: sendMessage
    mock_send_response = MagicMock()
    mock_send_response.__enter__.return_value = mock_send_response
    mock_send_response.read.return_value = json.dumps(
        {"ok": True, "result": {"message_id": 2}}
    ).encode("utf-8")

    typing_started = Event()

    def open_telegram(request, *, timeout=None):
        endpoint = request.full_url.rsplit("/", 1)[-1].split("?")[0]
        if endpoint == "sendChatAction":
            assert request.get_method() == "POST"
            assert json.loads(request.data) == {"chat_id": "789", "action": "typing"}
            assert timeout == 2.0
            typing_started.set()
            if typing_fails:
                raise urllib.error.URLError("typing unavailable")
            response = MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = b'{"ok":true,"result":true}'
            return response
        return {
            "getUpdates": mock_updates_response,
            "getMe": mock_me_response,
            "sendMessage": mock_send_response,
        }[endpoint]

    def generate_reply(*args, **kwargs):
        assert typing_started.wait(timeout=2.0)
        return {
            "stdout": "hello human",
            "stderr": "",
            "returncode": 0,
            "run_id": "run-telegram-1",
        }

    mock_urlopen.side_effect = open_telegram
    mock_chat.side_effect = generate_reply

    connector.poll_and_reply()

    # Check state file updated
    assert connector.state_file.exists()
    state = json.loads(connector.state_file.read_text())
    assert state["last_update_id"] == "100"

    # AI Chat triggered correctly
    mock_chat.assert_called_once()
    actual_prompt = mock_chat.call_args[0][0]
    assert "[Recent Chat History]" in actual_prompt
    assert "[Current Instruction]\nhello kage" in actual_prompt

    history = [
        json.loads(line)
        for line in connector.history_file.read_text(encoding="utf-8").splitlines()
    ]
    assert [entry["role"] for entry in history] == ["User", "Assistant"]
    assert all(entry["run_id"] == "run-telegram-1" for entry in history)
    mock_write_delivery.assert_called_once()
    mock_write_metadata.assert_called_once()
    metadata = mock_write_metadata.call_args.args[1]["connector"]
    assert metadata["posted_reply_id"] == "2"
    assert metadata["typing"] == {"attempted": 1, "accepted": int(not typing_fails)}
    assert [
        call.args[0].full_url.rsplit("/", 1)[-1].split("?")[0]
        for call in mock_urlopen.call_args_list
    ] == ["getUpdates", "getMe", "sendChatAction", "sendMessage"]


@patch("kage.connectors.base.BaseConnector._write_delivery_metadata")
@patch("kage.connectors.telegram.urllib.request.urlopen")
@patch("kage.connectors.telegram.generate_logged_chat_reply")
@patch("kage.connectors.telegram.write_run_metadata")
def test_telegram_connector_poll_and_reply_attachment_only(
    mock_write_metadata, mock_chat, mock_urlopen, mock_write_delivery, tmp_path
):
    import time

    config = TelegramConnectorConfig(poll=True, bot_token="123456:ABC", chat_id="789")
    connector = TelegramConnector("test_telegram", config)
    connector.state_file = tmp_path / "telegram_state.json"
    connector.history_file = tmp_path / "telegram_history.jsonl"

    now_unix = int(time.time())

    mock_updates_response = MagicMock()
    mock_updates_response.__enter__.return_value = mock_updates_response
    mock_updates_response.read.return_value = json.dumps(
        {
            "ok": True,
            "result": [
                {
                    "update_id": 100,
                    "message": {
                        "message_id": 1,
                        "from": {"id": 42, "is_bot": False, "first_name": "User"},
                        "chat": {"id": 789},
                        "date": now_unix,
                        "document": {
                            "file_id": "DOC1",
                            "file_name": "spec.txt",
                        },
                    },
                }
            ],
        }
    ).encode("utf-8")

    mock_me_response = MagicMock()
    mock_me_response.__enter__.return_value = mock_me_response
    mock_me_response.read.return_value = json.dumps(
        {"ok": True, "result": {"id": 999, "is_bot": True, "username": "kage_bot"}}
    ).encode("utf-8")

    mock_send_response = MagicMock()
    mock_send_response.__enter__.return_value = mock_send_response
    mock_send_response.read.return_value = json.dumps(
        {"ok": True, "result": {"message_id": 2}}
    ).encode("utf-8")

    mock_typing_response = MagicMock()
    mock_typing_response.__enter__.return_value = mock_typing_response
    mock_typing_response.read.return_value = b'{"ok":true,"result":true}'

    def open_telegram(request, **kwargs):
        endpoint = request.full_url.rsplit("/", 1)[-1].split("?")[0]
        return {
            "getUpdates": mock_updates_response,
            "getMe": mock_me_response,
            "sendChatAction": mock_typing_response,
            "sendMessage": mock_send_response,
        }[endpoint]

    mock_urlopen.side_effect = open_telegram
    mock_chat.return_value = {
        "stdout": "attachment handled",
        "stderr": "",
        "returncode": 0,
        "run_id": "run-telegram-attachment",
    }

    connector.poll_and_reply()

    actual_prompt = mock_chat.call_args[0][0]
    assert "attachments without any text" in actual_prompt
    assert "incoming_attachment_preparer" in mock_chat.call_args.kwargs
    history = [
        json.loads(line)
        for line in connector.history_file.read_text(encoding="utf-8").splitlines()
    ]
    assert "spec.txt" in history[0]["content"]
    mock_write_delivery.assert_called_once()
    mock_write_metadata.assert_called_once()


@patch("kage.connectors.telegram.urllib.request.urlopen")
def test_telegram_connector_ignores_bot_messages(mock_urlopen, tmp_path):
    import time

    config = TelegramConnectorConfig(poll=True, bot_token="123456:ABC", chat_id="789")
    connector = TelegramConnector("test_telegram", config)
    connector.state_file = tmp_path / "telegram_state.json"
    connector.history_file = tmp_path / "telegram_history.jsonl"

    now_unix = int(time.time())

    # Mock API: getUpdates — bot message only
    mock_updates_response = MagicMock()
    mock_updates_response.__enter__.return_value = mock_updates_response
    mock_updates_response.read.return_value = json.dumps(
        {
            "ok": True,
            "result": [
                {
                    "update_id": 200,
                    "message": {
                        "message_id": 5,
                        "from": {"id": 999, "is_bot": True, "first_name": "Kage Bot"},
                        "chat": {"id": 789},
                        "date": now_unix,
                        "text": "i am bot",
                    },
                }
            ],
        }
    ).encode("utf-8")

    mock_urlopen.side_effect = [mock_updates_response]

    connector.poll_and_reply()

    # State should advance to update_id 200 but no AI call should be made
    assert connector.state_file.exists()
    state = json.loads(connector.state_file.read_text())
    assert state["last_update_id"] == "200"
    assert all(
        not call.args[0].full_url.endswith("/sendChatAction")
        for call in mock_urlopen.call_args_list
    )


def test_telegram_refreshes_typing_until_stopped():
    connector = TelegramConnector(
        "test_telegram", TelegramConnectorConfig(bot_token="token", chat_id="789")
    )
    stop_typing = MagicMock(spec=Event)
    stop_typing.is_set.return_value = False
    stop_typing.wait.side_effect = [False, True]

    results = []
    with patch.object(
        connector, "_trigger_typing", side_effect=[False, True]
    ) as trigger_typing:
        connector._keep_typing_alive(stop_typing, results, 4)

    assert results == [False, True]
    assert [call.args for call in trigger_typing.call_args_list] == [(4,), (4,)]
    assert [call.kwargs for call in stop_typing.wait.call_args_list] == [
        {"timeout": 3.0},
        {"timeout": 3.0},
    ]


@patch("kage.connectors.base.BaseConnector._write_delivery_metadata")
@patch("kage.connectors.slack.urllib.request.urlopen")
@patch("kage.connectors.slack.generate_logged_chat_reply")
@patch("kage.connectors.slack.write_run_metadata")
def test_slack_connector_poll_and_reply_attachment_only(
    mock_write_metadata, mock_chat, mock_urlopen, mock_write_delivery, tmp_path
):
    import time

    config = SlackConnectorConfig(poll=True, bot_token="token", channel_id="C123")
    connector = SlackConnector("test_slack", config)
    connector.state_file = tmp_path / "slack_state.json"
    connector.history_file = tmp_path / "slack_history.jsonl"

    now_unix = time.time()

    history_response = MagicMock()
    history_response.__enter__.return_value = history_response
    history_response.read.return_value = json.dumps(
        {
            "ok": True,
            "messages": [
                {
                    "ts": str(now_unix),
                    "text": "",
                    "user": "U123",
                    "files": [
                        {
                            "name": "brief.pdf",
                            "url_private_download": "https://files.slack.test/download/brief.pdf",
                        }
                    ],
                }
            ],
        }
    ).encode("utf-8")

    identity_response = MagicMock()
    identity_response.__enter__.return_value = identity_response
    identity_response.read.return_value = json.dumps(
        {"ok": True, "user_id": "B123", "user": "kage"}
    ).encode("utf-8")

    send_response = MagicMock()
    send_response.__enter__.return_value = send_response
    send_response.read.return_value = json.dumps({"ok": True, "ts": "171.02"}).encode(
        "utf-8"
    )

    mock_urlopen.side_effect = [
        history_response,
        identity_response,
        send_response,
    ]
    mock_chat.return_value = {
        "stdout": "attachment handled",
        "stderr": "",
        "returncode": 0,
        "run_id": "run-slack-attachment",
    }

    connector.poll_and_reply()

    actual_prompt = mock_chat.call_args[0][0]
    assert "attachments without any text" in actual_prompt
    assert "incoming_attachment_preparer" in mock_chat.call_args.kwargs
    history = [
        json.loads(line)
        for line in connector.history_file.read_text(encoding="utf-8").splitlines()
    ]
    assert "brief.pdf" in history[0]["content"]
    mock_write_delivery.assert_called_once()
    mock_write_metadata.assert_called_once()


@patch("kage.connectors.slack.urllib.request.urlopen")
def test_slack_send_message_uploads_attachments(mock_urlopen, tmp_path):
    config = SlackConnectorConfig(bot_token="token", channel_id="C123")
    connector = SlackConnector("test_slack", config)
    connector.history_file = tmp_path / "slack_history.jsonl"

    attachment_path = tmp_path / "report.txt"
    attachment_path.write_text("artifact payload", encoding="utf-8")
    attachment = ConnectorAttachment.from_path(attachment_path)

    text_response = MagicMock()
    text_response.__enter__.return_value = text_response
    text_response.read.return_value = json.dumps({"ok": True, "ts": "171.01"}).encode(
        "utf-8"
    )

    upload_meta_response = MagicMock()
    upload_meta_response.__enter__.return_value = upload_meta_response
    upload_meta_response.read.return_value = json.dumps(
        {
            "ok": True,
            "upload_url": "https://files.slack.test/upload",
            "file_id": "F123",
        }
    ).encode("utf-8")

    upload_binary_response = MagicMock()
    upload_binary_response.__enter__.return_value = upload_binary_response
    upload_binary_response.read.return_value = b"OK - 16"

    complete_response = MagicMock()
    complete_response.__enter__.return_value = complete_response
    complete_response.read.return_value = json.dumps(
        {
            "ok": True,
            "files": [
                {
                    "shares": {
                        "public": {"C123": [{"ts": "171.02"}]},
                    }
                }
            ],
        }
    ).encode("utf-8")

    mock_urlopen.side_effect = [
        text_response,
        upload_meta_response,
        upload_binary_response,
        complete_response,
    ]

    delivery = connector._post_reply(
        ConnectorMessage(text="artifact ready", attachments=[attachment])
    )

    assert delivery.posted_message_id == "171.02"
    assert [item.name for item in delivery.uploaded_attachments] == ["report.txt"]
    assert [item.name for item in delivery.skipped_attachments] == []
    assert delivery.errors == []
    assert mock_urlopen.call_args_list[0].args[0].full_url.endswith("/chat.postMessage")
    assert (
        mock_urlopen.call_args_list[1]
        .args[0]
        .full_url.endswith("/files.getUploadURLExternal")
    )
    assert (
        mock_urlopen.call_args_list[2].args[0].full_url
        == "https://files.slack.test/upload"
    )
    assert (
        mock_urlopen.call_args_list[3]
        .args[0]
        .full_url.endswith("/files.completeUploadExternal")
    )


@patch("kage.connectors.slack.urllib.request.urlopen")
def test_slack_send_message_uploads_attachments_without_share_ts(
    mock_urlopen, tmp_path
):
    config = SlackConnectorConfig(bot_token="token", channel_id="C123")
    connector = SlackConnector("test_slack", config)
    connector.history_file = tmp_path / "slack_history.jsonl"

    attachment_path = tmp_path / "report.txt"
    attachment_path.write_text("artifact payload", encoding="utf-8")
    attachment = ConnectorAttachment.from_path(attachment_path)

    upload_meta_response = MagicMock()
    upload_meta_response.__enter__.return_value = upload_meta_response
    upload_meta_response.read.return_value = json.dumps(
        {
            "ok": True,
            "upload_url": "https://files.slack.test/upload",
            "file_id": "F123",
        }
    ).encode("utf-8")

    upload_binary_response = MagicMock()
    upload_binary_response.__enter__.return_value = upload_binary_response
    upload_binary_response.read.return_value = b"OK - 16"

    complete_response = MagicMock()
    complete_response.__enter__.return_value = complete_response
    complete_response.read.return_value = json.dumps(
        {
            "ok": True,
            "files": [{"id": "F123", "title": "report.txt"}],
        }
    ).encode("utf-8")

    info_response = MagicMock()
    info_response.__enter__.return_value = info_response
    info_response.read.return_value = json.dumps(
        {
            "ok": True,
            "file": {
                "id": "F123",
                "shares": {"public": {"C123": [{"ts": "171.03"}]}},
            },
        }
    ).encode("utf-8")

    mock_urlopen.side_effect = [
        upload_meta_response,
        upload_binary_response,
        complete_response,
        info_response,
    ]

    delivery = connector._post_reply(ConnectorMessage(attachments=[attachment]))

    assert delivery.posted_message_id == "171.03"
    assert [item.name for item in delivery.uploaded_attachments] == ["report.txt"]
    assert [item.name for item in delivery.skipped_attachments] == []
    assert delivery.errors == []
    assert mock_urlopen.call_args_list[3].args[0].full_url.endswith("/files.info")


@patch("kage.connectors.slack.urllib.request.urlopen")
def test_slack_send_message_skips_failed_attachments_with_metadata(
    mock_urlopen, tmp_path
):
    config = SlackConnectorConfig(bot_token="token", channel_id="C123")
    connector = SlackConnector("test_slack", config)
    connector.history_file = tmp_path / "slack_history.jsonl"

    attachment_path = tmp_path / "report.txt"
    attachment_path.write_text("artifact payload", encoding="utf-8")
    attachment = ConnectorAttachment.from_path(attachment_path)

    text_response = MagicMock()
    text_response.__enter__.return_value = text_response
    text_response.read.return_value = json.dumps({"ok": True, "ts": "171.01"}).encode(
        "utf-8"
    )

    upload_meta_response = MagicMock()
    upload_meta_response.__enter__.return_value = upload_meta_response
    upload_meta_response.read.return_value = json.dumps(
        {"ok": False, "error": "missing_scope"}
    ).encode("utf-8")

    mock_urlopen.side_effect = [text_response, upload_meta_response]

    delivery = connector._post_reply(
        ConnectorMessage(text="artifact ready", attachments=[attachment])
    )

    assert delivery.posted_message_id == "171.01"
    assert [item.name for item in delivery.uploaded_attachments] == []
    assert [item.name for item in delivery.skipped_attachments] == ["report.txt"]
    assert any("missing_scope" in err for err in delivery.errors)


@patch("kage.connectors.base.urllib.request.urlopen")
def test_slack_prepare_incoming_attachments_downloads_private_files(
    mock_urlopen, tmp_path
):
    config = SlackConnectorConfig(bot_token="token", channel_id="C123")
    connector = SlackConnector("test_slack", config)

    download_response = MagicMock()
    download_response.__enter__.return_value = download_response
    download_response.read.return_value = b"slack attachment"
    mock_urlopen.return_value = download_response

    preparation = connector._prepare_incoming_attachments(
        tmp_path / "artifacts",
        {
            "files": [
                {
                    "name": "brief.pdf",
                    "url_private_download": "https://files.slack.test/download/brief.pdf",
                }
            ]
        },
        has_text=True,
    )

    assert [item.name for item in preparation.attachments] == ["brief.pdf"]
    request = mock_urlopen.call_args.args[0]
    assert request.headers["Authorization"] == "Bearer token"
    assert preparation.errors == []


@patch("kage.connectors.telegram.urllib.request.urlopen")
def test_telegram_send_message_uploads_photo_attachments(mock_urlopen, tmp_path):
    config = TelegramConnectorConfig(bot_token="123456:ABC", chat_id="789")
    connector = TelegramConnector("test_telegram", config)
    connector.history_file = tmp_path / "telegram_history.jsonl"

    attachment_path = tmp_path / "photo.png"
    attachment_path.write_bytes(b"\x89PNG\r\n\x1a\nartifact payload")
    attachment = ConnectorAttachment.from_path(attachment_path)

    text_response = MagicMock()
    text_response.__enter__.return_value = text_response
    text_response.read.return_value = json.dumps(
        {"ok": True, "result": {"message_id": 21}}
    ).encode("utf-8")

    photo_response = MagicMock()
    photo_response.__enter__.return_value = photo_response
    photo_response.read.return_value = json.dumps(
        {"ok": True, "result": {"message_id": 22}}
    ).encode("utf-8")

    mock_urlopen.side_effect = [text_response, photo_response]

    delivery = connector._post_reply(
        ConnectorMessage(text="artifact ready", attachments=[attachment])
    )

    assert delivery.posted_message_id == "22"
    assert [item.name for item in delivery.uploaded_attachments] == ["photo.png"]
    assert [item.name for item in delivery.skipped_attachments] == []
    assert delivery.errors == []
    assert mock_urlopen.call_args_list[0].args[0].full_url.endswith("/sendMessage")
    photo_request = mock_urlopen.call_args_list[1].args[0]
    assert photo_request.full_url.endswith("/sendPhoto")
    assert photo_request.headers["Content-type"].startswith(
        "multipart/form-data; boundary="
    )
    assert b'filename="photo.png"' in photo_request.data
    assert b"artifact payload" in photo_request.data


@patch("kage.connectors.telegram.urllib.request.urlopen")
def test_telegram_send_message_skips_failed_document_attachments_with_metadata(
    mock_urlopen, tmp_path
):
    config = TelegramConnectorConfig(bot_token="123456:ABC", chat_id="789")
    connector = TelegramConnector("test_telegram", config)
    connector.history_file = tmp_path / "telegram_history.jsonl"

    attachment_path = tmp_path / "report.txt"
    attachment_path.write_text("artifact payload", encoding="utf-8")
    attachment = ConnectorAttachment.from_path(attachment_path)

    text_response = MagicMock()
    text_response.__enter__.return_value = text_response
    text_response.read.return_value = json.dumps(
        {"ok": True, "result": {"message_id": 31}}
    ).encode("utf-8")

    document_response = MagicMock()
    document_response.__enter__.return_value = document_response
    document_response.read.return_value = json.dumps(
        {"ok": False, "description": "Bad Request: upload failed"}
    ).encode("utf-8")

    mock_urlopen.side_effect = [text_response, document_response]

    delivery = connector._post_reply(
        ConnectorMessage(text="artifact ready", attachments=[attachment])
    )

    assert delivery.posted_message_id == "31"
    assert [item.name for item in delivery.uploaded_attachments] == []
    assert [item.name for item in delivery.skipped_attachments] == ["report.txt"]
    assert any("upload failed" in err for err in delivery.errors)
    assert mock_urlopen.call_args_list[1].args[0].full_url.endswith("/sendDocument")


@patch("kage.connectors.telegram.urllib.request.urlopen")
def test_telegram_send_message_uploads_large_png_as_document(mock_urlopen, tmp_path):
    config = TelegramConnectorConfig(bot_token="123456:ABC", chat_id="789")
    connector = TelegramConnector("test_telegram", config)
    connector.history_file = tmp_path / "telegram_history.jsonl"

    attachment_path = tmp_path / "large-photo.png"
    attachment_path.write_bytes(b"\x89PNG\r\n\x1a\nartifact payload")
    attachment = ConnectorAttachment(
        path=attachment_path,
        name="large-photo.png",
        size_bytes=11 * 1024 * 1024,
    )

    document_response = MagicMock()
    document_response.__enter__.return_value = document_response
    document_response.read.return_value = json.dumps(
        {"ok": True, "result": {"message_id": 41}}
    ).encode("utf-8")

    mock_urlopen.return_value = document_response

    delivery = connector._post_reply(ConnectorMessage(attachments=[attachment]))

    assert delivery.posted_message_id == "41"
    assert [item.name for item in delivery.uploaded_attachments] == ["large-photo.png"]
    assert [item.name for item in delivery.skipped_attachments] == []
    assert delivery.errors == []
    assert mock_urlopen.call_args.args[0].full_url.endswith("/sendDocument")


@patch("kage.connectors.telegram.urllib.request.urlopen")
def test_telegram_prepare_incoming_attachments_downloads_document_and_photo(
    mock_urlopen, tmp_path
):
    config = TelegramConnectorConfig(bot_token="123456:ABC", chat_id="789")
    connector = TelegramConnector("test_telegram", config)

    document_meta_response = MagicMock()
    document_meta_response.__enter__.return_value = document_meta_response
    document_meta_response.read.return_value = json.dumps(
        {"ok": True, "result": {"file_path": "documents/spec.txt"}}
    ).encode("utf-8")

    photo_meta_response = MagicMock()
    photo_meta_response.__enter__.return_value = photo_meta_response
    photo_meta_response.read.return_value = json.dumps(
        {"ok": True, "result": {"file_path": "photos/image.jpg"}}
    ).encode("utf-8")

    document_download = MagicMock()
    document_download.__enter__.return_value = document_download
    document_download.read.return_value = b"telegram document"

    photo_download = MagicMock()
    photo_download.__enter__.return_value = photo_download
    photo_download.read.return_value = b"telegram photo"

    def side_effect(request):
        url = request.full_url if hasattr(request, "full_url") else str(request)
        if "file_id=DOC1" in url:
            return document_meta_response
        if "file_id=P2" in url:
            return photo_meta_response
        if url.endswith("/documents/spec.txt"):
            return document_download
        if url.endswith("/photos/image.jpg"):
            return photo_download
        raise AssertionError(f"Unexpected Telegram URL: {url}")

    mock_urlopen.side_effect = side_effect

    preparation = connector._prepare_incoming_attachments(
        tmp_path / "artifacts",
        {
            "document": {"file_id": "DOC1", "file_name": "spec.txt"},
            "photo": [
                {"file_id": "P1", "file_size": 10},
                {"file_id": "P2", "file_size": 20},
            ],
        },
        has_text=True,
    )

    assert [item.name for item in preparation.attachments] == [
        "spec.txt",
        "telegram-photo.jpg",
    ]
    assert preparation.errors == []
    assert "file_id=DOC1" in mock_urlopen.call_args_list[0].args[0].full_url
    assert "file_id=P2" in mock_urlopen.call_args_list[2].args[0].full_url


# === Discord Realtime Connector Tests ===


def test_discord_connector_realtime_defaults_to_false():
    config = DiscordConnectorConfig()
    assert config.realtime is False


@patch("kage.connectors.base.BaseConnector._write_delivery_metadata")
@patch("kage.connectors.discord.urllib.request.urlopen")
@patch("kage.connectors.discord.generate_logged_chat_reply")
@patch("kage.connectors.discord.write_run_metadata")
def test_discord_handle_realtime_message_triggers_typing_and_replies(
    mock_write_metadata, mock_chat, mock_urlopen, mock_write_delivery, tmp_path
):
    from datetime import datetime, timezone

    config = DiscordConnectorConfig(realtime=True, bot_token="token", channel_id="123")
    connector = DiscordConnector("test_discord_rt", config)
    connector.state_file = tmp_path / "discord_rt_state.json"
    connector.history_file = tmp_path / "discord_rt_history.jsonl"

    recent_ts = datetime.now(timezone.utc).isoformat()

    # Mock API responses: typing POST, fetch history, identity, send reply
    mock_typing_response = MagicMock()
    mock_typing_response.__enter__.return_value = mock_typing_response

    mock_history_response = MagicMock()
    mock_history_response.__enter__.return_value = mock_history_response
    mock_history_response.read.return_value = json.dumps(
        [
            {
                "id": "1",
                "content": "hello kage",
                "author": {"bot": False, "id": "42", "username": "human"},
                "channel_id": "123",
                "timestamp": recent_ts,
            }
        ]
    ).encode("utf-8")

    mock_identity_response = MagicMock()
    mock_identity_response.__enter__.return_value = mock_identity_response
    mock_identity_response.read.return_value = json.dumps(
        {"id": "999", "username": "kage"}
    ).encode("utf-8")

    mock_post_response = MagicMock()
    mock_post_response.__enter__.return_value = mock_post_response
    mock_post_response.read.return_value = json.dumps({"id": "2"}).encode("utf-8")

    mock_urlopen.side_effect = [
        mock_typing_response,
        mock_history_response,
        mock_identity_response,
        mock_post_response,
    ]

    mock_chat.return_value = {
        "stdout": "hello human",
        "stderr": "",
        "returncode": 0,
        "run_id": "run-discord-rt-1",
    }

    connector._handle_realtime_message(
        {
            "id": "1",
            "content": "hello kage",
            "author": {"bot": False, "id": "42", "username": "human"},
            "channel_id": "123",
            "timestamp": recent_ts,
        }
    )

    # Typing indicator was triggered first
    typing_request = mock_urlopen.call_args_list[0].args[0]
    assert typing_request.get_method() == "POST"
    assert typing_request.full_url.endswith("/channels/123/typing")

    # AI was invoked with realtime execution kind
    mock_chat.assert_called_once()
    assert mock_chat.call_args.kwargs.get("execution_kind") == "connector_realtime"

    # Reply was posted
    assert connector.state_file.exists()
    state = json.loads(connector.state_file.read_text())
    assert state["last_message_id"] == "2"


@patch("kage.connectors.discord.urllib.request.urlopen")
def test_discord_handle_realtime_message_skips_other_channels(mock_urlopen, tmp_path):
    config = DiscordConnectorConfig(realtime=True, bot_token="token", channel_id="123")
    connector = DiscordConnector("test_discord_rt", config)
    connector.state_file = tmp_path / "discord_rt_state.json"

    connector._handle_realtime_message(
        {
            "id": "1",
            "content": "hello",
            "author": {"bot": False, "id": "42", "username": "human"},
            "channel_id": "999",
        }
    )

    assert not connector.state_file.exists()
    mock_urlopen.assert_not_called()


@patch("kage.connectors.discord.urllib.request.urlopen")
def test_discord_handle_realtime_message_skips_bot_messages(mock_urlopen, tmp_path):
    config = DiscordConnectorConfig(realtime=True, bot_token="token", channel_id="123")
    connector = DiscordConnector("test_discord_rt", config)
    connector.state_file = tmp_path / "discord_rt_state.json"

    connector._handle_realtime_message(
        {
            "id": "1",
            "content": "hello",
            "author": {"bot": True, "id": "999", "username": "kage"},
            "channel_id": "123",
        }
    )

    # State advances past bot message, but no HTTP calls are made
    assert connector.state_file.exists()
    state = json.loads(connector.state_file.read_text())
    assert state["last_message_id"] == "1"
    mock_urlopen.assert_not_called()


def test_discord_gateway_session_dispatches_message_create(tmp_path):
    import asyncio
    from unittest.mock import AsyncMock
    import websockets

    config = DiscordConnectorConfig(realtime=True, bot_token="token", channel_id="123")
    connector = DiscordConnector("test_discord_rt", config)
    connector.state_file = tmp_path / "discord_rt_state.json"

    websocket = AsyncMock(spec=websockets.ClientConnection)
    websocket.__aiter__.return_value = [
        json.dumps({"op": 10, "d": {"heartbeat_interval": 45000}}),
        json.dumps(
            {
                "op": 0,
                "t": "MESSAGE_CREATE",
                "d": {
                    "id": "1",
                    "content": "hello",
                    "author": {"bot": False, "id": "42", "username": "human"},
                    "channel_id": "123",
                },
            }
        ),
    ]

    async def run_session():
        with (
            patch.object(connector, "_handle_realtime_message") as mock_handle,
            patch.object(connector, "_send_identify") as mock_identify,
        ):
            task = asyncio.create_task(connector._gateway_session(websocket))
            await asyncio.sleep(0.2)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            mock_identify.assert_awaited_once()
            mock_handle.assert_called_once()
            assert mock_handle.call_args[0][0]["id"] == "1"

    asyncio.run(run_session())


# === Realtime Process Manager Tests ===


@patch("kage.connectors.realtime_manager.subprocess.Popen")
@patch("kage.connectors.realtime_manager._is_process_alive", return_value=False)
def test_start_realtime_connector_spawns_detached_process(
    mock_alive, mock_popen, tmp_path
):
    from kage.connectors.realtime_manager import _project_key, start_realtime_connector

    run_dir = tmp_path / "run"
    log_dir = tmp_path / "logs"
    lock_dir = tmp_path / "run" / "locks"

    mock_proc = MagicMock()
    mock_proc.pid = 12345
    mock_proc.poll.return_value = None
    mock_popen.return_value = mock_proc

    with (
        patch("kage.connectors.realtime_manager.RUN_DIR", run_dir),
        patch("kage.connectors.realtime_manager.LOG_DIR", log_dir),
        patch("kage.connectors.realtime_manager.LOCK_DIR", lock_dir),
    ):
        started, msg = start_realtime_connector("discord_test")

    assert started is True
    assert "12345" in msg

    pid_path = run_dir / f"connector-realtime-{_project_key()}-discord_test.pid"
    assert pid_path.exists()
    assert pid_path.read_text() == "12345"


@patch("kage.connectors.realtime_manager._is_process_alive", return_value=True)
def test_start_realtime_connector_skips_already_running(mock_alive, tmp_path):
    from kage.connectors.realtime_manager import _project_key, start_realtime_connector

    run_dir = tmp_path / "run"
    lock_dir = tmp_path / "run" / "locks"

    pid_path = run_dir / f"connector-realtime-{_project_key()}-discord_test.pid"
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("12345")

    with (
        patch("kage.connectors.realtime_manager.RUN_DIR", run_dir),
        patch("kage.connectors.realtime_manager.LOCK_DIR", lock_dir),
    ):
        started, msg = start_realtime_connector("discord_test")

    assert started is False
    assert "already running" in msg


@patch("kage.connectors.realtime_manager.os.kill")
@patch("kage.connectors.realtime_manager._is_process_alive")
def test_stop_realtime_connector_kills_process(mock_alive, mock_kill, tmp_path):
    from kage.connectors.realtime_manager import _project_key, stop_realtime_connector

    run_dir = tmp_path / "run"
    lock_dir = tmp_path / "run" / "locks"

    pid_path = run_dir / f"connector-realtime-{_project_key()}-discord_test.pid"
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("12345")

    # First call alive, then dead after SIGTERM
    mock_alive.side_effect = [True, False]

    with (
        patch("kage.connectors.realtime_manager.RUN_DIR", run_dir),
        patch("kage.connectors.realtime_manager.LOCK_DIR", lock_dir),
    ):
        stopped, msg = stop_realtime_connector("discord_test")

    assert stopped is True
    assert "Stopped" in msg
    assert not pid_path.exists()
    mock_kill.assert_called_once()


@patch(
    "kage.connectors.realtime_manager.get_realtime_connector_names", return_value=["c1"]
)
@patch("kage.connectors.realtime_manager.is_realtime_running", return_value=False)
@patch("kage.connectors.realtime_manager.start_realtime_connector")
def test_manage_realtime_processes_starts_missing(
    mock_start, mock_running, mock_names, tmp_path
):
    from kage.connectors.realtime_manager import manage_realtime_processes

    run_dir = tmp_path / "run"
    log_dir = tmp_path / "logs"
    lock_dir = tmp_path / "run" / "locks"

    mock_start.return_value = (True, "started")

    with (
        patch("kage.connectors.realtime_manager.RUN_DIR", run_dir),
        patch("kage.connectors.realtime_manager.LOG_DIR", log_dir),
        patch("kage.connectors.realtime_manager.LOCK_DIR", lock_dir),
    ):
        manage_realtime_processes()

    mock_start.assert_called_once_with("c1")


@patch("kage.connectors.realtime_manager.get_realtime_connector_names", return_value=[])
@patch("kage.connectors.realtime_manager.stop_realtime_connector")
def test_manage_realtime_processes_stops_unconfigured(mock_stop, mock_names, tmp_path):
    from kage.connectors.realtime_manager import _project_key, manage_realtime_processes

    run_dir = tmp_path / "run"
    lock_dir = tmp_path / "run" / "locks"

    # Stale PID file for a connector that is no longer configured
    pid_path = run_dir / f"connector-realtime-{_project_key()}-stale.pid"
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text("99999")

    mock_stop.return_value = (True, "stopped")

    with (
        patch("kage.connectors.realtime_manager.RUN_DIR", run_dir),
        patch("kage.connectors.realtime_manager.LOCK_DIR", lock_dir),
    ):
        manage_realtime_processes()

    mock_stop.assert_called_once_with("stale")


def test_rotate_log_rotates_existing_log_and_cleans_old(tmp_path):
    from kage.connectors.realtime_manager import _rotate_log, _log_file

    run_dir = tmp_path / "run"
    log_dir = tmp_path / "logs"
    lock_dir = tmp_path / "run" / "locks"

    with (
        patch("kage.connectors.realtime_manager.RUN_DIR", run_dir),
        patch("kage.connectors.realtime_manager.LOG_DIR", log_dir),
        patch("kage.connectors.realtime_manager.LOCK_DIR", lock_dir),
    ):
        log_path = _log_file("discord_test")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("old log content")

        _rotate_log("discord_test")

        assert not log_path.exists()
        rotated = list(log_path.parent.glob(f"{log_path.name}.*"))
        assert len(rotated) == 1
        assert rotated[0].read_text() == "old log content"


def test_cleanup_old_logs_keeps_recent_and_removes_aged(tmp_path):
    from kage.connectors.realtime_manager import _cleanup_old_logs, _log_file

    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    with patch("kage.connectors.realtime_manager.LOG_DIR", log_dir):
        base = _log_file("discord_test")
        for index in range(7):
            rotated = base.with_suffix(f".log.20260101-00000{index}")
            rotated.write_text("x")
            # Make the oldest entries older than 7 days
            age = 10 * 24 * 60 * 60 if index < 2 else 0
            os.utime(rotated, (time.time() - age, time.time() - age))

        _cleanup_old_logs("discord_test")

        remaining = sorted(base.parent.glob(f"{base.name}.*"))
        # 2 aged removed, then keep newest 5 of the remaining 5
        assert len(remaining) == 5


def test_telegram_poll_uses_prior_turn_on_next_poll(tmp_path, monkeypatch):
    from io import BytesIO

    connector = TelegramConnector(
        "my_telegram",
        TelegramConnectorConfig(poll=True, bot_token="token", chat_id="789"),
    )
    connector.state_file = tmp_path / "telegram_state.json"
    connector.history_file = tmp_path / "telegram_history.jsonl"
    monkeypatch.setattr("kage.runs.KAGE_LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(connector, "_get_bot_identity", lambda: ("999", "bot"))
    monkeypatch.setattr(connector, "_trigger_typing", lambda _thread_id: True)
    replies = iter(("The model is Cedar.", "Confirmed."))
    next_update = iter(((100, 1, "What is the model?"), (101, 3, "Repeat the name.")))
    prompts = []

    def open_request(request, *, timeout):
        assert timeout == 10
        update_id, message_id, text = next(next_update)
        if message_id == 3:
            assert request.full_url.endswith("&offset=101")
        update = {
            "update_id": update_id,
            "message": {
                "message_id": message_id,
                "date": int(time.time()),
                "chat": {"id": 789},
                "from": {"id": 42},
                "text": text,
            },
        }
        return BytesIO(json.dumps({"ok": True, "result": [update]}).encode())

    def generate_reply(prompt, **_kwargs):
        prompts.append(prompt)
        return {
            "stdout": next(replies),
            "returncode": 0,
            "run_id": f"run-{len(prompts)}",
        }

    monkeypatch.setattr("kage.connectors.telegram.urllib.request.urlopen", open_request)
    monkeypatch.setattr(
        "kage.connectors.telegram.generate_logged_chat_reply", generate_reply
    )
    sent_ids = iter(("2", "4"))
    monkeypatch.setattr(connector, "_send_text_chunk", lambda _: next(sent_ids))

    connector.poll_and_reply()
    connector.poll_and_reply()

    assert "User: What is the model?\nAssistant: The model is Cedar." in prompts[1]
    assert prompts[1].count("Repeat the name.") == 1


def test_telegram_history_is_scoped_and_limited(tmp_path, monkeypatch):
    from kage.runs import write_run_metadata

    connector = TelegramConnector(
        "my_telegram",
        TelegramConnectorConfig(bot_token="token", chat_id="789", user_id="42"),
    )
    connector.history_file = tmp_path / "telegram_history.jsonl"
    monkeypatch.setattr("kage.runs.KAGE_LOGS_DIR", tmp_path / "logs")
    matching = {
        "name": "my_telegram",
        "type": "telegram",
        "chat_id": "789",
        "source_user_id": "42",
        "source_message_id": "20",
        "input_message": "matching user",
        "posted_reply_id": "21",
        "posted_reply_text": "matching reply",
    }
    for run_id, owner, metadata in (
        ("matching", "example", matching),
        ("other-agent", "other", matching | {"input_message": "foreign agent"}),
        (
            "other-chat",
            "example",
            matching | {"chat_id": "456", "input_message": "foreign chat"},
        ),
        (
            "other-thread",
            "example",
            matching | {"message_thread_id": 4, "input_message": "foreign thread"},
        ),
        (
            "other-user",
            "example",
            matching | {"source_user_id": "99", "input_message": "foreign user"},
        ),
    ):
        connector._log_history("User", "record", run_id=run_id)
        write_run_metadata(run_id, {"agent_name": owner, "connector": metadata})

    target = {"message_id": 30, "text": "current question"}
    batch = [
        {"message_id": 20, "from": {"id": 42}, "text": "matching user"},
        {"message_id": 22, "from": {"id": 99}, "text": "ignored sender"},
        {"message_id": 23, "from": {"id": 42}, "text": "earlier in batch"},
        target,
    ]
    assert connector._build_recent_history("example", target, batch, 10) == (
        "User: matching user\nAssistant: matching reply\nUser: earlier in batch"
    )
    assert connector._build_recent_history("example", target, batch, 2) == (
        "Assistant: matching reply\nUser: earlier in batch"
    )


def test_telegram_realtime_replies_to_each_update_and_resumes_offset(
    tmp_path, monkeypatch
):
    from io import BytesIO

    connector = TelegramConnector(
        "my_telegram",
        TelegramConnectorConfig(
            realtime=True, poll=True, bot_token="token", chat_id="789"
        ),
    )
    connector.state_file = tmp_path / "telegram_state.json"
    connector.history_file = tmp_path / "telegram_history.jsonl"
    # The one-shot poller must stand down even if both flags are set.
    with patch("kage.connectors.telegram.urllib.request.urlopen") as urlopen:
        connector.poll_and_reply()
    urlopen.assert_not_called()

    connector.state_file.write_text('{"last_update_id":"99"}')
    monkeypatch.setattr("kage.runs.KAGE_LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(connector, "_trigger_typing", lambda _thread: True)
    monkeypatch.setattr(connector, "_has_other_receiver", lambda: False)
    identity = MagicMock(return_value=("999", "bot"))
    monkeypatch.setattr(connector, "_get_bot_identity", identity)
    sent_ids = iter(("2", "4"))
    monkeypatch.setattr(connector, "_send_text_chunk", lambda _: next(sent_ids))
    offsets = []
    generations = []

    def open_request(request, *, timeout):
        assert timeout == 60
        assert "getUpdates?limit=1&timeout=50&allowed_updates=" in request.full_url
        assert "callback_query" in request.full_url
        offset = int(request.full_url.rsplit("=", 1)[1])
        offsets.append(offset)
        if offset == 102:
            raise KeyboardInterrupt
        update = {
            "update_id": offset,
            "message": {
                "message_id": 1 if offset == 100 else 3,
                "date": int(time.time()),
                "chat": {"id": 789},
                "from": {"id": 42},
                "text": f"message {offset}",
            },
        }
        return BytesIO(json.dumps({"ok": True, "result": [update]}).encode())

    def generate_reply(prompt, **kwargs):
        assert kwargs["execution_kind"] == "connector_realtime"
        generations.append(prompt)
        n = len(generations)
        return {"stdout": f"reply {n}", "returncode": 0, "run_id": f"run-{n}"}

    monkeypatch.setattr("kage.connectors.telegram.urllib.request.urlopen", open_request)
    monkeypatch.setattr(
        "kage.connectors.telegram.generate_logged_chat_reply", generate_reply
    )

    with pytest.raises(KeyboardInterrupt):
        connector.realtime()

    assert offsets == [100, 101, 102]
    assert len(generations) == 2
    assert "User: message 100\nAssistant: reply 1" in generations[1]
    assert json.loads(connector.state_file.read_text())["last_update_id"] == "101"
    identity.assert_called_once()


def test_telegram_receivers_for_same_bot_share_lock(tmp_path):
    config = TelegramConnectorConfig(poll=True, bot_token="token", chat_id="789")
    first = TelegramConnector("first", config)
    second = TelegramConnector("second", config)
    first.state_file = tmp_path / "first.json"
    second.state_file = tmp_path / "second.json"

    with first._receive_lock() as acquired:
        assert acquired
        with patch.object(second, "_fetch_updates") as fetch:
            second.poll_and_reply()
        fetch.assert_not_called()

    with second._receive_lock() as acquired:
        assert acquired


def test_telegram_realtime_retries_and_honors_retry_after(tmp_path, monkeypatch):
    from io import BytesIO

    connector = TelegramConnector(
        "my_telegram",
        TelegramConnectorConfig(realtime=True, bot_token="token", chat_id="789"),
    )
    connector.state_file = tmp_path / "state.json"
    retry_response = BytesIO(b'{"parameters":{"retry_after":17}}')
    rate_limit = urllib.error.HTTPError(
        "https://example.com", 429, "rate limited", {}, retry_response
    )
    fetch = MagicMock(side_effect=[rate_limit, TimeoutError(), KeyboardInterrupt])
    monkeypatch.setattr(connector, "_fetch_updates", fetch)
    sleep = MagicMock()
    monkeypatch.setattr("kage.connectors.telegram.time.sleep", sleep)

    with pytest.raises(KeyboardInterrupt):
        connector._run_long_poll()

    assert [call.args[0] for call in sleep.call_args_list] == [17, 4]
    assert retry_response.closed


def test_telegram_old_offset_expires(tmp_path, monkeypatch):
    connector = TelegramConnector(
        "my_telegram", TelegramConnectorConfig(bot_token="token", chat_id="789")
    )
    connector.state_file = tmp_path / "state.json"
    connector.state_file.write_text('{"last_update_id":"800"}')
    now = connector.state_file.stat().st_mtime
    monkeypatch.setattr("kage.connectors.telegram.time.time", lambda: now)
    assert connector._update_offset(connector._load_state()) == 801
    assert (
        connector._update_offset(
            {"last_update_id": "800", "last_update_at": now - 6 * 24 * 60 * 60}
        )
        is None
    )


def test_telegram_history_recovers_delivered_legacy_dispatch_only_in_source_scope(
    tmp_path, monkeypatch
):
    from kage.runs import write_run_metadata

    connector = TelegramConnector(
        "telegram",
        TelegramConnectorConfig(bot_token="token", chat_id="789", user_id="42"),
    )
    connector.history_file = tmp_path / "history.jsonl"
    monkeypatch.setattr("kage.runs.KAGE_LOGS_DIR", tmp_path / "logs")
    origin = {
        "name": "telegram",
        "type": "telegram",
        "chat_id": "789",
        "source_user_id": "42",
        "source_message_id": "20",
        "input_message": "Compare products",
        "posted_reply_id": "21",
        "posted_reply_text": "I started a run.",
    }
    write_run_metadata("parent", {"agent_name": "agent", "connector": origin})
    connector._log_history("User", "Compare products", run_id="parent")
    connector._log_history("Assistant", "I started a run.", run_id="parent")
    connector._log_history("Assistant", "Product C | clamps", run_id="delivered")
    connector._log_history("Assistant", "Never posted", run_id="failed")
    connector._log_history("Assistant", "Foreign user", run_id="foreign")
    write_run_metadata(
        "foreign-parent",
        {"agent_name": "agent", "connector": origin | {"source_user_id": "99"}},
    )
    for run_id, parent_id, delivered in (
        ("delivered", "parent", "22"),
        ("failed", "parent", None),
        ("foreign", "foreign-parent", "23"),
    ):
        write_run_metadata(
            run_id,
            {
                "agent_name": "agent",
                "connector": {"name": "telegram", "type": "telegram"},
                "dispatch": {"parent_run_id": parent_id},
                "dispatch_delivery": {"posted_message_id": delivered, "errors": []},
            },
        )
    target = {"message_id": 24, "text": "Does the third one rotate?"}
    assert connector._build_recent_history("agent", target, [], 10) == (
        "User: Compare products\nAssistant: I started a run.\nAssistant: Product C | clamps"
    )
    assert "Product C" not in connector._build_recent_history(
        "agent", target | {"message_id": 22}, [], 10
    )
    assert connector._build_recent_history("elsewhere", target, [], 10) == ""
    assert (
        connector._build_recent_history(
            "agent", target | {"message_thread_id": 4}, [], 10
        )
        == ""
    )


def test_telegram_dispatch_posts_and_records_history_in_the_original_topic(
    tmp_path, monkeypatch
):
    from kage.connector_payload import ConnectorMessage
    from kage.runs import load_run_metadata, write_run_metadata

    connector = TelegramConnector(
        "telegram", TelegramConnectorConfig(bot_token="token", chat_id="-789")
    )
    connector.history_file = tmp_path / "history.jsonl"
    monkeypatch.setattr("kage.runs.KAGE_LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(connector, "_resolve_agent_name", lambda: "agent")
    receipt = {"ok": True, "result": {"message_id": 50}}
    requests = []

    def post(method, payload, **options):
        requests.append((method, payload))
        return receipt

    monkeypatch.setattr(connector, "_post_ui_json", post)
    write_run_metadata(
        "parent",
        {
            "agent_name": "agent",
            "connector": {
                "name": "telegram",
                "type": "telegram",
                "chat_id": "-789",
                "message_thread_id": 3,
                "source_user_id": "42",
            },
        },
    )
    write_run_metadata(
        "child",
        {
            "agent_name": "agent",
            "connector": {"name": "telegram", "type": "telegram"},
            "dispatch": {"parent_run_id": "parent"},
        },
    )
    connector.send_message(ConnectorMessage("The third product", run_id="child"))
    assert requests == [
        (
            "sendMessage",
            {"chat_id": "-789", "text": "The third product", "message_thread_id": 3},
        )
    ]
    assert load_run_metadata("child")["telegram_dispatch_reply"] == {
        "posted_message_id": "50",
        "message_thread_id": 3,
    }
    assert (
        connector._build_recent_history(
            "agent", {"message_id": 51, "message_thread_id": 3}, [], 10
        )
        == "Assistant: The third product"
    )
    assert (
        connector._build_recent_history(
            "agent", {"message_id": 51, "message_thread_id": 4}, [], 10
        )
        == ""
    )
    connector.config.chat_id = "-987"
    failed = connector.send_message(
        ConnectorMessage("The third product", run_id="child")
    )
    assert failed.posted_message_id is None
    assert failed.errors
    assert len(requests) == 1
