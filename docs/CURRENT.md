# 現行版（cron + radio.yaml）の使い方

`rec_radiko_pg.py` を cron などから定期実行し、`radio.yaml` に書いた番組を録音する版の説明。
番組名を元に radiko から録音開始、終了時間を取得して録音する。録音ファイルのタグやアートワーク、保存先を指定できるため、録音ファイルを使用する際に検索しやすくなる。
常駐サービス（発展版）は [README](../README.md) と [SERVICE.md](SERVICE.md) を参照。
コマンドはリポジトリのルートで実行する。

## 必要なもの

- [rec_radiko_ts](https://github.com/uru2/rec_radiko_ts)
- ffmpeg


## 使用方法

1. まず、以下のコマンドを実行して必要なパッケージをインストールする。

    ```bash
    uv sync
    ```

1. サンプルの設定ファイルをコピーする（コピー先の3ファイルは `.gitignore` 済み）。

    ```bash
    cp config.sample.yaml config.yaml
    cp radio.sample.yaml radio.yaml
    cp logger.sample.yaml logger.yaml
    ```

1. `config.yaml` ファイルを編集して、録音ファイルの保存先などを指定する。

1. 録音したいラジオ番組の情報を設定する。`radio.yaml` ファイルを編集して、番組のタイトルや放送局の情報を指定する。

1. 以下のコマンドを実行して、ラジオ番組を録音する。

    ```bash
    uv run python rec_radiko_pg.py
    ```

1. 今後録音される予定の番組を表示する場合は、以下を実行する。

    ```bash
    uv run python rec_radiko_pg.py --list-upcoming
    ```

    表示対象日数を変更する場合:

    ```bash
    uv run python rec_radiko_pg.py --list-upcoming --list-days 14
    ```

    連結録音になる番組は、一覧の下に連結対象の各枠が表示されます。
    一覧タイトルと実際の保存ファイル名が異なる場合は、`-> 実際のファイル名` が表示されます。

1. 過去N時間以内に開始した番組のみを録音対象にする場合は `--since-hours` を指定する。

    ```bash
    uv run python rec_radiko_pg.py --since-hours 24
    ```

## 設定

### config.yaml

config.yamlはrec_radiko_pgの設定。
このファイルに記載した内容は同名の環境変数が存在するとき、環境変数が優先される。
プロジェクトルートに `.env` ファイルを置くことで環境変数を設定できる（`.gitignore` 済み）。

#### raikoの認証情報

raikoを契約している場合は、radiko_emailとradiko_pwがrec_radiko_tsに引き渡される。不要な場合は空欄にする。

- radiko_email: <<radikoのメールアドレス>>
- radiko_pw: <<radikoのパスワード>>

#### メール発信

録音が成功するとメールを発信する。gmailで動作確認済み。不要な場合は空欄にする。

- gmail_sender: <<gmailのメールアドレス>>
- gmail_pw: <<gmailのパスワード>>
- gmail_receiver: <<受信者のメールアドレス>>

#### 録音ファイルを保存先

録音ファイルを保存するディレクトリを指定する。

- storage_dir: ./storage

#### rec_radiko_ts.shの設定

rec_radiko_ts.shのパスを指定します。ディレクトリを含まない場合、rec_radiko_pgと同じディレクトリにあるとみなす。

- rec_radiko_ts_sh: ../rec_radiko_ts/rec_radiko_ts.sh

### radio.yaml

radio.yamlは、録音するラジオ番組の設定。


#### 録音する番組を見つける設定

##### 番組決め打ち

- station  
  radikoのURLに含まれるステーションのコード

- radiko_title  
  radikoの番組名

- radiko_aliases
  番組名の表記ゆれ候補をリストで指定できます。

- title_match_mode
  `prefix`(既定), `contains`, `exact`, `regex` を指定できます。
  `radiko_title` と `radiko_aliases` の一致判定方法です。
  - `prefix`: 番組タイトルが指定文字列で始まると一致
  - `contains`: 番組タイトルに指定文字列が含まれると一致
  - `exact`: 番組タイトルと指定文字列が完全一致で一致
  - `regex`: 指定文字列を正規表現として `re.search` で一致判定
  `regex` 以外は、全角/半角差・空白・一部記号を正規化してから比較します。

- series_key
  重複録音判定に使う同一番組キー。放送局ごとに表記が揺れる番組は同じ値を指定すると、同一番組として扱えます。

- key_strip_regex
  `series_key` と `title_key` 生成時に末尾から除去する正規表現のリストです。指定しない場合は既定値（`第?\d+回$`, `\d+時台$`, `エンディング$`）が使われます。
  この設定は `radio.yaml` 内の先頭に近い共通ルール（例: `words_by_mode` ルール）に1回書けば有効です。

- radiko_dayw  
  番組の内、録音する曜日。曜日を無視する場合、この設定自体不要

##### ワード検索

- words_by_mode
  一致方法ごとに検索ワードを分けて書きます。番組のタイトルと出演者からワードを検索し、該当すれば録音します。
  例:
  `words_by_mode: { exact: ["番組名A"], contains: ["出演者名B"] }`

- stations  
  検索するステーションのコードをリストで書きます。

- preferred_station_by_word（任意）
  `words_by_mode` のワードごとに優先局を指定します。優先局は同じルールの
  `stations` に含めます。未指定のワードの動作は変わりません。

  ```yaml
  - words_by_mode:
      contains: [三四郎]
    stations: [LFR, OBC]
    preferred_station_by_word:
      三四郎: LFR
  ```

  優先局を指定しても検索対象局は絞りません。表記上の差を除いたタイトルと
  開始・終了時刻がすべて一致する候補だけを同じ放送回として扱います。分割放送
  は全枠のタイトル・開始・終了を比較します。優先局がなければ同じ放送回を
  他局から選びます。別番組、時刻や分割が異なる候補、優先局の指定が競合する
  候補は残します。同名ファイルが既にあれば局コードと開始時刻を付け、
  既存の録音は上書きしません。

- replace
  番組のタイトルを置換するための辞書を書きます。番組のタイトルを置換したい場合に使用します。

#### 録音したファイルのタグの設定

各設定には、datetime.strftimeの書式が指定でき、録音開始時間を埋め込める。
また、{artist}のようにして他の値を埋め込める。評価は2段階で行われる。
- 第1段階: artist, album を評価（{pfm} のみ参照可）
- 第2段階: title, filename, storage_dir を評価（{artist}, {album} を参照可）

{pfm}でradikoから得られる出演者の値を参照できるが、得られないことがあり、その際は''になる。アートワークはradikoから録音都度取得して設定される。

- artist  
  アーティスト名  

- album  
  アルバム名

- title  
  曲名


#### 録音したファイルの保存先の設定

各設定には、datetime.strftimeの書式が指定でき、録音開始時間を埋め込める。
また、{artist} {album} {title} で他の値を埋め込める。

- filename  
  ファイル名

- storage_dir  
  ディレクトリ。config.yamlのstorege_dir / radio.yamlのstorage_dir が最終のディレクトリになる。


## その他

last_record_at.yamlに番組ごとの最終録音時間を記録しており、それ以降の番組が録音対象になる。
