from datetime import datetime

import pytest

from radiko_service import conditions, planner, templates
from radiko_service.config import DEFAULT_KEY_STRIP_REGEX
from radiko_service.core import Invalid
from radiko_service.models import Rule, RES_CANCELLED, RES_DONE, RES_SCHEDULED
from radiko_service.radiko_api import parse_station_list, parse_weekly

from .helpers import make_service, prog, program, title_rule, weekly_xml


# ---------------- 条件木 ----------------

def test_condition_ops_normalize_like_current():
    p = program(title='オードリーのオールナイトニッポン', pfm='オードリー（若林正恭、春日俊彰）')
    f = p.field
    assert conditions.evaluate({'field': 'title', 'op': 'prefix', 'value': 'ｵｰﾄﾞﾘｰ'}, f)  # NFKC で半角カナも揃う
    assert conditions.evaluate({'field': 'title', 'op': 'prefix', 'value': 'オードリー'}, f)
    assert conditions.evaluate({'field': 'title', 'op': 'contains', 'value': 'オールナイト ニッポン'}, f)
    assert conditions.evaluate({'field': 'title', 'op': 'exact', 'value': 'オードリーのオールナイトニッポン！'}, f)
    assert conditions.evaluate({'field': 'pfm', 'op': 'regex', 'value': '若林|山里'}, f)


def test_condition_tree_and_or_not():
    p = program(title='三四郎のオールナイトニッポン0(ZERO)', station='LFR', start='20260106030000',
                end='20260106043000')
    cond = {'and': [
        {'or': [{'field': 'station', 'op': 'exact', 'value': 'LFR'}, {'field': 'station', 'op': 'exact', 'value': 'OBC'}]},
        {'field': 'title', 'op': 'contains', 'value': '三四郎'},
        {'not': {'field': 'title', 'op': 'contains', 'value': '再放送'}},
    ]}
    assert conditions.evaluate(cond, p.field)
    p2 = program(title='三四郎のオールナイトニッポン0 再放送')
    assert not conditions.evaluate(cond, p2.field)


def test_condition_weekday_and_time_fields():
    p = program(start='20260106013000', end='20260106030000')  # 2026-01-06 は火曜
    assert p.field('weekday') == '火'
    assert p.field('time') == '01:30-03:00'
    assert conditions.evaluate({'field': 'weekday', 'op': 'exact', 'value': '火'}, p.field)
    assert conditions.evaluate({'field': 'time', 'op': 'regex', 'value': r'^0[0-2]:'}, p.field)


@pytest.mark.parametrize('bad', [
    {}, {'and': []}, {'not': []}, {'field': 'x', 'op': 'exact', 'value': 'a'},
    {'field': 'title', 'op': 'like', 'value': 'a'}, {'field': 'title', 'op': 'regex', 'value': '('},
    {'field': 'title', 'op': 'contains', 'value': ''}, {'field': 'title', 'op': 'contains', 'value': '!!'},
    {'and': [{'field': 'title', 'op': 'contains', 'value': 'a'}], 'or': []},
])
def test_condition_validate_rejects(bad):
    with pytest.raises(conditions.ConditionError):
        conditions.validate(bad)


# ---------------- テンプレート ----------------

def test_template_title_rule_like_current():
    start = datetime(2026, 1, 6, 1, 0)
    t = templates.render({'album': 'オードリーのANN', 'title': '%Y-%m-%d',
                          'filename': 'オードリーのANN_%Y%m%d', 'storage_dir': 'オードリー/%Y'},
                         start, pfm='オードリー、ゲスト', radiko_title='x', title_key='x', station='LFR')
    assert t == {'artist': 'オードリー、ゲスト', 'album': 'オードリーのANN', 'title': '2026-01-06',
                 'filename': 'オードリーのANN_20260106.m4a', 'storage_dir': 'オードリー/2026'}


def test_template_artist_is_the_broadcast_performers():
    # artist はルールで設定できず、放送ごとの出演者になる。{artist} もその放送の出演者
    with pytest.raises(ValueError, match='artist'):
        templates.validate({'artist': 'オードリー'})
    start = datetime(2026, 1, 6, 1, 0)
    for pfm in ('オードリー', 'オードリー、ゲストA'):
        t = templates.render({'title': '{artist} %Y-%m-%d'}, start, pfm=pfm, radiko_title='x', title_key='x',
                             station='LFR')
        assert t['artist'] == pfm and t['title'] == f'{pfm} 2026-01-06'
    # 以前の形式（固定の artist）が残っていても使わない
    t = templates.render({'artist': '固定'}, start, pfm='出演者', radiko_title='x', title_key='x', station='LFR')
    assert t['artist'] == '出演者'


def test_without_artist_keeps_paths():
    assert templates.without_artist({'artist': 'オードリー', 'album': 'A', 'storage_dir': '{artist}/%Y',
                                     'filename': '{artist}_%Y%m%d'}) == {
        'album': 'A', 'storage_dir': 'オードリー/%Y', 'filename': 'オードリー_%Y%m%d'}
    assert templates.without_artist({'artist': 'a/b', 'storage_dir': '{artist}/%Y'}) == {'storage_dir': 'a／b/%Y'}
    assert templates.without_artist({'album': 'A'}) == {'album': 'A'}


def test_template_defaults_match_current_word_search():
    start = datetime(2026, 1, 6, 1, 0)
    t = templates.render({}, start, pfm='三四郎', radiko_title='三四郎のANN0 第3回', title_key='三四郎のANN0 ',
                         station='LFR')
    assert t['artist'] == '三四郎'
    assert t['album'] == t['title'] == t['storage_dir'] == '三四郎のANN0 '
    assert t['filename'] == '三四郎のANN0 _20260106.m4a'


def test_template_embedded_values_are_not_strftime_and_slash_is_escaped():
    start = datetime(2026, 1, 6)
    t = templates.render({'filename': '{title}_%Y', 'title': '{radiko_title}',
                          'storage_dir': '{artist}/%Y'},
                         start, pfm='100%Y/A', radiko_title='a/b', title_key='k', station='LFR')
    assert t['artist'] == '100%Y／A'
    assert t['filename'] == 'a／b_2026.m4a'
    assert t['storage_dir'] == '100%Y／A/2026'


# ---------------- 番組表解析 ----------------

def test_parse_weekly_and_station_list():
    xml = weekly_xml('LFR', [prog(title='ニチレイプレゼンツ　オードリーのANN', pfm='若林　春日', ts_ng=2)])
    st, progs = parse_weekly(xml, {'ニチレイプレゼンツ　': ''})
    assert st == 'LFR'
    assert progs[0].title == 'オードリーのANN' and progs[0].raw_title == 'ニチレイプレゼンツ　オードリーのANN'
    assert progs[0].pfm == '若林 春日' and progs[0].ts_ng == 2 and progs[0].genre == 'トーク'
    sl = parse_station_list('<region><stations region_id="kanto" region_name="関東"><station><id>LFR</id>'
                            '<name>ニッポン放送</name><area_id>JP13</area_id><timefree>1</timefree>'
                            '</station></stations></region>')
    assert sl == [{'id': 'LFR', 'name': 'ニッポン放送', 'ascii_name': '', 'region_id': 'kanto', 'region_name': '関東',
                   'area_id': 'JP13', 'logo': '', 'timefree': 1}]


# ---------------- 予約生成 ----------------

S = planner.Settings(key_strip_regex=DEFAULT_KEY_STRIP_REGEX)
NOW = datetime(2026, 1, 5, 12, 0)


def rule(id, cond, **kw):
    return Rule(id=id, name=f'r{id}', condition=cond, **kw)


def contains(v, field='title'):
    return {'field': field, 'op': 'contains', 'value': v}


def test_station_selection_prefers_listed_station_then_key_station_then_code_order():
    ps = [program(station=s, title='三四郎のANN0') for s in ('OBC', 'LFR', 'HBC')]
    r = rule(1, contains('三四郎'))
    # 既定の station_priority は関東のキー局（LFR, TBS, QRR, FMT, FMJ）
    assert S.station_priority == ['LFR', 'TBS', 'QRR', 'FMT', 'FMJ']
    assert [p.station for p in planner.rule_matches(r, ps, NOW, S)] == ['LFR']
    r.preferred_stations = ['QRR', 'OBC']  # 先頭の局に放送がなければ次（ルールの指定が設定より先）
    assert [p.station for p in planner.rule_matches(r, ps, NOW, S)] == ['OBC']
    # どちらにもない局だけなら局コード順
    ps2 = [program(station=s, title='三四郎のANN0') for s in ('OBC', 'HBC')]
    assert [p.station for p in planner.rule_matches(rule(1, contains('三四郎')), ps2, NOW, S)] == ['HBC']


def test_station_priority_is_configurable():
    ps = [program(station=s, title='三四郎のANN0') for s in ('OBC', 'LFR', 'HBC')]
    r = rule(1, contains('三四郎'))
    s2 = planner.Settings(key_strip_regex=DEFAULT_KEY_STRIP_REGEX, station_priority=['OBC'])
    assert [p.station for p in planner.rule_matches(r, ps, NOW, s2)] == ['OBC']
    s3 = planner.Settings(key_strip_regex=DEFAULT_KEY_STRIP_REGEX, station_priority=[])
    assert [p.station for p in planner.rule_matches(r, ps, NOW, s3)] == ['HBC']   # 空なら局コード順


def test_bundle_tie_on_length_prefers_key_station():
    """束ね: 優先局の指定がなく長さも同じなら、局コード順ではなく station_priority で代表を決める。"""
    ps = [program(station='CBC', title='三四郎のANN0 SP'), program(station='TBS', title='三四郎ANN0')]
    r = rule(1, contains('三四郎'), bundle_overlaps=True)
    sel = planner.rule_selection(r, ps, NOW, S)
    assert [x.program.station for x in sel] == ['TBS']
    assert [(p.station, reason) for p, reason in sel[0].bundled] == [('CBC', 'overlap')]


def test_station_selection_keeps_different_time_or_title():
    ps = [program(station='LFR', title='三四郎のANN0'),
          program(station='OBC', title='三四郎のANN0', start='20260106020000'),
          program(station='HBC', title='三四郎のANN0 特番')]
    r = rule(1, contains('三四郎'), preferred_stations=['LFR'])
    assert len(planner.rule_matches(r, ps, NOW, S)) == 3


def test_deadline_and_active_from():
    old = program(start='20251229100000', end='20251229110000')   # 7日前より前
    edge = program(start='20251229140000', end='20251229150000')  # 締め切り前（7日-60分）
    fut = program(start='20260107100000', end='20260107110000')
    r = rule(1, contains('番組'))
    assert [p.start for p in planner.rule_matches(r, [old, edge, fut], NOW, S)] == [edge.start, fut.start]
    r.active_from = '20260101000000'
    assert [p.start for p in planner.rule_matches(r, [old, edge, fut], NOW, S)] == [fut.start]
    r.enabled = False
    assert planner.rule_matches(r, [fut], NOW, S) == []


def test_adoption_by_priority_then_id():
    ps = [program(title='オードリーのANN', pfm='オードリー')]
    r1 = rule(1, contains('オードリー', 'pfm'))
    r2 = rule(2, contains('オードリーのANN'), priority=10)
    e = planner.plan(planner.Matcher(planner.ProgramList(ps), NOW, S), [r1, r2], [])[ps[0].key]
    assert e.rule_ids == [1, 2] and e.adopted.id == 2
    r2.priority = 0
    e = planner.plan(planner.Matcher(planner.ProgramList(ps), NOW, S), [r1, r2], [])[ps[0].key]
    assert e.adopted.id == 1


def test_concat_groups_contiguous_parts_of_same_source():
    ps = [program(title='ナイツ ザ・ラジオショー 1時台', start='20260106130000', end='20260106140000'),
          program(title='ナイツ ザ・ラジオショー 2時台', start='20260106140000', end='20260106150000'),
          program(title='ナイツ ザ・ラジオショー 3時台', start='20260106151000', end='20260106153000'),
          program(title='ナイツ ザ・ラジオショー 4時台', start='20260106160000', end='20260106170000')]  # 30分空く
    r = rule(1, contains('ナイツ'), template={'filename': 'ナイツ_%Y%m%d', 'storage_dir': 'ナイツ/%Y'})
    entries = planner.plan(planner.Matcher(planner.ProgramList(ps), NOW, S), [r], [])
    groups = planner.group_items(planner.items_from_entries(entries), S)
    assert [len(g) for g in groups] == [3, 1]
    assert planner.render_group(groups[0], S)['filename'] == 'ナイツ_20260106.m4a'


def test_concat_needs_same_series_key_unless_rule_sets_it():
    ps = [program(title='番組A', start='20260106130000', end='20260106140000'),
          program(title='番組B', start='20260106140000', end='20260106150000')]
    r = rule(1, {'or': [contains('番組A'), contains('番組B')]})
    groups = planner.group_items(planner.items_from_entries(planner.plan(planner.Matcher(planner.ProgramList(ps), NOW, S), [r], [])), S)
    assert [len(g) for g in groups] == [1, 1]
    r.series_key = '番組'
    groups = planner.group_items(planner.items_from_entries(planner.plan(planner.Matcher(planner.ProgramList(ps), NOW, S), [r], [])), S)
    assert [len(g) for g in groups] == [2]


# ---------------- サービス ----------------

def stations_basic():
    return {
        'LFR': [prog(title='オードリーのオールナイトニッポン', pfm='オードリー', start='20260106010000', end='20260106030000'),
                prog(title='三四郎のオールナイトニッポン0', pfm='三四郎', start='20260106030000', end='20260106043000'),
                prog(title='三四郎のオールナイトニッポン0', pfm='三四郎', start='20260113030000', end='20260113043000')],
        'OBC': [prog(station='OBC', title='三四郎のオールナイトニッポン0', pfm='三四郎', start='20260106030000',
                     end='20260106043000')],
    }


def test_fetch_and_generate(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    svc.add_rule(Rule.from_dict(title_rule('LFR', 'オードリー')))
    svc.add_rule(Rule.from_dict({'name': '三四郎', 'condition': contains('三四郎', 'pfm'),
                                 'preferred_stations': ['LFR']}))
    r = svc.fetch_programs()
    assert r['ok'] == 2 and r['errors'] == {}
    up = svc.upcoming()
    assert [(u['station'], u['start']) for u in up] == [
        ('LFR', '20260106010000'), ('LFR', '20260106030000'), ('LFR', '20260113030000')]
    assert up[0]['output']['path'] == 'オードリーのオールナイトニッポン/オードリーのオールナイトニッポン_20260106.m4a'
    assert svc.health()['fetch']['ok']


def test_fetch_error_on_one_station_does_not_stop_others(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    svc.client.fail = {'OBC'}
    r = svc.fetch_programs()
    assert r['ok'] == 1 and 'OBC' in r['errors']


def test_rule_change_impact_and_keep(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    svc.fetch_programs()
    rid = svc.add_rule(Rule.from_dict({'name': '三四郎', 'condition': contains('三四郎'),
                                       'preferred_stations': ['LFR']}))['id']
    assert len(svc.upcoming()) == 2
    # 曜日を絞ると 1/13 だけが残る…のではなく、1/6 と 1/13 はどちらも火曜。月曜に絞って全部消える
    new = svc.rule_from_input({'condition': {'and': [contains('三四郎'),
                                                     {'field': 'weekday', 'op': 'exact', 'value': '月'}]}},
                              base=svc.get_rule(rid))
    dr = svc.dry_run(new, replace_id=rid)
    assert [x['start'] for x in dr['impact']['removed']] == ['20260106030000', '20260113030000']
    assert dr['impact']['added'] == [] and dr['matches'] == []
    # 1件だけ残す
    keep_id = svc.upcoming()[0]['parts'][0]['id']
    svc.update_rule(rid, new, keep=[keep_id])
    up = svc.upcoming()
    assert len(up) == 1 and up[0]['detached'] and up[0]['rule']['name'] == '三四郎'
    res = svc.db.reservation(keep_id)
    assert res.rule_ids == [] and res.adopted_rule_id is None
    assert res.snapshot['condition'] == contains('三四郎')  # 変更前のルールを予約側に記録
    # ルールを戻すと参照に戻り、写しは捨てる
    svc.update_rule(rid, svc.rule_from_input({'condition': contains('三四郎')}, base=svc.get_rule(rid)))
    res = svc.db.reservation(keep_id)
    assert res.rule_ids == [rid] and res.snapshot is None and res.adopted_rule_id == rid


def test_adopted_change_is_reported(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    svc.fetch_programs()
    svc.add_rule(Rule.from_dict({'name': 'ワード', 'condition': contains('オードリー', 'pfm')}))
    new = Rule.from_dict(title_rule('LFR', 'オードリー', priority=10))
    dr = svc.dry_run(new)
    ch = dr['impact']['adopted_changed']
    assert len(ch) == 1 and ch[0]['adopted_before']['name'] == 'ワード' and ch[0]['adopted_after']['name'] == 'オードリー'
    m = dr['matches'][0]
    assert m['status'] == 'adopted' and m['also_matched_by'][0]['name'] == 'ワード'


def test_dry_run_shows_station_selection_and_duplicates(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    svc.fetch_programs()
    svc.add_rule(Rule.from_dict({'name': 'OBC派', 'condition': contains('三四郎'), 'preferred_stations': ['OBC']}))
    dr = svc.dry_run(Rule.from_dict({'name': 'LFR派', 'condition': contains('三四郎'), 'preferred_stations': ['LFR']}))
    st = {(m['station'], m['start']): m['status'] for m in dr['matches']}
    assert st[('OBC', '20260106030000')] == 'station_not_selected'
    assert st[('LFR', '20260106030000')] == 'adopted'
    assert len(dr['duplicates']) == 1 and {s['station'] for s in dr['duplicates'][0]['stations']} == {'LFR', 'OBC'}


def test_dry_run_shows_station_change_of_same_episode(tmp_path):
    """採用局だけが変わる場合は、消える予約・増える予約ではなく「採用局が変わる」の組にする。"""
    svc, _ = make_service(tmp_path, stations_basic())
    svc.fetch_programs()
    added = svc.add_rule(Rule.from_dict({'name': '三四郎', 'condition': contains('三四郎', 'pfm'),
                                         'preferred_stations': ['OBC']}))
    changed = Rule.from_dict({**added, 'preferred_stations': []})   # 既定の station_priority で LFR になる
    im = svc.dry_run(changed, replace_id=added['id'])['impact']
    assert im['added'] == [] and im['removed'] == []
    sc = im['station_changed']
    assert [(x['station_before'], x['station_after'], x['start']) for x in sc] == [('OBC', 'LFR', '20260106030000')]
    assert sc[0]['before']['station'] == 'OBC' and sc[0]['before']['reservation_id'] is not None
    assert sc[0]['station'] == 'LFR' and sc[0]['title'] == '三四郎のオールナイトニッポン0'
    # 別の放送回が増える・消えるのは従来どおり
    im = svc.dry_run(Rule.from_dict({**added, 'condition': contains('オードリー', 'pfm')}), replace_id=added['id'])['impact']
    assert [(x['station'], x['start'][:8]) for x in im['added']] == [('LFR', '20260106')]
    assert sorted((x['station'], x['start'][:8]) for x in im['removed']) == [('LFR', '20260113'), ('OBC', '20260106')]
    assert im['station_changed'] == []


def test_reserve_once_cancel_restore_and_program_removal(tmp_path):
    data = stations_basic()
    svc, _ = make_service(tmp_path, data)
    svc.fetch_programs()
    key = ('LFR', '20260106010000', '20260106030000')
    r = svc.reserve_once(key, template={'filename': 'once_%Y%m%d'})
    assert r['detached'] and r['state'] == RES_SCHEDULED
    assert svc.upcoming()[0]['output']['filename'] == 'once_20260106.m4a'
    svc.cancel(r['id'])
    svc.regenerate()
    assert svc.db.reservation(r['id']).state == RES_CANCELLED
    svc.restore(r['id'])
    # 番組表から消えても写しの予約は残る（録音側で失敗として扱う）
    data['LFR'] = data['LFR'][1:]
    svc.fetch_programs()
    assert svc.db.reservation(r['id']) is not None


def test_rule_derived_reservation_disappears_with_program(tmp_path):
    data = stations_basic()
    svc, _ = make_service(tmp_path, data)
    svc.fetch_programs()
    svc.add_rule(Rule.from_dict(title_rule('LFR', 'オードリー')))
    assert len(svc.upcoming()) == 1
    data['LFR'] = data['LFR'][1:]
    svc.fetch_programs()
    assert svc.upcoming() == []


def test_done_reservation_not_touched_by_rule_removal(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    svc.fetch_programs()
    rid = svc.add_rule(Rule.from_dict(title_rule('LFR', 'オードリー')))['id']
    res = svc.db.reservations()[0]
    res.state = RES_DONE
    svc.db.save_reservation(res, svc.now_str())
    dr = svc.dry_run(None, replace_id=rid, remove=True)
    assert dr['impact']['removed'] == []
    svc.remove_rule(rid)
    assert svc.db.reservation(res.id).state == RES_DONE


def test_invalid_rule_rejected(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    with pytest.raises(Invalid):
        svc.add_rule(Rule.from_dict({'name': 'x', 'condition': {'field': 'title', 'op': 'regex', 'value': '('}}))
    with pytest.raises(Invalid):
        svc.add_rule(Rule.from_dict({'name': 'x', 'condition': contains('a'), 'template': {'foo': 'x'}}))


def test_search(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    svc.fetch_programs()
    assert {(p['station']) for p in svc.search('三四郎')} == {'LFR', 'OBC'}
    assert [p['title'] for p in svc.search('', condition=contains('オードリー'))] == ['オードリーのオールナイトニッポン']


def test_sample_config_loads_and_env_overrides(tmp_path):
    from pathlib import Path
    from radiko_service import config
    sample = Path(__file__).resolve().parent.parent / 'service.sample.yaml'
    cfg = config.load(sample, env={'RADIKO_PW': 'pw', 'SLACK_WEBHOOK_URL': 'https://hooks.example/x'})
    assert cfg.radiko_pw == 'pw' and cfg.notify.slack.webhook_url == 'https://hooks.example/x'
    assert cfg.db_path.is_absolute() and cfg.recording.retry_intervals_minutes == [10, 30, 60, 180, 360]
    assert cfg.favorites == ['LFR', 'TBS', 'QRR']
    assert cfg.station_priority == ['LFR', 'TBS', 'QRR', 'FMT', 'FMJ']
    own = tmp_path / 'own.yaml'
    own.write_text('station_priority: [OBC, LFR]\n')
    assert config.load(own, env={}).station_priority == ['OBC', 'LFR']
    assert config.load(tmp_path / 'none.yaml', env={}).station_priority == ['LFR', 'TBS', 'QRR', 'FMT', 'FMJ']
    bad_prio = tmp_path / 'bad_prio.yaml'
    bad_prio.write_text('station_priority: LFR\n')
    with pytest.raises(ValueError):
        config.load(bad_prio, env={})
    bad = tmp_path / 'bad.yaml'
    bad.write_text('fetch: {unknown: 1}\n')
    with pytest.raises(ValueError):
        config.load(bad, env={})
