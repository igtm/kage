# Linux で agent を分離して運用する

kage は agent ごとに専用の Linux ユーザーと rootless Podman コンテナを使えます。コンテナは常駐し、OS cron が毎分 `kage isolation tick <profile>` を起動します。通常返信、リアルタイムリスナー、タスク、dispatch、自発調査がすべて同じコンテナ内で動きます。

```text
OS cron
  ├─ 専用 UID A → rootless Podman A → kage / AI / DB / 認証 A
  └─ 専用 UID B → rootless Podman B → kage / AI / DB / 認証 B
```

## ホストの準備

1. Linux に Podman 5.4 以降、systemd と cgroup v2、コンテナ用の init（例 `catatonit`）、rootless 実行に必要な UID・GID マッピングを準備します。cgroup v2 では CPU・メモリ・プロセス数のコントローラーが必要です。外部接続には `slirp4netns` も必要です。agent ごとに権限を絞った OS ユーザーを作成し、`sudo` や共有の管理グループへのアクセスを付与しません。
2. 各ユーザーの HOME とその直下の `kage-data` を、そのユーザーが所有するモード `0700` のディレクトリにします。ログアウト後にも cron から起動できるよう、管理者が `loginctl enable-linger <user>` でユーザーマネージャーを有効にします。ホストの kage CLI は各ユーザーから使えるパスにインストールします。
3. [Containerfile.isolated](../Containerfile.isolated) をベースに、必要な AI プロバイダーの CLI やスキルの実行環境を追加したイメージを用意します。イメージは `/usr/local/bin/kage` と `/usr/bin/sleep` を含む必要があります。各ユーザーの rootless Podman ストレージにイメージを読み込んでください。たとえば、対象ユーザーが読めるソースツリーから `podman build -f Containerfile.isolated -t localhost/kage-agent:local-v1 .` でベースを作れます。認証情報はイメージに入れず、各ユーザーの `kage-data` に個別に配置します。
4. 管理者が `/etc/kage/isolation/research.toml` を作成します。ファイルと親ディレクトリは root 所有とし、グループや他ユーザーの書き込み権限を外してください。

```toml
user = "kage-research"
image = "localhost/kage-agent:local-v1"
network = "none"
cpus = 1
memory_mb = 1024
pids_limit = 128
# workspace = "/srv/kage/workspaces/research"
```

同じ Linux ユーザーに複数のプロファイルを割り当てると、2つ目は既存のコンテナと設定が一致せず起動を拒否します。イメージタグを差し替えるときは、既存コンテナを停止・削除して新しいタグで作り直してください。

## agent の移行と cron

コンテナ内では `kage-data` が `/home/kage` になります。その中に対象 agent のプロジェクト、専用の `.kage/config.toml`、認証情報を置きます。設定のプロジェクトパスはコンテナ内のパスで登録します。既存の複数 agent の設定や共有 DB、履歴を丸ごと移すと、移行先から他 agent のデータも読めます。必要なデータだけを配置してください。

既存のホスト側ワークスペースを使う場合は、隔離プロファイルの `workspace` にそのディレクトリの絶対パスを設定します。指定したディレクトリがコンテナの `/workspace` に読み書き可能で追加され、ホストとコンテナで同じファイルを編集します。専用 Linux ユーザーに、親ディレクトリを通過する権限とワークスペースを読み書きする権限を付与してください。シンボリックリンクを経由するパスは使えません。

コネクターの `working_dir` や agent の `default_working_dir` を `/workspace` に設定します。タスクで使う場合は、コンテナ内でそのパスをプロジェクトとして登録します。`workspace` を追加・変更するときは、編集する前に cron とコンテナを停止し、以下の更新手順でコンテナを作り直してください。ホスト側で同じ絶対パスに別のディレクトリを置き直した場合も、再作成が必要です。

専用ユーザーで動作を確認し、切り替えるコネクターを旧インスタンスで停止してから、専用ユーザーの crontab に毎分の実行を登録します。同じボットを旧・新インスタンスの両方で受信しないようにします。

```sh
kage isolation start research
kage isolation exec research -- doctor
kage isolation exec research -- project list
kage isolation status research
```

```cron
* * * * * /usr/local/bin/kage isolation tick research
```

イメージやプロファイルの更新時は、まず cron を止めてからコンテナを停止し、専用ユーザーで確認した上で `podman rm kage-isolated` を実行します。永続データは `kage-data` にあります。コンテナが停止していても cron が有効なら次の tick で起動します。

## 分離の範囲

- 永続マウントは専用の `kage-data` と、管理者が任意で指定するワークスペースです。ワークスペースには公開したいプロジェクトのディレクトリを指定してください。同じワークスペースを複数の agent に指定すると、ファイルを共有します。イメージは読み取り専用で、各コンテナはホストの Linux カーネルを共有します。
- `network = "none"` では、ホスト外への通信を必要とする Telegram、Discord、クラウド AI は使えません。`network = "outbound"` はポートを公開せず、slirp4netns のホストループバック接続を無効にします。LAN やホストの非ループバックアドレスへの通信も制限したい場合は、ホスト側で専用 UID ごとに送信先を制限します。
- 同じ外部サービスの認証を複数 agent に渡した場合、そのサービス上では同じ権限を共有します。ディスク使用量を分けたい場合は、ホスト側で専用ディレクトリにクォータを設定します。
- Linux 以外や Podman がない環境では、`kage isolation` はエラーになります。既存の kage 実行方式は引き続き選べます。
