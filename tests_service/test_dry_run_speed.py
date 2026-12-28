"""実運用の不具合（2026-12-28）: 番組表から遷移したルール作成画面で dry-run が出ない。

全局（111局、約6万番組）の番組表では dry-run 1回に約6秒かかり、その間 UI は
「条件を入れると一致する放送がここに出る」のままだった。dry-run は番組表を1回だけ読み、
放送ごとに時刻を解析し直さず、同じ文字列を正規化し直さない。定義（結果）は変えない。
"""
from datetime import datetime, timedelta

import pytest

from radiko_service import planner
from radiko_service.config import DEFAULT_KEY_STRIP_REGEX
from radiko_service.models import TIME_FMT, Rule, parse_time

from .helpers import make_service, prog, program, title_rule

S = planner.Settings(key_strip_regex=DEFAULT_KEY_STRIP_REGEX)
NOW = datetime(2026, 1, 5, 12, 0)


@pytest.mark.parametrize('s', ['20260105120000', '20261231235959', '20240229000000', '20260101050000'])
def test_parse_time_same_as_strptime(s):
    assert parse_time(s) == datetime.strptime(s, TIME_FMT)


@pytest.mark.parametrize('s', ['', '202601051200000', '2026010512000x', '20261301000000',
                               '20260230000000', '2026-01-05 1200'])
def test_parse_time_rejects_what_strptime_rejects(s):
    with pytest.raises(ValueError):
        datetime.strptime(s, TIME_FMT)
    with pytest.raises(ValueError):
        parse_time(s)


@pytest.mark.parametrize('s', ['2026010512000', '２０２６０１０５１２００００'])
def test_parse_time_accepts_only_fixed_length_ascii(s):
    # 時刻は固定長 14 桁（文字列のまま比較できる前提）。strptime は 13 桁も通すが、それは受けない
    with pytest.raises(ValueError):
        parse_time(s)


def test_recordable_window_is_the_deadline_definition():
    """一致に入る放送 = deadline(start) > now。境界の前後1秒で確かめる。"""
    edge = NOW - timedelta(days=S.timefree_days) + timedelta(minutes=S.deadline_margin_minutes)
    starts = [(edge + timedelta(seconds=d)).strftime(TIME_FMT) for d in (-1, 0, 1)]
    ps = [program(start=s, end=(parse_time(s) + timedelta(hours=1)).strftime(TIME_FMT)) for s in starts]
    r = Rule(id=1, name='r', condition={'field': 'title', 'op': 'contains', 'value': '番組'})
    got = [p.start for p in planner.rule_hits(r, ps, NOW, S)]
    assert got == [p.start for p in ps if S.deadline(p.start) > NOW] == [starts[2]]


def test_dry_run_reads_program_table_through_store_without_reloading(tmp_path):
    """dry-run は番組表サービス経由で番組表を読み、番組表が変わらない限りキャッシュを読み直さない。
    全件は読まず、ルールごとに SQL で絞った候補だけを読む。変わらないルールの候補は1回だけ求める。"""
    svc, _ = make_service(tmp_path, {'LFR': [prog(title='オードリーのANN'), prog(title='他', start='20260106030000',
                                                                             end='20260106050000')]})
    svc.fetch_programs(sleep=lambda s: None)
    svc.add_rule(svc.rule_from_input(title_rule('LFR', 'オードリー')))
    svc.add_rule(svc.rule_from_input(title_rule('LFR', '他')))
    loads = svc.store.loads
    calls = []
    orig_all, orig_cand = svc.store.all, svc.store.candidates
    svc.store.all = lambda *a, **kw: calls.append('all') or orig_all(*a, **kw)
    svc.store.candidates = lambda cond, since='': calls.append(cond) or orig_cand(cond, since)
    new = svc.rule_from_input(title_rule('LFR', 'ANN'))
    d = svc.dry_run(new)
    assert [m['title'] for m in d['matches']] == ['オードリーのANN']
    # 既存2ルール（変更前・変更後で共通）と新しいルールで 3 回。全件読み（all）はしない
    assert sorted(map(str, calls)) == sorted(map(str, [r.condition for r in svc.db.rules()] + [new.condition]))
    svc.dry_run(new)
    assert svc.store.loads == loads
