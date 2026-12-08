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

## モデルと実装の対応

比較元は v0.17.2。`Outbox.tla` は通知の永続化、事実の重複判定、Telegram の新着投稿の保存順序を表す。以下の関数を変えたらモデルとテストを再照合する。

| モデル | 実装 |
|---|---|
| `StartResearch`、`Queue` | `follow_up.tick` は cron のファイルロックを取り、`_research` がメモと送信待ちの通知を revision の照合と同じトランザクションで保存する。`_prepare_notice` が、別のキーや話題名でも同じ正規化済みの事実を照合する。 |
| `NewPost`、`Cancel`、`Claim` | Telegram の `record_user_message` と `_deliver_pending` が、会話単位で同じファイルロックを使う。SQLite に保存済みの投稿があれば `_deliver_pending_in_order` は古い通知を取り消す。送信処理中は同じ会話の投稿の保存を待たせる。 |
| `RestartBeforeClaim`、`UncertainOrInterrupted` | 未着手の通知は次の cron に引き継がれる。着手済みで結果が残っていない通知は受理された可能性があるため、同じ通知キーと事実を再送しない。 |
| `RateLimitedAndDueAgain`、`PermanentlyRejected`、`Accepted` | `TelegramConnector.send_message` は通知全体を未受理と判断できるときだけ拒否を返す。レート制限は待ち時間を保存して再開し、恒久的拒否は終了する。受理や部分配信は同じ通知キーと事実を記録する。 |

## 確認する条件

- `OneSendPerKey` は同じ正規化済みの通知キーで二重送信しないことを検査する。
- `OneSendPerFactualChange` は同じ構造化された事実に複数の通知キーが付いても二重送信しないことを検査する。
- `FreshAtClaim` と `FreshAtDelivery` は SQLite に保存済みの投稿があれば、古い通知を着手から受理確認まで進めないことを検査する。
- `NoFactOrOrder.cfg` では事実の照合および受信記録と送信の直列化を外し、`OneSendPerFactualChange` と `FreshAtDelivery` の反例が出ることを確認する。`NoGenerationCheck.cfg` では `FreshAtClaim` の反例を確認する。

モデルの範囲は共有 DB と同じファイルロックを使う cron と Telegram リスナー、1つの通知先、同じ事実を指す2つのキー、1件の新着投稿、最大2回の受理。投稿が Telegram 側に到着してから kage が受信して保存するまでの遅延、応答が不明な送信の実際の受理時刻、分割配信、別 DB、外部ソースの正しさは対象外。事実を表す項目自体が異なる場合の意味の同一性は仮定しない。旧DBの期限を含む6時間の起動条件と再試行の待機は Python テストで確認する。構造化できない場合の同一文面による重複防止、価格・通貨の正規化、相異なる価格の通知、再起動や送信中の別会話への非干渉は Python テストで確認する。
