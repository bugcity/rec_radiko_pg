"""MCP サーバー（stdio）。コアサービスの HTTP API のクライアントで、状態は持たない。

起動: python -m radiko_service.mcp_server
環境変数:
  RADIKO_SERVICE_URL  サービスの URL（既定 http://127.0.0.1:8765）
  API_TOKEN           サービスに api_token を設定している場合
手順書は skills/rec-radiko/SKILL.md。
"""
from __future__ import annotations

import os
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

INSTRUCTIONS = """radiko 録音サービスの操作。
ルールを追加・変更・削除する前に必ず dry_run_rule で結果を利用者に見せ、了承を得てから確定する。
確定後は list_upcoming で次回録音日時を報告する。
「この回だけ」録るときはルールを作らず reserve_once を使う（放送は search_programs で特定する）。
条件木: 葉 {"field","op","value"}、節 {"and":[...]} / {"or":[...]} / {"not":{...}}。
field: title(番組名) pfm(出演者) desc(説明文) station(局コード) weekday(月..日) time("HH:MM-HH:MM")
op: exact / contains / prefix / regex（regex 以外は全角半角・空白・記号の差を無視）。
時刻は YYYYMMDDHHMMSS（日本時間）。"""


class Api:
    def __init__(self, client: httpx.Client):
        self.c = client

    def __call__(self, method: str, path: str, **kw) -> Any:
        r = self.c.request(method, path, **kw)
        if r.status_code >= 400:
            try:
                detail = r.json().get('detail')
            except ValueError:
                detail = r.text
            raise ToolError(f'{r.status_code}: {detail}')
        return r.json()


def default_client() -> httpx.Client:
    headers = {}
    if os.environ.get('API_TOKEN'):
        headers['Authorization'] = f'Bearer {os.environ["API_TOKEN"]}'
    return httpx.Client(base_url=os.environ.get('RADIKO_SERVICE_URL', 'http://127.0.0.1:8765'),
                        headers=headers, timeout=120)


def _brief_program(p: dict) -> dict:
    r = p.get('reservation')
    return {k: p[k] for k in ('station', 'start', 'end', 'title', 'pfm', 'weekday', 'genre', 'recordable')} | {
        'desc': (p.get('desc') or '')[:200],
        'reservation': {'state': r['state'], 'rule': r.get('adopted_rule_name')} if r else None}


def build(client: httpx.Client | None = None) -> MCPServer:
    api = Api(client or default_client())
    mcp = MCPServer('rec-radiko', instructions=INSTRUCTIONS)

    @mcp.tool()
    def search_programs(query: str = '', fields: list[str] | None = None, stations: list[str] | None = None,
                        condition: dict | None = None, limit: int = 50) -> list[dict]:
        """番組表を検索する（タイムフリーで聴ける過去分〜radiko にある先の分）。
        query は fields（既定: title, pfm）への部分一致。condition に条件木を渡すとそれで絞る。
        各番組に予約状態（reservation）が付く。"""
        res = api('POST', '/api/programs/search', json={'q': query, 'fields': fields, 'stations': stations,
                                                        'condition': condition, 'limit': limit})
        return [_brief_program(p) for p in res]

    @mcp.tool()
    def dry_run_rule(rule: dict | None = None, rule_id: int | None = None, remove: bool = False) -> dict:
        """ルールを確定する前の結果を返す。確定前に必ず呼び、利用者に見せる。
        - 追加: rule に新しいルール（name, condition 必須。template, series_key, preferred_stations, priority,
          bundle_overlaps, keep_range, enabled, active_from は任意）
          keep_range は残す範囲 {"start": 分, "end": 分}（放送開始からの分）。録音後にその範囲だけ切り出す。null・省略なら全部残す
        - 変更: rule_id と、rule に変える項目だけ
        - 削除: rule_id と remove=true
        戻り値: matches（一致した放送、status: adopted=このルールで録る / other_rule_adopted=他ルールの設定で録る /
        station_not_selected=同じ放送回を別局で録る / bundled=時間の重なる最長の放送に束ねた（bundled_into が束ね先）、
        bundled=この放送に束ねた元、output.path=保存先、concat=連結、
        keep_range=録音後に切り出す範囲（連結するなら連結後の全体に対する分。warning があれば切り出せず全部残る見込み））、
        impact（added/removed/adopted_changed/station_changed。station_changed は同じ放送回で採用局だけが変わる予約で、
        station_before → station_after。added/removed には含めない）、duplicates（同じ放送回を複数局で録る競合）。"""
        body: dict = {'replace_id': rule_id, 'remove': remove}
        if not remove:
            body['rule'] = rule or {}
            body['partial'] = rule_id is not None
        return api('POST', '/api/rules/dry-run', json=body)

    @mcp.tool()
    def list_rules() -> list[dict]:
        """ルール一覧。条件の一行表現、予約件数、次回、最終録音日時（止まったルールの発見に使う）付き。"""
        return api('GET', '/api/rules')

    @mcp.tool()
    def add_rule(rule: dict) -> dict:
        """ルールを追加して確定する（先に dry_run_rule で利用者の了承を得ること）。
        active_from を省略すると放送済み（タイムフリー期間内）の回も録る。今後の回だけなら現在時刻を入れる。
        戻り値は追加したルールと、そのルールの予約予定。"""
        created = api('POST', '/api/rules', json={'rule': rule})
        return {'rule': created, 'upcoming': _upcoming_for(created['id'])}

    @mcp.tool()
    def update_rule(rule_id: int, changes: dict, keep: list[int] | str | None = None) -> dict:
        """ルールを変更して確定する（先に dry_run_rule で利用者の了承を得ること）。changes は変える項目だけ。
        keep: 変更で消える予約のうち残すもの（予約 id のリスト、または "all"）。残した予約には変更前のルールが記録される。"""
        updated = api('PUT', f'/api/rules/{rule_id}', json={'rule': changes, 'keep': keep})
        return {'rule': updated, 'upcoming': _upcoming_for(rule_id)}

    @mcp.tool()
    def remove_rule(rule_id: int, keep: list[int] | str | None = None) -> dict:
        """ルールを削除する（先に dry_run_rule(remove=true) で利用者の了承を得ること）。
        keep: 消える予約のうち残すもの（予約 id のリスト、または "all"）。"""
        k = 'all' if keep == 'all' else ','.join(str(i) for i in (keep or []))
        return api('DELETE', f'/api/rules/{rule_id}', params={'keep': k})

    def _upcoming_for(rule_id: int) -> list[dict]:
        # 写しで録る予約（参照を切ったもの）はそのルールの予約ではない
        return [_brief_job(u) for u in api('GET', '/api/upcoming') if u['rule']['id'] == rule_id and not u['detached']]

    def _brief_job(u: dict) -> dict:
        return {'reservation_ids': [p['id'] for p in u['parts']], 'station': u['station'], 'start': u['start'],
                'end': u['end'], 'title': u['title'], 'state': u['state'], 'rule': u['rule']['name'],
                'detached': u['detached'], 'path': u['output']['path'], 'keep_range': u['keep_range'],
                'record_at': u['record_at'],
                'parts': len(u['parts']), 'last_error': u['last_error'],
                'bundled': [{k: b[k] for k in ('station', 'start', 'end', 'title', 'reason')} for b in u['bundled']]}

    @mcp.tool()
    def reserve_once(station: str, start: str, end: str, template: dict | None = None,
                     name: str | None = None) -> dict:
        """「この回だけ」予約する。ルールは作らない。放送は search_programs の station / start / end で指定する。
        template（album/title/filename/storage_dir）を省略した項目は、設定画面の「この回だけ録音」の保存先とタグ（未設定なら既定値）。artist は指定できない（放送ごとの出演者）。
        すでにルールで予約されている放送なら、その予約を返す（取り消し済みなら予約に戻す）。
        戻り値は予約と、それを含む録音予定（upcoming。保存先と録音開始時刻）。"""
        res = api('POST', '/api/reservations/once', json={'station': station, 'start': start, 'end': end,
                                                          'template': template, 'name': name})
        job = next((u for u in api('GET', '/api/upcoming') if any(p['id'] == res['id'] for p in u['parts'])), None)
        return {'reservation': {k: res[k] for k in ('id', 'station', 'start', 'end', 'title', 'state',
                                                    'adopted_rule_name', 'detached', 'record_at')},
                'upcoming': _brief_job(job) if job else None}

    @mcp.tool()
    def list_upcoming(days: int | None = None, rule_id: int | None = None) -> list[dict]:
        """予約予定（録音ジョブ単位。連結は1件）。record_at は録音を始める時刻（放送終了後）。"""
        res = api('GET', '/api/upcoming', params={'days': days} if days else None)
        return [_brief_job(u) for u in res if rule_id is None or (u['rule']['id'] == rule_id and not u['detached'])]

    @mcp.tool()
    def cancel_reservation(reservation_ids: list[int]) -> list[dict]:
        """予約を取り消す（この回だけ録らない）。ルールは変わらない。連結ジョブは全枠の id を渡す。"""
        return [api('POST', f'/api/reservations/{i}/cancel') for i in reservation_ids]

    @mcp.tool()
    def recording_history(status: str | None = None, rule_id: int | None = None, limit: int = 50) -> list[dict]:
        """録音履歴（新しい順）。status: success / failed。失敗には理由（reason）がある。
        dedupe は内容による集約の記録: state が merged（重複として into の録音に集約し、ファイルを moved_to に移した）/
        duplicate（重複と判定したが移していない）/ kept（重複を集約して残した方。merged に集約した録音）/ restored（集約を取り消した）。
        deleted があれば録音ファイルは削除済み（at: 時刻、by: user は利用者が削除、quarantine_days は重複の保存期間の経過、path: 削除したファイル）。
        削除済みの重複は集約を取り消せない。
        evidence / comparisons に判定根拠（ber: 音声指紋のビット誤り率、match_ratio: 一致ブロック率、offset_seconds: ずれ）がある。
        evidence.method が manual なら利用者が録音履歴から手動で集約した。
        rerecord は再録音の可否（available、期限 deadline、予約済みなら pending）。再録音・手動の集約は Web UI の録音履歴で行う。
        previous_id は同じ放送の前回の履歴（再録音した場合）。
        audio は録音ファイルの今の場所（available、path。重複として移した録音は移した先、再生できなければ reason）。再生・録音ファイルの削除は Web UI の録音履歴で行う。
        concat は録音の連結（集約とは別。別の部分の録音を開始順に1ファイルにつないだもの）の記録: sources があれば連結した録音
        （元の録音の一覧。元のファイルは重複置き場）。join は連結に選べるか（available / reason）と、連結した録音なら取り消せるか（undo）。
        連結・取り消しは Web UI の録音履歴で行う。
        cut はルールの残す範囲への切り出しの記録: made_at があれば range（分）だけを残し、元の録音は moved_to（重複置き場）にある。
        trim があれば利用者が録音履歴のトリムで範囲を決め直した（start / end は元の録音の先頭からの秒。今の範囲は range でなくこちら）。
        reason があれば切り出せずに全部残した。undone_at があれば元に戻した。original は元の録音がまだあるか（available / path / reason）。
        トリム・元に戻す・元の録音の再生は Web UI の録音履歴で行う（trim / uncut が可否）。"""
        params = {'limit': limit} | ({'status': status} if status else {}) | ({'rule_id': rule_id} if rule_id else {})
        return api('GET', '/api/history', params=params)

    @mcp.tool()
    def recommendations(limit: int = 20) -> list[dict]:
        """録音履歴からのおすすめ。各提案の reason と evidence（元にした録音履歴）を利用者に必ず添える。
        提案は放送回の単位。同じ放送回が複数局にあれば代表局の program と、ほかの局（other_stations）を返す。
        program の項目は search_programs と同じ。recordable は今から録音できるか（other_stations にも付く）。
        予約済みの放送回（どれかの局で予約済み）は出ない（取り消した予約は reservation に cancelled と出る）。"""
        res = api('GET', '/api/recommendations', params={'limit': limit})
        return [{'kind': r['kind'], 'reason': r['reason'], 'evidence': r['evidence'],
                 'program': _brief_program(r['program']),
                 'other_stations': r['other_stations']} for r in res]

    return mcp


def main() -> None:
    import logging
    logging.getLogger('httpx').setLevel(logging.WARNING)
    build().run('stdio')


if __name__ == '__main__':
    main()
