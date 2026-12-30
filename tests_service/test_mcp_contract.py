"""MCP の全ツールが読む項目を、API がどの状態でも返すこと（項目が欠けると MCP は KeyError になる）。

定義: 項目は API が保証し、MCP は補わない。番組を返す API はすべて Service.program_dicts で作る。
番組表は実データ（LXC 124、2027-01-01 の新春特番。局ごとに枠と表記が違う）に相当するもの。
"""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from radiko_service.mcp_server import build
from radiko_service.models import RES_FAILED
from radiko_service.server import create_app

from .helpers import prog
from .test_mcp import EXPECTED_TOOLS, call
from .test_recommend import PFM, T0, T1, T3, T45, build_split

PROGRAM_KEYS = {'station', 'start', 'end', 'title', 'pfm', 'weekday', 'genre', 'recordable', 'desc', 'reservation'}
JOB_KEYS = {'reservation_ids', 'station', 'start', 'end', 'title', 'state', 'rule', 'detached', 'path', 'keep_range',
            'record_at', 'parts', 'last_error', 'bundled'}
# 聴取期限（開始から7日）の60分前を過ぎた放送。検索の対象にはまだ入る
EXPIRED = ('LFR', '20261223123000', '20261223140000')


@pytest.fixture
def env(tmp_path):
    svc = build_split(tmp_path, extra={'LFR': [
        prog(title='三四郎の昼特番', pfm=PFM, start=EXPIRED[1], end=EXPIRED[2])]})
    client = TestClient(create_app(svc))
    return svc, client, build(client)


def rule(**kw) -> dict:
    return {'name': '三四郎', 'condition': {'field': 'pfm', 'op': 'contains', 'value': '三四郎'},
            'preferred_stations': ['LFR'], 'bundle_overlaps': True, 'active_from': '20261230120000', **kw}


def test_recommendations_usecase(env):
    _, client, m = env
    recs = call(m, 'recommendations')
    assert [(r['program']['station'], r['program']['start']) for r in recs] == [('LFR', T0), ('LFR', T1), ('LFR', T3)]
    for r in recs:
        assert set(r) == {'kind', 'reason', 'evidence', 'program', 'other_stations'} and r['reason'] and r['evidence']
        assert set(r['program']) == PROGRAM_KEYS
        assert r['program']['recordable'] is True and r['program']['reservation'] is None
    assert {'station': 'RNB', 'start': T1, 'end': T45, 'recordable': True} in recs[1]['other_stations']
    # limit で絞っても同じ
    assert call(m, 'recommendations', limit=1) == recs[:1]
    # 提案をそのまま予約でき、予約するとその放送回は出なくなる
    p = recs[1]['program']
    call(m, 'reserve_once', station=p['station'], start=p['start'], end=p['end'])
    assert [r['program']['start'] for r in call(m, 'recommendations')] == [T0, T3]


def test_program_is_same_in_every_api(env):
    """おすすめの番組は、番組検索・番組表・番組の詳細と同じ項目・同じ値（取り消した予約も含む）。"""
    svc, client, m = env
    svc.cancel(svc.reserve_once(('LFR', T1, T3))['id'])
    found = {(p['station'], p['start'], p['end']): p for p in client.get('/api/programs/search').json()}
    recs = client.get('/api/recommendations').json()
    assert len(recs) == 3
    for r in recs:
        p = r['program']
        key = (p['station'], p['start'], p['end'])
        assert p == found[key]
        assert p in client.get('/api/guide', params={'station': key[0], 'date': '20261231'}).json()
        detail = client.get('/api/program', params=dict(zip(('station', 'start', 'end'), key))).json()
        assert p.items() <= detail.items()
        for o in r['other_stations']:
            assert o['recordable'] == found[o['station'], o['start'], o['end']]['recordable']
    states = {r['program']['start']: r['program']['reservation'] for r in call(m, 'recommendations')}
    assert states[T0] is None and states[T1]['state'] == 'cancelled'


def test_recordable_is_the_reservation_deadline(env):
    """recordable の値は「この回だけ」を受け付けるかと同じ。境界（締め切りちょうど）も含む。"""
    svc, client, m = env
    got = {(p['station'], p['start'], p['end']): p['recordable'] for p in call(m, 'search_programs', query='三四郎')}
    assert got[EXPIRED] is False and got['LFR', T1, T3] is True
    with pytest.raises(Exception, match='期限を過ぎている'):
        call(m, 'reserve_once', station=EXPIRED[0], start=EXPIRED[1], end=EXPIRED[2])
    s = svc.settings
    deadline = s.deadline(EXPIRED[1])
    for d in (timedelta(seconds=-1), timedelta(0), timedelta(microseconds=-1), timedelta(seconds=1)):
        now = deadline + d
        assert s.recordable(EXPIRED[1], now) == (EXPIRED[1] > s.recordable_after(now)) == (d < timedelta(0))


def test_every_tool_reads_only_guaranteed_fields(env):
    """全ツールを、束ね・連結・残す範囲・写し・取消・失敗のある状態で呼ぶ。"""
    svc, client, m = env
    used = set()

    def tool(name, **a):
        used.add(name)
        return call(m, name, **a)

    assert all(set(p) == PROGRAM_KEYS for p in tool('search_programs', query='三四郎'))
    assert len(tool('recommendations')) == 3
    r = rule(series_key='新春', keep_range={'start': 1, 'end': 9})
    dr = tool('dry_run_rule', rule=r)
    assert dr['matches'] and dr['impact']['added']
    added = tool('add_rule', rule=r)
    rid = added['rule']['id']
    jobs = tool('list_upcoming')
    assert jobs and added['upcoming'] == jobs and all(set(j) == JOB_KEYS for j in jobs)
    # 束ねた元・連結・残す範囲がそろった予約予定で確かめている
    assert any(b['reason'] for j in jobs for b in j['bundled'])
    assert any(j['parts'] > 1 for j in jobs) and all(j['keep_range'] for j in jobs)
    # ルールで予約した放送・束ねた元の放送の検索
    states = [p['reservation'] for p in tool('search_programs', query='三四郎')]
    assert any(s and s['rule'] == '三四郎' for s in states) and None in states
    assert tool('list_rules')[0]['id'] == rid
    # すでにルールで予約済みの放送の reserve_once はその予約と、それを含むジョブを返す
    once = tool('reserve_once', station='LFR', start=T1, end=T3)
    assert set(once['upcoming']) == JOB_KEYS and once['reservation']['id'] in once['upcoming']['reservation_ids']
    # 取消
    done = tool('cancel_reservation', reservation_ids=[once['reservation']['id']])
    assert done[0]['state'] == 'cancelled'
    assert any(s and s['state'] == 'cancelled' for s in
               (p['reservation'] for p in tool('search_programs', query='三四郎')))
    # ルールを変え、消える予約を写しで残す
    upd = tool('update_rule', rule_id=rid, keep='all',
               changes={'condition': {'field': 'title', 'op': 'exact', 'value': '一致しない'}})
    assert upd['upcoming'] == []
    kept = tool('list_upcoming', days=30)
    assert kept and all(j['detached'] and set(j) == JOB_KEYS for j in kept)
    assert tool('remove_rule', rule_id=rid, keep='all')['removed'] == rid
    assert len(tool('list_upcoming')) == len(kept)
    # 失敗が確定した予約と履歴
    svc._fail(svc.jobs()[0], 'テスト')
    assert {s['state'] for s in (p['reservation'] for p in tool('search_programs', query='三四郎')) if s} >= {RES_FAILED}
    failed = tool('recording_history', status='failed')
    assert failed[0]['reason'] == 'テスト' and tool('recording_history')
    tool('recommendations')
    assert used == EXPECTED_TOOLS
