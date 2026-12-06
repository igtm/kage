# Linux のプロジェクトコンテナ

Linux では、プロジェクトを専用ユーザーの rootless Podman コンテナで実行できます。

```text
ホストの cron（プロジェクトごとに毎分 1 行）
  └─ kage cron run-in-container /path/to/project
       ├─ .kage/config.toml の [container] を読む
       └─ プロジェクトのコンテナを起動または再利用
            └─ kage cron run /workspace
                 ├─ タスク、quest、ポーリング、follow-up
                 └─ リアルタイムリスナーをコンテナ内で起動・維持
```

## 準備

agent 間の OS 権限を分けるには、agent ごとに専用の非 root Linux ユーザーを用意します。各ユーザーに非公開の HOME、Podman の UID/GID マッピング、systemd ユーザーセッション（ログアウト後も cron から起動するなら linger）、cgroup v2 が必要です。以降は対象の専用ユーザーで実行します。

プロジェクトのルートに `Dockerfile` を置き、`.kage/config.toml` に設定します。

```toml
default_agent = "research"

[container]
build = "."
network = "outbound"
volumes = ["./assets:/assets:ro", "cache:/cache"]
ports = ["127.0.0.1:8080:8080"]

[agents.research]
working_dir = "/workspace"

[connectors.research_telegram]
type = "telegram"
agent = "research"
realtime = true
```

| 設定 | 動作 |
| --- | --- |
| `build = "."` | プロジェクトルートをビルドコンテキストにする。既定のファイル名は `Dockerfile`、無ければ `Containerfile` |
| `[container.build]` | `context = "."` からの相対パスで `file = "Dockerfile"` を指定できる。コンテキストはプロジェクトからの相対パス |
| `image = "docker.io/example/kage-runtime:1.0"` | 用意済みのイメージを使う。`build` といずれか一方を指定し、イメージは専用ユーザーの Podman で事前に pull する |
| `network` | 既定は `none`。`outbound` で外部 API やコネクターに接続できる |
| `volumes` | `source:target[:ro\|rw]`。`./` で始まるプロジェクト内のバインド、またはプロジェクト専用の名前付きボリューム。既定は `rw` |
| `ports` | `[host:]host-port:container-port[/tcp\|udp]`。`outbound` が必要。ホストアドレス省略時は `127.0.0.1` |
| `memory_mb`, `cpus`, `pids_limit` | 既定は順に 1024、1、128 |

元のプロジェクトを読み書き可能な `/workspace` にマウントします。永続 HOME の `/home/kage` は専用ユーザーの `~/kage-data/<project-id>/` です。DB、履歴、プロバイダー認証、ユーザー設定はそこに保存できます。プロジェクトの設定にはコネクター名と動作を置き、同名の認証設定は永続 HOME の `.kage/config.toml` に置けます。追加ボリュームには `/workspace`、`/home/kage`、システムディレクトリと重なるマウント先を指定できません。

イメージには `/usr/local/bin/kage`、`/usr/bin/sleep`、使用するプロバイダー CLI を入れます。同梱の [Dockerfile の例](../Containerfile.isolated) は kage 本体のビルド手順を示します。

## 起動と更新

プロジェクトのルートで実行します。

```sh
kage container build .           # build を選んだ場合
kage container exec . -- onboard
kage container exec . -- doctor
kage cron run-in-container .
kage cron install . --container
kage cron status .
```

新しいイメージやマウント設定を反映する場合は `kage cron stop .`、`kage container stop .`、`kage container remove .` の順で実行し、必要に応じてイメージを用意してから `kage cron start .` で再開します。コンテナの削除後も永続 HOME と名前付きボリュームは残ります。cron 経由でイメージのビルドや pull は行いません。

0.17 から cron の実行行ごとにプロジェクトディレクトリを指定します。更新時は古い crontab の行や launchd ジョブを外し、使うプロジェクトごとに登録してください。コンテナを使わないプロジェクトは `kage cron install .` で登録できます。
