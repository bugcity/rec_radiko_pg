"""束ね（ルール属性 bundle_overlaps）と、束ねた元の記録・表示。

番組の形は 2026-12-27 の実データ（QUESTIONS の例）に合わせている。
"""
import asyncio
import sqlite3

from fastapi.testclient import TestClient

from radiko_service import planner
from radiko_service.db import Database
from radiko_service.mcp_server import build
from radiko_service.models import Rule
from radiko_service.server import create_app

from .helpers import make_service, prog, program
from .test_core import NOW, S, rule
from .test_mcp import call

WORDS = ['三四郎', '山田裕貴', 'サクラバシ', 'パンサー']


def word_cond(words=WORDS):
    return {'or': [leaf for w in words for leaf in (
        {'field': 'title', 'op': 'contains', 'value': w}, {'field': 'pfm', 'op': 'contains', 'value': w})]}


def sanshiro():
    """1/1 三四郎の新春特番。局ごとに番組名の表記と枠の切り方が違う。"""
    return [
        program(station='LFR', start='20260106000000', end='20260106005800', title='三四郎のANN ～新春SP～'),
        program(station='LFR', start='20260106010000', end='20260106030000', title='三四郎のANN ～新春SP～ Part2'),
        program(station='SBC', start='20260106010000', end='20260106043000', title='三四郎のANN　新春ＳＰ'),
        program(station='OBC', start='20260106010000', end='20260106030000', title='三四郎のANN　新春SP 2026'),
        program(station='LFR', start='20260106030000', end='20260106043000', title='三四郎のANN ～新春SP～ Part3'),
    ]


def keys(sel):
    return [(x.program.station, x.program.start[8:12]) for x in sel]


def test_overlapping_matches_are_bundled_into_longest():
    r = rule(1, word_cond(), bundle_overlaps=True)
    sel = planner.rule_selection(r, sanshiro(), NOW, S)
    # SBC 01:00-04:30 が最長。重なる OBC・LFR Part2・Part3 を束ね、重ならない LFR 00:00-00:58 は残す
    assert keys(sel) == [('LFR', '0000'), ('SBC', '0100')]
    sbc = sel[1]
    assert [(p.station, p.start[8:12], reason) for p, reason in sbc.bundled] == [
        ('LFR', '0100', 'overlap'), ('OBC', '0100', 'overlap'), ('LFR', '0300', 'overlap')]
    # 属性がなければ放送ごと（従来どおり）
    assert len(planner.rule_matches(rule(1, word_cond()), sanshiro(), NOW, S)) == 5


def test_same_time_different_notation_is_bundled():
    """山田裕貴の ANN GOLD: LFR と SBC が同時刻で、番組名の表記が違う（LFR は出演者で一致）。"""
    ps = [program(station='LFR', start='20260106220000', end='20260107000000', title='オールナイトニッポンGOLD～SP～',
                  pfm='山田裕貴'),
          program(station='SBC', start='20260106220000', end='20260107000000', title='山田裕貴のオールナイトニッポンＧＯＬＤ',
                  pfm='山田裕貴')]
    sel = planner.rule_selection(rule(1, word_cond(), bundle_overlaps=True), ps, NOW, S)
    assert keys(sel) == [('LFR', '2200')]          # 同じ長さなら局コード順
    assert [(p.station, reason) for p, reason in sel[0].bundled] == [('SBC', 'overlap')]


def test_same_day_non_overlapping_episodes_are_not_bundled():
    """同じ日の別の回（サクラバシ 00:00 と 23:00）や続く枠（ふらっと (1)(2)）は束ねない。"""
    ps = [program(station='OBC', start='20260106000000', end='20260106010000', title='サクラバシ919'),
          program(station='OBC', start='20260106230000', end='20260107000000', title='サクラバシ919'),
          program(station='TBS', start='20260106083000', end='20260106100000', title='パンサー向井の#ふらっと (1)'),
          program(station='TBS', start='20260106100000', end='20260106110000', title='パンサー向井の#ふらっと (2)')]
    sel = planner.rule_selection(rule(1, word_cond(), bundle_overlaps=True), ps, NOW, S)
    assert len(sel) == 4 and all(not x.bundled for x in sel)


def test_overlap_with_different_words_is_not_bundled():
    """同じ時間でも、別の語に一致した別番組は束ねない（1ルールに多くの語があっても全部は束ねない）。"""
    ps = [program(station='LFR', start='20260106010000', end='20260106030000', title='三四郎のANN'),
          program(station='TBS', start='20260106010000', end='20260106020000', title='パンサーのラジオ')]
    sel = planner.rule_selection(rule(1, word_cond(), bundle_overlaps=True), ps, NOW, S)
    assert len(sel) == 2


def test_preferred_station_wins_over_longest():
    r = rule(1, word_cond(), bundle_overlaps=True, preferred_stations=['OBC'])
    sel = planner.rule_selection(r, sanshiro(), NOW, S)
    # OBC 01:00-03:00 が代表。重なる SBC・LFR Part2 を束ね、OBC と重ならない LFR Part3 は SBC に束ねられず残る
    assert keys(sel) == [('LFR', '0000'), ('OBC', '0100'), ('LFR', '0300')]
    assert {p.station for p, _ in sel[1].bundled} == {'SBC', 'LFR'}


def test_same_episode_station_selection_is_recorded_as_bundled():
    """局選択（同じ放送回）で外した放送も、束ねた元として記録する（定義を1つにする）。"""
    ps = [program(station=s, title='三四郎のANN0') for s in ('OBC', 'LFR')]
    sel = planner.rule_selection(rule(1, word_cond(), preferred_stations=['LFR']), ps, NOW, S)
    assert keys(sel) == [('LFR', '0100')]
    assert [(p.station, reason) for p, reason in sel[0].bundled] == [('OBC', 'same_episode')]


def test_plan_excludes_bundled_broadcast_reserved_by_other_rule():
    ps = sanshiro()
    rules = [rule(1, word_cond(), bundle_overlaps=True),
             rule(2, {'and': [{'field': 'station', 'op': 'exact', 'value': 'OBC'},
                              {'field': 'title', 'op': 'contains', 'value': '三四郎'}]}, priority=10)]
    entries = planner.plan(planner.Matcher(planner.ProgramList(ps), NOW, S), rules, [])
    obc = ('OBC', '20260106010000', '20260106030000')
    assert obc in entries                                  # OBC は決め打ちルールで別に録る
    sbc = entries[('SBC', '20260106010000', '20260106043000')]
    assert [(b['station'], b['start'][8:12]) for b in sbc.bundled] == [('LFR', '0100'), ('LFR', '0300')]
    assert all(b['rule_id'] == 1 and b['reason'] == 'overlap' for b in sbc.bundled)


# ---------------- サービス: 記録と表示 ----------------

def stations_sanshiro():
    out: dict[str, list[dict]] = {}
    for p in sanshiro():
        out.setdefault(p.station, []).append(prog(station=p.station, start=p.start, end=p.end, title=p.title))
    return out


def test_reservation_records_bundled_sources_and_upcoming_shows_them(tmp_path):
    svc, _ = make_service(tmp_path, stations_sanshiro())
    svc.fetch_programs()
    rule_in = {'name': 'ワード', 'condition': word_cond(), 'bundle_overlaps': True}
    dr = svc.dry_run(Rule.from_dict(rule_in))
    st = {(m['station'], m['start'][8:12]): m for m in dr['matches']}
    assert st[('SBC', '0100')]['status'] == 'adopted'
    assert [b['station'] for b in st[('SBC', '0100')]['bundled']] == ['LFR', 'OBC', 'LFR']
    assert st[('OBC', '0100')]['status'] == 'bundled'
    assert st[('OBC', '0100')]['bundled_into']['station'] == 'SBC'
    assert [x['station'] for x in dr['impact']['added']] == ['LFR', 'SBC']
    assert len(dr['impact']['added'][1]['bundled']) == 3

    svc.add_rule(Rule.from_dict(rule_in))
    up = svc.upcoming()
    assert [(u['station'], u['start'][8:12]) for u in up] == [('LFR', '0000'), ('SBC', '0100')]
    assert up[0]['bundled'] == []
    assert [(b['station'], b['start'][8:12], b['title']) for b in up[1]['bundled']] == [
        ('LFR', '0100', '三四郎のANN ～新春SP～ Part2'), ('OBC', '0100', '三四郎のANN　新春SP 2026'),
        ('LFR', '0300', '三四郎のANN ～新春SP～ Part3')]
    # 番組表: 束ねた元には代わりに録る予約が付く
    guide = {p['start'][8:12]: p for p in svc.guide('OBC', '20260105')}
    assert guide['0100']['reservation'] is None
    assert guide['0100']['bundled_into']['station'] == 'SBC'
    sbc = {p['start'][8:12]: p for p in svc.guide('SBC', '20260105')}['0100']
    assert len(sbc['reservation']['bundled']) == 3

    # 束ねた元を「この回だけ」で予約すると、束ねた元から外れる
    svc.reserve_once(('OBC', '20260106010000', '20260106030000'))
    up = {(u['station'], u['start'][8:12]): u for u in svc.upcoming()}
    assert [b['station'] for b in up[('SBC', '0100')]['bundled']] == ['LFR', 'LFR']
    assert ('OBC', '0100') in up

    # 属性を外すと束ねがなくなり、各放送が予約になる
    rid = svc.list_rules()[0]['id']
    svc.update_rule(rid, svc.rule_from_input({'bundle_overlaps': False}, svc.get_rule(rid)))
    assert len(svc.upcoming()) == 5 and all(u['bundled'] == [] for u in svc.upcoming())


def test_bundle_overlaps_must_be_bool(tmp_path):
    import pytest
    from radiko_service.core import Invalid
    svc, _ = make_service(tmp_path, stations_sanshiro())
    with pytest.raises(Invalid, match='bundle_overlaps'):
        svc.rule_from_input({'name': 'x', 'condition': word_cond(), 'bundle_overlaps': 'yes'})


def test_existing_db_gets_new_columns(tmp_path):
    path = tmp_path / 'old.sqlite'
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE rules (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, condition TEXT NOT NULL,
      template TEXT NOT NULL, series_key TEXT NOT NULL DEFAULT '', preferred_stations TEXT NOT NULL DEFAULT '[]',
      priority INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1, active_from TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    INSERT INTO rules (name, condition, template, created_at, updated_at)
      VALUES ('古いルール', '{"field":"title","op":"contains","value":"a"}', '{}', 'x', 'x');
    CREATE TABLE reservations (id INTEGER PRIMARY KEY AUTOINCREMENT, station TEXT NOT NULL, start TEXT NOT NULL,
      end TEXT NOT NULL, state TEXT NOT NULL, snapshot TEXT, adopted_rule_id INTEGER, title TEXT NOT NULL DEFAULT '',
      pfm TEXT NOT NULL DEFAULT '', img TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
      next_attempt_at TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL, UNIQUE (station, start, end));
    INSERT INTO reservations (station, start, end, state, created_at, updated_at)
      VALUES ('LFR', '20260106010000', '20260106030000', 'scheduled', 'x', 'x');
    """)
    c.commit()
    c.close()
    db = Database(path)
    assert db.rules()[0].bundle_overlaps is False
    assert db.reservations()[0].bundled == []


# ---------------- MCP: reserve_once と束ねの表示 ----------------

def test_mcp_reserve_once_and_bundled(tmp_path):
    svc, _ = make_service(tmp_path, stations_sanshiro())
    svc.fetch_programs()
    m = build(TestClient(create_app(svc)))
    assert 'reserve_once' in {t.name for t in asyncio.run(m.list_tools())}
    found = call(m, 'search_programs', query='Part3')
    assert len(found) == 1
    p = found[0]
    r = call(m, 'reserve_once', station=p['station'], start=p['start'], end=p['end'],
             template={'filename': 'once_%Y%m%d'})
    assert r['reservation']['detached'] and r['reservation']['state'] == 'scheduled'
    assert r['upcoming']['path'].endswith('once_20260106.m4a')
    assert [u['start'][8:12] for u in call(m, 'list_upcoming')] == ['0300']
    # ルールで束ねても、この回だけの予約は束ねた元に入らない
    call(m, 'add_rule', rule={'name': 'ワード', 'condition': word_cond(), 'bundle_overlaps': True})
    up = {(u['station'], u['start'][8:12]): u for u in call(m, 'list_upcoming')}
    assert [(b['station'], b['start'][8:12], b['reason']) for b in up[('SBC', '0100')]['bundled']] == [
        ('LFR', '0100', 'overlap'), ('OBC', '0100', 'overlap')]
    assert up[('LFR', '0300')]['detached']
    # 番組表にない放送はツールエラー
    import pytest
    from mcp.server.mcpserver.exceptions import ToolError
    with pytest.raises(ToolError, match='番組表にない'):
        asyncio.run(m.call_tool('reserve_once', {'station': 'LFR', 'start': '20260106050000', 'end': '20260106060000'}))
