import io
import json
import urllib.error
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import closing
from threading import Event
from unittest.mock import MagicMock

import pytest

from kage import follow_up, runs
from kage.config import AgentConfig, GlobalConfig, follow_up_enabled
from kage.connector_payload import ConnectorDelivery
from kage.connectors.runner import _build_connector
from kage.connectors.telegram import TelegramConnector

telegram_send_message = TelegramConnector.send_message


@pytest.fixture
def setup_follow_up(tmp_path, monkeypatch):
    monkeypatch.delenv("KAGE_RUN_ID", raising=False)
    monkeypatch.delenv("KAGE_AGENT_NAME", raising=False)
    now = [1_800_000_000.0]
    config = GlobalConfig(
        agents={"researcher": AgentConfig(name="researcher")},
        connectors={
            "my_telegram": {
                "type": "telegram",
                "agent": "researcher",
                "poll": True,
                "bot_token": "fixture",
                "chat_id": "123",
                "follow_up": {"enabled": True},
            },
            "my_discord": {
                "type": "discord",
                "agent": "researcher",
                "channel_id": "456",
            },
        },
    )
    connector = _build_connector("my_telegram", config.connectors["my_telegram"])
    monkeypatch.setattr(follow_up, "KAGE_DB_PATH", tmp_path / "kage.db")
    monkeypatch.setattr(runs, "KAGE_LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(follow_up.time, "time", lambda: now[0])
    monkeypatch.setattr(follow_up, "get_global_config", lambda **_: config)
    monkeypatch.setattr(follow_up, "build_full_system_prompt", lambda *_, **__: "")
    generate = MagicMock()
    monkeypatch.setattr(follow_up, "generate_logged_chat_reply", generate)
    send = MagicMock(return_value=ConnectorDelivery(posted_message_id="4"))
    monkeypatch.setattr(type(connector), "send_message", send)
    return now, config, connector, generate, send


def research_result(topics, notice=None):
    return {
        "returncode": 0,
        "stdout": json.dumps({"topics": topics, "notice": notice}),
    }


def read_state(connector, agent="researcher"):
    conn = follow_up._connect()
    try:
        return follow_up._load(conn, follow_up._scope(connector, agent))[1]
    finally:
        conn.close()


@pytest.mark.parametrize(
    "value", [None, {}, {"enabled": False}, {"enabled": "true"}, {"enabled": 1}]
)
def test_requires_explicit_toml_true(value):
    assert not follow_up_enabled(value)


def test_uses_user_post_as_anchor_and_sends_only_significant_changes(setup_follow_up):
    now, config, connector, generate, send = setup_follow_up
    disabled = _build_connector("my_discord", config.connectors["my_discord"])
    disabled._record_follow_up_message(
        "researcher", "d1", now[0], "different conversation"
    )

    connector._record_follow_up_message(
        "researcher", "t1", now[0], "掃除機 A は4万円だと高い"
    )
    now[0] += 60
    connector._record_follow_up_reply(
        "researcher",
        "t1",
        "A の軽さが希望に合う",
        ConnectorDelivery(posted_message_id="t2"),
    )
    now[0] += follow_up.INITIAL_DELAY - 61
    follow_up.tick()
    generate.assert_not_called()
    assert read_state(disabled) is None

    observation = {"key": "vacuum", "context": "掃除機 A、現在4万円"}
    generate.return_value = research_result([observation | {"source_id": "t1"}])
    now[0] += 1
    follow_up.tick()
    send.assert_not_called()
    generate.assert_called_once()
    prompt = json.loads(generate.call_args.args[0])
    assert prompt["conversation"][0]["reply"] == "A の軽さが希望に合う"
    assert generate.call_args.kwargs["execution_kind"] == "follow_up"
    assert generate.call_args.kwargs["agent_name"] == "researcher"

    notice = {
        "topic_key": "vacuum",
        "change_key": "A PRICE 32000",
        "message": "A が3.2万円に値下がりしました。軽さで選ぶならAです。",
        "source_url": "https://example.com/vacuum",
    }
    generate.return_value = research_result([observation], notice)
    now[0] += follow_up.DAY
    follow_up.tick()
    assert send.call_args.args[0].text == f"{notice['message']}\n{notice['source_url']}"
    assert read_state(connector).topics["vacuum"].next_at == now[0] + 3 * follow_up.DAY

    now[0] += 3 * follow_up.DAY
    follow_up.tick()
    send.assert_called_once()


def test_recent_notice_does_not_delay_new_conversation_with_legacy_state(
    setup_follow_up,
):
    now, _, connector, generate, send = setup_follow_up
    posted_at = now[0]
    connector._record_follow_up_message("researcher", "t1", posted_at, "掃除機の比較")
    last_notice = posted_at - follow_up.HOUR

    scope = follow_up._scope(connector, "researcher")
    with closing(follow_up._connect()) as db, db:
        _, state = follow_up._load(db, scope)
        legacy_state = state.model_dump() | {"last_notice_at": last_notice}
        db.execute(
            "UPDATE connector_follow_ups SET next_at = ?, state = ? WHERE scope = ?",
            (last_notice + follow_up.DAY, json.dumps(legacy_state), scope),
        )

    now[0] += follow_up.INITIAL_DELAY - 1
    follow_up.tick()
    generate.assert_not_called()

    notice_message = "条件に合う掃除機の新型が発売されました。"
    generate.return_value = research_result(
        [{"key": "vacuum", "context": "軽い掃除機", "source_id": "t1"}],
        {"topic_key": "vacuum", "change_key": "new model", "message": notice_message},
    )
    now[0] += 1
    follow_up.tick()

    generate.assert_called_once()
    send.assert_called_once()
    assert send.call_args.args[0].text == notice_message
    assert read_state(connector).next_at() == now[0] + follow_up.DAY


def test_telegram_follow_up_uses_connector_prompt_and_posts_rich_notice(
    setup_follow_up, monkeypatch
):
    now, config, connector, generate, _ = setup_follow_up
    monkeypatch.setattr(TelegramConnector, "send_message", telegram_send_message)
    monkeypatch.setattr(
        TelegramConnector, "_log_history", lambda *_args, **_kwargs: None
    )
    post = MagicMock(return_value={"ok": True, "result": {"message_id": 9}})
    monkeypatch.setattr(TelegramConnector, "_post_ui_json", post)
    config.connectors["my_telegram"]["system_prompt"] = "用語は日本語にする。"

    connector._record_follow_up_message("researcher", "t1", now[0], "掃除機の比較")
    now[0] += follow_up.INITIAL_DELAY
    comparison = '```telegram-ui\n{"type":"table","headers":["候補","価格"],"rows":[["A","3万円"]]}\n```'
    generate.return_value = research_result(
        [{"key": "vacuum", "context": "A が値下がり", "source_id": "t1"}],
        {
            "topic_key": "vacuum",
            "change_key": "A 30000",
            "message": f"A が値下がりしました。\n{comparison}",
            "source_url": "https://example.com/vacuum",
        },
    )
    follow_up.tick()

    kwargs = generate.call_args.kwargs
    system_prompt = kwargs["system_prompt"]
    assert "[Telegram System Prompt]" in system_prompt
    assert "用語は日本語にする。" in system_prompt
    assert "optional notice.message" in system_prompt
    assert system_prompt.index("[Telegram System Prompt]") < system_prompt.index(
        "Use read-only"
    )
    assert "connector" not in kwargs["metadata"]
    method, payload = post.call_args.args
    assert method == "sendRichMessage"
    blocks = payload["rich_message"]["blocks"]
    assert blocks[1]["type"] == "table"
    assert blocks[-1]["text"] == "https://example.com/vacuum"


def test_long_follow_up_keeps_the_memo_and_delivers_all_telegram_chunks(
    setup_follow_up, monkeypatch
):
    now, _, connector, generate, _ = setup_follow_up
    monkeypatch.setattr(TelegramConnector, "send_message", telegram_send_message)
    monkeypatch.setattr(TelegramConnector, "_log_history", lambda *_a, **_kw: None)
    post = MagicMock(return_value="posted")
    monkeypatch.setattr(TelegramConnector, "_send_text_chunk", post)
    connector._record_follow_up_message("researcher", "t1", now[0], "掃除機の比較")
    now[0] += follow_up.INITIAL_DELAY
    context = "軽い掃除機の価格と条件。" * 100
    message = "新型の発売日と従来機との違いです。" * 300
    generate.return_value = research_result(
        [{"key": "vacuum", "context": f"  {context}  ", "source_id": "t1"}],
        {
            "topic_key": "vacuum",
            "change_key": "A 30000",
            "message": message,
        },
    )

    follow_up.tick()

    state = read_state(connector)
    assert state.retry_at == 0
    assert state.turns[0].reviewed
    assert state.topics["vacuum"].context == context
    assert post.call_count > 1
    assert "".join(call.args[0] for call in post.call_args_list) == message


def test_valid_notice_survives_invalid_topic_memo(setup_follow_up):
    now, _, connector, generate, send = setup_follow_up
    connector._record_follow_up_message(
        "researcher", "t1", now[0], "修正の進捗が気になる"
    )
    now[0] += follow_up.INITIAL_DELAY
    notice = {
        "topic_key": "fix",
        "change_key": "regression test passes",
        "message": "修正した箇所の回帰テストが通りました。",
        "source_id": "t1",
    }
    generate.return_value = research_result([{"key": "fix", "context": 123}], notice)

    follow_up.tick()

    state = read_state(connector)
    assert not state.topics
    assert not state.turns[0].reviewed
    assert state.retry_at == now[0] + follow_up.INITIAL_DELAY
    assert send.call_args.args[0].text == notice["message"]
    send.assert_called_once()

    now[0] += follow_up.DAY
    follow_up.tick()
    send.assert_called_once()


def test_echoed_topic_does_not_block_new_conversation_review(setup_follow_up):
    now, _, connector, generate, send = setup_follow_up
    connector._record_follow_up_message("researcher", "first", now[0], "掃除機の比較")
    now[0] += follow_up.INITIAL_DELAY
    generate.return_value = research_result(
        [{"key": "vacuum", "context": "前回の比較", "source_id": "first"}]
    )
    follow_up.tick()
    baseline = read_state(connector).topics["vacuum"]

    connector._record_follow_up_message("researcher", "second", now[0], "今は椅子も検討中")
    now[0] += follow_up.INITIAL_DELAY
    generate.return_value = research_result(
        [
            {"key": "vacuum", "context": "参考として繰り返した比較"},
            {"key": "chair", "context": "検討中の椅子", "source_id": "second"},
        ]
    )
    follow_up.tick()

    state = read_state(connector)
    assert state.retry_at == 0
    assert state.topics["vacuum"] == baseline
    assert state.topics["chair"].context == "検討中の椅子"
    assert all(turn.reviewed for turn in state.turns)
    send.assert_not_called()


def test_backoff_repeats_monthly_and_only_matching_topics_reset(setup_follow_up):
    now, _, connector, generate, _ = setup_follow_up
    connector._record_follow_up_message(
        "researcher", "t1", now[0], "掃除機と椅子を検討"
    )
    observations = [
        {"key": "vacuum", "context": "軽い掃除機"},
        {"key": "chair", "context": "腰に合う椅子"},
    ]
    now[0] += follow_up.INITIAL_DELAY
    generate.return_value = research_result(
        [observation | {"source_id": "t1"} for observation in observations]
    )
    follow_up.tick()
    generate.return_value = research_result(observations)
    for days in (1, 3, 7, 14, 30, 30):
        state = read_state(connector)
        assert state.topics["vacuum"].next_at == now[0] + days * follow_up.DAY
        now[0] += days * follow_up.DAY
        follow_up.tick()

    chair_due = read_state(connector).topics["chair"].next_at
    connector._record_follow_up_message(
        "researcher", "t2", now[0], "掃除機の予算を上げた"
    )
    now[0] += follow_up.INITIAL_DELAY
    generate.return_value = research_result([observations[0] | {"source_id": "t2"}])
    follow_up.tick()
    state = read_state(connector)
    assert state.topics["chair"].next_at == chair_due
    assert state.topics["vacuum"].next_at == now[0] + follow_up.DAY

    connector._record_follow_up_message("researcher", "t3", now[0], "掃除機は購入済み")
    now[0] += follow_up.INITIAL_DELAY
    generate.return_value = research_result(
        [observations[0] | {"source_id": "t3", "closed": True}]
    )
    follow_up.tick()
    assert list(read_state(connector).topics) == ["chair"]


def test_new_post_during_research_discards_stale_work_and_error_waits(setup_follow_up):
    now, _, connector, generate, send = setup_follow_up
    connector._record_follow_up_message("researcher", "t1", now[0], "掃除機を検討")
    now[0] += follow_up.INITIAL_DELAY

    def receive_during_research(*args, **kwargs):
        connector._record_follow_up_message("researcher", "t2", now[0], "もう買った")
        return research_result(
            [{"key": "vacuum", "context": "掃除機を検討", "source_id": "t1"}],
            {
                "topic_key": "vacuum",
                "change_key": "PRICE",
                "message": "値下がりしました。",
                "source_url": "https://example.com/vacuum",
            },
        )

    generate.side_effect = receive_during_research
    follow_up.tick()
    send.assert_not_called()
    state = read_state(connector)
    assert not state.topics
    assert state.next_at() == now[0] + follow_up.INITIAL_DELAY

    generate.side_effect = RuntimeError("provider unavailable")
    now[0] += follow_up.INITIAL_DELAY
    follow_up.tick()
    now[0] += 60
    follow_up.tick()
    assert generate.call_count == 2


def queue_example(fixture):
    now, _, connector, generate, _ = fixture
    connector._record_follow_up_message("researcher", "t1", now[0], "掃除機を検討")
    now[0] += follow_up.INITIAL_DELAY
    generate.return_value = research_result(
        [{"key": "vacuum", "context": "値下がり", "source_id": "t1"}],
        {
            "topic_key": "vacuum",
            "change_key": "price-drop",
            "message": "値下がりしました。",
            "source_id": "t1",
        },
    )

    generate.return_value["run_id"] = "follow-up-run"


@pytest.mark.parametrize("uncertain_first_delivery", [False, True])
def test_same_structured_fact_survives_new_keys_and_wording(
    setup_follow_up, uncertain_first_delivery
):
    queue_example(setup_follow_up)
    now, _, connector, generate, send = setup_follow_up
    first = json.loads(generate.return_value["stdout"])
    fact = {
        "subject": "Maker ABC-123",
        "attribute": "price",
        "value": "30,000.00",
        "unit": "JPY",
    }
    first["notice"]["fact"] = fact
    generate.return_value["stdout"] = json.dumps(first)
    if uncertain_first_delivery:
        send.return_value = ConnectorDelivery(errors=["Response lost"])
    follow_up.tick()
    send.assert_called_once()
    assert read_state(connector).consumed_facts == [
        follow_up.NoticeFact(
            subject="maker abc-123", attribute="price", value="30000", unit="jpy"
        )
    ]

    first["topics"][0].pop("source_id")
    now[0] += follow_up.DAY
    repeated = first["notice"] | {
        "change_key": "abc-now-30k",
        "message": "ABC-123 が予算内の3万円になっています。",
        "fact": {
            "subject": "ＭＡＫＥＲ　ＡＢＣ-１２３",
            "attribute": "販売価格",
            "value": "3",
            "unit": "万円",
        },
    }
    generate.return_value = research_result(first["topics"], repeated)
    follow_up.tick()
    assert generate.call_count == 2
    assert (
        json.loads(generate.call_args.args[0])["previously_handled_facts"][0]["value"]
        == "30000"
    )
    send.assert_called_once()

    now[0] += 3 * follow_up.DAY
    changed = first["notice"] | {
        "change_key": "abc-now-29k",
        "fact": fact | {"value": "29000"},
    }
    send.return_value = ConnectorDelivery(posted_message_id="5")
    generate.return_value = research_result(first["topics"], changed)
    follow_up.tick()
    assert send.call_count == 2
    assert read_state(connector).consumed_facts[-1].value == "29000"


def test_previously_handled_fact_is_shared_between_topics_in_the_same_conversation(
    setup_follow_up,
):
    queue_example(setup_follow_up)
    now, _, connector, generate, send = setup_follow_up
    first = json.loads(generate.return_value["stdout"])
    fact = {
        "subject": "maker/abc-123",
        "attribute": "price",
        "value": "30000",
        "unit": "jpy",
    }
    first["notice"]["fact"] = fact
    generate.return_value["stdout"] = json.dumps(first)
    follow_up.tick()

    now[0] += follow_up.DAY - follow_up.INITIAL_DELAY
    connector._record_follow_up_message(
        "researcher", "t2", now[0], "別の比較でもABC-123を見た"
    )
    now[0] += follow_up.INITIAL_DELAY
    topics = [
        {"key": "vacuum", "context": "価格は同じ"},
        {"key": "second-topic", "context": "別の比較", "source_id": "t2"},
    ]
    notice = {
        "topic_key": "second-topic",
        "change_key": "second-topic-price",
        "message": "ABC-123 が3万円です。",
        "source_id": "t2",
        "fact": fact,
    }
    generate.return_value = research_result(topics, notice)
    follow_up.tick()
    assert generate.call_count == 2
    assert "second-topic" in read_state(connector).topics
    send.assert_called_once()


def test_same_notice_body_is_deduplicated_when_result_has_no_valid_fact(
    setup_follow_up,
):
    queue_example(setup_follow_up)
    now, _, _, generate, send = setup_follow_up
    follow_up.tick()
    send.assert_called_once()

    result = json.loads(generate.return_value["stdout"])
    result["topics"][0].pop("source_id")
    result["notice"].update(
        change_key="replacement-key",
        source_url="https://example.com/confirmation",
        fact={"subject": "incomplete"},
    )
    generate.return_value = research_result(result["topics"], result["notice"])
    now[0] += follow_up.DAY
    follow_up.tick()
    assert generate.call_count == 2
    send.assert_called_once()


def test_telegram_orders_committed_inbound_posts_with_delivery_by_conversation(
    setup_follow_up,
):
    queue_example(setup_follow_up)
    now, config, connector, _, send = setup_follow_up
    other = _build_connector(
        "other", config.connectors["my_telegram"] | {"chat_id": "456"}
    )
    sending = Event()
    release = Event()
    recording = Event()

    def post_notice(_message):
        sending.set()
        assert release.wait(5)
        assert read_state(connector).turns[-1].id == "t1"
        return ConnectorDelivery(posted_message_id="5")

    def record_new_turn():
        recording.set()
        connector._record_follow_up_message("researcher", "t2", now[0], "もう買った")

    send.side_effect = post_notice
    with ThreadPoolExecutor(max_workers=2) as pool:
        delivery = pool.submit(follow_up.tick)
        try:
            assert sending.wait(5)
            writer = pool.submit(record_new_turn)
            assert recording.wait(5)
            other._record_follow_up_message("researcher", "t3", now[0], "別の会話")
            assert read_state(other).turns[-1].id == "t3"
            with pytest.raises(FutureTimeout):
                writer.result(timeout=0.25)
        finally:
            release.set()
        delivery.result(timeout=5)
        writer.result(timeout=5)
    assert read_state(connector).turns[-1].id == "t2"
    assert read_state(connector).delivered_changes == {"vacuum": ["price-drop"]}


@pytest.mark.parametrize("new_post", [False, True])
def test_committed_notice_survives_stop_before_claim(
    setup_follow_up, monkeypatch, new_post
):
    queue_example(setup_follow_up)
    now, _, connector, generate, send = setup_follow_up
    deliver = follow_up._deliver_pending

    def stop_after_queue(*args):
        if read_state(connector).pending_notice:
            raise SystemExit
        return deliver(*args)

    with monkeypatch.context() as patch:
        patch.setattr(follow_up, "_deliver_pending", stop_after_queue)
        with pytest.raises(SystemExit):
            follow_up.tick()
    send.assert_not_called()
    assert read_state(connector).pending_notice.started_at is None
    assert not read_state(connector).delivered_changes
    if new_post:
        connector._record_follow_up_message("researcher", "t2", now[0], "もう買った")

    follow_up.tick()
    assert read_state(connector).pending_notice is None
    assert send.call_count == (0 if new_post else 1)
    generate.assert_called_once()


def test_crash_after_claim_never_replays_the_notice(setup_follow_up):
    queue_example(setup_follow_up)
    now, _, connector, generate, send = setup_follow_up
    send.side_effect = SystemExit
    with pytest.raises(SystemExit):
        follow_up.tick()
    assert read_state(connector).pending_notice.started_at == now[0]

    send.side_effect = None
    follow_up.tick()
    state = read_state(connector)
    assert state.pending_notice is None
    assert not state.delivered_changes
    assert state.uncertain_changes == {"vacuum": ["price-drop"]}
    assert runs.load_run_metadata("follow-up-run")["follow_up"] == {
        "connector": "my_telegram",
        "due_topics": [],
        "outcome": "delivery_unknown",
    }

    result = json.loads(generate.return_value["stdout"])
    result["topics"][0].pop("source_id")
    generate.return_value = research_result(result["topics"], result["notice"])
    now[0] += follow_up.DAY
    follow_up.tick()
    assert generate.call_count == 2
    send.assert_called_once()


@pytest.mark.parametrize("status", [429, 403, 503])
def test_plain_telegram_retries_only_confirmed_rate_limit(
    setup_follow_up, monkeypatch, status
):
    queue_example(setup_follow_up)
    now, _, connector, generate, _ = setup_follow_up
    monkeypatch.setattr(TelegramConnector, "send_message", telegram_send_message)
    history = MagicMock()
    monkeypatch.setattr(TelegramConnector, "_log_history", history)
    retry_after = 120
    failure = urllib.error.HTTPError(
        "https://example.invalid/sendMessage",
        status,
        "fixture",
        {},
        io.BytesIO(b'{"ok":false,"parameters":{"retry_after":120}}'),
    )
    post = MagicMock(
        side_effect=[failure, io.BytesIO(b'{"ok":true,"result":{"message_id":42}}')]
    )
    monkeypatch.setattr("kage.connectors.telegram.urllib.request.urlopen", post)

    follow_up.tick()
    state = read_state(connector)
    assert not state.delivered_changes
    history.assert_not_called()
    if status == 429:
        assert state.pending_notice.started_at is None
        assert state.pending_notice.next_at == now[0] + retry_after
        now[0] += retry_after - 1
        follow_up.tick()
        assert post.call_count == 1
        now[0] += 1
        follow_up.tick()
        assert post.call_count == 2
        history.assert_called_once()
        assert read_state(connector).delivered_changes == {"vacuum": ["price-drop"]}
    else:
        assert state.pending_notice is None
        assert bool(state.uncertain_changes) == (status == 503)
        now[0] += retry_after
        follow_up.tick()
        assert post.call_count == 1
    generate.assert_called_once()


def test_partial_telegram_delivery_is_never_replayed(setup_follow_up, monkeypatch):
    queue_example(setup_follow_up)
    now, _, connector, generate, _ = setup_follow_up
    result = json.loads(generate.return_value["stdout"])
    result["notice"]["message"] = "x" * 5000
    generate.return_value["stdout"] = json.dumps(result)
    monkeypatch.setattr(TelegramConnector, "send_message", telegram_send_message)
    history = MagicMock()
    monkeypatch.setattr(TelegramConnector, "_log_history", history)
    post = MagicMock(
        side_effect=[
            io.BytesIO(b'{"ok":true,"result":{"message_id":42}}'),
            urllib.error.HTTPError(
                "https://example.invalid", 429, "fixture", {}, io.BytesIO(b"{}")
            ),
        ]
    )
    monkeypatch.setattr("kage.connectors.telegram.urllib.request.urlopen", post)

    follow_up.tick()
    assert read_state(connector).pending_notice is None
    assert read_state(connector).delivered_changes == {"vacuum": ["price-drop"]}
    now[0] += 60
    follow_up.tick()
    assert post.call_count == 2
    history.assert_called_once()


def test_opt_out_and_agent_rebinding_do_not_use_old_context(setup_follow_up):
    now, config, connector, generate, _ = setup_follow_up
    connector._record_follow_up_message("researcher", "t1", now[0], "掃除機を検討")
    now[0] += follow_up.INITIAL_DELAY
    settings = config.connectors["my_telegram"]
    settings["follow_up"]["enabled"] = False
    follow_up.tick()
    settings["follow_up"]["enabled"] = True
    config.agents["other"] = AgentConfig(name="other")
    settings["agent"] = "other"
    follow_up.tick()
    generate.assert_not_called()


def test_telegram_poll_records_new_user_post_before_reply(
    setup_follow_up, monkeypatch, tmp_path
):
    now, _, connector, _, _ = setup_follow_up
    connector.state_file = tmp_path / "telegram_state.json"
    connector.history_file = tmp_path / "telegram_history.jsonl"
    timestamp = int(now[0]) - 30
    response = MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = json.dumps(
        {
            "ok": True,
            "result": [
                {
                    "update_id": 321,
                    "message": {
                        "message_id": 123,
                        "date": timestamp,
                        "chat": {"id": 123},
                        "from": {"id": 1, "is_bot": False},
                        "text": "軽い掃除機を見ている",
                    },
                }
            ],
        }
    ).encode()
    monkeypatch.setattr(
        "kage.connectors.telegram.urllib.request.urlopen", lambda *_a, **_kw: response
    )
    monkeypatch.setattr(connector, "_get_bot_identity", lambda: (None, None))
    monkeypatch.setattr(
        connector, "_post_reply", lambda _: ConnectorDelivery(posted_message_id="124")
    )
    monkeypatch.setattr("kage.config.get_global_config", follow_up.get_global_config)

    def reply(*args, **kwargs):
        state = read_state(connector)
        assert state.last_user_at == timestamp
        assert state.turns[-1].content == "軽い掃除機を見ている"
        return {"stdout": "候補Aは軽いようです", "returncode": 0}

    monkeypatch.setattr("kage.connectors.telegram.generate_logged_chat_reply", reply)
    connector.poll_and_reply()
    assert read_state(connector).turns[-1].reply == "候補Aは軽いようです"


def test_cron_invokes_follow_up_after_connector_poll(monkeypatch, tmp_path):
    from kage import scheduler

    order = []
    monkeypatch.setattr("kage.config.KAGE_GLOBAL_DIR", tmp_path / "global")
    monkeypatch.setattr(scheduler, "get_global_config", lambda **_: GlobalConfig())
    monkeypatch.setattr(
        "kage.connectors.runner.run_connectors", lambda project: order.append(("poll", project))
    )
    monkeypatch.setattr(
        "kage.connectors.realtime_manager.manage_realtime_processes", lambda _: None
    )
    monkeypatch.setattr("kage.quest.tick", lambda **_: None)
    monkeypatch.setattr(follow_up, "tick", lambda project: order.append(("follow_up", project)))

    scheduler.run_scheduled_tasks(tmp_path)

    assert order == [("poll", tmp_path), ("follow_up", tmp_path)]


def test_follow_up_provider_cannot_bypass_scheduler_delivery(tmp_path, monkeypatch):
    import sqlite3
    import typer
    from kage import agent

    db_path = tmp_path / "kage.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE executions (id TEXT, agent_name TEXT, execution_kind TEXT)"
        )
        conn.execute(
            "INSERT INTO executions VALUES ('run-1', 'researcher', 'follow_up')"
        )
    monkeypatch.setattr(agent, "KAGE_DB_PATH", db_path)
    monkeypatch.setenv("KAGE_RUN_ID", "run-1")
    config = GlobalConfig(connectors={"my_telegram": {"agent": "researcher"}})

    with pytest.raises(typer.Exit):
        agent.assert_connector_command_allowed(config, "my_telegram")
