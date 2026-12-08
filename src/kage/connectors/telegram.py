import hashlib
import json
import mimetypes
import sqlite3
import threading
import time
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from ..ai.chat import clean_ai_reply, generate_logged_chat_reply
from ..artifacts import IncomingAttachmentPreparation
from ..connector_payload import (
    ConnectorAttachment,
    ConnectorDelivery,
    ConnectorMessage,
    normalize_connector_message,
)
from ..runs import load_run_metadata, write_run_metadata
from .base import BaseConnector
from .telegram_draft import DRAFT_INSTRUCTIONS, ReplyDraft, strip_preview_markers
from .telegram_markdown import formatted_messages, markdown_inline
from .telegram_ui import (
    CALLBACK_PREFIX,
    TELEGRAM_SYSTEM_PROMPT,
    ButtonAction,
    ButtonActions,
    Buttons,
    Checklist,
    HtmlWidget,
    ImageLayout,
    ImageReference,
    Media,
    Part,
    ReplyTarget,
    button_rows,
    checklist_html,
    widget_html_fits,
    parse_ui,
    plain_text,
    rich_blocks,
)

# For one outbound text/rich notice, collect the disposition of each request.
# None includes accepted or uncertain requests, which rule out replaying the whole notice.
_delivery_rejections: ContextVar[list[int | None] | None] = ContextVar(
    "telegram_delivery_rejections", default=None
)

LONG_POLL_TIMEOUT = 50
OFFSET_MAX_AGE = 6 * 24 * 60 * 60
MAX_IMAGE_BATCH_BYTES = 32 * 1024 * 1024
MEDIA_EXTENSIONS = {
    "video": {".mp4"},
    "animation": {".gif", ".mp4"},
    "audio": {".mp3", ".m4a"},
    "voice_note": {".ogg", ".oga", ".opus", ".mp3", ".m4a"},
}
MEDIA_SEND_METHODS = {
    "video": ("sendVideo", "video"),
    "animation": ("sendAnimation", "animation"),
    "audio": ("sendAudio", "audio"),
    "voice_note": ("sendVoice", "voice"),
}


class TelegramConnector(BaseConnector):
    def __init__(self, name: str, config):
        super().__init__(name, config)
        self.api_base = f"https://api.telegram.org/bot{self.config.bot_token}"
        self._bot_identity: tuple[str | None, str | None] = (None, None)

    def system_instructions(self) -> str:
        telegram_prompt = f"[Telegram System Prompt]\n{TELEGRAM_SYSTEM_PROMPT.strip()}"
        return "\n\n".join(
            filter(None, [super().system_instructions(), telegram_prompt])
        )

    @staticmethod
    def _get_message_text(message: dict) -> str:
        return (message.get("text") or message.get("caption") or "").strip()

    @staticmethod
    def _select_largest_photo(message: dict) -> dict | None:
        photos = message.get("photo") or []
        if not isinstance(photos, list) or not photos:
            return None
        return max(
            (item for item in photos if isinstance(item, dict)),
            key=lambda item: (
                int(item.get("file_size", 0)),
                int(item.get("width", 0)) * int(item.get("height", 0)),
            ),
            default=None,
        )

    def _get_attachment_names(self, message: dict) -> list[str]:
        names: list[str] = []
        document = message.get("document")
        if isinstance(document, dict):
            names.append(str(document.get("file_name") or "telegram-document"))
        largest_photo = self._select_largest_photo(message)
        if largest_photo is not None:
            names.append("telegram-photo.jpg")
        return names

    def _get_file_info(self, file_id: str) -> dict:
        req = urllib.request.Request(
            f"{self.api_base}/getFile?file_id={file_id}",
            headers={"User-Agent": "kage-connector"},
        )
        with urllib.request.urlopen(req) as response:
            return json.loads(response.read().decode())

    def _prepare_telegram_file(
        self,
        artifact_dir: Path,
        *,
        file_id: str,
        filename: str | None,
        fallback_stem: str,
    ) -> ConnectorAttachment:
        file_info = self._get_file_info(file_id)
        if not file_info.get("ok"):
            raise RuntimeError(str(file_info.get("description") or "Telegram getFile"))
        result = file_info.get("result") or {}
        file_path = result.get("file_path")
        if not file_path:
            raise RuntimeError("Telegram getFile response was missing file_path.")
        resolved_name = filename
        if not resolved_name:
            suffix = Path(str(file_path)).suffix
            resolved_name = f"{fallback_stem}{suffix}" if suffix else fallback_stem
        return self._download_to_incoming_attachment(
            artifact_dir,
            f"https://api.telegram.org/file/bot{self.config.bot_token}/{file_path}",
            resolved_name,
            fallback_stem=fallback_stem,
        )

    def _prepare_incoming_attachments(
        self,
        artifact_dir: Path,
        message: dict,
        *,
        has_text: bool,
    ) -> IncomingAttachmentPreparation:
        preparation = IncomingAttachmentPreparation()

        document = message.get("document")
        if isinstance(document, dict):
            file_id = document.get("file_id")
            if file_id:
                try:
                    preparation.attachments.append(
                        self._prepare_telegram_file(
                            artifact_dir,
                            file_id=str(file_id),
                            filename=(
                                str(document.get("file_name"))
                                if document.get("file_name")
                                else None
                            ),
                            fallback_stem="telegram-document",
                        )
                    )
                except Exception as exc:
                    preparation.errors.append(
                        f"{document.get('file_name') or 'telegram-document'}: {exc}"
                    )
            else:
                preparation.errors.append(
                    "telegram-document: Telegram document file_id was missing."
                )

        largest_photo = self._select_largest_photo(message)
        if largest_photo is not None:
            photo_file_id = largest_photo.get("file_id")
            if photo_file_id:
                try:
                    preparation.attachments.append(
                        self._prepare_telegram_file(
                            artifact_dir,
                            file_id=str(photo_file_id),
                            filename=None,
                            fallback_stem="telegram-photo",
                        )
                    )
                except Exception as exc:
                    preparation.errors.append(f"telegram-photo: {exc}")
            else:
                preparation.errors.append(
                    "telegram-photo: Telegram photo file_id was missing."
                )

        if not has_text and not preparation.attachments:
            preparation.skip_execution = True
            preparation.skip_reason = self._incoming_attachment_failure_reply()
        return preparation

    def _get_bot_identity(self):
        """Fetch bot's own user id and username using getMe."""
        url = f"{self.api_base}/getMe"
        req = urllib.request.Request(url, headers={"User-Agent": "kage-connector"})
        try:
            with urllib.request.urlopen(req, timeout=5.0) as response:
                data = json.loads(response.read().decode())
                if data.get("ok"):
                    result = data["result"]
                    return str(result.get("id")), result.get("username")
        except Exception:
            pass
        return None, None

    def _trigger_typing(self, message_thread_id: int | None = None) -> bool:
        payload = {"chat_id": self.config.chat_id, "action": "typing"}
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        request = urllib.request.Request(
            f"{self.api_base}/sendChatAction",
            data=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "kage-connector",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=2.0) as response:
                data = json.loads(response.read())
        except (OSError, HTTPException, ValueError):
            return False
        return (
            isinstance(data, dict)
            and data.get("ok") is True
            and data.get("result") is True
        )

    def _keep_typing_alive(
        self,
        stop_event: threading.Event,
        results: list[bool],
        message_thread_id: int | None,
    ) -> None:
        # Leave time for the next request before the current status expires.
        while not stop_event.is_set():
            results.append(self._trigger_typing(message_thread_id))
            if stop_event.wait(timeout=3.0):
                break

    def _recent_history_runs(self, limit: int) -> dict[str, str]:
        # Read a bounded tail, since this log can grow indefinitely.
        tail_size = 256 * 1024
        try:
            with self.history_file.open("rb") as handle:
                offset = max(0, handle.seek(0, 2) - tail_size)
                handle.seek(offset)
                if offset:
                    handle.readline()
                rows = handle.read(tail_size).splitlines()
        except OSError:
            return {}

        replies: dict[str, str] = {}
        for line in reversed(rows):
            try:
                row = json.loads(line)
            except (UnicodeError, ValueError):
                continue
            if not isinstance(row, dict):
                continue
            run_id = row.get("run_id")
            if not self._valid_history_run_id(run_id):
                continue
            if run_id not in replies and len(replies) >= limit:
                break
            replies.setdefault(run_id, "")
            content = row.get("content")
            if (
                row.get("role") == "Assistant"
                and isinstance(content, str)
                and not replies[run_id]
            ):
                replies[run_id] = content
        return replies

    @staticmethod
    def _valid_history_run_id(run_id: object) -> bool:
        return (
            isinstance(run_id, str)
            and run_id not in {"", ".", ".."}
            and Path(run_id).name == run_id
        )

    def _matches_history_origin(self, source: object) -> bool:
        return (
            isinstance(source, dict)
            and source.get("name") == self.name
            and source.get("type") == self.config.type
            and str(source.get("chat_id")) == str(self.config.chat_id)
            and (
                not self.config.user_id
                or str(source.get("source_user_id")) == str(self.config.user_id)
            )
        )

    def _dispatch_history_origin(self, metadata: dict, agent_name: str) -> dict | None:
        dispatch = metadata.get("dispatch")
        connector = metadata.get("connector")
        if (
            not isinstance(dispatch, dict)
            or not isinstance(connector, dict)
            or connector.get("name") != self.name
            or connector.get("type") != self.config.type
            or metadata.get("agent_name") != agent_name
        ):
            return None
        parent_id = dispatch.get("parent_run_id")
        if not self._valid_history_run_id(parent_id):
            return None
        parent = load_run_metadata(parent_id)
        source = parent.get("connector")
        if parent.get("agent_name") == agent_name and self._matches_history_origin(
            source
        ):
            return source
        return None

    def _build_recent_history(
        self, agent_name: str, target: dict, messages: list[dict], limit: int
    ) -> str:
        target_id = target.get("message_id")
        if not isinstance(target_id, int) and not target.get("callback_query_id"):
            return ""
        target_thread = target.get("message_thread_id")
        history: dict[tuple[int, int], str] = {}

        def add(message_id: object, role: str, content: str, *, order: int = 0) -> None:
            if isinstance(message_id, str) and message_id.isdecimal():
                message_id = int(message_id)
            if not isinstance(message_id, int) or message_id <= 0 or not content:
                return
            if target_id is None or message_id < target_id:
                history[message_id, order] = f"{role}: {content}"

        # Existing JSONL entries are reused only when their run proves the chat,
        # agent, and user match. The run also records which replies were delivered.
        for run_id, assistant_reply in self._recent_history_runs(limit * 3).items():
            metadata = load_run_metadata(run_id)
            if "dispatch" in metadata:
                source = self._dispatch_history_origin(metadata, agent_name)
                if source is None:
                    continue
                reply = metadata.get("telegram_dispatch_reply")
                if isinstance(reply, dict):
                    if (
                        reply.get("message_thread_id")
                        == target_thread
                        == source.get("message_thread_id")
                    ):
                        add(
                            reply.get("posted_message_id"), "Assistant", assistant_reply
                        )
                else:
                    # Older dispatch workers posted to the chat without a topic.
                    delivery = metadata.get("dispatch_delivery")
                    if (
                        target_thread is None
                        and source.get("message_thread_id") is None
                        and isinstance(delivery, dict)
                        and "Failed to send a Telegram message chunk."
                        not in (delivery.get("errors") or [])
                    ):
                        add(
                            delivery.get("posted_message_id"),
                            "Assistant",
                            assistant_reply,
                        )
                continue
            source = metadata.get("connector")
            if (
                metadata.get("agent_name") != agent_name
                or not self._matches_history_origin(source)
                or source.get("message_thread_id") != target_thread
            ):
                continue
            user_text = self._build_history_entry(
                source.get("input_message") or "",
                source.get("input_attachment_names") or [],
            )
            if source.get("source_callback_id"):
                add(source.get("posted_reply_id"), "User (button)", user_text, order=-1)
            else:
                add(source.get("source_message_id"), "User", user_text)
            if "Failed to send a Telegram message chunk." not in (
                source.get("attachment_errors") or []
            ):
                add(
                    source.get("posted_reply_id"),
                    "Assistant",
                    source.get("posted_reply_text") or "",
                )

        for message in messages:
            sender = message.get("from", {})
            if (
                sender.get("is_bot")
                or message.get("message_thread_id") != target_thread
                or (
                    self.config.user_id
                    and str(sender.get("id")) != str(self.config.user_id)
                )
            ):
                continue
            add(
                message.get("message_id"),
                "User",
                self._build_history_entry(
                    self._get_message_text(message),
                    self._get_attachment_names(message),
                ),
            )

        # Bound the bytes supplied to the provider CLI as well as the message count.
        remaining = 24 * 1024
        recent = []
        for message_id in sorted(history, reverse=True)[:limit]:
            entry = history[message_id].encode("utf-8")[:remaining]
            recent.append(entry.decode("utf-8", errors="ignore"))
            remaining -= len(entry) + 1
            if remaining <= 0:
                break
        return "\n".join(reversed(recent))

    @contextmanager
    def _receive_lock(self):
        import fcntl

        # Telegram has one update queue per bot. Protect it across manual runs,
        # cron ticks, and realtime/poll mode changes.
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        bot_key = hashlib.sha256(self.config.bot_token.encode()).hexdigest()
        path = self.state_file.parent / f"telegram-receive-{bot_key}.lock"
        with path.open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    def _update_offset(self, state: dict) -> int | None:
        last_id = state.get("last_update_id")
        if not last_id:
            return None
        last_at = state.get("last_update_at")
        if last_at is None:
            # The previous state format stored only the update ID.
            last_at = self.state_file.stat().st_mtime
        # After a week without updates Telegram can restart the ID sequence
        # at a random value. Drop the old offset before that can happen.
        if time.time() - last_at >= OFFSET_MAX_AGE:
            return None
        return int(last_id) + 1

    def _fetch_updates(self, state: dict, *, limit: int, wait: int) -> list[dict]:
        url = f"{self.api_base}/getUpdates?limit={limit}&timeout={wait}"
        allowed = quote(
            json.dumps(["message", "callback_query"], separators=(",", ":"))
        )
        url += f"&allowed_updates={allowed}"
        if (offset := self._update_offset(state)) is not None:
            url += f"&offset={offset}"
        request = urllib.request.Request(url, headers={"User-Agent": "kage-connector"})
        with urllib.request.urlopen(request, timeout=wait + 10) as response:
            data = json.loads(response.read())
        if not isinstance(data, dict) or data.get("ok") is not True:
            raise ValueError("Unexpected Telegram getUpdates response")
        updates = data.get("result")
        if not isinstance(updates, list) or any(
            not isinstance(update, dict) or not isinstance(update.get("update_id"), int)
            for update in updates
        ):
            raise ValueError("Invalid Telegram update list")
        return updates

    def poll_and_reply(self):
        if self.config.realtime or not self.config.bot_token or not self.config.chat_id:
            return
        with self._receive_lock() as acquired:
            if not acquired:
                return
            state = self._load_state()
            limit = max(1, min(100, self.config.history_limit))
            try:
                updates = self._fetch_updates(state, limit=limit, wait=0)
            except (OSError, HTTPException, ValueError):
                return
            self._reply_to_updates(updates, state, execution_kind="connector_poll")

    def _reply_to_updates(
        self, updates: list[dict], state: dict, *, execution_kind: str
    ) -> None:
        if not updates:
            return
        limit = max(1, min(100, self.config.history_limit))
        # Advance the same watermark for text and button callbacks.
        state["last_update_id"] = str(updates[-1]["update_id"])
        state["last_update_at"] = time.time()
        self._save_state(state)

        chat_messages = [
            msg
            for update in updates
            if isinstance(msg := update.get("message"), dict)
            and str(msg.get("chat", {}).get("id")) == str(self.config.chat_id)
        ]

        # Find the single newest user message to respond to
        target_msg = None

        for msg in chat_messages:
            from_user = msg.get("from", {})

            # Skip bot messages
            if from_user.get("is_bot", False):
                continue

            # Filtering by user_id
            if self.config.user_id:
                author_id = str(from_user.get("id", ""))
                if author_id != str(self.config.user_id):
                    continue

            content = self._get_message_text(msg)
            if not content and not (
                isinstance(msg.get("document"), dict) or self._select_largest_photo(msg)
            ):
                continue

            # Filtering by message age
            try:
                msg_date = msg.get("date", 0)
                age = datetime.now(timezone.utc).timestamp() - msg_date
                if age > self.config.max_age_seconds:
                    continue
            except Exception:
                continue

            # Keep the NEWEST one
            target_msg = msg

        for update in updates:
            if isinstance(callback := update.get("callback_query"), dict):
                selected = self._read_button_callback(callback)
                if selected is not None:
                    self._reply_to_message(selected, [], limit, execution_kind)
            elif target_msg is not None and update.get("message") is target_msg:
                self._reply_to_message(target_msg, chat_messages, limit, execution_kind)

    def _reply_to_message(
        self,
        target_msg: dict,
        chat_messages: list[dict],
        limit: int,
        execution_kind: str,
    ) -> None:
        if self._bot_identity[0] is None:
            self._bot_identity = self._get_bot_identity()
        bot_user_id, bot_name = self._bot_identity
        identity_context = ""
        if bot_user_id:
            identity_context = (
                f"[YOUR IDENTITY ON TELEGRAM]\n- Your Username: @{bot_name}\n"
                f"- Your User ID: {bot_user_id}\n- Do not greet yourself.\n\n"
            )
        content = self._get_message_text(target_msg)
        attachment_names = self._get_attachment_names(target_msg)
        # agent 解決 + system_prompt 合成
        from ..agent import get_agent_for_connector, build_full_system_prompt
        from ..config import get_global_config

        config = get_global_config()
        agent = get_agent_for_connector(config, self.name, self._config_dict())
        history_context = self._build_recent_history(
            agent.name, target_msg, chat_messages, limit
        )
        if target_msg.get("callback_query_id"):
            context = target_msg["callback_context"]
            current_input = (
                f"[Button panel, for context]\n{context}\n\n"
                f"[Current Instruction]\nThe user selected this button: {content}"
            )
        else:
            current_input = f"[Current Instruction]\n{content or self._build_attachment_only_instruction()}"
        prompt_with_history = f"{identity_context}[Recent Chat History]\n{history_context}\n\n{current_input}"
        composed_system = (
            f"{build_full_system_prompt(config, agent, project_dir=Path.cwd())}\n\n{self.system_instructions()}"
        )

        working_dir = self.config.working_dir or agent.working_dir
        from_user = target_msg.get("from", {})
        connector_meta = {
            "connector": {
                "name": self.name,
                "type": self.config.type,
                "chat_id": str(self.config.chat_id),
                "conversation_id": str(self.config.chat_id),
                "message_thread_id": target_msg.get("message_thread_id"),
                "source_message_id": str(target_msg.get("message_id", "")),
                "source_user_id": str(from_user.get("id", "")),
                "source_user_name": (
                    f"{from_user.get('first_name', '')} {from_user.get('last_name', '')}".strip()
                    or from_user.get("username", "")
                ),
                "input_message": content,
                "input_attachment_names": attachment_names,
                "input_attachment_count": len(attachment_names),
                "history_snapshot": history_context,
            },
            "agent_name": agent.name,
        }
        target = ReplyTarget(
            agent_name=agent.name,
            user_id=str(from_user["id"]) if from_user.get("id") else None,
            thread_id=target_msg.get("message_thread_id"),
            is_private=target_msg.get("chat", {}).get("type") == "private",
        )
        draft = None
        if target.is_private:
            composed_system += f"\n\n{DRAFT_INSTRUCTIONS}"
            draft = ReplyDraft(lambda payload: self._send_draft(payload, target))

        source_id = connector_meta["connector"]["source_message_id"]
        if callback_id := target_msg.get("callback_query_id"):
            connector_meta["connector"]["source_callback_id"] = callback_id
            source_id = f"callback:{callback_id}"
        self._record_follow_up_message(
            agent.name, source_id, target_msg.get("date"), content
        )
        stop_typing = threading.Event()
        typing_results: list[bool] = []
        typing_thread = threading.Thread(
            target=self._keep_typing_alive,
            args=(stop_typing, typing_results, target_msg.get("message_thread_id")),
            daemon=True,
        )
        typing_thread.start()
        if draft is not None:
            draft.start()
        try:
            reply_data = generate_logged_chat_reply(
                prompt_with_history,
                system_prompt=composed_system,
                working_dir=working_dir,
                run_name=self._build_run_name(),
                execution_kind=execution_kind,
                metadata=connector_meta,
                agent_name=agent.name,
                run_id=self.inherit_parent_run_env(),
                **({"on_stdout": draft.feed} if draft is not None else {}),
                incoming_attachment_preparer=lambda artifact_dir: (
                    self._prepare_incoming_attachments(
                        artifact_dir,
                        target_msg,
                        has_text=bool(content),
                    )
                ),
            )
        finally:
            stop_typing.set()
            if draft is not None:
                draft.close()
            typing_thread.join(timeout=2.0)
        completed_attempts = tuple(typing_results)
        connector_meta["connector"]["typing"] = {
            "attempted": len(completed_attempts),
            "accepted": sum(completed_attempts),
        }
        run_id = reply_data.get("run_id")
        reply_text = reply_data.get("stdout", "")
        if reply_data.get("skipped_execution"):
            reply_text = reply_data.get("stderr", "")
        elif reply_data.get("returncode") != 0 and not reply_text:
            err_text = reply_data.get("stderr") or "unknown error"
            reply_text = f"Error generating reply: {err_text}"
        final_reply_text = strip_preview_markers(clean_ai_reply(reply_text))
        self._log_history(
            "User",
            self._build_history_entry(content, attachment_names),
            run_id=run_id,
        )
        ui = parse_ui(final_reply_text)
        message = ConnectorMessage(
            text=final_reply_text,
            attachments=list(reply_data.get("attachments", [])),
            run_id=run_id,
        )
        if ui is not None or target_msg.get("message_thread_id") is not None:
            delivery = self._post_reply(
                message,
                ui=ui,
                target=target,
            )
        else:
            delivery = self._post_reply(message)
        if ui is not None:
            final_reply_text = "\n\n".join(plain_text(part) for part in ui)
        if reply_data.get("returncode") == 0:
            self._record_follow_up_reply(
                agent.name, source_id, final_reply_text, delivery
            )
        self._write_delivery_metadata(run_id, delivery)
        if run_id:
            write_run_metadata(
                run_id,
                {
                    "agent_name": agent.name,
                    "connector": {
                        **connector_meta["connector"],
                        "posted_reply_id": delivery.posted_message_id,
                        "posted_reply_text": final_reply_text,
                        "uploaded_attachment_names": [
                            item.name for item in delivery.uploaded_attachments
                        ],
                        "skipped_attachment_names": [
                            item.name for item in delivery.skipped_attachments
                        ],
                        "attachment_errors": list(delivery.errors),
                    },
                },
            )

    def send_message(self, payload):
        if not self.config.bot_token or not self.config.chat_id:
            return ConnectorDelivery(
                errors=["Telegram bot_token and chat_id are required."],
                definitively_rejected=True,
            )
        message = normalize_connector_message(payload)
        target = None
        metadata = load_run_metadata(message.run_id) if message.run_id else {}
        if message.run_id:
            if "dispatch" in metadata:
                agent_name = self._resolve_agent_name()
                source = self._dispatch_history_origin(metadata, agent_name)
                if source is None:
                    return ConnectorDelivery(
                        errors=[
                            "Could not verify the originating Telegram chat for this dispatch."
                        ]
                    )
                chat_id = str(self.config.chat_id)
                target = ReplyTarget(
                    agent_name=agent_name,
                    user_id=source.get("source_user_id"),
                    thread_id=source.get("message_thread_id"),
                    is_private=chat_id.isdecimal() and int(chat_id) > 0,
                )
        rejections = []
        tracking = _delivery_rejections.set(
            rejections if not message.attachments else None
        )
        try:
            delivery = self._post_reply(
                ConnectorMessage(
                    text=clean_ai_reply(message.text),
                    attachments=list(message.attachments),
                    run_id=message.run_id,
                ),
                target=target,
                log_after_delivery="follow_up" in metadata,
            )
        finally:
            _delivery_rejections.reset(tracking)
        if not delivery.posted_message_id and rejections and None not in rejections:
            delivery.definitively_rejected = True
            delivery.retry_after = (
                max(value for value in rejections if value is not None) or None
            )
        self._write_delivery_metadata(message.run_id, delivery)
        if target is not None:
            posted_id = delivery.posted_message_id
            if "Failed to send a Telegram message chunk." in delivery.errors:
                posted_id = None
            write_run_metadata(
                message.run_id,
                {
                    "telegram_dispatch_reply": {
                        "posted_message_id": posted_id,
                        "message_thread_id": target.thread_id,
                    }
                },
            )
        return delivery

    def realtime(self):
        if not self.config.bot_token or not self.config.chat_id:
            print(
                f"[kage] Telegram listener '{self.name}' needs bot_token and chat_id."
            )
            return
        if self._has_other_receiver():
            print(
                f"[kage] Telegram listener '{self.name}' requires a dedicated bot token."
            )
            return
        with self._receive_lock() as acquired:
            if not acquired:
                # A final short poll can still be finishing during a mode switch.
                print(
                    f"[kage] Another receiver is active for Telegram listener '{self.name}'."
                )
                return
            print(f"[kage] Starting Telegram long polling for '{self.name}'.")
            self._run_long_poll()

    def _has_other_receiver(self) -> bool:
        from ..config import get_global_config

        return any(
            name != self.name
            and settings.get("type") == "telegram"
            and settings.get("bot_token") == self.config.bot_token
            and (settings.get("poll") or settings.get("realtime"))
            for name, settings in get_global_config().connectors.items()
        )

    def _run_long_poll(self) -> None:
        delay = 2
        while True:
            state = self._load_state()
            started = time.monotonic()
            try:
                # One update at a time preserves messages that arrived while
                # the previous reply was being generated.
                updates = self._fetch_updates(state, limit=1, wait=LONG_POLL_TIMEOUT)
            except (OSError, HTTPException, ValueError) as exc:
                retry_after = 0
                if isinstance(exc, urllib.error.HTTPError):
                    retry_after = self._retry_after(exc)
                    problem = f"HTTP {exc.code}"
                    if exc.code == 409:
                        problem += ". Check for a webhook or another bot receiver"
                else:
                    problem = type(exc).__name__
                print(
                    f"[kage] Telegram getUpdates failed for '{self.name}' ({problem})."
                )
                time.sleep(max(delay, retry_after))
                delay = min(delay * 2, 60)
                continue

            delay = 2
            self._reply_to_updates(updates, state, execution_kind="connector_realtime")
            if not updates:
                # Avoid a tight loop if a proxy returns empty results immediately.
                remaining = 1 - (time.monotonic() - started)
                if remaining > 0:
                    time.sleep(remaining)

    @staticmethod
    def _retry_after(error: urllib.error.HTTPError) -> int:
        with error:
            if error.code != 429:
                return 0
            try:
                value = json.load(error).get("parameters", {}).get("retry_after")
                if type(value) is int and value > 0:
                    return value
            except (AttributeError, OSError, ValueError):
                pass
        return 0

    def _button_store(self) -> ButtonActions:
        return ButtonActions(self.state_file.with_suffix(".buttons.sqlite3"))

    def _button_scope(self, target: ReplyTarget) -> str:
        attributes = [
            self.name,
            self.config.bot_token,
            self.config.chat_id,
            target.agent_name,
            target.user_id,
            target.thread_id,
        ]
        return hashlib.sha256(json.dumps(attributes).encode()).hexdigest()

    def _read_button_callback(self, query: dict) -> dict | None:
        token = query.get("data")
        callback_id = query.get("id")
        message = query.get("message")
        if (
            not isinstance(token, str)
            or not token.startswith(CALLBACK_PREFIX)
            or not isinstance(callback_id, str)
            or not isinstance(message, dict)
            or str(message.get("chat", {}).get("id")) != str(self.config.chat_id)
        ):
            return None

        sender = query.get("from", {})
        permitted = (
            sender.get("id")
            and not sender.get("is_bot")
            and (
                not self.config.user_id or str(sender["id"]) == str(self.config.user_id)
            )
        )
        choice = None
        if permitted and message.get("message_id"):
            try:
                choice = self._button_store().claim(
                    token,
                    self._button_scope(
                        ReplyTarget(
                            agent_name=self._resolve_agent_name(),
                            user_id=str(sender["id"]),
                            thread_id=message.get("message_thread_id"),
                            is_private=message["chat"].get("type") == "private",
                        )
                    ),
                    str(message["message_id"]),
                )
            except (sqlite3.Error, OSError):
                print(f"[kage] Could not read a Telegram button for '{self.name}'.")
        answer = {"callback_query_id": callback_id}
        if choice is None:
            answer["text"] = (
                "このボタンは使用できません。"
                if str(sender.get("language_code", "")).startswith("ja")
                else "This button is no longer available."
            )
        self._post_ui_json("answerCallbackQuery", answer, timeout=3.0)
        if choice is None:
            return None
        label, context = choice
        return {
            "callback_query_id": callback_id,
            "callback_context": context,
            "text": label,
            "date": time.time(),
            "from": sender,
            "chat": message["chat"],
            "message_thread_id": message.get("message_thread_id"),
        }

    def _post_ui_json(
        self, method: str, payload: dict, *, timeout: float = 10
    ) -> dict | None:
        request = urllib.request.Request(
            f"{self.api_base}/{method}",
            data=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "kage-connector",
            },
            method="POST",
        )
        return self._read_ui_response(request, timeout=timeout)

    @staticmethod
    def _read_ui_response(
        request: urllib.request.Request, *, timeout: float
    ) -> dict | None:
        rejections = _delivery_rejections.get()
        rejection = None
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and rejections is not None:
                rejection = TelegramConnector._retry_after(exc) or 60
                return None
            exc.close()
            # Preserve format fallback for the existing definitive rejections.
            if exc.code in (400, 403, 404, 413):
                rejection = 0
                return {"ok": False}
            if exc.code == 401:
                rejection = 0
            return None
        except (OSError, HTTPException, ValueError):
            return None
        else:
            if TelegramConnector._ui_rejected(data if isinstance(data, dict) else None):
                rejection = 0
            return data if isinstance(data, dict) else None
        finally:
            if rejections is not None:
                rejections.append(rejection)

    @staticmethod
    def _ui_message_id(response: dict | None) -> str | None:
        if response and response.get("ok") is True:
            result = response.get("result")
            if isinstance(result, dict) and result.get("message_id"):
                return str(result["message_id"])
        return None

    @staticmethod
    def _ui_rejected(response: dict | None) -> bool:
        return (
            response is not None
            and response.get("ok") is False
            and response.get("error_code") in (None, 400, 403, 404, 413)
        )

    def _send_ui_message(
        self,
        method: str,
        body: dict,
        target: ReplyTarget | None,
        *,
        files: dict[str, ConnectorAttachment] | None = None,
    ) -> dict | None:
        payload = {"chat_id": self.config.chat_id, **body}
        if target is not None and target.thread_id is not None:
            payload["message_thread_id"] = target.thread_id
        if files:
            return self._post_ui_files(method, payload, files)
        return self._post_ui_json(method, payload)

    def _send_draft(self, body: dict, target: ReplyTarget) -> dict | None:
        payload = {"chat_id": self.config.chat_id, **body}
        if target.thread_id is not None:
            payload["message_thread_id"] = target.thread_id
        return self._post_ui_json("sendRichMessageDraft", payload, timeout=2.0)

    def _store_button_actions(
        self,
        message_id: str,
        target: ReplyTarget,
        actions: list[ButtonAction],
        delivery: ConnectorDelivery,
    ) -> None:
        try:
            self._button_store().store(self._button_scope(target), message_id, actions)
        except (sqlite3.Error, OSError):
            delivery.errors.append("Failed to save Telegram reply buttons.")

    def _send_rich_ui(
        self,
        parts: list[Part],
        target: ReplyTarget,
        delivery: ConnectorDelivery,
        attachments: list[ConnectorAttachment],
    ) -> set[ConnectorAttachment]:
        native = []
        actions = []
        files: dict[str, ConnectorAttachment] = {}
        layouts = self._resolve_media(parts, attachments)
        for index, part in enumerate(parts):
            if isinstance(part, ImageLayout):
                self._append_layout_blocks(native, files, part, layouts[index])
                continue
            if isinstance(part, Media):
                if layouts[index]:
                    native.append(self._media_block(files, *layouts[index][0]))
                else:
                    native.extend(rich_blocks(plain_text(part)))
                continue
            native.extend(rich_blocks(part))
            if isinstance(part, Buttons):
                rows, callbacks = button_rows(
                    part,
                    is_private=target.is_private,
                    allow_replies=bool(target.user_id),
                    styles=True,
                )
                native.extend({"type": "buttons", "buttons": row} for row in rows)
                actions.extend(callbacks)

        if (
            0 < len(native) <= 32
            and len(json.dumps(native, ensure_ascii=False).encode()) <= 24000
            and sum(attachment.size_bytes for attachment in files.values())
            <= MAX_IMAGE_BATCH_BYTES
        ):
            response = self._send_ui_message(
                "sendRichMessage",
                {"rich_message": {"blocks": native}},
                target,
                files=files,
            )
            if message_id := self._ui_message_id(response):
                self._record_uploads(message_id, list(files.values()), delivery)
                self._store_button_actions(message_id, target, actions, delivery)
                return set(files.values())
            if not self._ui_rejected(response):
                delivery.errors.append("Failed to send a Telegram message chunk.")
                delivery.skipped_attachments.extend(files.values())
                return set(files.values())

        for index, part in enumerate(parts):
            if isinstance(part, ImageLayout):
                if part.caption:
                    self._send_plain_text(part.caption, target, delivery)
                elif not layouts[index]:
                    self._send_plain_text(plain_text(part), target, delivery)
                if all(item.kind == "photo" for _, item in layouts[index]):
                    self._send_attachment_items(
                        [
                            (attachment, item.caption)
                            for attachment, item in layouts[index]
                        ],
                        target,
                        delivery,
                    )
                else:
                    for attachment, item in layouts[index]:
                        self._send_media_attachment(attachment, item, target, delivery)
                continue
            if isinstance(part, Media) and layouts[index]:
                self._send_media_attachment(*layouts[index][0], target, delivery)
                continue
            if isinstance(part, Buttons):
                rows, callbacks = button_rows(
                    part,
                    is_private=target.is_private,
                    allow_replies=bool(target.user_id),
                    styles=False,
                )
                if rows:
                    chunks = formatted_messages(part.text, inline=True)
                    body = chunks[0] if chunks else {"text": part.text}
                    body["reply_markup"] = {"inline_keyboard": rows}
                    response = self._send_ui_message("sendMessage", body, target)
                    if "entities" in body and self._ui_rejected(response):
                        body = {
                            key: value
                            for key, value in body.items()
                            if key != "entities"
                        }
                        response = self._send_ui_message("sendMessage", body, target)
                    if message_id := self._ui_message_id(response):
                        delivery.posted_message_id = message_id
                        self._store_button_actions(
                            message_id, target, callbacks, delivery
                        )
                        continue
                    if not self._ui_rejected(response):
                        delivery.errors.append(
                            "Failed to send a Telegram message chunk."
                        )
                        continue
            self._send_plain_text(plain_text(part), target, delivery)
        return set(files.values())

    def _send_plain_text(
        self, text: str, target: ReplyTarget | None, delivery: ConnectorDelivery
    ) -> None:
        if not text:
            return
        chunks = formatted_messages(text) or [
            {"text": chunk} for chunk in self._split_message(text)
        ]
        for chunk in chunks:
            response = None
            if "entities" in chunk:
                response = self._send_ui_message("sendMessage", chunk, target)
                if not self._ui_rejected(response):
                    if message_id := self._ui_message_id(response):
                        delivery.posted_message_id = message_id
                    else:
                        delivery.errors.append(
                            "Failed to send a Telegram message chunk."
                        )
                    continue

            if target is not None and target.thread_id is not None:
                response = self._send_ui_message(
                    "sendMessage", {"text": chunk["text"]}, target
                )
                message_id = self._ui_message_id(response)
            else:
                message_id = self._send_text_chunk(chunk["text"])
            if message_id:
                delivery.posted_message_id = message_id
            else:
                delivery.errors.append("Failed to send a Telegram message chunk.")

    def _post_ui_files(
        self, method: str, payload: dict, files: dict[str, ConnectorAttachment]
    ) -> dict | None:
        boundary = f"kage-{uuid4().hex}"
        fields = {
            key: json.dumps(value) if isinstance(value, (dict, list)) else str(value)
            for key, value in payload.items()
        }
        try:
            body = self._build_multipart_body(fields, files, boundary)
        except OSError:
            # No request was made; fall back to whichever files remain readable.
            return {"ok": False}
        request = urllib.request.Request(
            f"{self.api_base}/{method}",
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": "kage-connector",
            },
            method="POST",
        )
        return self._read_ui_response(request, timeout=60)

    def _resolve_media(
        self, parts: list[Part], attachments: list[ConnectorAttachment]
    ) -> dict[int, list[tuple[ConnectorAttachment, ImageReference | Media]]]:
        counts = Counter(attachment.name for attachment in attachments)
        available = {
            attachment.name: attachment
            for attachment in attachments
            if counts[attachment.name] == 1
        }
        selections = {}
        for index, part in enumerate(parts):
            if isinstance(part, (ImageLayout, Media)):
                selections[index] = []
                for item in part.images if isinstance(part, ImageLayout) else [part]:
                    attachment = available.get(item.file)
                    extensions = MEDIA_EXTENSIONS.get(item.kind)
                    if attachment is not None and (
                        (
                            item.kind == "photo"
                            and self._should_send_as_photo(attachment)
                        )
                        or (
                            item.kind != "photo"
                            and (
                                extensions is None
                                or Path(attachment.name).suffix.lower() in extensions
                            )
                        )
                    ):
                        selections[index].append((available.pop(item.file), item))
        return selections

    @staticmethod
    def _media_block(
        files: dict[str, ConnectorAttachment],
        attachment: ConnectorAttachment,
        item: ImageReference | Media,
    ) -> dict:
        field = f"image_{len(files)}"
        files[field] = attachment
        block = {
            "type": item.kind,
            item.kind: {"type": item.kind, "media": f"attach://{field}"},
        }
        if item.caption:
            block["caption"] = {"text": markdown_inline(item.caption)}
        return block

    def _append_layout_blocks(
        self,
        native: list[dict],
        files: dict[str, ConnectorAttachment],
        layout: ImageLayout,
        images: list[tuple[ConnectorAttachment, ImageReference | Media]],
    ) -> None:
        blocks = [
            self._media_block(files, attachment, item) for attachment, item in images
        ]
        if not blocks:
            native.extend(rich_blocks(plain_text(layout)))
            return

        if len(blocks) > 1:
            group = {"type": layout.type, "blocks": blocks}
            if layout.caption:
                group["caption"] = {"text": markdown_inline(layout.caption)}
            native.append(group)
        else:
            if layout.caption:
                native.extend(rich_blocks(layout.caption))
            native.extend(blocks)

    def _record_uploads(
        self,
        message_id: str,
        attachments: list[ConnectorAttachment],
        delivery: ConnectorDelivery,
    ) -> None:
        delivery.posted_message_id = message_id
        delivery.uploaded_attachments.extend(attachments)

    def _send_photo_batch(
        self,
        photos: list[tuple[ConnectorAttachment, str | None]],
        target: ReplyTarget | None,
        delivery: ConnectorDelivery,
    ) -> None:
        if len(photos) > 1:
            files = {}
            media = []
            for index, (attachment, caption) in enumerate(photos):
                field = f"image_{index}"
                files[field] = attachment
                photo = {"type": "photo", "media": f"attach://{field}"}
                if caption:
                    photo["caption"] = caption
                media.append(photo)
            response = self._send_ui_message(
                "sendMediaGroup", {"media": media}, target, files=files
            )
            messages = (
                response.get("result")
                if response and response.get("ok") is True
                else None
            )
            if (
                isinstance(messages, list)
                and len(messages) == len(photos)
                and all(
                    isinstance(message, dict) and message.get("message_id")
                    for message in messages
                )
            ):
                self._record_uploads(
                    str(messages[-1]["message_id"]), list(files.values()), delivery
                )
                return
            if not self._ui_rejected(response):
                delivery.skipped_attachments.extend(files.values())
                delivery.errors.append("Could not confirm Telegram album delivery.")
                return
        for attachment, caption in photos:
            self._send_one_attachment(attachment, caption, target, delivery)

    def _send_attachment_items(
        self,
        items: list[tuple[ConnectorAttachment, str | None]],
        target: ReplyTarget | None,
        delivery: ConnectorDelivery,
    ) -> None:
        photos: list[tuple[ConnectorAttachment, str | None]] = []
        batch_bytes = 0
        for attachment, caption in items:
            is_photo = self._should_send_as_photo(attachment)
            if photos and (
                not is_photo
                or len(photos) == 10
                or batch_bytes + attachment.size_bytes > MAX_IMAGE_BATCH_BYTES
            ):
                self._send_photo_batch(photos, target, delivery)
                photos = []
                batch_bytes = 0
            if is_photo:
                photos.append((attachment, caption))
                batch_bytes += attachment.size_bytes
            else:
                self._send_one_attachment(attachment, caption, target, delivery)

        if photos:
            self._send_photo_batch(photos, target, delivery)

    def _send_one_attachment(
        self,
        attachment: ConnectorAttachment,
        caption: str | None,
        target: ReplyTarget | None,
        delivery: ConnectorDelivery,
        *,
        force_document: bool = False,
    ) -> None:
        options = {}
        if target is not None and target.thread_id is not None:
            options["thread_id"] = target.thread_id
        if caption:
            options["caption"] = caption
        if force_document:
            options["force_document"] = True
        message_id, error = self._send_attachment(attachment, **options)
        if message_id:
            delivery.posted_message_id = message_id
            delivery.uploaded_attachments.append(attachment)
        else:
            delivery.skipped_attachments.append(attachment)
            delivery.errors.append(
                error or f"Failed to upload Telegram attachment: {attachment.name}"
            )

    def _send_media_attachment(
        self,
        attachment: ConnectorAttachment,
        item: ImageReference | Media,
        target: ReplyTarget,
        delivery: ConnectorDelivery,
    ) -> None:
        if item.kind in {"photo", "document"}:
            self._send_one_attachment(
                attachment,
                item.caption,
                target,
                delivery,
                force_document=item.kind == "document",
            )
            return
        method, field = MEDIA_SEND_METHODS[item.kind]
        body = {"caption": item.caption} if item.caption else {}
        response = self._send_ui_message(
            method, body, target, files={field: attachment}
        )
        if message_id := self._ui_message_id(response):
            self._record_uploads(message_id, [attachment], delivery)
        elif self._ui_rejected(response):
            self._send_one_attachment(attachment, item.caption, target, delivery)
        else:
            delivery.skipped_attachments.append(attachment)
            delivery.errors.append(
                f"Could not confirm Telegram upload: {attachment.name}"
            )

    def _send_separate_ui(
        self,
        part: Checklist | HtmlWidget,
        target: ReplyTarget,
        delivery: ConnectorDelivery,
    ) -> None:
        response = {"ok": False}
        # The Business API does not accept a message_thread_id.
        if (
            isinstance(part, Checklist)
            and self.config.business_connection_id
            and target.thread_id is None
        ):
            response = self._send_ui_message(
                "sendChecklist",
                {
                    "business_connection_id": self.config.business_connection_id,
                    "checklist": {
                        "title": part.title,
                        "tasks": [
                            {"id": index, "text": item}
                            for index, item in enumerate(part.items, 1)
                        ],
                        "others_can_mark_tasks_as_done": True,
                    },
                },
                target,
            )
        if target.is_private and self._ui_rejected(response):
            if isinstance(part, Checklist):
                body = {
                    "html": checklist_html(part),
                    "caption": plain_text(part)[:1024],
                }
            else:
                body = {
                    "html": part.html,
                    "caption": part.caption or part.fallback[:1024],
                }
                if part.height is not None:
                    body["height"] = part.height
            if widget_html_fits(body["html"]):
                response = self._send_ui_message("sendWidget", body, target)
        if message_id := self._ui_message_id(response):
            delivery.posted_message_id = message_id
        elif self._ui_rejected(response):
            self._send_plain_text(plain_text(part), target, delivery)
        else:
            delivery.errors.append(
                "Could not confirm Telegram widget or checklist delivery."
            )

    def _send_reply_parts(
        self,
        parts: list[Part],
        target: ReplyTarget,
        delivery: ConnectorDelivery,
        attachments: list[ConnectorAttachment],
    ) -> set[ConnectorAttachment]:
        available = attachments
        used = set()
        pending = []
        for part in parts:
            if not isinstance(part, (HtmlWidget, Checklist)):
                pending.append(part)
                continue
            if pending:
                used.update(self._send_rich_ui(pending, target, delivery, available))
                available = [
                    attachment for attachment in available if attachment not in used
                ]
                pending.clear()
            self._send_separate_ui(part, target, delivery)
        if pending:
            used.update(self._send_rich_ui(pending, target, delivery, available))
        return used

    def _post_reply(
        self,
        message: str | ConnectorMessage,
        *,
        ui: list[Part] | None = None,
        target: ReplyTarget | None = None,
        log_after_delivery: bool = False,
    ) -> ConnectorDelivery:
        payload = normalize_connector_message(message)
        text = payload.text
        attachments = payload.attachments
        delivery = ConnectorDelivery()
        ui = ui if ui is not None else parse_ui(text)
        if (
            ui is None
            and text
            and rich_blocks(text) != [{"type": "paragraph", "text": text}]
        ):
            ui = [text]

        history_text = (
            "\n\n".join(plain_text(part) for part in ui) if ui is not None else text
        )
        if not log_after_delivery:
            self._log_history("Assistant", history_text, run_id=payload.run_id)

        used: set[ConnectorAttachment] = set()
        if ui is not None:
            if target is None:
                chat_id = str(self.config.chat_id)
                is_private = chat_id.isdecimal() and int(chat_id) > 0
                target = ReplyTarget(
                    agent_name=self._resolve_agent_name(),
                    user_id=self.config.user_id or (chat_id if is_private else None),
                    thread_id=None,
                    is_private=is_private,
                )
            used = self._send_reply_parts(ui, target, delivery, attachments)
        elif text:
            self._send_plain_text(text, target, delivery)
        if log_after_delivery and delivery.posted_message_id:
            self._log_history("Assistant", history_text, run_id=payload.run_id)

        remaining = [
            (attachment, None) for attachment in attachments if attachment not in used
        ]
        self._send_attachment_items(remaining, target, delivery)
        return delivery

    @staticmethod
    def _split_message(text: str, max_len: int = 4000) -> list[str]:
        """Split a message into chunks that fit within Telegram's character limit."""
        if len(text) <= max_len:
            return [text]

        chunks = []
        remaining = text
        while remaining:
            if len(remaining) <= max_len:
                chunks.append(remaining)
                break

            split_at = remaining.rfind("\n", 0, max_len)
            if split_at <= 0:
                split_at = max_len

            chunks.append(remaining[:split_at])
            remaining = remaining[split_at:].lstrip("\n")

        return chunks

    def _send_text_chunk(self, text: str) -> str | None:
        """Send a single message chunk to Telegram. Returns the posted message ID."""
        response = self._post_ui_json(
            "sendMessage", {"chat_id": self.config.chat_id, "text": text}
        )
        return self._ui_message_id(response)

    def _send_attachment(
        self,
        attachment: ConnectorAttachment,
        *,
        thread_id: int | None = None,
        caption: str | None = None,
        force_document: bool = False,
    ) -> tuple[str | None, str | None]:
        as_photo = not force_document and self._should_send_as_photo(attachment)
        method = "sendPhoto" if as_photo else "sendDocument"
        field_name = "photo" if as_photo else "document"
        boundary = f"kage-{uuid4().hex}"
        fields = {"chat_id": str(self.config.chat_id)}
        if thread_id is not None:
            fields["message_thread_id"] = str(thread_id)
        if caption:
            fields["caption"] = caption
        try:
            data = self._build_multipart_body(
                fields, {field_name: attachment}, boundary
            )
        except OSError as exc:
            return None, str(exc)

        req = urllib.request.Request(
            f"{self.api_base}/{method}",
            data=data,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": "kage-connector",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(req) as response:
                res_data = json.loads(response.read().decode())
                if res_data.get("ok"):
                    return str(res_data.get("result", {}).get("message_id")), None
                return None, str(res_data.get("description") or method)
        except Exception as exc:
            return None, str(exc)

    @staticmethod
    def _should_send_as_photo(attachment: ConnectorAttachment) -> bool:
        mime_type = mimetypes.guess_type(attachment.name)[0]
        return (
            mime_type in {"image/jpeg", "image/png"}
            and attachment.size_bytes <= 10 * 1024 * 1024
        )

    @staticmethod
    def _build_multipart_body(
        fields: dict[str, str],
        files: dict[str, ConnectorAttachment],
        boundary: str,
    ) -> bytes:
        chunks: list[bytes] = []
        boundary_bytes = boundary.encode("utf-8")

        for name, value in fields.items():
            chunks.extend(
                [
                    b"--" + boundary_bytes + b"\r\n",
                    (f'Content-Disposition: form-data; name="{name}"\r\n\r\n').encode(
                        "utf-8"
                    ),
                    str(value).encode("utf-8"),
                    b"\r\n",
                ]
            )

        for file_field, attachment in files.items():
            mime_type = (
                mimetypes.guess_type(attachment.name)[0] or "application/octet-stream"
            )
            filename = attachment.name.translate(
                str.maketrans({'"': "_", "\\": "_", "\r": "_", "\n": "_"})
            )
            chunks.extend(
                [
                    b"--" + boundary_bytes + b"\r\n",
                    (
                        f'Content-Disposition: form-data; name="{file_field}"; '
                        f'filename="{filename}"\r\n'
                    ).encode("utf-8"),
                    f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"),
                    attachment.path.read_bytes(),
                    b"\r\n",
                ]
            )
        chunks.append(b"--" + boundary_bytes + b"--\r\n")
        return b"".join(chunks)
