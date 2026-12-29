import pytest
from fastapi.testclient import TestClient

from radiko_service.server import create_app

from .helpers import make_service, prog
from .test_core import stations_basic


@pytest.fixture
def client(tmp_path):
    svc, clock = make_service(tmp_path, stations_basic(), favorites=['LFR'])
    svc.fetch_programs()
    return TestClient(create_app(svc)), svc, clock


def test_rejects_outside_lan(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    c = TestClient(create_app(svc), client=('203.0.113.5', 1234))
    assert c.get('/api/meta').status_code == 403
    c = TestClient(create_app(svc), client=('192.168.1.20', 1234))
    assert c.get('/api/meta').status_code == 200


def test_token(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    svc.cfg.server.api_token = 'secret'
    c = TestClient(create_app(svc), client=('192.168.1.20', 1234))
    assert c.get('/api/auth').json() == {'token_required': True}
    assert c.get('/api/meta').status_code == 401
    assert c.get('/api/meta', headers={'Authorization': 'Bearer secret'}).status_code == 200
    assert c.get('/').status_code == 200   # UI 自体は読める（API でトークンを求める）


def test_guide_detail_search(client):
    c, _, _ = client
    assert c.get('/api/meta').json()['favorites'] == ['LFR']
    st = c.get('/api/stations').json()
    assert {s['id']: s['favorite'] for s in st} == {'LFR': True, 'OBC': False}
    g = c.get('/api/guide', params={'station': 'LFR', 'date': '20260105'}).json()
    assert [p['title'] for p in g] == ['オードリーのオールナイトニッポン', '三四郎のオールナイトニッポン0']  # 5時区切り
    d = c.get('/api/program', params={'station': 'LFR', 'start': '20260106010000', 'end': '20260106030000'}).json()
    assert d['station_name'] == 'LFR' and d['reservation'] is None and d['recordable']
    assert c.get('/api/program', params={'station': 'LFR', 'start': '1', 'end': '2'}).status_code == 404
    s = c.get('/api/programs/search', params={'q': '三四郎'}).json()
    assert len(s) == 3


def test_rule_flow_propose_dryrun_add_update_keep_delete(client):
    c, svc, _ = client
    key = {'station': 'LFR', 'start': '20260106030000', 'end': '20260106043000'}
    rule = c.post('/api/rules/propose', json=key).json()
    assert rule['condition']['and'][2] == {'field': 'weekday', 'op': 'exact', 'value': '火'}
    dr = c.post('/api/rules/dry-run', json={'rule': rule}).json()
    assert [m['start'] for m in dr['matches']] == ['20260106030000', '20260113030000']
    assert len(dr['impact']['added']) == 2
    bad = c.post('/api/rules/dry-run', json={'rule': {**rule, 'condition': {'field': 'title', 'op': 'regex', 'value': '('}}})
    assert bad.status_code == 400 and '正規表現' in bad.json()['detail']
    created = c.post('/api/rules', json={'rule': rule}).json()
    rid = created['id']
    up = c.get('/api/upcoming').json()
    assert len(up) == 2 and up[0]['output']['path'] == '三四郎のオールナイトニッポン0/2026/三四郎のオールナイトニッポン0_20260106.m4a'
    # 変更: 月曜に → 2件消える。1件残す
    new = {**rule, 'condition': {'and': rule['condition']['and'][:2] + [{'field': 'weekday', 'op': 'exact', 'value': '月'}]}}
    dr = c.post('/api/rules/dry-run', json={'rule': new, 'replace_id': rid}).json()
    removed = dr['impact']['removed']
    assert len(removed) == 2
    r = c.put(f'/api/rules/{rid}', json={'rule': new, 'keep': [removed[0]['reservation_id']]})
    assert r.status_code == 200
    up = c.get('/api/upcoming').json()
    assert len(up) == 1 and up[0]['detached']
    rules = c.get('/api/rules').json()
    assert rules[0]['upcoming_count'] == 0
    dr = c.post('/api/rules/dry-run', json={'replace_id': rid, 'remove': True}).json()
    assert dr['impact']['removed'] == []
    assert c.delete(f'/api/rules/{rid}').status_code == 200
    assert c.get('/api/rules').json() == []
    assert len(c.get('/api/upcoming').json()) == 1   # 写しの予約は残る


def test_reserve_once_cancel_restore(client):
    c, _, _ = client
    key = {'station': 'OBC', 'start': '20260106030000', 'end': '20260106043000'}
    r = c.post('/api/reservations/once', json=key).json()
    assert r['state'] == 'scheduled'
    assert c.post(f'/api/reservations/{r["id"]}/cancel').json()['state'] == 'cancelled'
    assert c.get('/api/upcoming').json() == []
    assert len(c.get('/api/upcoming', params={'include_cancelled': True}).json()) == 1
    assert c.post(f'/api/reservations/{r["id"]}/cancel').status_code == 400
    assert c.post(f'/api/reservations/{r["id"]}/restore').json()['state'] == 'scheduled'


def test_health_history_index(client):
    c, _, _ = client
    h = c.get('/api/health').json()
    assert h['fetch']['ok'] and h['programs'] == 4
    assert c.get('/api/history').json() == []
    assert 'app.js' in c.get('/').text
    assert c.get('/static/app.js').status_code == 200


def test_recommendations_with_evidence(tmp_path):
    data = {'LFR': [
        prog(title='三四郎のオールナイトニッポン0', pfm='三四郎（小宮浩信、相田周二）', start='20260106030000', end='20260106043000'),
        prog(title='三四郎のオールナイトニッポン0', pfm='三四郎（小宮浩信、相田周二）', start='20260113030000', end='20260113043000'),
        prog(title='三四郎の年末スペシャル', pfm='三四郎、ゲスト', start='20260110200000', end='20260110220000'),
        prog(title='関係ない番組', pfm='だれか', start='20260110220000', end='20260110230000'),
    ]}
    svc, clock = make_service(tmp_path, data)
    svc.fetch_programs()
    for start in ('20251230030000', '20260102030000'):
        svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': start, 'end': start, 'title': '三四郎のANN0 過去',
                            'pfm': '三四郎（小宮浩信、相田周二）', 'rule_name': 'x', 'status': 'success',
                            'finished_at': start})
    c = TestClient(create_app(svc))
    rec = c.get('/api/recommendations').json()
    titles = [(r['kind'], r['program']['title']) for r in rec]
    assert titles[0] == ('special', '三四郎の年末スペシャル')
    assert ('performer', '三四郎のオールナイトニッポン0') in titles
    assert all(t != '関係ない番組' for _, t in titles)
    assert rec[0]['evidence'][0]['title'] == '三四郎のANN0 過去' and '三四郎' in rec[0]['reason']


def test_history_limit_returns_latest(client):
    # 録音履歴の表示件数（画面の 10 / 50 / 100 / 200 件）は limit で直近の N 件を返すことに依る
    c, svc, _ = client
    for i in range(12):
        svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': f'202601{i + 1:02d}010000',
                            'end': f'202601{i + 1:02d}020000', 'title': f'回{i}', 'status': 'success' if i % 2 else 'failed',
                            'finished_at': f'202601{i + 1:02d}020500'})
    got = c.get('/api/history', params={'limit': 10}).json()
    assert [x['title'] for x in got] == [f'回{i}' for i in range(11, 1, -1)]
    got = c.get('/api/history', params={'limit': 3, 'status': 'success'}).json()
    assert [x['title'] for x in got] == ['回11', '回9', '回7']
    assert len(c.get('/api/history', params={'limit': 200}).json()) == 12
