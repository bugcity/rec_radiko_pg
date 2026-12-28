"""実運用の不具合（2026-12-28）: 番組名に # が含まれているとルールが一致しない。

radiko の番組名は '# ラジぐぅ(1)' 'パンサー向井の#ふらっと (1)' '＃みちょパラ' のように # を飾りとして付ける
（同じ番組でも付かない回・局がある）。# は他の記号と同じく表記の差として正規化で消す。
"""
import pytest

from radiko_service import conditions
from radiko_service.models import Rule
from radiko_service.scheduler import Scheduler
from radiko_service.text import episode_title, normalize, series_key

from .helpers import make_service, prog, program, title_rule


@pytest.mark.parametrize('title, op, value', [
    ('# ラジぐぅ(1)', 'prefix', 'ラジぐぅ'),
    ('# ラジぐぅ(1)', 'prefix', '# ラジぐぅ'),
    ('# ラジぐぅ', 'exact', 'ラジぐぅ'),
    ('パンサー向井の#ふらっと (1)', 'contains', 'パンサー向井のふらっと'),
    ('パンサー向井の#ふらっと (1)', 'contains', '#ふらっと'),
    ('＃みちょパラ', 'prefix', 'みちょパラ'),     # 全角
    ('＃みちょパラ', 'exact', '#みちょパラ'),     # 全角と半角
    ('#みちょパラ', 'exact', '＃みちょパラ'),
    ('♯みちょパラ', 'exact', '#みちょパラ'),     # 音楽記号の ♯
    ('文化放送スポーツストリーム　#ラジオ版西村駅伝', 'contains', 'ラジオ版西村駅伝'),
])
def test_hash_is_ignored_like_other_symbols(title, op, value):
    p = program(title=title)
    assert conditions.evaluate({'field': 'title', 'op': op, 'value': value}, p.field)


def test_hash_does_not_change_other_words():
    p = program(title='# ラジぐぅ(1)')
    assert not conditions.evaluate({'field': 'title', 'op': 'prefix', 'value': 'ラジオ'}, p.field)
    assert normalize('# ラジぐぅ') == normalize('ラジぐぅ') == normalize('＃ラジぐぅ')


def test_hash_only_value_is_rejected():
    with pytest.raises(conditions.ConditionError, match='正規化すると空'):
        conditions.validate({'field': 'title', 'op': 'contains', 'value': '#'})


def test_same_episode_and_series_ignore_hash():
    assert episode_title('#ふらっと') == episode_title('ふらっと') == episode_title('＃ふらっと')
    assert series_key('# ラジぐぅ', []) == series_key('ラジぐぅ', [])


def test_rule_without_hash_reserves_hash_titles(tmp_path):
    data = {'OBC': [prog(station='OBC', start='20260107110000', end='20260107120000', title='# ラジぐぅ(1)'),
                    prog(station='OBC', start='20260108110000', end='20260108120000', title='# ラジぐぅ')],
            'LFR': [prog(start='20260110223000', end='20260110230000', title='＃みちょパラ')]}
    svc, _ = make_service(tmp_path, data)
    svc.fetch_programs()
    svc.add_rule(Rule.from_dict(title_rule('OBC', 'ラジぐぅ', mode='prefix')))
    svc.add_rule(Rule.from_dict(title_rule('LFR', '#みちょパラ', mode='exact')))
    got = sorted((u['station'], u['start']) for u in svc.upcoming())
    assert got == [('LFR', '20260110223000'), ('OBC', '20260107110000'), ('OBC', '20260108110000')]


def test_proposed_rule_from_hash_title_matches(tmp_path):
    data = {'LFR': [prog(start='20260110223000', end='20260110230000', title='＃みちょパラ'),
                    prog(start='20260117223000', end='20260117230000', title='みちょパラ')]}
    svc, _ = make_service(tmp_path, data)
    svc.fetch_programs()
    d = svc.propose_rule(('LFR', '20260110223000', '20260110230000'))
    r = svc.dry_run(Rule.from_dict(d))
    assert [(m['start'], m['status']) for m in r['matches']] == [('20260110223000', 'adopted'), ('20260117223000', 'adopted')]


def test_scheduler_start_regenerates_reservations(tmp_path):
    """一致の定義が変わった版で起動したとき、次の番組表取得を待たずに予約が揃う。"""
    svc, _ = make_service(tmp_path, {'OBC': [prog(station='OBC', start='20260107110000', end='20260107120000',
                                                  title='# ラジぐぅ(1)')]})
    svc.fetch_programs()
    svc.add_rule(Rule.from_dict(title_rule('OBC', 'ラジぐぅ', mode='prefix')))
    with svc.db.tx() as c:   # 以前の版で作られた状態（予約がない）を再現する
        c.execute('DELETE FROM reservation_rules')
        c.execute('DELETE FROM reservations')
    assert svc.upcoming() == []
    sch = Scheduler(svc)
    sch._stop.set()   # ループには入らず、起動時の処理だけ行う
    sch.run()
    assert [u['start'] for u in svc.upcoming()] == ['20260107110000']
