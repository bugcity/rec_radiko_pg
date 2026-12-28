# REPORT

実装担当（Codex / Claude）からの報告。新しいものを上に追記する。

形式:

## 2026-12-28 実運用の修正依頼（番組表の地域、ルール名、artist、履歴のタグ）

- やったこと:
  - 1. 番組表の地域選択: 地域を選ぶとその地域の局すべての番組表を並べる（URL `#/guide?region=…`）。地域を選んだ後に出る局の選択で、その地域の中の1局に絞れる（「〇〇の全局」で戻る）。お気に入りの切り替え・「お気に入りに戻す」は地域を解除する。
  - 2. ルール名の変更が予約予定に出ない:
    - 原因: ルールを参照している予約は表示時に今のルール名を引いていたが、写し（snapshot）で録る予約は写しに記録した名前を出していた。ルール変更で「予約を残す」を選んだ予約は変更前のルールの写しを持つので、その後ルールを改名しても予約予定・番組詳細には古い名前が出続けた（参照で持つ予約だけなら改名は反映されていた。テストで確認）。
    - 対応: 「ルール名はルール（id）の表示名で、録音設定ではない。表示するときは常に id から今の名前を引く」と定義した。写しは元のルールの id を持つ（`Rule.to_dict` に含まれていた）ので、元のルールが残っていればその今の名前、ない（「この回だけ」、削除したルール）ときは写しに記録した名前を出す。予約予定・予約・番組表/番組詳細・録音履歴で同じ関数を使う。録音設定（条件・テンプレート）は写しのまま変えない（参照を切る決定事項は変えていない）。
    - 録音履歴のルール名も同じ定義で今の名前を出す（記録した名前は残し、ルールがなければそれを出す）。通知メールは送った時点の名前のまま。
  - 3. artist は放送ごとの出演者:
    - `artist` をルールのテンプレート項目から外した。タグの artist は常にその放送の出演者（radiko の pfm）。`{artist}` もその放送の出演者を指す。ルール・「この回だけ」の template に `artist` を入れると 400（理由つき）。
    - 移行（`migrate convert`）: radio.yaml の `artist` は移さない。ほかの項目の `{artist}` は固定の値に置き換えて保存先を変えない（例: さまぁ～ずのさまラジ `storage_dir: '{artist}/%Y'` → `さまぁ～ず/%Y`）。注意書きに件数を1行出す。
    - 移行済みの DB: 起動時に、ルールと予約の写しの template から固定の artist を同じ規則で外す（冪等）。
    - 「毎回（ルールを作る）」の下書き、Web UI のルール編集（artist 欄を削除し説明を追加）、skill と MCP の説明を合わせた。PLAN に日付つきでユーザー決定を追記。
  - 4. 録音履歴にタグ: 履歴に `tags`（artist / album / title / filename / storage_dir）を記録し（`history.tags` 列。既存の DB には起動時に列を足す）、Web UI の履歴に「タグ: artist: … / album: … / title: …」を出す。失敗の履歴は「設定する予定だったタグ」。この変更より前の履歴には記録がないので出さない。予約予定にも同じ形でタグを出した。
- テスト結果:
  - `uv run pytest -q tests_service` → `87 passed in 4.12s`（追加 `test_feedback.py` 13件: 改名が予約予定・予約・番組表に出る、写しで残した予約も元ルールの今の名前（録音設定は写しのまま、元ルール削除後は記録した名前）、「この回だけ」は自分の名前、HTTP API での改名、artist が放送ごとに変わる（予約予定・dry-run）、ルール / この回だけ / dry-run で artist を拒否、下書きに artist がない、既存 DB のルールと写しから固定 artist を外して保存先が変わらないこと・冪等、履歴 API の tags と以前の行、履歴のルール名、既存の history テーブルへの列追加。既存テストは artist を固定していた部分を更新し、録音テストで履歴の tags（成功・失敗）、移行テストで artist を移さないことと `{artist}` の置き換えを確認）
  - 現行版: `uv run pytest -q test_radiko.py` → `44 passed in 0.20s`。現行版のファイルはブランチ起点 199bffc から差分なし（`git diff --stat 199bffc -- …` が空）。
  - `node --check radiko_service/web/app.js` → OK
  - 実ブラウザ確認（手動、headless Chromium、偽の番組表で一時サービス。関東3局・近畿2局）: 地域「近畿」で OBC・ABC の2列、局 ABC で1列、「近畿の全局」で2列に戻る、「関東」で3列、「お気に入りに戻す」で LFR のみ。ルール編集に artist 欄がなく、dry-run の artist が回ごとの出演者（ゲストA / ゲストB）。ルール名を変えて確定すると予約予定に新しい名前。履歴に「タグ: artist: … / album: … / title: …」。JS エラーなし。
- 残件:
  - 実データ（radiko）・実運用 DB での確認は未実施（この環境に稼働中のサービスがないため）。実運用の DB は次の起動時に固定 artist が外れる。予約予定の保存先は変わらないが、タグの artist は以前の固定値から放送ごとの出演者に変わる。

## 2026-12-28 QUESTIONS 回答への対応（束ね・過去分・reserve_once）

- やったこと:
  - 回答を `docs/QUESTIONS.md` に記録し、PLAN の決定事項に追記した（束ねのルール属性、MCP の reserve_once）。
  - 1. 重複の束ね（ルール属性 `bundle_overlaps`）:
    - `planner.rule_selection`: 局選択の後、同じルールの一致のうち、時間が重なり、一致した語（番組名・出演者・説明文の葉の値）を共有する放送を1件に束ねる。代表は優先局の順 → 最長 → 局コード順。代表とだけ重なりを判定するので、束ねた元はすべて代表と時間が重なる。時間の重ならない同じ日の別の回・続く枠・別の語に一致した別番組は束ねない（「全部は束ねない」への対応）。
    - 束ねた元: 予約に `bundled`（局・開始・終了・番組名・理由・ルール）として記録する。同じ放送回の局選択で外した放送も同じ仕組みで記録する（理由 `same_episode` / `overlap`）。ほかのルールや「この回だけ」で予約される放送は束ねた元に数えない。
    - 表示: 予約予定（「N件を束ねた」と一覧）、番組表・番組詳細（代表側は束ねた元、束ねた元の側は「〜の録音にまとめた」）、dry-run（`status: bundled` と `bundled_into`、代表の `bundled`、影響範囲にも）、MCP の list_upcoming / reserve_once の戻り値。
    - Web UI のルール編集に「時間が重なり同じ語に一致した放送は最長の1件に束ねる」を追加。
    - 移行: ワードルール（優先局で分けたものも含む）に `bundle_overlaps: true` を付ける。決め打ちルールには付けない。
    - DB: `rules.bundle_overlaps` と `reservations.bundled` を追加。既存の DB には起動時に列を足す。
  - 2. 新規ルールの過去分: 現状のまま（変更なし）。
  - 3. MCP `reserve_once(station, start, end, template?, name?)` を追加（11ツール）。予約と、それを含む録音予定（保存先・録音開始時刻）を返す。skill の単発予約とおすすめの案内を reserve_once に変えた。
  - 「時間が異なるものを束ねる」の解釈と、時差ネット（ももクロくらぶの LFR 22:00 / SBC 23:00）の扱いを QUESTIONS に確認として書いた。時差ネットの束ねだけ止めている。
- テスト結果:
  - `uv run pytest -q tests_service` → `74 passed in 3.87s`（追加 `test_bundle.py` 11件: 三四郎の新春特番の形で最長への束ねと重ならない枠を残すこと、同時刻・表記違いの束ね、同日の別の回・続く枠・別の語を束ねないこと、優先局が最長に優先すること、局選択も束ねた元に記録すること、他ルールで予約される放送を束ねた元から除くこと、dry-run / 予約予定 / 番組表の表示、この回だけ予約で束ねた元から外れること、属性を外すと元に戻ること、型検査、既存 DB への列追加、MCP reserve_once と束ねの表示。既存の MCP ツール一覧と移行のテストも更新）
  - 現行版: `uv run pytest -q test_radiko.py` → `44 passed in 0.19s`。現行版のファイルはブランチ起点 199bffc から差分なし（`git diff --stat 199bffc -- …` が空）。
  - `node --check radiko_service/web/app.js` → OK
  - 実データでの並行比較（手動、一時ディレクトリ、2026-12-28 取得。12/27 と同じ 9 局）: `import --apply`（28 ルール）、`compare --days 7` → 「一致 26 / 内容差 0 / 現行のみ 4 / サービスのみ 9」。番組表が1日進んでいるので 12/27 の数字とは直接比べられない。
    - 三四郎の新春特番: SBC 01:00-04:30 に LFR Part2・OBC・LFR Part3 を束ね、現行と一致。LFR 00:00-00:58（SBC と時間が重ならない）はサービスのみ。
    - 山田裕貴の ANN GOLD: 1件に束ねた。同じ長さなのでサービスは局コード順で LFR、現行は SBC（現行のみ1 / サービスのみ1。件数は同じ）。
    - サクラバシ919 12/31 23:00、ふらっと (2): 時間が重ならないので束ねない（意図どおりのサービスのみ）。
    - ももクロくらぶxoxo LFR 22:00 / SBC 23:00（1/3、新たに出た）: 時差ネットで時間が重ならないので両方サービスのみ。現行は同日のハッピー・クローバー TOP10 1件にしていた。QUESTIONS で確認中。
    - 日本住宅ローン GO!GO!家族 2件・ハッピー・クローバー TOP10: 同じ放送回の局選択（サービスは局コード順で FMT、現行は RADIOBERRY）。件数は同じ。
    - 内容差 0（12/27 の `／` 置換の差は、今回の番組表に該当番組がなかった）。
  - 実ブラウザ確認（手動、headless Chromium、上の一時サービス）: 予約予定に「3件を束ねた」と束ねた元3件（局・時刻・番組名・理由）が出ること、ルール編集で束ねのチェックが付いていること、dry-run で LFR Part3 が「束ねた」と束ね先 SBC を示すこと、番組詳細で Part3 に「SBC … の録音にまとめた」と出ることを確認。JS エラーなし。
- 残件:
  - ~~QUESTIONS「時間が異なるものを束ねる」の解釈の確認（時差ネットを束ねるか）~~ → 2026-12-28 回答「束ねない。現状のままでよい」。変更なし。
  - 段階6の未実施分（専用 LXC での並行運用、通知の実送信、実際の AI エージェントからの MCP 利用）は変わらず。

## 2026-12-27 段階6: 移行スクリプトと並行運用確認

- やったこと:
  - `migrate.py`:
    - `convert`: radio.yaml → ルール（純関数）。決め打ち → AND(局, 番組名[別名の OR], 曜日)、演算子は title_match_mode、テンプレートと series_key はそのまま、priority 10。ワード → AND(局の OR, ワードごとに 番組名 OR 出演者)、priority 0。preferred_station_by_word は優先局ごとにルールを分けて preferred_stations に入れる。key_strip_regex / replace は service.yaml 用に表示。active_from は既定で変換時刻、`--last-record-at` で決め打ちルールは現行の最終録音の1秒後から。
    - `import`: HTTP API 経由で各ルールを dry-run して表示。`--apply` で追加（同名ルールがあれば二重取り込み防止で中止）。
    - `compare`: 現行版のロジック（現行の `radiko` / `latest` モジュールを読むだけ）で計算した予約予定と、サービスの予約予定を (局, 開始) で突き合わせ、終了・枠数・保存先の差を出す。
    - `compare-files`: 両方の storage の m4a を相対パスで比べる（録音結果の比較）。
  - `docs/SERVICE.md`（セットアップ、MCP 設定、移行と並行運用の手順、既知の差）、`deploy/rec-radiko-service.service`（systemd ユニット例）。
- テスト結果:
  - `uv run pytest -q tests_service` → `63 passed`（移行: radio.sample.yaml 全件の変換と検証、優先局の分割、last_record_at、取り込み（dry-run / apply / 二重取り込み防止）、偽の番組表で現行ロジックとサービスの予約予定が一致すること、compare-files）
  - 現行版: `uv run pytest -q test_radiko.py` → `44 passed`。現行版のファイル（rec_radiko_pg.py / .sh、radiko、config_loader、gmail、latest、各 sample、README、既存テスト）はブランチ起点 199bffc から差分なし（`git diff --stat 199bffc -- …` が空）。
  - 実データでの並行比較（手動、一時ディレクトリ）: radio.sample.yaml を変換して一時サービス（9 局、4,361 番組）に `import --apply`（28 ルール）、`compare --days 7` の結果は「一致 23 / 内容差 1 / 現行のみ 2 / サービスのみ 9」。
    - 内容差 1: 番組名の `/` を `／` に置換（現行は意図しないサブディレクトリができる）。意図した差。
    - 現行のみ 2 / サービスのみのうち 2: 同時刻・同名の「日本住宅ローン GO!GO!家族」を、現行は RADIOBERRY、サービスは FMT で録る（優先局なしの局選択。サービスは局コード順、現行は実行ごとに決まらない）。録る件数は同じ。
    - サービスのみの残り 7: 現行の「同日・同一ワードで最長1件」がないため（QUESTIONS に具体例を追記）。
- 未実施:
  - 実際の並行運用（専用 LXC での数日間の常駐、録音結果の比較）。置き場所（E495 上の LXC）が用意されてからになる。手順は `docs/SERVICE.md`。
  - メール・Slack の実送信、実際の AI エージェント（Muse 等）からの MCP 利用。
- 残件: QUESTIONS の未回答 3 件（同日1件の重複排除、新規ルールの過去分、MCP の単発予約）。回答に応じて対応する。

## 2026-12-27 段階5: skill 同梱

- やったこと:
  - `skills/rec-radiko/SKILL.md` を追加（frontmatter の name / description つき。Muse 以外のエージェントでも同じ手順で使える形）。
    - 大原則: 確定前に dry-run を見せる / 確定後は予約予定で次回録音日時を報告 / 条件木は AI が書く。
    - 検索 → dry-run（見せる項目: 一致件数、保存先・タグ、他ルール採用・別局選択、連結、放送済み、タイムフリー不可、影響範囲、競合）→ 確定 → 予約予定報告。
    - ルール提案の作法: 条件木の書き方と例、狭く始めて dry-run を見て広げる、template / series_key / preferred_stations / priority / active_from の使い分け（active_from は既定で現在時刻）。
    - 変更・削除: 消える予約を見せて残すか聞き、`keep` に渡す。
    - 失敗と止まったルールの見つけ方、おすすめは reason と evidence を必ず添える。
    - 単発予約は MCP ツールがないため Web UI を案内（QUESTIONS 参照）。
- テスト結果:
  - `uv run pytest -q tests_service` → `58 passed`（skill: frontmatter、条件木の例2つが検証を通る、本文で使うツール名がすべて MCP サーバーに存在する）
  - 実際の AI エージェントに skill を読ませての確認は未実施。
- 残件: 段階6。

## 2026-12-27 段階4: MCP サーバー

- やったこと:
  - `mcp_server.py`: stdio の MCP サーバー。HTTP API のクライアントで状態は持たない（`RADIKO_SERVICE_URL`、必要なら `API_TOKEN`）。起動は `python -m radiko_service.mcp_server`。
  - ツールは PLAN の10個: search_programs / dry_run_rule / list_rules / add_rule / update_rule / remove_rule / list_upcoming / cancel_reservation / recording_history / recommendations。
    - dry_run_rule は追加・部分変更・削除の3通り。update_rule / remove_rule は `keep`（予約 id のリストか "all"）で「予約は残すがルールは変える」を選べる。
    - add_rule / update_rule はそのルールの予約予定を返す（次回録音日時の報告用）。参照を切って写しで録る予約はそのルールの予約に数えない。
    - サーバーの instructions に「確定前に dry-run を見せる」「確定後に予約予定を報告する」と条件木の書き方を入れた。
    - 検証エラー（不正な正規表現など）はツールエラーとして理由つきで返す。
  - SDK は mcp 2.x（FastMCP は MCPServer に改名済み）。依存を `mcp>=2.4,<3` にした。
- テスト結果:
  - `uv run pytest -q tests_service` → `55 passed`（MCP: ツール一覧が PLAN と一致、検索 → dry-run → 追加 → 部分変更（1件残す）→ 予約予定 → 取消 → 削除、不正な条件がエラーになる）
  - 実プロセス確認（手動）: 実データで起動したサービスに対し、MCP クライアント（stdio）から MCP サーバーを起動。10ツールの一覧、`search_programs('爆笑問題')`、TBS「爆笑問題カーボーイ」ルールの dry-run（12/30 の回が採用、保存先付き）、不正な正規表現で is_error=True と理由が返ることを確認。
  - Muse など実際の AI エージェントからの接続は未確認。
- 残件: QUESTIONS「MCP に『この回だけ』予約のツールがない」。

## 2026-12-27 段階3: Web UI

- やったこと:
  - `server.py`: FastAPI の HTTP API（番組表・検索・番組詳細・ルール CRUD / 提案 / dry-run・この回だけ・取消/復帰・予約予定・履歴・おすすめ・健全性・手動取得）。Web UI と MCP はこの API のクライアント。
    - LAN 内のみ: `server.allow_networks`（既定はプライベートアドレス）以外の送信元は 403。
    - 認証は最小限: `server.api_token` を設定したときだけ API に Bearer トークンを要求。
    - 手動取得は全局だと数分かかるため既定でバックグラウンド実行。
  - `web/`: ビルド不要の素の HTML/CSS/JS。状態は持たず表示はすべて API から取る。サーバーのデータは textContent でのみ描画（XSS 対策）。
    - 番組表: 既定はお気に入り局（`favorites`）の列表示。地域 → 局の選択、日付（radiko と同じ 5 時区切り）。スマホでは列を横スワイプ。
    - 番組詳細: 画像・説明・出演者・時間・局。「この回だけ」「毎回（ルールを作る）」「取り消す」。
    - 全局横断検索（番組名・出演者、任意で説明文）。
    - ルール編集: 条件木エディタ（AND/OR/NOT/葉）と JSON 編集。条件を変えると 350ms 後に dry-run を取り直し、影響範囲・一致一覧・保存先・連結・競合を表示。変更・削除の確定時に、消える予約を残すか選ぶダイアログ。
    - 予約予定（連結表示、失敗回数と次回再試行、取消/戻す）、ルール一覧（最終録音、14日以上録音なしの警告）、録音履歴、状態（取得・スケジューラの健全性、止まっているかもしれないルール）。
  - コアに追加: `propose_rule`（番組から「毎回」ルールの下書き: 局・番組名前方一致・曜日、active_from = 現在）と `recommendations`。
    - おすすめは録音履歴（成功）から: よく録る出演者（2回以上）が出る未予約番組（特番らしい名前は「特番」）、よく録るジャンルの「新番組」。各提案に根拠（理由と元の録音履歴）を付ける。同じ番組を録ったことがあるもの（連結キー一致）は除く。
    - 履歴にジャンルを保存するよう追加。
- テスト結果:
  - `uv run pytest -q tests_service` → `52 passed`（API: LAN 外拒否、トークン、番組表の 5 時区切り、ルールの提案 → dry-run → 追加 → 変更（1件残す）→ 削除、この回だけ / 取消 / 復帰、おすすめの根拠）
  - `node --check radiko_service/web/app.js` → OK
  - 実ブラウザ確認（手動、一時ディレクトリ）: 実データ（LFR/TBS/QRR/OBC、1,791 番組）でサービスを起動し、headless Chromium（Playwright、/tmp に一時導入）で操作。番組表（PC 3列 121 番組 / スマホ幅 390px）、番組詳細、「毎回」からのルール作成画面、条件編集で dry-run が変わること、検索（58件）、ワードルール作成（一致30件、予約28件）、予約予定と取消、状態画面、削除時の「消える予約」ダイアログを確認。JS エラーは空の値で dry-run したときの想定どおりの 400 のみ。この環境の Chromium には日本語フォントがないため、スクリーンショットの日本語は豆腐表示（アプリの問題ではない）。
  - この確認中に、配列・null を `replaceChildren` に渡して文字列化されるバグを見つけて修正した（`fill()` ヘルパー）。
- 残件: 段階4以降。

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
