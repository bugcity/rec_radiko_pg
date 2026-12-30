"""録音履歴の連結（選んだ録音を開始時刻順に1つのファイルにする。元は重複置き場へ。取り消せる）。"""
import hashlib
import subprocess
from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from mutagen.mp4 import MP4

from radiko_service import concat as concat_mod
from radiko_service import files as files_mod
from radiko_service.concat import ConcatError, probe
from radiko_service.core import Invalid
from radiko_service.models import TIME_FMT
from radiko_service.server import create_app

from .test_dedupe import SR, audio, build, record_both, synth  # noqa: F401


def digest(p) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def length(p) -> float:
    return MP4(p).info.length


def recorded(tmp_path, audio, sbc='other'):
    """自動の集約を止めて LFR 22:00 / SBC 23:00 を録った状態（別の内容）。"""
    svc, clock = build(tmp_path, audio, sbc=sbc)
    svc.cfg.dedupe.enabled = False
    record_both(svc, clock)
    h = {x['station']: x for x in svc.history()}
    return svc, clock, h['LFR'], h['SBC']


def listed(svc):
    return {x['id']: x for x in svc.history()}


def state_of(svc, tmp_path):
    """履歴の全行（一覧に出ないものも）とファイルの中身。失敗で何も変わっていないことの確認に使う。"""
    rows = svc.db.history_where()
    files = {str(p): digest(p) for p in sorted(tmp_path.rglob('*.m4a')) if 'audio' not in p.parts
             and p.parent.name != 'tmp' and 'tmp' not in p.relative_to(tmp_path).parts}
    return rows, files


def test_concat_in_start_order_moves_sources_and_follows_first(tmp_path, audio):
    svc, _, lfr, sbc = recorded(tmp_path, audio)
    lfr_hash, sbc_hash = digest(lfr['filepath']), digest(sbc['filepath'])
    want = length(lfr['filepath']) + length(sbc['filepath'])
    lfr_tags = dict(MP4(lfr['filepath']).tags)
    assert lfr['join']['available'] and sbc['join']['available']

    # 選んだ順ではなく開始時刻順。保存先・タグは先頭（LFR）
    plan = svc.concat_plan([sbc['id'], lfr['id']])
    assert [o['id'] for o in plan['order']] == [lfr['id'], sbc['id']]
    assert plan['filepath'] == lfr['filepath'] and plan['method'] == 'copy'
    r = svc.concat_history([sbc['id'], lfr['id']])

    assert r['filepath'] == lfr['filepath'] and r['tags'] == lfr['tags']
    assert (r['station'], r['start'], r['end']) == ('LFR', lfr['start'], sbc['end'])
    assert r['title'] == lfr['title'] and r['rule_id'] == lfr['rule_id'] and r['previous_id'] is None
    assert [p['station'] for p in r['parts']] == ['LFR', 'SBC']
    assert r['reservation_ids'] == lfr['reservation_ids'] + sbc['reservation_ids']
    c = r['concat']
    assert [s['id'] for s in c['sources']] == [lfr['id'], sbc['id']] and c['method'] == 'copy'
    # 連結したファイル: 長さは元の合計、タグは先頭の録音のまま、先頭は LFR の音
    assert abs(length(r['filepath']) - want) < 0.5
    assert dict(MP4(r['filepath']).tags) == lfr_tags
    # 元のファイルは重複置き場へ（中身はそのまま）
    q = tmp_path / 'quarantine'
    for h, hsh in ((lfr, lfr_hash), (sbc, sbc_hash)):
        e = svc.db.history_entry(h['id'])
        assert e['concat']['into'] == r['id'] and e['concat']['original_path'] == h['filepath']
        assert Path(e['concat']['moved_to']).parent == q and digest(e['concat']['moved_to']) == hsh
    assert not Path(sbc['filepath']).exists()
    # 一覧は連結結果の1件だけ（元は出ない）。結果は取り消せる、再録音・自動の集約の対象ではない
    L = listed(svc)
    assert set(L) == {r['id']}
    assert L[r['id']]['join'] == {'available': True, 'reason': '', 'undo': {'available': True, 'reason': ''}}
    assert not L[r['id']]['rerecord']['available'] and '連結' in L[r['id']]['rerecord']['reason']
    assert r['id'] not in svc.deduper.unchecked()
    # 再生は連結したファイル。元の録音の再生は重複置き場のファイル
    assert svc.audio_file(r['id']) == Path(r['filepath'])
    assert svc.audio_file(sbc['id']) == Path(svc.db.history_entry(sbc['id'])['concat']['moved_to'])


def test_undo_restores_sources_and_removes_result(tmp_path, audio):
    svc, _, lfr, sbc = recorded(tmp_path, audio)
    before = {h['id']: digest(h['filepath']) for h in (lfr, sbc)}
    r = svc.concat_history([lfr['id'], sbc['id']])
    out = svc.undo_concat(r['id'])
    # 元のファイルが元の場所に、中身もそのまま
    for h in (lfr, sbc):
        assert digest(h['filepath']) == before[h['id']]
        e = svc.db.history_entry(h['id'])
        assert 'into' not in e['concat'] and e['concat']['returned'][0]['into'] == r['id']
    assert [x['id'] for x in out['restored']] == [lfr['id'], sbc['id']]
    # 結果は取り消した記録だけ残り（一覧に出ない）、連結したファイルは消えた（先頭の場所は LFR の元のファイル）
    u = svc.db.history_entry(r['id'])
    assert u['concat']['undone_at'] and u['deleted']['by'] == 'concat_undo'
    assert set(listed(svc)) == {lfr['id'], sbc['id']}
    assert not list((tmp_path / 'quarantine').glob('*'))
    # 取り消した後は普通の録音: もう一度連結できる、再録音の判定も前と同じ、取り消しは2回できない
    L = listed(svc)
    assert L[lfr['id']]['join']['available'] and L[lfr['id']]['rerecord'] == lfr['rerecord']
    with pytest.raises(Invalid, match='連結した録音ではない'):
        svc.undo_concat(r['id'])
    r2 = svc.concat_history([lfr['id'], sbc['id']])
    assert set(listed(svc)) == {r2['id']}


def test_concat_of_concat_and_undo_in_reverse(tmp_path, audio):
    svc, clock, lfr, sbc = recorded(tmp_path, audio)
    r1 = svc.concat_history([lfr['id'], sbc['id']])
    # 3件目（同じ局の別の録音）を作り、結果とさらに連結する
    third = Path(tmp_path / 'storage' / 'extra.m4a')
    third.write_bytes(Path(audio['short']).read_bytes())
    hid = svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': '20260107220000',
                              'end': '20260107223000', 'title': 'extra', 'status': 'success',
                              'filepath': str(third), 'finished_at': svc.now_str()})
    r2 = svc.concat_history([hid, r1['id']])
    assert [s['id'] for s in r2['concat']['sources']] == [r1['id'], hid]
    assert r2['filepath'] == lfr['filepath'] and set(listed(svc)) == {r2['id']}
    # 内側を先に取り消すことはできない（理由を出す）
    with pytest.raises(Invalid, match=f'#{r2["id"]}'):
        svc.undo_concat(r1['id'])
    svc.undo_concat(r2['id'])
    assert set(listed(svc)) == {r1['id'], hid} and third.is_file()
    assert listed(svc)[r1['id']]['join']['undo']['available']
    svc.undo_concat(r1['id'])
    assert set(listed(svc)) == {lfr['id'], sbc['id'], hid}
    assert abs(length(lfr['filepath']) - length(audio['a'])) < 0.5


def test_reencode_when_formats_differ(tmp_path, audio):
    svc, _, lfr, sbc = recorded(tmp_path, audio)
    # SBC を別の形式（44.1kHz ステレオ）にする
    x = synth(5, 20)
    pcm = (np.clip(np.stack([x, x], 1), -1, 1) * 32767).astype('<i2').tobytes()
    subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 's16le', '-ar', str(SR), '-ac', '2', '-i', '-',
                    '-ar', '44100', '-c:a', 'aac', '-b:a', '96k', sbc['filepath']], input=pcm, check=True)
    want = length(lfr['filepath']) + length(sbc['filepath'])
    assert svc.concat_plan([lfr['id'], sbc['id']])['method'] == 'reencode'
    r = svc.concat_history([lfr['id'], sbc['id']])
    assert r['concat']['method'] == 'reencode'
    f, f0 = probe(Path(r['filepath'])), probe(Path(svc.db.history_entry(lfr['id'])['concat']['moved_to']))
    assert (f['codec'], f['sample_rate'], f['channels']) == (f0['codec'], f0['sample_rate'], f0['channels'])
    assert abs(length(r['filepath']) - want) < 1.0
    assert MP4(r['filepath']).tags['\xa9alb'] == [lfr['tags']['album']]


@pytest.mark.parametrize('where', ['build', 'length', 'move_second', 'place', 'db'])
def test_failure_changes_nothing(tmp_path, audio, monkeypatch, where):
    svc, _, lfr, sbc = recorded(tmp_path, audio)
    before = state_of(svc, tmp_path)
    if where == 'build':
        real = subprocess.run
        monkeypatch.setattr(concat_mod.subprocess, 'run', lambda a, **k: real(
            a if a[0] != 'ffmpeg' else ['ffmpeg', '-v', 'error', '-i', '/nonexistent.m4a', '/tmp/x.m4a'], **k))
    elif where == 'length':
        real_len = concat_mod.length
        monkeypatch.setattr(concat_mod, 'length', lambda p: real_len(p) / 2 if Path(p).name.startswith('joined') else real_len(p))
    elif where in ('move_second', 'place'):
        real_move, n = files_mod.relocate, {'i': 0}

        def flaky(src, dst):
            n['i'] += 1
            if (where == 'move_second' and n['i'] == 2) or (where == 'place' and n['i'] == 3):
                raise OSError('disk full')
            real_move(src, dst)
        monkeypatch.setattr(files_mod, 'relocate', flaky)
    else:
        def broken(*a, **k):
            raise RuntimeError('db down')
        monkeypatch.setattr(svc.db, 'set_history_concat', broken)
    with pytest.raises((Invalid, OSError, RuntimeError)):
        svc.concat_history([lfr['id'], sbc['id']])
    assert state_of(svc, tmp_path) == before
    assert set(listed(svc)) == {lfr['id'], sbc['id']}
    assert not list((tmp_path / 'tmp').glob('concat_*'))


def test_undo_failure_changes_nothing(tmp_path, audio, monkeypatch):
    svc, _, lfr, sbc = recorded(tmp_path, audio)
    r = svc.concat_history([lfr['id'], sbc['id']])
    before = state_of(svc, tmp_path)
    real_move, n = files_mod.relocate, {'i': 0}

    def flaky(src, dst):
        n['i'] += 1
        if n['i'] == 2:
            raise OSError('disk full')
        real_move(src, dst)
    monkeypatch.setattr(files_mod, 'relocate', flaky)
    with pytest.raises(OSError):
        svc.undo_concat(r['id'])
    assert state_of(svc, tmp_path) == before and set(listed(svc)) == {r['id']}


def test_not_joinable_shows_reason(tmp_path, audio):
    svc, _, lfr, sbc = recorded(tmp_path, audio, sbc='same')
    # ファイルを削除した録音
    svc.delete_file(sbc['id'])
    L = listed(svc)
    assert not L[sbc['id']]['join']['available'] and '削除済み' in L[sbc['id']]['join']['reason']
    with pytest.raises(Invalid, match='削除済み'):
        svc.concat_history([lfr['id'], sbc['id']])
    with pytest.raises(Invalid, match='2件以上'):
        svc.concat_plan([lfr['id'], lfr['id']])
    # ファイルが見つからない録音
    Path(lfr['filepath']).rename(tmp_path / 'away.m4a')
    assert 'ファイルが見つからない' in listed(svc)[lfr['id']]['join']['reason']
    # 失敗した録音
    hid = svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': '20260108220000', 'end': '20260108223000',
                              'title': 'x', 'status': 'failed', 'finished_at': svc.now_str()})
    assert listed(svc)[hid]['join'] == {'available': False, 'reason': '成功した録音ではない'}


def test_dedupe_group_and_concat_do_not_overlap(tmp_path, audio):
    svc, _, lfr, sbc = recorded(tmp_path, audio, sbc='same')
    svc.merge_history([lfr['id'], sbc['id']])
    L = listed(svc)
    # 集約のまとまり（残した方も重複も）は連結に選べない
    assert '集約を取り消してから' in L[lfr['id']]['join']['reason']
    assert '重複として集約' in L[sbc['id']]['join']['reason']
    svc.restore_duplicate(sbc['id'])
    r = svc.concat_history([lfr['id'], sbc['id']])
    # 連結した元は集約に選べない。結果は手動で集約できるが、集約のまとまりに入ると連結を取り消せない
    assert svc.deduper.mergeable(svc.db.history_entry(lfr['id'])).startswith('連結した元')
    other = tmp_path / 'storage' / 'other.m4a'
    other.write_bytes(Path(audio['other']).read_bytes())
    oid = svc.db.add_history({'reservation_ids': [], 'station': 'QRR', 'start': '20260106220000', 'end': '20260106233000',
                              'title': lfr['title'], 'status': 'success', 'filepath': str(other), 'finished_at': svc.now_str()})
    svc.merge_history([r['id'], oid], keep=oid)
    assert '集約' in listed(svc)[oid]['join']['reason']
    with pytest.raises(Invalid, match='先に集約を取り消す'):
        svc.undo_concat(r['id'])
    svc.restore_duplicate(r['id'])
    svc.undo_concat(r['id'])
    assert set(listed(svc)) == {lfr['id'], sbc['id'], oid}


def test_purge_deletes_sources_after_quarantine_days(tmp_path, audio):
    svc, clock, lfr, sbc = recorded(tmp_path, audio)
    svc.cfg.dedupe.quarantine_days = 30
    r = svc.concat_history([lfr['id'], sbc['id']])
    assert svc.purge()['duplicates'] == 0
    clock.t = clock.t + timedelta(days=31)
    assert svc.purge()['duplicates'] == 2
    s = svc.db.history_entry(sbc['id'])
    assert s['deleted']['by'] == 'quarantine_days' and not Path(s['concat']['moved_to']).exists()
    u = listed(svc)[r['id']]['join']['undo']
    assert not u['available'] and '削除済み' in u['reason']
    assert Path(r['filepath']).is_file()      # 連結したファイルは残る


def test_api(tmp_path, audio):
    svc, _, lfr, sbc = recorded(tmp_path, audio)
    c = TestClient(create_app(svc))
    assert c.post('/api/history/concat/preview', json={'ids': 'x'}).status_code == 400
    p = c.post('/api/history/concat/preview', json={'ids': [sbc['id'], lfr['id']]}).json()
    assert [o['id'] for o in p['order']] == [lfr['id'], sbc['id']] and p['filepath'] == lfr['filepath']
    r = c.post('/api/history/concat', json={'ids': [sbc['id'], lfr['id']]}).json()
    assert [x['id'] for x in c.get('/api/history').json()] == [r['id']]
    assert c.post(f'/api/history/{lfr["id"]}/undo-concat').status_code == 400
    assert c.post('/api/history/9999/undo-concat').status_code == 404
    assert c.post(f'/api/history/{r["id"]}/undo-concat').status_code == 200
    assert {x['id'] for x in c.get('/api/history').json()} == {lfr['id'], sbc['id']}
