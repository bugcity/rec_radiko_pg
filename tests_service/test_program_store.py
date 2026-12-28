"""番組表サービスレイヤー（programs.ProgramStore）と、条件木の SQL での絞り込み。

定義は conditions.evaluate だけ。SQL は候補を絞るだけなので、
「SQL で絞った候補を evaluate で判定」と「全件を evaluate で判定」が常に同じになることを確かめる。
"""
import itertools
import random

import pytest

from radiko_service import conditions, planner
from radiko_service.config import DEFAULT_KEY_STRIP_REGEX
from radiko_service.core import Service
from radiko_service.db import Database
from radiko_service.models import Rule

from .helpers import FakeClient, make_service, prog, title_rule

S = planner.Settings(key_strip_regex=DEFAULT_KEY_STRIP_REGEX)

# 表記の差（全角半角・大小文字・空白・記号・#）を含む番組
PROGS = {
    'LFR': [
        prog(title='オードリーのオールナイトニッポン', pfm='オードリー（若林正恭、春日俊彰）', start='20260106010000',
             end='20260106030000', desc='<p>ゲスト：<b>星野源</b></p>'),
        prog(title='＃ふらっと　ＡＮＮ', pfm='パンサー向井', start='20260106030000', end='20260106050000'),
        prog(title='三四郎のオールナイトニッポン0(ZERO)', pfm='三四郎', start='20260107030000', end='20260107043000'),
        prog(title='ナイツ ザ・ラジオショー(13時台)', pfm='ナイツ', start='20260105130000', end='20260105140000',
             desc='ゲスト 星野源'),
    ],
    'TBS': [
        prog(station='TBS', title='JUNK 爆笑問題カーボーイ', pfm='爆笑問題', start='20260106010000',
             end='20260106030000', desc='ふつおた'),
        prog(station='TBS', title='ｵｰﾄﾞﾘｰ特番', pfm='若林正恭', start='20260110200000', end='20260110210000'),
    ],
    'OBC': [
        prog(station='OBC', title='オードリーのオールナイトニッポン', pfm='オードリー', start='20260106010000',
             end='20260106030000'),
    ],
}

LEAVES = [
    {'field': 'title', 'op': 'contains', 'value': 'オールナイトニッポン'},
    {'field': 'title', 'op': 'contains', 'value': 'オールナイト ニッポン'},
    {'field': 'title', 'op': 'prefix', 'value': 'ｵｰﾄﾞﾘｰ'},
    {'field': 'title', 'op': 'exact', 'value': 'ふらっとANN'},
    {'field': 'title', 'op': 'exact', 'value': 'オードリーのオールナイトニッポン！'},
    {'field': 'title', 'op': 'regex', 'value': '^JUNK'},
    {'field': 'title', 'op': 'regex', 'value': 'ニッポン$'},
    {'field': 'pfm', 'op': 'contains', 'value': '若林'},
    {'field': 'pfm', 'op': 'regex', 'value': '若林|三四郎'},
    {'field': 'desc', 'op': 'contains', 'value': '星野源'},
    {'field': 'desc', 'op': 'exact', 'value': 'ふつおた'},
    {'field': 'station', 'op': 'exact', 'value': 'lfr'},
    {'field': 'station', 'op': 'prefix', 'value': 'T'},
    {'field': 'weekday', 'op': 'exact', 'value': '火'},
    {'field': 'time', 'op': 'prefix', 'value': '01:00'},
    {'field': 'time', 'op': 'contains', 'value': '-03:00'},
    {'field': 'time', 'op': 'regex', 'value': r'^0[0-2]:'},
]


def random_tree(rng: random.Random, depth: int) -> dict:
    if depth == 0 or rng.random() < 0.3:
        return dict(rng.choice(LEAVES))
    kind = rng.choice(['and', 'or', 'not'])
    if kind == 'not':
        return {'not': random_tree(rng, depth - 1)}
    return {kind: [random_tree(rng, depth - 1) for _ in range(rng.randint(1, 3))]}


@pytest.fixture
def svc(tmp_path):
    s, _ = make_service(tmp_path, PROGS)
    s.fetch_programs()
    return s


def has_regex(cond: dict) -> bool:
    if 'and' in cond or 'or' in cond:
        return any(has_regex(c) for c in cond.get('and', cond.get('or', [])))
    if 'not' in cond:
        return has_regex(cond['not'])
    return cond['op'] == 'regex'


def test_sql_narrowing_never_changes_the_result(svc):
    everything = svc.store.all()
    assert len(everything) == 7
    rng = random.Random(20261228)
    trees = [dict(l) for l in LEAVES] + [{'not': dict(l)} for l in LEAVES] \
        + [{'and': [a, b]} for a, b in itertools.combinations(LEAVES, 2)] \
        + [{'or': [a, {'not': b}]} for a, b in itertools.combinations(LEAVES, 2)] \
        + [random_tree(rng, 4) for _ in range(500)]
    for cond in trees:
        conditions.validate(cond)
        want = [p.key for p in everything if conditions.evaluate(cond, p.field)]
        cands = svc.store.candidates(cond)
        assert {p.key for p in cands} >= set(want), cond          # 上界: 一致するものはすべて候補にある
        assert [p.key for p in cands if conditions.evaluate(cond, p.field)] == want, cond
        if not has_regex(cond):                                   # regex がなければ SQL だけで同じ集合になる
            assert [p.key for p in cands] == want, cond


def test_regex_only_condition_reads_all_candidates_and_judges_in_python(svc):
    cond = {'field': 'title', 'op': 'regex', 'value': '^JUNK'}
    assert len(svc.store.candidates(cond)) == 7
    sql, _ = conditions.narrow_sql({'and': [{'field': 'station', 'op': 'exact', 'value': 'TBS'}, cond]},
                                   lambda f: f'n_{f}')
    assert sql == 'n_station = ?'   # 落とせない葉は畳まれ、落とせる葉で絞る
    assert [p.title for p in svc.store.candidates({'and': [{'field': 'station', 'op': 'exact', 'value': 'TBS'}, cond]})] \
        == ['JUNK 爆笑問題カーボーイ', 'ｵｰﾄﾞﾘｰ特番']


def test_candidates_respect_since(svc):
    cond = {'field': 'title', 'op': 'contains', 'value': 'オールナイトニッポン'}
    assert [p.start for p in svc.store.candidates(cond, '20260107000000')] == ['20260107030000']


def test_planner_gives_same_result_from_store_and_from_list(svc):
    rules = [Rule(id=i + 1, name=f'r{i}', condition=c, bundle_overlaps=bool(i % 2), preferred_stations=['OBC'])
             for i, c in enumerate([LEAVES[0], LEAVES[5], {'or': [LEAVES[7], LEAVES[9]]}, {'not': LEAVES[11]}])]
    now = svc.now()
    a = planner.plan(planner.Matcher(svc.store, now, S), rules, [])
    b = planner.plan(planner.Matcher(planner.ProgramList(svc.store.all()), now, S), rules, [])
    assert {k: (e.rule_ids, e.adopted_rule_id, e.bundled) for k, e in a.items()} \
        == {k: (e.rule_ids, e.adopted_rule_id, e.bundled) for k, e in b.items()}
    assert a


def test_cache_follows_writes_from_another_process(svc, tmp_path):
    """別プロセス（CLI の fetch）が書いた番組表も、版が変わるのでキャッシュを読み直す。"""
    assert len(svc.store.all()) == 7
    loads = svc.store.loads
    svc.store.all()
    assert svc.store.loads == loads               # 変わっていなければ読み直さない
    other = Service(svc.cfg, Database(svc.cfg.db_path),
                    FakeClient({'LFR': [prog(title='新番組です')]}), svc.clock)
    other.store.fetch(['LFR'], sleep=lambda s: None)
    titles = [p.title for p in svc.store.all()]
    assert '新番組です' in titles and 'オードリーのオールナイトニッポン' in titles[1:] and len(titles) == 4
    assert svc.store.loads == loads + 1
    assert [p.title for p in svc.store.candidates({'field': 'title', 'op': 'contains', 'value': '新番組'})] == ['新番組です']


def test_index_is_rebuilt_when_title_replace_changes(tmp_path):
    """索引列は置換後の番組名から作る。置換設定が変われば起動時に作り直す。"""
    svc, _ = make_service(tmp_path, PROGS)
    svc.fetch_programs()
    cond = {'field': 'title', 'op': 'prefix', 'value': 'ANN '}
    assert svc.store.candidates(cond) == []
    svc.cfg.title_replace = {'オールナイトニッポン': 'ANN '}
    again = Service(svc.cfg, Database(svc.cfg.db_path), svc.client, svc.clock)
    assert again.store.ensure_index() is False   # 起動時に作り直し済み
    got = [p.title for p in again.store.candidates({'field': 'title', 'op': 'contains', 'value': 'ANN'})]
    assert got == [p.title for p in again.store.all() if conditions.evaluate(
        {'field': 'title', 'op': 'contains', 'value': 'ANN'}, p.field)]
    assert 'オードリーのANN ' in got


def test_dry_run_same_as_full_scan(svc):
    """dry-run の結果は、番組表を全件読んで判定した場合と同じ。"""
    svc.add_rule(svc.rule_from_input(title_rule('LFR', 'オードリー')))
    svc.add_rule(svc.rule_from_input({'name': 'w', 'bundle_overlaps': True, 'condition': {
        'or': [{'field': 'title', 'op': 'contains', 'value': 'オードリー'},
               {'field': 'pfm', 'op': 'regex', 'value': '若林'}]}}))
    rule = svc.rule_from_input({'name': 'n', 'condition': {'and': [
        {'field': 'desc', 'op': 'contains', 'value': '星野源'}, {'not': {'field': 'title', 'op': 'regex', 'value': '^ナイツ'}}]}})
    got = svc.dry_run(rule)
    full = planner.ProgramList(svc.store.all())
    svc.store.candidates = lambda cond, since='': full.candidates(cond, since)
    assert svc.dry_run(rule) == got
    assert [m['title'] for m in got['matches']] == ['オードリーのオールナイトニッポン']
