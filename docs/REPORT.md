# REPORT

実装担当（Codex / Claude）からの報告。新しいものを上に追記する。

形式:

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
