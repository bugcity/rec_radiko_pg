"""二重実行: 同じ操作が同時・続けて来ても、元ファイルを二重に動かさず、既存の結果か理由の分かる競合にする。"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from radiko_service.core import Invalid
from radiko_service.server import create_app

from .helpers import make_service, prog, title_rule
from .test_concat import digest, listed, recorded
from .test_dedupe import audio, build, by_station, record_both  # noqa: F401


def together(*fs):
    """同時に始めて、それぞれの結果か例外を返す。"""
    gate = threading.Barrier(len(fs))

    def run(f):
        gate.wait()
        try:
            return f()
        except Exception as e:  # noqa: BLE001
            return e
    with ThreadPoolExecutor(len(fs)) as ex:
        return list(ex.map(run, fs))


def count_builds(svc, monkeypatch, wait=0.3):
    real, calls = svc.concatenator._build, []

    def slow(plan, work):
        calls.append([o['id'] for o in plan['order']])
        time.sleep(wait)
        return real(plan, work)
    monkeypatch.setattr(svc.concatenator, '_build', slow)
    return calls


def test_same_concat_at_once_runs_once_and_returns_same_result(tmp_path, audio, monkeypatch):
    svc, _, lfr, sbc = recorded(tmp_path, audio)
    before = {h['id']: digest(h['filepath']) for h in (lfr, sbc)}
    calls = count_builds(svc, monkeypatch)
    ids = [lfr['id'], sbc['id']]
    out = together(*[lambda i=i: svc.concat_history(i) for i in (ids, ids[::-1], ids, ids)])
    assert len({r['id'] for r in out}) == 1 and len(calls) == 1
    assert set(listed(svc)) == {out[0]['id']}
    q = sorted((tmp_path / 'quarantine').iterdir())
    assert len(q) == 2
    # 後から続けて来ても同じ結果。結果のファイルは変わらない
    result = digest(out[0]['filepath'])
    r = TestClient(create_app(svc)).post('/api/history/concat', json={'ids': ids})
    assert r.status_code == 200 and r.json()['id'] == out[0]['id'] and digest(out[0]['filepath']) == result
    # 元に戻せる（二重に移していない）。取り消した後の連結は新しい連結
    svc.undo_concat(out[0]['id'])
    assert {h['id']: digest(h['filepath']) for h in (lfr, sbc)} == before
    assert svc.concat_history(ids)['id'] != out[0]['id']


def test_partly_overlapping_concat_is_a_conflict(tmp_path, audio, monkeypatch):
    svc, _, lfr, sbc = recorded(tmp_path, audio)
    third = tmp_path / 'storage' / 'third.m4a'
    third.write_bytes(Path(audio['short']).read_bytes())
    tid = svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': '20260107220000', 'end': '20260107223000',
                              'title': 'third', 'status': 'success', 'filepath': str(third), 'finished_at': svc.now_str()})
    count_builds(svc, monkeypatch)
    out = together(lambda: svc.concat_history([lfr['id'], sbc['id']]), lambda: svc.concat_history([sbc['id'], tid]))
    done = [r for r in out if isinstance(r, dict)]
    lost = [r for r in out if isinstance(r, Exception)]
    assert len(done) == 1 and isinstance(lost[0], Invalid) and f'履歴 #{done[0]["id"]} に連結済み' in str(lost[0])
    assert len(list((tmp_path / 'quarantine').iterdir())) == 2


def test_delete_during_concat_keeps_the_rest(tmp_path, audio, monkeypatch):
    svc, _, lfr, sbc = recorded(tmp_path, audio)
    real = svc.concatenator._build

    def build_then_delete(plan, work):
        out = real(plan, work)
        svc.delete_file(sbc['id'])
        return out
    monkeypatch.setattr(svc.concatenator, '_build', build_then_delete)
    with pytest.raises(Invalid, match='削除済み'):
        svc.concat_history([lfr['id'], sbc['id']])
    assert Path(lfr['filepath']).is_file()
    assert set(listed(svc)) == {lfr['id'], sbc['id']} and not list((tmp_path / 'quarantine').glob('*'))


@pytest.mark.parametrize('op', ['undo', 'delete', 'merge', 'unmerge', 'rerecord'])
def test_same_history_operation_at_once_takes_effect_once(tmp_path, audio, op):
    svc, _, lfr, sbc = recorded(tmp_path, audio, sbc='same')
    ids = [lfr['id'], sbc['id']]
    if op == 'undo':
        rid = svc.concat_history(ids)['id']
        f = lambda: svc.undo_concat(rid)  # noqa: E731
    elif op == 'delete':
        f = lambda: svc.delete_file(sbc['id'])  # noqa: E731
    elif op == 'merge':
        f = lambda: svc.merge_history(ids)  # noqa: E731
    elif op == 'unmerge':
        svc.merge_history(ids)
        f = lambda: svc.restore_duplicate(sbc['id'])  # noqa: E731
    else:
        f = lambda: svc.rerecord(lfr['id'])  # noqa: E731
    out = together(f, f, f)
    assert sum(isinstance(r, dict) for r in out) == 1
    assert all(isinstance(r, Invalid) and str(r) for r in out if not isinstance(r, dict))   # 後発は理由の分かる競合
    q = list((tmp_path / 'quarantine').glob('*'))
    assert len(q) == (1 if op == 'merge' else 0)
    assert Path(lfr['filepath']).is_file() and Path(sbc['filepath']).is_file() == (op not in ('delete', 'merge'))


@pytest.mark.parametrize('op', ['concat', 'delete', 'merge'])
def test_auto_dedupe_does_not_touch_recordings_changed_while_comparing(tmp_path, audio, monkeypatch, op):
    """自動の集約が比べているあいだに利用者が操作した録音は、集約しない（ファイルを二重に動かさない）。"""
    svc, _, lfr, sbc = recorded(tmp_path, audio, sbc='same')
    svc.cfg.dedupe.enabled = True
    real = svc.deduper.compare

    def compare(h, c):
        ev = real(h, c)
        {'concat': lambda: svc.concat_history([lfr['id'], sbc['id']]), 'delete': lambda: svc.delete_file(lfr['id']),
         'merge': lambda: svc.merge_history([lfr['id'], sbc['id']])}[op]()
        return ev
    monkeypatch.setattr(svc.deduper, 'compare', compare)
    d = svc.dedupe(sbc['id'])
    assert 'error' not in d and d['comparisons'][0]['same']
    L = by_station(svc)
    if op == 'concat':
        r = next(iter(listed(svc).values()))
        assert r['concat']['sources'] and Path(r['filepath']).is_file() and r['join']['undo']['available']
    elif op == 'delete':
        assert Path(sbc['filepath']).is_file() and L['SBC']['dedupe'].get('state') is None
    else:
        assert L['SBC']['dedupe']['state'] == 'merged' and len(L['LFR']['dedupe']['merged']) == 1


def test_deleted_recording_is_not_mergeable_even_if_path_is_reused(tmp_path, audio):
    """削除した録音の場所に別の録音が置かれても、削除した録音としては集約しない。"""
    svc, _, lfr, sbc = recorded(tmp_path, audio, sbc='same')
    svc.delete_file(lfr['id'])
    Path(lfr['filepath']).write_bytes(Path(audio['other']).read_bytes())
    assert not listed(svc)[lfr['id']]['mergeable']
    with pytest.raises(Invalid, match='削除済み'):
        svc.merge_history([lfr['id'], sbc['id']])


def test_add_same_rule_at_once_adds_one(tmp_path):
    svc, _ = make_service(tmp_path, {'LFR': [prog(title='番組')]})
    svc.fetch_programs(sleep=lambda s: None)
    rule = svc.rule_from_input(title_rule('LFR', '番組'))
    out = together(*[lambda: svc.add_rule(rule)] * 4)
    assert len({r['id'] for r in out}) == 1 and len(svc.db.rules()) == 1
    # 内容が違えば別のルール
    svc.add_rule(svc.rule_from_input(title_rule('LFR', '番組', priority=1)))
    assert len(svc.db.rules()) == 2


def test_reservation_and_fetch_at_once(tmp_path, monkeypatch):
    svc, _ = make_service(tmp_path, {'LFR': [prog(title='番組')]})
    svc.fetch_programs(sleep=lambda s: None)
    key = ('LFR', '20260106010000', '20260106030000')
    out = together(*[lambda: svc.reserve_once(key)] * 4)
    assert len({r['id'] for r in out}) == 1 and len(svc.db.reservations()) == 1
    rid = out[0]['id']
    out = together(*[lambda: svc.cancel(rid)] * 3)
    assert sum(isinstance(r, dict) for r in out) == 1 and svc.db.reservation(rid).state == 'cancelled'
    # 番組表の取得は、同時に押しても1回だけ始める
    release, n = threading.Event(), []
    monkeypatch.setattr(svc, 'fetch_programs', lambda: (n.append(1), release.wait(5)))
    c = TestClient(create_app(svc))
    out = together(*[lambda: c.post('/api/fetch').json()['started']] * 5)
    release.set()
    assert sorted(out) == [False] * 4 + [True] and len(n) == 1
