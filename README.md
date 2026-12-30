# rec_radiko_pg — radiko 録音サービス

radiko の番組を予約・録音する常駐サービスです。番組表の取得、ルールによる予約、録音、履歴の管理をサービスが行い、次の方法で操作できます。

- **Web UI**: ブラウザ（スマホ可）から番組表を見て予約する
- **MCP サーバー**: AI エージェントから番組の検索・予約・履歴の確認をする
- **AI 用 skill**: AI エージェント向けの操作手順書（[skills/rec-radiko/SKILL.md](skills/rec-radiko/SKILL.md)）

録音はタイムフリーで行い、[rec_radiko_ts](https://github.com/uru2/rec_radiko_ts) を呼び出します。リアルタイム録音には対応していません。

cron と `radio.yaml` で動かす従来のスクリプト（`rec_radiko_pg.py`、以下「現行版」）も残しており、これまでどおり使えます。→ [現行版](#現行版cron--radioyaml)

## できること

| 機能 | 内容 |
|---|---|
| 番組表 | お気に入り局の番組表、番組名・出演者での全局検索、番組詳細からの予約 |
| 予約 | 「この回だけ」と「毎回（ルール）」。予約予定の確認、取り消し、取り消しの戻し |
| ルール | 番組名・出演者・説明文・局・曜日・時間帯の条件を AND / OR / NOT と正規表現で組み合わせる |
| dry-run | ルールの追加・変更・削除を確定する前に、一致する放送、保存先、予約への影響を表示する |
| 録音 | 続いた枠を1ファイルに連結。タグとアートワークを設定。失敗したら聴取期限まで再試行 |
| おすすめ | 録音履歴をもとに、よく録る出演者の番組や新番組を根拠つきで提案する |
| 録音履歴 | 成否と失敗理由、ブラウザでの再生、再録音、録音ファイルの削除 |
| 集約 | 別の局・時間帯で録った同じ内容の録音を音声で判定し、1つにまとめる（手動も可） |
| 残す範囲 | ルールに「開始◯分〜終了◯分」を指定すると、録音後にその範囲だけを切り出して保存する |
| トリム | 録音履歴から、聞きながら前後の位置を決めて切り出す。切り出した録音は、切り出す前の録音（オリジナル）を基準に微調整できる |
| 連結 | 選んだ録音を開始時刻順につないで1ファイルにする |
| 通知 | 録音の成功・失敗、番組表の取得エラーをメールまたは Slack に送る |

集約・連結・切り出しで不要になった元のファイルは重複置き場へ移し、既定で30日後に削除します。それまでは録音履歴から取り消せます。

## 必要なもの

- Python 3.12 以上と [uv](https://docs.astral.sh/uv/)
- [rec_radiko_ts](https://github.com/uru2/rec_radiko_ts)（`rec_radiko_ts.sh` に実行権限を付けておく）
- ffmpeg（`ffprobe` を含む）
- curl と xmllint（rec_radiko_ts が使う。xmllint は Debian / Ubuntu では `libxml2-utils` パッケージ）

エリア外の局を録音するには、radiko プレミアム（エリアフリー）のアカウントが必要です。

## 起動と配置

### 1. インストールと設定

```bash
git clone https://github.com/uru2/rec_radiko_ts.git
git clone https://github.com/bugcity/rec_radiko_pg.git
cd rec_radiko_pg
uv sync --group service
cp service.sample.yaml service.yaml
```

サービス用の依存は `service` グループにあり、`uv sync` だけでは入りません。

`service.yaml` を編集します。相対パスは `service.yaml` の置き場所を基準に解決します。全項目の説明は [service.sample.yaml](service.sample.yaml) にあります。主な項目:

| 項目 | 内容 | サンプルの値 |
|---|---|---|
| `storage_dir` | 録音ファイルの保存先 | `./storage` |
| `rec_radiko_ts_sh` | `rec_radiko_ts.sh` のパス | `../rec_radiko_ts/rec_radiko_ts.sh` |
| `db_path` | 状態を保存する SQLite のファイル | `./service_data/service.db` |
| `favorites` | 番組表に既定で表示する局（Web UI でも変更可） | `[LFR, TBS, QRR]` |
| `recommend_exclude_words` | おすすめの根拠に数えない語（Web UI でも変更可） | `[]` |
| `station_priority` | 同じ放送が複数局にあるときの優先順（Web UI でも変更可） | `[LFR, TBS, QRR, FMT, FMJ]` |
| `notify` | 通知の方法と送る条件（Web UI でも変更可） | `method: none` |
| `server.port` | Web UI / API のポート | `8765` |
| `server.api_token` | 設定すると API にトークンが必要になる | 空（認証なし） |

認証情報は環境変数でも渡せます。両方にあれば環境変数が優先されます。

| 環境変数 | 内容 |
|---|---|
| `RADIKO_EMAIL` / `RADIKO_PW` | radiko プレミアムのアカウント |
| `SMTP_PASSWORD` | メール通知の SMTP パスワード |
| `SLACK_WEBHOOK_URL` | Slack 通知の webhook URL |
| `API_TOKEN` | `server.api_token` と同じ |

`service.yaml` は `.gitignore` 済みです。認証情報をコミットしないでください。

### 2. 起動

```bash
uv run python -m radiko_service -c service.yaml fetch   # 局一覧と番組表を取得
uv run python -m radiko_service -c service.yaml serve   # スケジューラと Web UI / API を起動
```

ブラウザで `http://<host>:8765/` を開きます。

`serve` のほかに `upcoming`（予約予定）、`health`（健全性）などのコマンドがあります。→ [SERVICE.md](docs/SERVICE.md#セットアップ)

### 3. systemd で常駐させる

ユニットの例は [deploy/rec-radiko-service.service](deploy/rec-radiko-service.service) です。`/opt/rec_radiko_pg` に置き、ユーザー `radiko` で動かす想定なので、環境に合わせて `User` とパスを書き換えてください。このユーザーには、`storage_dir` と `service_data/` への書き込み権限が必要です。

```bash
sudo cp deploy/rec-radiko-service.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rec-radiko-service
```

認証情報を環境変数で渡す場合は、`/etc/rec-radiko/env` に `RADIKO_EMAIL=...` の形で1行ずつ書きます。

### 公開範囲は LAN 内のみ

LAN 内での利用を前提にしています。インターネットへ公開しないでください。

`server.allow_networks` にない送信元からの接続は拒否します（既定はプライベートアドレスとループバックだけを許可）。`server.api_token` が空なら、LAN 内の誰でも操作できます。

## MCP サーバーと skill

MCP サーバーは stdio で動き、サービスの HTTP API を呼び出します。AI エージェントを動かすマシンにもこのリポジトリを置いて `uv sync --group service` を実行し、エージェントの MCP 設定に追加します。

```json
{
  "mcpServers": {
    "rec-radiko": {
      "command": "/opt/rec_radiko_pg/.venv/bin/python",
      "args": ["-m", "radiko_service.mcp_server"],
      "cwd": "/opt/rec_radiko_pg",
      "env": { "RADIKO_SERVICE_URL": "http://<host>:8765" }
    }
  }
}
```

`server.api_token` を設定しているときは、`env` に `API_TOKEN` も加えます。

| ツール | 内容 |
|---|---|
| `search_programs` | 番組表を検索する |
| `dry_run_rule` | ルールの追加・変更・削除の結果を、確定前に確認する |
| `list_rules` | ルールの一覧 |
| `add_rule` | ルールを追加する |
| `update_rule` | ルールを変更する |
| `remove_rule` | ルールを削除する |
| `reserve_once` | この回だけ予約する |
| `list_upcoming` | 予約予定の一覧 |
| `cancel_reservation` | 予約を取り消す |
| `recording_history` | 録音履歴（失敗理由を含む） |
| `recommendations` | 録音履歴からのおすすめ |

再生・再録音・集約・連結・ファイルの削除は Web UI で行います。

[skills/rec-radiko/SKILL.md](skills/rec-radiko/SKILL.md) は、検索 → dry-run の提示 → 確定 → 予約予定の報告、という手順をまとめたものです。お使いのエージェントの skill として読み込ませてください。

## 現行版からの移行

`radio.yaml` のルールをサービスに取り込めます。移行中は現行版と並行して動かし、結果を比べてから切り替えます。並行運用中は、サービスの `storage_dir` を現行版と別の場所にしてください。

1. `radio.yaml` の変換結果を確認する（何も書き込まない）。先頭に出る `key_strip_regex` と `title_replace` を `service.yaml` に写し、サービスを再起動する。

    ```bash
    uv run python -m radiko_service.migrate convert radio.yaml
    ```

1. 取り込み結果を dry-run で確認し、問題がなければ `--apply` を付けて追加する。

    ```bash
    uv run python -m radiko_service.migrate import radio.yaml --url http://<host>:8765
    uv run python -m radiko_service.migrate import radio.yaml --url http://<host>:8765 --apply
    ```

1. 現行版とサービスの予約予定を比べる。

    ```bash
    uv run python -m radiko_service.migrate compare radio.yaml --url http://<host>:8765 --days 7
    ```

1. 録音結果を比べる。

    ```bash
    uv run python -m radiko_service.migrate compare-files <現行版の保存先> <サービスの保存先> --since YYYYMMDD
    ```

1. 差が説明できるものだけになったら、現行版の cron を止める。

`--url` を省くと `http://127.0.0.1:8765` に接続します。`server.api_token` を設定しているときは、`import` と `compare` に `--token <token>` を付けます。

`radio.yaml` の `artist` は移行されず、放送ごとの出演者がタグに入ります。そのほかの違いと取り込みのやり直し（`--redo`）は [SERVICE.md の「移行と並行運用」](docs/SERVICE.md#移行と並行運用) を参照してください。

## 現行版（cron + radio.yaml）

`radio.yaml` に書いた番組を、`rec_radiko_pg.py` の実行時にまとめて録音する版です。サービスとは独立して動きます。

```bash
uv sync
cp config.sample.yaml config.yaml
cp radio.sample.yaml radio.yaml
cp logger.sample.yaml logger.yaml
# config.yaml と radio.yaml を編集してから
uv run python rec_radiko_pg.py                   # 録音する
uv run python rec_radiko_pg.py --list-upcoming   # 録音予定を表示する
```

`config.yaml` / `radio.yaml` の設定項目とオプションの説明は [docs/CURRENT.md](docs/CURRENT.md) にあります。

## ドキュメント

- [docs/SERVICE.md](docs/SERVICE.md) — サービスの詳しい使い方と動作
- [docs/CURRENT.md](docs/CURRENT.md) — 現行版の使い方と設定項目
- [docs/PLAN.md](docs/PLAN.md) — 発展版の計画と決定事項
- [docs/REPORT.md](docs/REPORT.md) — 実装の経過
- [docs/QUESTIONS.md](docs/QUESTIONS.md) — 判断に迷った点と決定の記録

## ライセンス

このプロジェクトは [MIT ライセンス](LICENSE)のもとで公開されています。
