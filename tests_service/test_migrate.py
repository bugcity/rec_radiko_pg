import io
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient

from radiko_service import conditions, migrate
from radiko_service.models import Rule
from radiko_service.server import create_app

from .helpers import make_service, prog, weekly_xml

ROOT = Path(__file__).resolve().parent.parent
NOW = '20260105120000'


def test_convert_sample_radio_yaml():
    radio = yaml.safe_load((ROOT / 'radio.sample.yaml').read_text(encoding='utf-8'))
    rules, notes = migrate.convert(radio, NOW)
    fixed_artist = sum('artist' in cf for cf in radio)
    assert fixed_artist and notes == [f'artist を固定していた {fixed_artist} 件は artist を移さない'
                                      '（放送ごとの出演者になる。保存先などの {artist} は固定の値に置き換えた）']
    assert all('artist' not in r['template'] for r in rules)
    word_cf = radio[0]['words_by_mode']['contains']
    assert len(rules) == len(word_cf) + len(radio) - 1   # ワードごとに1ルール + 決め打ち
    for r in rules:
        conditions.validate(r['condition'])
        Rule.from_dict(r)
    word_rules = [r for r in rules if r['name'].startswith('ワード: ')]
    assert [r['name'] for r in word_rules] == ['ワード: ' + w for w in word_cf]
    for r in word_rules:
        assert r['priority'] == 0 and r['template'] == {}
        assert r['bundle_overlaps'] is True              # 現行の「同日・同一ワードで最長1件」の後継
        assert r['condition']['and'][0]['or'][0] == {'field': 'station', 'op': 'exact', 'value': 'LFR'}
    audrey = next(r for r in word_rules if r['name'] == 'ワード: オードリー')
    assert audrey['condition']['and'][1] == {'or': [{'field': 'title', 'op': 'contains', 'value': 'オードリー'},
                                                    {'field': 'pfm', 'op': 'contains', 'value': 'オードリー'}]}
    audee = next(r for r in rules if r['name'] == 'AuDee CONNECT')
    assert audee['condition'] == {'and': [
        {'field': 'station', 'op': 'exact', 'value': 'FMT'},
        {'field': 'title', 'op': 'contains', 'value': 'AuDee CONNECT'},
        {'field': 'weekday', 'op': 'exact', 'value': '火'}]}
    assert audee['template'] == {'album': 'AuDee CONNECT', 'title': '%Y-%m-%d',
                                 'filename': 'AuDee_CONNECT_%Y%m%d', 'storage_dir': '{album}/%Y'}
    assert audee['priority'] == 10 and audee['series_key'] == 'AuDee CONNECT' and audee['active_from'] == NOW
    assert 'bundle_overlaps' not in audee               # 決め打ちには付けない
    samaraji = next(r for r in rules if r['name'] == 'さまぁ～ずのさまラジ')   # storage_dir '{artist}/%Y'
    assert samaraji['template']['storage_dir'] == 'さまぁ～ず/%Y'           # 固定の値を書き込み、保存先を変えない
    ann0 = next(r for r in rules if r['name'] == '三四郎のオールナイトニッポン0(ZERO)')
    assert len(ann0['condition']['and'][1]['or']) == 3   # radiko_title + aliases
    g = migrate.global_settings(radio)
    assert g['title_replace'] and g['key_strip_regex'][0] == r'第?\d+回$'


def test_convert_splits_words_into_rules():
    radio = [{'words_by_mode': {'contains': ['三四郎', '千鳥', 100], 'exact': ['オードリー', '千鳥']},
              'stations': ['LFR', 'OBC'], 'preferred_station_by_word': {'三四郎': 'LFR', 'オードリー': 'LFR'}},
             {'words_by_mode': {'contains': ['千鳥']}, 'stations': ['TBS']}]
    rules, _ = migrate.convert(radio, NOW)
    assert [(r['name'], r['preferred_stations']) for r in rules] == [
        ('ワード: 三四郎', ['LFR']), ('ワード: 千鳥', []), ('ワード: 100', []), ('ワード: オードリー', ['LFR']),
        ('ワード: 千鳥 #1', [])]
    assert all(r['bundle_overlaps'] for r in rules)
    leaves = {r['name']: r['condition']['and'][1]['or'] for r in rules}
    assert leaves['ワード: オードリー'] == [{'field': 'title', 'op': 'exact', 'value': 'オードリー'},
                                         {'field': 'pfm', 'op': 'exact', 'value': 'オードリー'}]
    # 同じワードが複数の演算子にあれば、その葉をすべて入れる
    assert {(l['op'], l['value']) for l in leaves['ワード: 千鳥']} == {('contains', '千鳥'), ('exact', '千鳥')}
    assert rules[4]['condition'] == {'and': [{'field': 'station', 'op': 'exact', 'value': 'TBS'}, {'or': [
        {'field': 'title', 'op': 'contains', 'value': '千鳥'}, {'field': 'pfm', 'op': 'contains', 'value': '千鳥'}]}]}


def test_redo_splits_bundled_word_rule(tmp_path):
    """以前の版が作ったまとめルールを、ワード単位のルールに置き換える。予約は消えず、取消も残る。"""
    data = {'LFR': [
        prog(title='オードリーのオールナイトニッポン', pfm='オードリー', start='20260106010000', end='20260106030000'),
        prog(title='三四郎のオールナイトニッポン0', pfm='三四郎', start='20260106030000', end='20260106043000'),
        prog(title='千鳥のラジオ', pfm='千鳥', start='20260105110000', end='20260105113000'),   # 放送済み・録音待ち
        prog(title='関係ない', pfm='', start='20260106050000', end='20260106060000'),
    ]}
    radio = [{'words_by_mode': {'contains': ['オードリー', '三四郎', '千鳥']}, 'stations': ['LFR']},
             {'station': 'LFR', 'radiko_title': '関係ない', 'title_match_mode': 'contains'}]
    svc, clock = make_service(tmp_path, data)
    svc.fetch_programs()
    c = TestClient(create_app(svc))
    out = io.StringIO()
    words = ['オードリー', '三四郎', '千鳥']
    leaves = [{'field': f, 'op': 'contains', 'value': w} for w in words for f in ('title', 'pfm')]
    bundled = {'name': 'ワード: オードリー、三四郎、千鳥', 'condition': {'and': [
        {'field': 'station', 'op': 'exact', 'value': 'LFR'}, {'or': leaves}]},
        'priority': 0, 'bundle_overlaps': True, 'active_from': '20260101000000'}
    c.post('/api/rules', json={'rule': bundled})
    single = {**bundled, 'name': 'ワード: 千鳥', 'condition': {'and': [
        {'field': 'station', 'op': 'exact', 'value': 'LFR'}, {'or': leaves[4:]}]}}
    single_id = c.post('/api/rules', json={'rule': single}).json()['id']
    title_rules, _ = migrate.convert(radio[1:], NOW)
    c.post('/api/rules', json={'rule': title_rules[0]})
    manual_id = c.post('/api/rules', json={'rule': {'name': '手で作った', 'condition': {
        'field': 'title', 'op': 'contains', 'value': '三四郎'}}}).json()['id']
    before = {(u['station'], u['start']): u['parts'][0]['id'] for u in c.get('/api/upcoming').json()}
    assert len(before) == 4
    audrey_res = before[('LFR', '20260106010000')]
    c.post(f'/api/reservations/{audrey_res}/cancel')

    rules, _ = migrate.convert(radio, NOW)
    assert migrate.do_import(c, rules, apply=True, out=io.StringIO()) == 1        # --redo なしは中止
    assert migrate.do_import(c, rules, apply=False, out=out, redo=True) == 0      # dry-run
    assert len(svc.db.rules()) == 4
    text = out.getvalue()
    assert '古いワードルール 2 件 → 新しいワードルール 3 件' in text and '消える予約 0 件' in text
    assert '触らない（同名の決め打ちがある）: 関係ない' in text

    # 影響範囲: 新しい変換に含まれないワードの予約は「消える」と出す
    fewer, _ = migrate.convert([{'words_by_mode': {'contains': ['オードリー', '三四郎']}, 'stations': ['LFR']}], NOW)
    out3 = io.StringIO()
    migrate.do_import(c, fewer, apply=False, out=out3, redo=True)
    assert '消える予約 1 件' in out3.getvalue() and '千鳥のラジオ' in out3.getvalue()

    assert migrate.do_import(c, rules, apply=True, out=io.StringIO(), redo=True) == 0
    got = {r.name: r for r in svc.db.rules()}
    assert sorted(got) == ['ワード: オードリー', 'ワード: 三四郎', 'ワード: 千鳥', '手で作った', '関係ない']
    assert got['ワード: 千鳥'].id == single_id                      # 同名は更新
    assert got['手で作った'].id == manual_id                       # 移行以外のルールは触らない
    for w in words:
        r = got['ワード: ' + w]
        assert r.active_from == '20260101000000' and r.bundle_overlaps   # 古いルールから引き継ぐ
        assert migrate._leaf_values(r.condition) == {w}
    after = {(u['station'], u['start']): u['parts'][0]['id'] for u in c.get('/api/upcoming').json()}
    assert after == {k: v for k, v in before.items() if v != audrey_res}   # 同じ予約がそのまま残る
    cancelled = svc.db.reservations('WHERE id = ?', (audrey_res,))[0]
    assert cancelled.state == 'cancelled' and cancelled.rule_ids == [got['ワード: オードリー'].id]
    # 2回目のやり直しは何も変えない
    out2 = io.StringIO()
    assert migrate.do_import(c, rules, apply=True, out=out2, redo=True) == 0
    assert '0 件追加、3 件更新、0 件削除した' in out2.getvalue()
    assert {r.name: r.id for r in svc.db.rules()} == {n: r.id for n, r in got.items()}


def test_convert_uses_last_record_at_for_title_rules():
    radio = [{'station': 'TBS', 'radiko_title': 'ハライチのターン！', 'series_key': 'ハライチのターン',
              'artist': 'a', 'album': 'b', 'title': 't', 'filename': 'f', 'storage_dir': 's'}]
    rules, _ = migrate.convert(radio, NOW, {'ハライチのターン': 20260101000000})
    assert rules[0]['active_from'] == '20260101000001'


def test_import_and_compare_with_current(tmp_path):
    data = {'LFR': [
        prog(title='オードリーのオールナイトニッポン', pfm='オードリー', start='20260106010000', end='20260106030000'),
        prog(title='三四郎のオールナイトニッポン0', pfm='三四郎', start='20260106030000', end='20260106043000'),
        prog(title='関係ない', pfm='', start='20260106050000', end='20260106060000'),
    ]}
    radio = [
        {'words_by_mode': {'contains': ['三四郎']}, 'stations': ['LFR']},
        {'station': 'LFR', 'radiko_title': 'オードリーのオールナイトニッポン', 'title_match_mode': 'contains',
         'artist': 'オードリー', 'album': 'オードリーのANN', 'series_key': 'オードリーのANN', 'title': '%Y-%m-%d',
         'filename': 'オードリーのANN_%Y%m%d', 'storage_dir': '{artist}/%Y'},
    ]
    svc, clock = make_service(tmp_path, data)
    svc.fetch_programs()
    c = TestClient(create_app(svc))
    out = io.StringIO()
    rules, _ = migrate.convert(radio, NOW)
    assert migrate.do_import(c, rules, apply=False, out=out) == 0 and svc.db.rules() == []
    assert migrate.do_import(c, rules, apply=True, out=out) == 0 and len(svc.db.rules()) == 2
    assert migrate.do_import(c, rules, apply=True, out=out) == 1   # 二重取り込みしない
    now = datetime(2026, 1, 5, 12, 0)
    with patch('radiko.Radiko._get_programs_xml', side_effect=lambda st: weekly_xml(st, data[st])):
        cur, errors = migrate.current_upcoming(radio, None, now, 7)
    assert errors == []
    result = migrate.compare(cur, migrate.service_upcoming(c, now, 7), out=out)
    assert result['match'] == 2 and not result['diff'] and not result['only_current'] and not result['only_service']


def test_compare_files(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    for d, names in ((a, ['x/1.m4a', 'x/2.m4a']), (b, ['x/1.m4a', 'x/3.m4a'])):
        for n in names:
            (d / n).parent.mkdir(parents=True, exist_ok=True)
            (d / n).write_bytes(b'1')
    r = migrate.compare_files(a, b, '20000101', out=io.StringIO())
    assert r == {'both': ['x/1.m4a'], 'only_current': ['x/2.m4a'], 'only_service': ['x/3.m4a']}
