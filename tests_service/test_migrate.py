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
    assert len(rules) == len(radio)          # ワード1 + 決め打ち
    for r in rules:
        conditions.validate(r['condition'])
        Rule.from_dict(r)
    words = rules[0]
    assert words['priority'] == 0 and words['template'] == {}
    assert words['bundle_overlaps'] is True              # 現行の「同日・同一ワードで最長1件」の後継
    assert words['condition']['and'][0]['or'][0] == {'field': 'station', 'op': 'exact', 'value': 'LFR'}
    assert {'field': 'pfm', 'op': 'contains', 'value': '三四郎'} in words['condition']['and'][1]['or']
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


def test_convert_preferred_station_by_word_splits_rules():
    radio = [{'words_by_mode': {'contains': ['三四郎', '千鳥'], 'exact': ['オードリー']},
              'stations': ['LFR', 'OBC'], 'preferred_station_by_word': {'三四郎': 'LFR', 'オードリー': 'LFR'}}]
    rules, _ = migrate.convert(radio, NOW)
    assert [(r['name'], r['preferred_stations']) for r in rules] == [
        ('ワード: 千鳥', []), ('ワード: オードリー、三四郎（LFR 優先）', ['LFR'])]
    assert all(r['bundle_overlaps'] for r in rules)
    leaves = rules[1]['condition']['and'][1]['or']
    assert {'field': 'title', 'op': 'exact', 'value': 'オードリー'} in leaves
    assert all(l['value'] != '千鳥' for l in leaves)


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
