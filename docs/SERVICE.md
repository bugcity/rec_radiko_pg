# 発展版（常駐サービス）の使い方

現行版（cron + `rec_radiko_pg.py` + `radio.yaml`）とは別系統。現行版はそのまま動く。
計画と決定事項は `docs/PLAN.md`、実装の経過は `docs/REPORT.md`。

## 構成

- `radiko_service/` コアサービス（番組表取得・ルール・予約・録音・履歴・通知）と HTTP API、Web UI（`web/`）
- `radiko_service/mcp_server.py` MCP サーバー（HTTP API のクライアント）
- `skills/rec-radiko/SKILL.md` AI エージェント向けの手順書
- `radiko_service/migrate.py` 現行 radio.yaml の取り込みと並行運用の比較
- 状態はすべて SQLite（`db_path`）。Web UI と MCP は状態を持たない。
- 番組表は番組表サービスレイヤー（`radiko_service/programs.py` の `ProgramStore`）が取得・保持・キャッシュする。予約生成・dry-run・検索・番組表表示はここから読む。
  - ルールの条件は SQL（正規化済みの索引列 `n_<フィールド>`）で候補を絞り、一致の判定は Python（`conditions.evaluate`）で行う。正規表現の葉は SQL にしない（絞った後に Python で判定する）。
  - 番組はメモリにキャッシュし、番組表の版（`meta.programs_version`）が変わったときだけ読み直す。CLI の `fetch` で別プロセスが書いても気付く。
  - 索引列は置換設定（`title_replace`）と正規化の規則から作る。変えたら起動時に作り直す。

## セットアップ

```bash
uv sync --group service
cp service.sample.yaml service.yaml   # .gitignore 済み
# service.yaml を編集（storage_dir, rec_radiko_ts_sh, favorites, notify など）
uv run python -m radiko_service -c service.yaml fetch      # 局一覧と番組表を取得
uv run python -m radiko_service -c service.yaml serve      # スケジューラ + Web UI / API
```

Web UI: `http://<LXC のアドレス>:8765/`。LAN 内（`server.allow_networks`）以外からの接続は拒否する。
外からの経路は利用者が用意する（このサービスは LAN 外への公開を前提にしない）。
`server.api_token` を設定すると API にトークンが必要になる（UI は初回に入力を求める）。
トークンは `Authorization: Bearer <token>` で渡す。ヘッダーを付けられないもの（ブラウザの音声プレーヤー）は `?token=<token>` でも渡せる。

認証情報は環境変数で渡せる: `RADIKO_EMAIL` `RADIKO_PW` `SMTP_PASSWORD` `SLACK_WEBHOOK_URL` `API_TOKEN`。
systemd で常駐させる例は `deploy/rec-radiko-service.service`（認証情報は `EnvironmentFile` に置く）。

CLI:

| コマンド | 内容 |
|---|---|
| `serve` | 常駐（スケジューラ + Web UI / API） |
| `fetch` | 番組表を取得して予約を作り直す |
| `upcoming --days 7` | 予約予定 |
| `run-due` | 実行時刻を過ぎた録音を実行 |
| `health` | 健全性 |
| `dedupe` | まだ比べていない録音を内容で比べて集約する（既存の録音に後から適用する） |

## MCP

```json
{
  "mcpServers": {
    "rec-radiko": {
      "command": "/opt/rec_radiko_pg/.venv/bin/python",
      "args": ["-m", "radiko_service.mcp_server"],
      "cwd": "/opt/rec_radiko_pg",
      "env": { "RADIKO_SERVICE_URL": "http://<LXC のアドレス>:8765" }
    }
  }
}
```

`api_token` を設定しているなら `env` に `API_TOKEN` を足す。手順は `skills/rec-radiko/SKILL.md`。

## お気に入り局

- 番組表の既定表示（局を指定しないで開いたとき・「お気に入りに戻す」）の局と列の順。
- 設定画面（`#/settings`）の「お気に入り局」で、全局から検索して追加・削除し、↑↓ で並べ替えて保存する。番組表の「お気に入りを編集」からも開ける。
- 局の指定はどこも検索付き選択（局コードを覚えていなくてよい）: 検索欄に局名・局コード・地域（「関東」など）・都道府県（「大阪」など）を入れると候補が絞られ、クリックか ↑↓ と Enter で選ぶ。全角半角・大文字小文字・空白や記号（AIR-G と airg など）の違いは区別しない。空白で区切るとすべての語に一致する局（「大阪 FM」）。選んだ局は「局名（コード）」で表示する。
  - 使っている場所: お気に入り局、ルールの優先局（上から順に優先。↑↓ で並べ替え）、ルール条件の「局」（演算子が正規表現以外のとき。正規表現のときは従来どおり文字で入れる）。
  - 局一覧にない局コード（以前の設定値など）はそのまま残して「局一覧にない局／値」と表示する。保存形式（局コードのリスト・条件の値）は従来と同じ。
- 保存した値はサービスの DB に保持し、再起動後も保持する。保存していなければ `service.yaml` の `favorites` を使う（`service.yaml` は書き換えない）。「service.yaml の値に戻す」で保存を消せる。
- API: `GET/PUT/DELETE /api/settings/favorites`（PUT の body は `{"favorites": ["LFR", ...]}`。局一覧にある局だけ、重複なし、空でもよい）。

## 録音の流れ

- 予約は放送（局・開始・終了）ごと。連続する枠（10 分以内、同じ採用ルール・局・連結キー）は1ファイルに連結する。
  連結するのは同じ状態の枠どうし（予約中の枠と取消の枠は連結しない）。一部の枠だけ取り消すと、残りの予約中の枠が録音され、予約予定でも取消の枠と予約中の枠は別の行に出る（「取り消す / 戻す」はその行の枠だけに効く）。
- 取り消した予約は「この回だけ録音」または予約予定の「戻す」で予約中に戻る。ルールが選ぶ放送ならそのルールで、選ばない放送なら「この回だけ」の写しで録音する。
- 録音は放送終了の `start_delay_minutes` 分後にタイムフリーで行う（リアルタイム録音はしない）。
- 失敗したら `retry_intervals_minutes` の間隔で再試行し、聴取期限（開始 + `timefree_days` − `deadline_margin_minutes`）を過ぎたら失敗として通知し、履歴に理由を残す。
- 既存の録音ファイルは上書きしない（同名なら `_{局}_{開始}` を付ける）。
- タグの artist は放送ごとの出演者（radiko の出演者欄）。ルールでは設定しない（ゲストが変わるため）。album / title / filename / storage_dir はルールのテンプレートで決める。
- 録音履歴には設定したタグ（artist / album / title）と保存先を記録する。
- 「この回だけ録音」の保存先とタグ（storage_dir / filename / album / title）は設定画面で決める（`GET/PUT/DELETE /api/settings/once`、保存せずに例を見る `POST /api/settings/once/preview`）。
  サービスに保存し、再起動後も保持する。空の項目は既定値（ルールで省略したときと同じ）。artist はルールと同じく放送ごとの出演者。
  予約したときの設定を予約の写しに記録するので、設定を変えても既に予約した回は変わらない。MCP の `reserve_once` で template を渡すと、渡した項目だけ設定より優先する。
- 録音履歴の画面は新しい順に直近10件を表示する。件数は 10 / 50 / 100 / 200 件から選べる（成功・失敗の絞り込みと併用できる。選んだ件数は URL の `#/history?limit=N` に残る）。
- 再生: 録音履歴の「再生」でブラウザの音声プレーヤーで聞ける（シークできる）。ファイルは `GET /api/history/{id}/audio`（Range 対応）。
  重複として移した録音は移した先（重複置き場）のファイルを再生する（「再生（重複置き場のファイル）」）。集約を取り消せば元の場所のファイル。
  再生できないもの（失敗した録音、削除済みの重複、ファイルが見つからない）は理由を出す。履歴の `audio`（`available` / `path` / `reason`）が今のファイルの場所。
- 録音ファイルの削除: 録音履歴の「録音ファイルを削除」（重複として移した録音は「重複ファイルを削除」）で、確認のうえ今のファイル（`audio.path`）を削除する
  （`POST /api/history/{id}/delete-file`）。履歴は消さず、削除の時刻・きっかけ・削除したファイル（`deleted`: `at` / `by`（`user` か `quarantine_days`）/ `path`）を残し、
  録音履歴に「録音ファイルを削除済み」と表示する。削除したファイルは戻せない。残した録音を削除しても、それに集約した重複のファイルは重複置き場に残る。
- 内容による集約（`dedupe`）: 同じ放送回が別の局・別の時間帯で放送される（時差ネット）と予約・録音は別々になる。
  録音に成功するたびに、放送開始が `window_days` 以内の別の局の同じ番組（同じルール、または連結キーが同じ番組名）の録音と、
  先頭 `compare_seconds` 秒の音声指紋（`radiko_service/fingerprint.py`。局ごとの開始のずれは ±`max_offset_seconds` 秒探す）で比べる。
  同じと判定したら、局の順位（ルールの優先局 → `station_priority`）→ 長い方 → 先の録音 で1つを残し、もう片方は削除せず
  `quarantine_dir` へ移す。移したファイルは `quarantine_days` 日後に削除する。それまでは録音履歴の「集約を取り消す」で元に戻せる。
  保存期間を待たずに消すなら録音履歴の「重複ファイルを削除」（録音ファイルの削除と同じ。`POST /api/history/{id}/delete-file`）。
  削除した録音は履歴に「録音ファイルを削除済み」と削除の時刻・きっかけ（`deleted.at` / `deleted.by`: `user` か `quarantine_days`）が残り、以後は集約を取り消せない。
  （以前の形式の `dedupe.deleted_at` / `deleted_by` は起動時に `deleted` へ移す。）
  判定根拠（ビット誤り率、一致ブロック率、ずれ、長さ、しきい値）と集約先・元の場所・移した先は録音履歴に残る。
  迷う値・比べられないもの（復号できない、長さが分からない、長さの差が大きい）は同じとしない。`action: report` なら判定を残すだけで移さない。
- 手動の集約: 録音履歴で録音を2件以上選び「選んだ録音を同じ内容として集約」で、1件を残しほかを重複として扱う
  （`POST /api/history/merge` `{"ids": [...], "keep": id}`。`keep` を省くと自動の集約と同じ順位で決める）。
  指紋で別と判定したもの・同じ局のもの・集約を取り消したものも指定できる。移す・記録・取り消し・削除は自動の集約と同じ
  （根拠は `evidence.method: manual`）。
  集約済みの録音（重複ファイルを削除済みのものも）も選べる。選ぶと、それを集約した先（残した録音）のまとまりとして扱い、
  まとまりごと集約する（まとまりの中の録音はすべて残した方へ付け替える）。`keep` に集約済みの録音を指定すると、その集約先を残す。
  選んだ録音がすべて同じまとまりなら集約しない。
- 再録音: タイムフリーの聴取期限（開始 + `timefree_days` − `deadline_margin_minutes`）内なら、録音履歴の「再録音」で
  その放送（連結した枠すべて）を録り直す（`POST /api/history/{id}/rerecord`）。予約を予約中に戻すだけで、録音・再試行・
  締め切り・通知・集約は通常の予約と同じ。一致するルールがあればそのルールで、なければ前回の保存先・タグの写しで録る
  （「この回だけ」と同じ仕組み）。前の録音（ファイル・履歴）は残す。保存先に同名のファイルがあれば別の名前で保存する。
  新しい履歴の `previous_id` は同じ放送の前回の履歴。
- 予約予定・番組詳細・録音履歴のルール名は、ルールの今の名前を出す（ルールを変更して変更前の設定で残した予約も、元のルールが残っていれば今の名前）。

## 移行と並行運用

1. 共通設定を確認する: `uv run python -m radiko_service.migrate convert radio.yaml`
   先頭に出る `key_strip_regex` と `title_replace` を service.yaml に写す。
2. 並行運用中は **storage_dir を現行版と別にする**（同じにすると同名ファイルに局と時刻が付いた別ファイルができる）。
3. dry-run で取り込み内容を見る: `uv run python -m radiko_service.migrate import radio.yaml --url http://<LXC>:8765`
   追加する: `... import radio.yaml --apply`（同名ルールがあれば中止する）。
   ワード検索はワードごとに1ルール（名前は `ワード: {ワード}`、条件は「指定局 かつ 番組名か出演者にワードを含む」）になる。
   移行のやり直し: `... import radio.yaml --redo` で置き換えの内容（消す・追加・更新するルール、消える予約）を見て、
   `... import radio.yaml --redo --apply` で置き換える。対象は名前が `ワード: ` で始まるルール（以前の版が複数ワードを
   1つにまとめたものを含む）だけで、決め打ちルールと手で作ったルールは触らない。新しいルールを足してから古いルールを
   消すので、予約は参照が新しいルールに移るだけで残る（取消も残る）。active_from・有効/無効は、そのワードを含んでいた
   古いルールから引き継ぐ（放送済みで録音待ちの回も外れない）。
   `--last-record-at last_record_at.yaml` を付けると、決め打ちルールは現行の最終録音より後の放送から予約する（既定は取り込み時刻以降）。
4. 予約予定を比べる（現行版のロジックで計算した予定とサービスの予定）:
   `uv run python -m radiko_service.migrate compare radio.yaml --url http://<LXC>:8765 --days 7`
5. 録音結果を比べる: `uv run python -m radiko_service.migrate compare-files <現行storage> <サービスstorage> --since YYYYMMDD`
6. 差が説明できるものだけになったら、現行の cron を止めて切り替える。

既知の差（`docs/REPORT.md` の段階6と `docs/QUESTIONS.md` 参照）:
- 現行は「同じ日・同じワード（番組）で最長1件」に絞る。サービスは放送ごとに予約し、同じ放送回（番組名・開始・終了が同じ）が複数局にあるときは1局に絞る。
  移行したワードルールには `bundle_overlaps` が付き、時間が重なり同じ語に一致した放送を最長の1件に束ねる（束ねた元は予約予定・番組詳細・dry-run に出る）。
  時間の重ならない同じ日の別の回や続く枠は束ねないので、現行より予約が増えることがある。
- 同じ長さの放送を束ねるときや局選択で優先局がないとき、サービスは局コード順で選ぶ（現行は取得順で決まる）。
- 番組名に含まれる `/` は、サービスでは `／` に置き換える（現行は意図しない階層ができる）。
- 現行は radio.yaml の `artist` をタグに書く。サービスは artist を移さず、放送ごとの出演者をタグに書く（保存先の `{artist}` は移行時に固定の値に置き換えるので、保存先は変わらない）。
  以前の版で取り込んだルール・予約の写しに残る固定の artist は、サービスの起動時に同じ規則で外す。
