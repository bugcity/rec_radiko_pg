# REPORT

実装担当（Codex / Claude）からの報告。新しいものを上に追記する。

形式:

## 2026-12-27 段階2: 録音実行、履歴、失敗通知

- やったこと:
  - `recorder.py`: rec_radiko_ts を現行と同じ引数（`-u https://radiko.jp/#!/ts/{局}/{開始} -o … [-m -p]`）で呼ぶ。複数枠は ffmpeg concat で連結、mutagen でタグ（artist/album/title/アートワーク）、保存先へ配置。既存ファイルは上書きせず、同名なら `_{局}_{開始}`（2件目以降は連番）を付ける。保存先が storage_dir の外になるテンプレートは失敗にする。
  - `notifier.py`: メール（SMTP STARTTLS）と Slack（Incoming Webhook）を `notify.method` で選ぶ。通知の失敗は録音を止めない。
  - `core.py` に録音ジョブを追加。ジョブ = 連結まとまり（予約は放送ごと、ジョブはファイルごと）。
    - 実行時刻 = 最後の枠の終了 + `start_delay_minutes`。締め切り = 最初の枠の開始 + `timefree_days` - `deadline_margin_minutes`。
    - 失敗したら `retry_intervals_minutes` の間隔で再試行（最後の値を繰り返す）。次の再試行が締め切りを越えるなら失敗を確定し、通知し、履歴に理由を残す。
    - 締め切りを過ぎても録音されていない予約（サービス停止中など）は、予約生成の前に失敗として確定する（黙って消さない）。
    - 起動時、録音中のまま止まった予約は予約中に戻して再試行する。
    - 履歴はジョブごと（由来ルール、試行回数、保存先、理由、各枠）。保存期間 `history.retention_days` を過ぎたら日次で削除。番組表の範囲を外れた確定済み予約も削除。
    - 番組表取得のエラーは、エラー局の顔ぶれが変わったときだけ通知する。
  - `scheduler.py`: 常駐ループ（ハートビート、定期取得、録音、日次整理）。例外はループを止めず健全性に出す。
  - `__main__.py`: `python -m radiko_service -c service.yaml {serve|fetch|upcoming|run-due|health}`。`service.sample.yaml` を追加。
- テスト結果:
  - `uv run pytest -q tests_service` → `45 passed in 1.77s`（録音系は偽の rec_radiko_ts が ffmpeg で実際に m4a を作る形で、タグ・連結後の長さ・上書きしない・再試行・締め切り後の失敗と通知・期限切れ・復帰・履歴削除を確認）
  - 実録音確認（手動、一時ディレクトリ）: rec_radiko_ts（github.com/uru2/rec_radiko_ts を /tmp に取得）で LFR「有楽町930ステーション」2026-12-27 17:50-18:00 を「この回だけ」予約し、`run_due` で録音成功、保存先 `有楽町930ステーション/有楽町930ステーション_20261227.m4a`（3,713,708 bytes）。
  - メール・Slack の実送信は未実施（認証情報を使わないため）。送信失敗が録音を止めないことは到達不能な webhook で確認。
- 現行版との違い（意図したもの）:
  - 録音成功の通知は既定で送らない（`notify.on_success: true` で送る）。失敗は常に通知。
  - 保存時に上書きしないのは全予約共通（現行は優先局つきの場合だけ）。
- 残件: 段階3以降。

## 2026-12-27 段階1: コア + SQLite + 番組表取得 + 予約生成

- やったこと:
  - 発展版を `radiko_service/` に新設（現行版のモジュールは import しない。正規化規則は複製）。依存は `pyproject.toml` の `service` グループに分離（`uv sync --group service`）。現行版の依存・動作は変更なし。
  - `config.py`: `service.yaml`（`.gitignore` 済み）の読み込み。認証情報は環境変数でも渡せる。
  - `db.py`: SQLite スキーマ（stations / programs / rules / reservations / reservation_rules / history / health）。
  - `radiko_api.py`: 局一覧（region/full.xml）と週間番組表の取得・解析。局ごとに取得結果で置き換え、保持範囲を radiko に合わせる。
  - `conditions.py`: 条件木（葉 = title/pfm/desc/station/weekday/time × exact/contains/prefix/regex、節 = and/or/not）。検証と一致理由の抽出つき。
  - `templates.py`: 現行のテンプレート方式（strftime + 埋め込み）。省略時の既定値は現行のワード検索と同じ結果になる。
  - `planner.py`: 予約生成（副作用なし）。定義は以下で、例外処理は持たない。
    - 予約は放送 (局, 開始, 終了) ごとに1件。由来ルールは参照（reservation_rules）で持つ。採用は priority 降順 → id 昇順。
    - 由来がない予約はルールの写し（snapshot）を予約側に持つ。「この回だけ」と「ルール変更時に残した予約」は同じ仕組み。由来ができれば写しを捨てて参照に戻る。
    - 局選択（現行 preferred_station_by_word の後継）は条件ではなくルール属性 `preferred_stations`。同じルールの一致の中で、表記差を除いた番組名・開始・終了が同じ放送が複数局にあれば1局に絞る。
    - 連結は「採用元・局・連結キーが同じで、間隔 10 分以内に続く放送」。
  - `core.py`: Service（番組表取得、予約生成、ルール CRUD、dry-run、影響範囲、この回だけ、取消/復帰、予約予定、健全性）。
    - dry-run は一致一覧（一致した葉、採用ルール、他の由来、局選択で外れた放送、保存先、連結、タイムフリー不可フラグ）、影響範囲（増える / 消える / 採用ルールが変わる）、ルール間で同じ放送回を複数局で録る競合を返す。
    - ルール変更・削除時に `keep`（'all' または予約 id）を指定すると、由来がなくなる予約に変更前のルールを記録して参照を切る。
- テスト結果:
  - `uv run pytest -q tests_service` → `32 passed in 0.26s`
  - 現行版: `uv run pytest -q test_radiko.py` → `44 passed in 0.24s`
  - 現行版: `test_rec_radiko_pg.py` は logger.yaml / config.yaml がないと import 時に FileNotFoundError（変更前から同じ。本作業では触っていない）。
  - 実データ確認（手動、一時 DB）: radiko から局一覧 111 局を取得、LFR・TBS の週間番組表 736 件を保存、「LFR かつ番組名に オールナイトニッポン」ルールで 46 件の予約と保存先が生成された。
- 現行版との違い（意図したもの）:
  - 連結に「同じ日」の条件を持たない（日付をまたいで続く枠も連結する）。保存名は最初の枠の開始日。
  - テンプレートは3段階評価にし、filename / storage_dir で {title} を使える（README の記述どおりに動く）。埋め込み値の '/' は '／' に置換する。
  - 同じ日・同じワードで最長の1件だけ残す現行の重複排除は入れていない（QUESTIONS 参照）。
- 残件: QUESTIONS.md の 2 件。段階2以降。

## YYYY-MM-DD 段階N: タイトル

- やったこと:
- テスト結果:
- 残件:
