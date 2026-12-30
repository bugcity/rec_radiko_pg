"""局の優先順位の編集: service.yaml の station_priority を初期値にし、画面で保存すると再起動なしで代表局評価に反映する。"""
from fastapi.testclient import TestClient

from radiko_service import config as config_mod
from radiko_service.core import Service
from radiko_service.db import Database
from radiko_service.server import create_app

from .helpers import Clock, FakeClient, prog
from .test_settings import YAML

URL = '/api/settings/station-priority'
S, E = '20260106010000', '20260106030000'
YAML_VALUE = ['LFR', 'OBC']


def start(tmp_path):
    """service.yaml から起動する（再起動はもう一度呼ぶ）。4局で同じ放送回を流す。"""
    path = tmp_path / 'service.yaml'
    if not path.exists():
        path.write_text(YAML + 'station_priority: [LFR, OBC]\n')
    cfg = config_mod.load(path, env={})
    cfg.fetch.request_interval_seconds = 0
    cfg.notify.method = 'none'
    data = {st: [prog(station=st, title='特番 合同企画', pfm='出演 太郎', start=S, end=E)] for st in ('CBC', 'LFR', 'OBC', 'SBC')}
    svc = Service(cfg, Database(cfg.db_path), FakeClient(data), Clock('20260105120000'))
    svc.fetch_programs()
    return svc, TestClient(create_app(svc))


def add_history(svc):
    for d in ('20251230030000', '20260102030000'):
        svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': d, 'end': d, 'title': '過去の番組',
                            'pfm': '出演 太郎', 'rule_name': 'x', 'status': 'success', 'finished_at': d})


def add_rule(c):
    r = c.post('/api/rules', json={'rule': {'name': '合同', 'condition': {'field': 'title', 'op': 'contains', 'value': '合同企画'}}})
    assert r.status_code == 200, r.text


def representative(c):
    r, = c.get('/api/recommendations').json()
    return r['program']['station'], [o['station'] for o in r['other_stations']]


def reserved(svc):
    return [r.station for r in svc.db.reservations() if r.state == 'scheduled']


def test_initial_value_is_service_yaml(tmp_path):
    _, c = start(tmp_path)
    assert c.get(URL).json() == {'station_priority': YAML_VALUE, 'defaults': YAML_VALUE, 'saved': False}


def test_save_applies_to_representative_without_restart_and_persists(tmp_path):
    svc, c = start(tmp_path)
    add_history(svc)
    assert representative(c) == ('LFR', ['OBC', 'CBC', 'SBC'])
    # 追加と並び替え
    r = c.put(URL, json={'station_priority': ['SBC', 'OBC', 'LFR']}).json()
    assert r == {'station_priority': ['SBC', 'OBC', 'LFR'], 'defaults': YAML_VALUE, 'saved': True}
    assert representative(c) == ('SBC', ['OBC', 'LFR', 'CBC'])
    # 削除
    c.put(URL, json={'station_priority': ['OBC']})
    assert representative(c) == ('OBC', ['CBC', 'LFR', 'SBC'])
    # 再起動後も保持し、service.yaml は書き換えない
    _, c = start(tmp_path)
    assert c.get(URL).json()['station_priority'] == ['OBC'] and representative(c)[0] == 'OBC'
    assert 'station_priority: [LFR, OBC]' in (tmp_path / 'service.yaml').read_text()
    # 空も保存できる（局コード順）。戻すと service.yaml の値
    assert c.put(URL, json={'station_priority': []}).json()['saved'] is True
    assert representative(c)[0] == 'CBC'
    assert c.delete(URL).json() == {'station_priority': YAML_VALUE, 'defaults': YAML_VALUE, 'saved': False}
    assert representative(c)[0] == 'LFR'


def test_preview_shows_reservation_impact_and_save_applies_it(tmp_path):
    svc, c = start(tmp_path)
    add_rule(c)
    assert reserved(svc) == ['LFR']
    im = c.post(URL + '/preview', json={'station_priority': ['SBC']}).json()['impact']
    assert [(x['station_before'], x['station_after']) for x in im['station_changed']] == [('LFR', 'SBC')]
    assert im['added'] == im['removed'] == im['adopted_changed'] == []
    # 影響を見るだけでは何も変わらない
    assert reserved(svc) == ['LFR'] and c.get(URL).json()['saved'] is False
    c.put(URL, json={'station_priority': ['SBC']})
    assert reserved(svc) == ['SBC']
    # 省くと service.yaml の値に戻したときの影響
    im = c.post(URL + '/preview', json={}).json()['impact']
    assert [(x['station_before'], x['station_after']) for x in im['station_changed']] == [('SBC', 'LFR')]
    c.delete(URL)
    assert reserved(svc) == ['LFR']


def test_preview_shows_rerecording_of_recorded_broadcast(tmp_path):
    """録音済みの放送回の代表局が変わると、別の局の予約が増える。影響範囲の「増える」に出る。"""
    svc, c = start(tmp_path)
    add_rule(c)
    r, = svc.db.reservations()
    r.state = 'done'
    svc.db.save_reservation(r, svc.now_str())
    im = c.post(URL + '/preview', json={'station_priority': ['SBC']}).json()['impact']
    assert [x['station'] for x in im['added']] == ['SBC'] and im['station_changed'] == []


def test_invalid_values_are_rejected_and_not_saved(tmp_path):
    svc, c = start(tmp_path)
    c.put(URL, json={'station_priority': ['OBC']})
    for body in ({'station_priority': 'LFR'}, {'station_priority': None}, {'station_priority': [1]},
                 {'station_priority': ['LFR', 'LFR']}, {'station_priority': ['LFR', 'NOPE']}, {}):
        assert c.put(URL, json=body).status_code == 400, body
    assert c.post(URL + '/preview', json={'station_priority': ['NOPE']}).status_code == 400
    assert c.get(URL).json()['station_priority'] == svc.settings.station_priority == ['OBC']
