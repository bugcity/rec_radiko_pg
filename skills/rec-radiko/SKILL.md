---
name: rec-radiko
description: radiko 録音サービス（rec_radiko_pg 発展版）を MCP で操作する手順。番組の検索、録音ルールの追加・変更・削除、予約予定・録音履歴の確認、おすすめの提示に使う。「この番組を録って」「〇〇が出る番組を毎週録音」「録音予定を見せて」「録音が失敗していないか」「おすすめある？」などの依頼で使う。
---

# rec-radiko: radiko 録音サービスの操作手順

MCP サーバー `rec-radiko`（`python -m radiko_service.mcp_server`）のツールで操作する。
状態の正本はサービス側にある。推測で答えず、必ずツールで確かめてから答える。

## 大原則

1. **確定前に必ず dry-run を見せる。** add_rule / update_rule / remove_rule を、dry_run_rule の結果を利用者に示して了承を得る前に呼ばない。
2. **確定後は予約予定で報告する。** 確定したら返ってきた `upcoming`（または list_upcoming）から次回の録音日時と保存先を伝える。
3. **人は意図を言い、AI がルールに翻訳する。** 条件木は AI が書く。利用者に JSON を書かせない。表現力の高い条件ほど誤爆するので、一致・不一致を dry-run で見せて対話で直す。

## 基本の流れ（検索 → dry-run → 確定 → 予約予定報告）

1. **検索**: `search_programs(query=...)` で番組を探す。局・曜日・時刻・出演者・予約状態（`reservation`）を確かめる。番組名が曖昧なら候補を並べて聞く。
2. **ルール案を作る**（下の「ルール提案の作法」）。
3. **dry-run**: `dry_run_rule(rule=案)`。次を短くまとめて見せる。
   - 一致する放送（`matches`）の件数と、直近数件の日時・局・番組名
   - 保存先（`output.path`）とタグ（artist / album / title）
   - `status` が `other_rule_adopted`（他ルールの設定で録る）や `station_not_selected`（同じ放送回を別局で録る）のもの
   - `status` が `bundled`（時間の重なる最長の放送に束ねた。束ね先は `bundled_into`）のもの。採用される放送の `bundled` には束ねた元が並ぶので、「この1件で〈束ねた元〉の分も録る」と伝える
   - `concat`（連結される枠）
   - `past: true`（放送済みでタイムフリーから録る回）
   - `ts_ng` が 0 でない回（radiko 上でタイムフリー不可の可能性）
   - `impact`: 増える / 消える / 採用ルールが変わる予約
   - `duplicates`: 同じ放送回を複数局で録る競合
   - 一致が多すぎる・少なすぎる、意図しない番組が混ざる場合は、確定を勧めずに条件を直して再度 dry-run する。
4. **確定**: 了承を得たら `add_rule(rule=案)`。
5. **報告**: 返ってきた `upcoming` の先頭から「次回は M/D(曜) HH:MM-HH:MM の〈番組〉、HH:MM 以降に録音、保存先〈path〉」と伝える。予約が0件なら、その理由（番組表が先の分までない、active_from で過去分を除いた等）を添える。

## ルール提案の作法

条件木:
- 葉 `{"field": F, "op": O, "value": "..."}`
  - F: `title`（番組名） `pfm`（出演者） `desc`（説明文） `station`（局コード、例 LFR / TBS / QRR） `weekday`（月 火 水 木 金 土 日） `time`（`"HH:MM-HH:MM"`、開始-終了、24時間表記）
  - O: `exact` `contains` `prefix` `regex`。regex 以外は全角半角・大小文字・空白・記号（`#` の有無を含む）の差を無視する。regex は大小文字を無視して部分一致（re.search）。
- 節 `{"and": [...]}` `{"or": [...]}` `{"not": {...}}`。除外は NOT で書く。

作り方:
- **決まった番組を毎週**: 局 + 番組名（`prefix` か `contains`）。曜日で絞る必要があるときだけ `weekday` を足す。
  ```json
  {"and": [{"field": "station", "op": "exact", "value": "TBS"},
           {"field": "title", "op": "contains", "value": "爆笑問題カーボーイ"}]}
  ```
- **出演者で拾う**: 番組名と出演者への OR。局を絞るなら station の OR を AND で掛ける。再放送などを除くなら NOT。
  ```json
  {"and": [{"or": [{"field": "title", "op": "contains", "value": "三四郎"},
                   {"field": "pfm", "op": "contains", "value": "三四郎"}]},
           {"not": {"field": "title", "op": "contains", "value": "再放送"}}]}
  ```
- 狭い条件から始める。広げるのは dry-run を見てから。
- `time` で時間帯を絞るときは regex を使う（例: 深夜 0-4 時開始 `^0[0-4]:`）。
- 曜日・時刻は開始時刻の暦日・24時間表記で判定する（radiko の「25時」は翌日の 01:00）。

その他の項目:
- `name`: 利用者が見て分かる名前。
- `template`: 保存先とタグ。`album` `title` `filename` `storage_dir`。strftime 書式（開始時刻）と `{pfm}` `{radiko_title}` `{title_key}` `{station}` `{artist}` `{album}` `{title}` が使える。省略すると番組名ベースの既定値。決まった番組なら次の形を勧める:
  `{"album": "番組名", "title": "%Y-%m-%d", "filename": "番組名_%Y%m%d", "storage_dir": "{album}/%Y"}`
  - **artist はルールで設定しない（設定するとエラー）。** ゲストが変わるので、artist は放送ごとの出演者（radiko の出演者欄）で決まる。`{artist}` もその放送の出演者を指すので、保存先（`storage_dir` / `filename`）に使うと回ごとに変わる。保存先を出演者名で分けたいときは名前を直接書く（例: `"storage_dir": "オードリー/%Y"`）。
- `series_key`: 分割放送（1時台・2時台など）を1ファイルに連結したいとき、枠ごとに番組名が違うなら共通の名前を入れる。
- `preferred_stations`: 同じ放送回が複数局（ネット局）にあるときに録る局の優先順。条件ではないので検索対象局は絞らない。
- `bundle_overlaps`: `true` にすると、このルールの一致のうち時間が重なり同じ語（番組名・出演者・説明文の葉の値）に一致した放送を、最長の1件に束ねる（ネット局ごとに番組名の表記や枠の切り方が違う特番などの重複を防ぐ）。時間の重ならない同じ日の別の回は束ねない。広い出演者ルールで重複が多いときに勧める。決まった番組のルールには通常不要。
- `priority`: 複数ルールが同じ放送に一致したとき大きい方の設定を使う。決まった番組のルールは 10、出演者などの広いルールは 0 を目安にする。
- `active_from`: これより前に始まる放送は録らない（YYYYMMDDHHMMSS）。**既定は現在時刻を入れて今後の回だけにする。** 放送済みの回（タイムフリー期間内）も録りたいと言われたときだけ空にする。

## 変更・削除

1. `list_rules` で対象を確かめる。
2. `dry_run_rule(rule_id=..., rule={変える項目だけ})`（削除は `remove=true`）。
3. `impact.removed`（消える予約）があれば一覧を見せ、「残すか」を聞く。残す予約は `keep` に予約 id（`reservation_id`）を渡す。残した予約には変更前のルールが記録され、以後そのルールとは切り離されて録音される。`impact.station_changed`（同じ放送回で採用局だけが変わる予約。`station_before` → `station_after`）は消える予約ではないので、残すかは聞かず「採用局が変わる」と伝える。
4. 了承を得て `update_rule` / `remove_rule`。返ってきた予約予定を報告する。

## 予約予定・取消

- `list_upcoming(days=7)` で一覧。`record_at` は録音を始める時刻（放送終了の数分後。タイムフリーで録る）。`last_error` があれば失敗して再試行中。
- 「この回だけ録らない」は `cancel_reservation(reservation_ids=...)`。連結ジョブは全枠の id を渡す。ルールは変わらない。
- 「この回だけ録る」（単発予約）は `reserve_once(station, start, end)`。ルールは作らない。放送は search_programs で特定し、番組名・日時・局を確かめてから呼ぶ。省略した項目は設定画面の「この回だけ録音」の保存先とタグ（未設定なら既定値）。保存先を変えたいときだけ `template` を渡す（渡した項目だけ優先）。返ってきた `upcoming` の保存先と `record_at` を報告する。

## 録音履歴と失敗

- `recording_history(status="failed")` で失敗と理由（`reason`）を確認する。失敗はタイムフリーの聴取期限まで間隔を空けて再試行され、期限を過ぎて初めて失敗として記録・通知される。
- 同じ放送回を別の局・別の時間帯で録った録音は、録音後に先頭の音声で比べて同じなら集約される。`recording_history` の `dedupe.state` が `merged` なら重複として `dedupe.into` の録音に集約し、ファイルは `dedupe.moved_to` に移した（削除ではない）。聞かれたら根拠（`dedupe.evidence` の `ber`・`match_ratio`・`offset_seconds`）と残した録音を伝える。取り消し・録音ファイルの削除は Web UI の録音履歴から行う。履歴の `deleted` があればファイルは削除済み（`deleted.at`・`deleted.by`）で、集約は取り消せない。
- 録音の漏れ（失敗、途中で切れた等）に気づいたら、タイムフリーの聴取期限内なら Web UI の録音履歴の「再録音」で録り直せると伝える（`recording_history` の `rerecord.available` が true のもの。`rerecord.deadline` が期限）。同じ内容の録音が集約されずに残っていれば、録音履歴で選んで「同じ内容として集約」できると伝える。どちらも MCP からは操作しない。
- 録音を聞きたいと言われたら、Web UI の録音履歴の「再生」で聞けると伝える（`recording_history` の `audio.available` が true のもの。`audio.path` が今のファイルの場所で、重複として移した録音は重複置き場のファイル）。
- `list_rules` の `last_recorded_at` が古く `upcoming_count` が 0 のルールは止まっている可能性がある（番組名の変更、放送終了など）。気付いたら利用者に伝え、search_programs で現在の番組名を調べて条件の修正を提案する。

## おすすめ

- `recommendations()` の提案には、**必ず根拠を添える**: `reason`（例: 出演者「三四郎」を12回録音している）と `evidence`（元にした録音履歴の番組名と日付）。
- 提案は放送回の単位。同じ放送回（放送時間が重なる同じ番組。局ごとに枠や番組名の表記が違うものを含む）が複数局にあれば代表局を `program`、ほかの局・枠を `other_stations` で返す。どれかの局で予約済みの放送回は出ない。
- 種類: `special`（よく録る出演者の特番） `performer`（よく録る出演者が出る番組） `genre_new`（よく録るジャンルの新番組）。
- 了承されたら、毎回録るならルール追加の流れ（dry-run から）に進む。単発なら `reserve_once` で予約し、予約予定を報告する。

## してはいけないこと

- dry-run を見せずにルールを確定する。
- 利用者の了承なしに予約を残す・消す選択（`keep`）を決める。
- 推測で予約予定や録音結果を答える（必ずツールで確かめる）。
