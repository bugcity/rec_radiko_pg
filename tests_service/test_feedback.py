"""実運用の修正依頼（2026-12-28）: ルール名の表示、artist は放送ごとの出演者、履歴のタグ。"""
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from radiko_service.core import Invalid
from radiko_service.db import Database
from radiko_service.models import Rule
from radiko_service.server import create_app

from .helpers import make_service, prog, title_rule
from .test_core import contains, stations_basic


def rename(svc, rid, name):
    svc.update_rule(rid, svc.rule_from_input({'name': name}, base=svc.get_rule(rid)))


# ---------------- 2. ルール名の変更が予約予定に反映される ----------------

def test_rename_is_shown_in_upcoming_guide_and_reservation(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    svc.fetch_programs()
    rid = svc.add_rule(Rule.from_dict(title_rule('LFR', '三四郎')))['id']
    rename(svc, rid, '三四郎 ANN0')
    up = svc.upcoming()
    assert {u['rule']['name'] for u in up} == {'三四郎 ANN0'}
    assert {p['adopted_rule_name'] for u in up for p in u['parts']} == {'三四郎 ANN0'}
    g = svc.guide('LFR', '20260105')
    assert [p['reservation']['adopted_rule_name'] for p in g if p['reservation']] == ['三四郎 ANN0']


def test_rename_is_shown_for_reservations_kept_with_old_settings(tmp_path):
    # 変更で由来がなくなり、変更前のルールを写しとして残した予約も、元のルールの今の名前で出す
    svc, _ = make_service(tmp_path, stations_basic())
    svc.fetch_programs()
    rid = svc.add_rule(Rule.from_dict({'name': '三四郎', 'condition': contains('三四郎'),
                                       'preferred_stations': ['LFR']}))['id']
    keep_id = svc.upcoming()[0]['parts'][0]['id']
    narrowed = svc.rule_from_input({'condition': {'and': [contains('三四郎'),
                                                          {'field': 'weekday', 'op': 'exact', 'value': '月'}]}},
                                   base=svc.get_rule(rid))
    svc.update_rule(rid, narrowed, keep=[keep_id])
    rename(svc, rid, '三四郎（改名）')
    up = svc.upcoming()
    assert len(up) == 1 and up[0]['detached']
    assert up[0]['rule'] == {'id': rid, 'name': '三四郎（改名）'}
    assert up[0]['parts'][0]['adopted_rule_name'] == '三四郎（改名）'
    # 録音設定は写し（変更前のルール）のまま
    assert svc.db.reservation(keep_id).snapshot['condition'] == contains('三四郎')
    # 元のルールを消したら、写しに記録した名前を出す
    svc.remove_rule(rid, keep='all')
    assert svc.upcoming()[0]['rule']['name'] == '三四郎'


def test_reserve_once_keeps_its_own_name(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    svc.fetch_programs()
    svc.add_rule(Rule.from_dict(title_rule('LFR', '三四郎')))
    svc.reserve_once(('LFR', '20260106010000', '20260106030000'))
    names = {u['start']: u['rule']['name'] for u in svc.upcoming()}
    assert names['20260106010000'] == 'この回だけ: オードリーのオールナイトニッポン'


def test_rename_via_api(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    svc.fetch_programs()
    c = TestClient(create_app(svc))
    rid = c.post('/api/rules', json={'rule': title_rule('LFR', '三四郎')}).json()['id']
    rule = c.get(f'/api/rules/{rid}').json()
    rule['name'] = '改名'
    assert c.put(f'/api/rules/{rid}', json={'rule': rule, 'keep': []}).status_code == 200
    assert {u['rule']['name'] for u in c.get('/api/upcoming').json()} == {'改名'}


# ---------------- 3. artist は放送ごとの出演者 ----------------

def guests():
    return {'LFR': [
        prog(title='オードリーのオールナイトニッポン', pfm='オードリー、ゲストA', start='20260106010000', end='20260106030000'),
        prog(title='オードリーのオールナイトニッポン', pfm='オードリー、ゲストB', start='20260113010000', end='20260113030000'),
    ]}


def test_artist_follows_each_broadcast(tmp_path):
    svc, _ = make_service(tmp_path, guests())
    svc.fetch_programs()
    rid = svc.add_rule(Rule.from_dict(title_rule('LFR', 'オードリー', template={
        'album': 'オードリーのANN', 'title': '%Y-%m-%d', 'storage_dir': '{album}/%Y'})))['id']
    assert [u['output']['artist'] for u in svc.upcoming()] == ['オードリー、ゲストA', 'オードリー、ゲストB']
    dr = svc.dry_run(svc.get_rule(rid), replace_id=rid)
    assert [m['output']['artist'] for m in dr['matches']] == ['オードリー、ゲストA', 'オードリー、ゲストB']


def test_rule_cannot_set_artist(tmp_path):
    svc, _ = make_service(tmp_path, guests())
    svc.fetch_programs()
    with pytest.raises(Invalid, match='artist'):
        svc.add_rule(Rule.from_dict(title_rule('LFR', 'オードリー', template={'artist': 'オードリー'})))
    with pytest.raises(Invalid, match='artist'):
        svc.reserve_once(('LFR', '20260106010000', '20260106030000'), template={'artist': 'x'})
    c = TestClient(create_app(svc))
    r = c.post('/api/rules/dry-run', json={'rule': title_rule('LFR', 'オードリー', template={'artist': 'x'})})
    assert r.status_code == 400 and 'artist' in r.json()['detail']


def test_propose_rule_does_not_fix_artist(tmp_path):
    svc, _ = make_service(tmp_path, guests())
    svc.fetch_programs()
    rule = svc.propose_rule(('LFR', '20260106010000', '20260106030000'))
    assert 'artist' not in rule['template']


def test_existing_db_drops_fixed_artist(tmp_path):
    # 以前の形式（移行で artist を固定した）のルールと写しを、起動時に変換する
    svc, _ = make_service(tmp_path, guests())
    svc.fetch_programs()
    rid = svc.add_rule(Rule.from_dict(title_rule('LFR', 'オードリー', template={
        'album': 'オードリーのANN', 'title': '%Y-%m-%d', 'storage_dir': '{album}/%Y'})))['id']
    keep_id = svc.upcoming()[1]['parts'][0]['id']
    legacy = {'artist': 'オードリー', 'album': 'オードリーのANN', 'title': '%Y-%m-%d',
              'filename': 'オードリーのANN_%Y%m%d', 'storage_dir': '{artist}/%Y'}
    con = sqlite3.connect(svc.cfg.db_path)
    con.execute('UPDATE rules SET template = ? WHERE id = ?', (json.dumps(legacy, ensure_ascii=False), rid))
    snap = {**svc.get_rule(rid).to_dict(), 'template': legacy}
    con.execute('UPDATE reservations SET snapshot = ? WHERE id = ?', (json.dumps(snap, ensure_ascii=False), keep_id))
    con.commit()
    con.close()

    svc.db = Database(svc.cfg.db_path)   # 再起動
    expected = {'album': 'オードリーのANN', 'title': '%Y-%m-%d', 'filename': 'オードリーのANN_%Y%m%d',
                'storage_dir': 'オードリー/%Y'}
    assert svc.get_rule(rid).template == expected
    assert svc.db.reservation(keep_id).snapshot['template'] == expected
    up = svc.upcoming()
    assert [u['output']['artist'] for u in up] == ['オードリー、ゲストA', 'オードリー、ゲストB']
    assert [u['output']['path'] for u in up] == ['オードリー/2026/オードリーのANN_20260106.m4a',
                                                 'オードリー/2026/オードリーのANN_20260113.m4a']   # 保存先は変わらない
    assert Database(svc.cfg.db_path).drop_fixed_artist() == 0   # 冪等


# ---------------- 4. 録音履歴のタグ ----------------

def test_history_api_returns_tags_and_old_rows_have_none(tmp_path):
    svc, _ = make_service(tmp_path, guests())
    base = {'reservation_ids': [1], 'station': 'LFR', 'start': '20260106010000', 'end': '20260106030000',
            'title': 'x', 'rule_id': None, 'rule_name': 'r', 'status': 'success', 'finished_at': '20260106030500'}
    svc.db.add_history({**base, 'tags': {'artist': 'a', 'album': 'b', 'title': 't'}})
    con = sqlite3.connect(svc.cfg.db_path)   # 列を足す前の履歴（tags の既定値）
    con.execute("INSERT INTO history (reservation_ids, station, start, end, title, status, finished_at)"
                " VALUES ('[]', 'LFR', '20251230010000', '20251230030000', 'old', 'success', '20260101000000')")
    con.commit()
    con.close()
    h = TestClient(create_app(svc)).get('/api/history').json()
    assert [x['tags'] for x in h] == [{'artist': 'a', 'album': 'b', 'title': 't'}, {}]


def test_history_shows_current_rule_name(tmp_path):
    svc, _ = make_service(tmp_path, guests())
    svc.fetch_programs()
    rid = svc.add_rule(Rule.from_dict(title_rule('LFR', 'オードリー')))['id']
    base = {'reservation_ids': [1], 'station': 'LFR', 'start': '20260106010000', 'end': '20260106030000',
            'title': 'x', 'status': 'success', 'finished_at': '20260106030500'}
    svc.db.add_history({**base, 'rule_id': rid, 'rule_name': 'オードリー'})
    svc.db.add_history({**base, 'rule_id': 999, 'rule_name': '消したルール'})
    rename(svc, rid, 'オードリー ANN')
    assert {h['rule_id']: h['rule_name'] for h in svc.history()} == {rid: 'オードリー ANN', 999: '消したルール'}


def test_existing_history_table_gets_tags_column(tmp_path):
    path = tmp_path / 'old.sqlite'
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE history (id INTEGER PRIMARY KEY AUTOINCREMENT, reservation_ids TEXT NOT NULL, station TEXT NOT NULL,
      start TEXT NOT NULL, end TEXT NOT NULL, title TEXT NOT NULL, pfm TEXT NOT NULL DEFAULT '',
      genre TEXT NOT NULL DEFAULT '', rule_id INTEGER, rule_name TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
      reason TEXT NOT NULL DEFAULT '', filepath TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
      parts TEXT NOT NULL DEFAULT '[]', finished_at TEXT NOT NULL);
    INSERT INTO history (reservation_ids, station, start, end, title, status, finished_at)
      VALUES ('[]', 'LFR', '1', '2', 'old', 'success', '20260101000000');
    """)
    c.commit()
    c.close()
    assert Database(path).history()[0]['tags'] == {}
