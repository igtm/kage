---
name: verify-follow-up
description: Telegram の自発調査で通知の重複・欠落・古い会話に基づく送信を TLA+ で検証する。follow-up の cron、SQLite の更新、通知キー、送信と再試行の順序を変更するときに使う。
---

# Telegram の follow-up を検証する

プロジェクトルートで TLC 1.7.4 を実行する。

```sh
tlc -workers 1 -continue -metadir "$(mktemp -d)" -config skills/verify-follow-up/Outbox.cfg skills/verify-follow-up/Outbox.tla
```

`/statechart` で結果と最短の反例を確認する。使い方はインストール済みのスキルに従う。

## 現行モデルと対応する実装

比較元は `6381d4ce82881b4b38e0df55dae2ce1442f39402`（v0.17.1）。`Outbox.tla` はその後の送信待ち永続化をモデル化する。以下の関数を変更するときはモデルとテストも再照合する。

| モデル | 実装 |
|---|---|
| `StartResearch`、`Queue` | `follow_up.tick` はファイルロックで直列化する。`_research` はメモと送信待ちの通知を、revision を照合して同じ SQLite トランザクションで保存する。 |
| `NewPost`、`Cancel`、`Claim` | `record_user_message` が新着投稿で会話の世代を進める。`_deliver_pending` は SQLite のトランザクション内で世代を比較し、送信直前に claim を永続化する。 |
| `RestartBeforeClaim`、`UncertainOrInterrupted` | 未着手の通知は次の cron に引き継がれる。着手済みで結果が残っていない通知は受理された可能性があり、同じキーを再送しない。 |
| `RateLimitedAndDueAgain`、`PermanentlyRejected`、`Accepted` | `TelegramConnector.send_message` は通知全体を未受理と判断できるときだけ拒否を返す。`_deliver_pending` は送信制限なら待ち時間を保存し、恒久的拒否なら終了する。受理や部分配信は送信済みキーを記録する。 |

同じ正規化済みキーの二重送信を防ぐ `OneSendPerKey` と、着手時点で会話が新しい `FreshAtClaim` を検査する。`NoGenerationCheck.cfg` では `FreshAtClaim` が破れることを確認する。`OneSendPerFactualChange` は、同じ事実に異なるキーが付くと現在も破れる。比較元のモデルは `FollowUp.tla` と `FollowUp.cfg` に残している。

範囲は共有 DB と同じロックを使う cron、1つの通知先、1つの話題、1件の新着投稿、2つのキー、最大2回の受理。送信直前の claim 以降にも新着投稿は起き得る。タイミングは期限到達に抽象化し、Telegram の分割配信、別 DB や別ホスト、設定の変更、LLM の判断精度は対象外。再起動と Telegram の応答区分は `tests/test_follow_up.py` で検証する。
