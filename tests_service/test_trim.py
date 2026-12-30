"""トリム（録音履歴から範囲を決めて切り出す・切り出し直す）と、オリジナル（切り出す前の録音）の再生。音声はすべて合成。"""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mutagen.mp4 import MP4

from radiko_service import cut as cut_mod
from radiko_service.core import Invalid
from radiko_service.server import create_app

from .test_concat import digest, length
from .test_concat_usecase import nas  # noqa: F401
from .test_cut import offset_in, quarantined, record_lfr, sec, set_range
from .test_dedupe import audio, build, by_station, record_both  # noqa: F401


def entry(svc, hid):
    return next(h for h in svc.history() if h['id'] == hid)


def test_usecase_adjust_cut_recording(tmp_path, audio, nas):  # noqa: F811
    """ルールで 10〜40 秒に切り出した録音を、オリジナルを基準に 7.5〜42 秒へ広げる → 切り出し版が変わり、オリジナルは聞ける → 元に戻す。"""
    svc, clock, rec = record_lfr(tmp_path, audio, sec(10, 40))
    c = TestClient(create_app(svc))
    hid, url = rec['id'], f'/api/history/{rec["id"]}'
    [orig] = quarantined(svc)
    before, kept = digest(orig), Path(rec['filepath'])
    tags = dict(MP4(kept).tags)
    [h] = c.get('/api/history').json()
    assert h['trim'] == {'available': True, 'reason': ''} and h['original'] == {'available': True, 'path': str(orig), 'reason': ''}
    # 画面の初期値は今の切り出し範囲で、基準はオリジナル
    t = c.get(f'{url}/trim').json()
    assert (t['original'], t['base'], t['start'], t['end']) == (True, str(orig), 10, 40)
    assert t['seconds'] == pytest.approx(75, abs=0.5)
    # オリジナルは途中から取れる（画面は範囲の前後だけを読む）
    r = c.get(f'{url}/original', headers={'Range': 'bytes=1000-1999'})
    assert r.status_code == 206 and r.content == orig.read_bytes()[1000:2000] and r.headers['cache-control'] == 'no-cache'

    clock.set('20260110120000')
    r = c.post(f'{url}/trim', json={'start': 7.5, 'end': 42, 'base': t['base']})
    assert r.status_code == 200
    [h] = c.get('/api/history').json()
    assert h['filepath'] == str(kept) and h['cut']['trim'] == {'start': 7.5, 'end': 42}
    assert h['cut']['range'] == sec(10, 40) and h['cut']['made_at'] == '20260110120000'
    assert length(kept) == pytest.approx(34.5, abs=0.15) and offset_in(kept, orig, 7.5) == pytest.approx(7.5, abs=0.15)
    assert dict(MP4(kept).tags) == tags
    # オリジナルは重複置き場にそのまま1つだけ。両方とも聞ける
    assert quarantined(svc) == [orig] and digest(orig) == before and not list(Path(svc.cfg.tmp_dir).iterdir())
    assert c.get(f'{url}/original').content == orig.read_bytes() and c.get(f'{url}/audio').content == kept.read_bytes()
    # もう一度開くと、今の範囲から始まる
    assert [c.get(f'{url}/trim').json()[k] for k in ('start', 'end')] == [7.5, 42]

    # 元に戻すと、切り出す前の録音。オリジナルの再生はなくなる
    assert c.post(f'{url}/undo-cut').status_code == 200
    assert digest(kept) == before and quarantined(svc) == []
    [h] = c.get('/api/history').json()
    assert not h['original']['available'] and c.get(f'{url}/original').status_code == 400
    # 戻した後は全体が基準。範囲はルールのものを再録音に使う（トリムは引き継がない）
    t = c.get(f'{url}/trim').json()
    assert (t['original'], t['base'], t['start'], t['end']) == (False, str(kept), 0, t['seconds'])
    assert h['cut']['range'] == sec(10, 40)


def test_usecase_whole_recording(tmp_path, audio, nas):  # noqa: F811
    """切り出しのない録音は全体から範囲を決める。今のファイルがオリジナルとして重複置き場に残る。"""
    svc, _, rec = record_lfr(tmp_path, audio, None)
    h, path = entry(svc, rec['id']), Path(rec['filepath'])
    before = digest(path)
    assert not h['original']['available'] and h['trim']['available']
    svc.trim(h['id'], 20, 50, svc.trim_state(h['id'])['base'])
    [orig] = quarantined(svc)
    assert digest(orig) == before and length(path) == pytest.approx(30, abs=0.15)
    assert offset_in(path, orig, 20) == pytest.approx(20, abs=0.15) and MP4(path).tags['\xa9alb'] == ['ももクロ']
    h = entry(svc, h['id'])
    assert 'range' not in h['cut'] and h['original']['path'] == str(orig) and h['uncut']['available']
    svc.undo_cut(h['id'])
    assert digest(path) == before and quarantined(svc) == []
    # 再録音しても、トリムした範囲では切り出さない
    svc.rerecord(h['id'])
    assert [u['keep_range'] for u in svc.upcoming() if u['station'] == 'LFR'] == [None]


@pytest.mark.parametrize('body', [
    {}, {'start': 5}, {'start': 40, 'end': 10}, {'start': 10, 'end': 10.5}, {'start': -1, 'end': 10}, {'start': '1', 'end': 10},
    {'start': True, 'end': 10}, {'start': 10, 'end': 90}, {'start': 100, 'end': 200}, {'start': 10, 'end': 20, 'base': 1},
    {'start': 10, 'end': 20, 'base': '/x'}, {'start': 0, 'end': 75}])
def test_invalid_trim_changes_nothing(tmp_path, audio, body):  # noqa: F811
    svc, _, rec = record_lfr(tmp_path, audio, None)
    before = digest(rec['filepath'])
    if body.get('end') == 75:       # 全体の指定は、切り出すところがない
        body = {'start': 0, 'end': length(rec['filepath'])}
    c = TestClient(create_app(svc))
    r = c.post(f'/api/history/{rec["id"]}/trim', json=body)
    assert r.status_code == 400 and r.json()['detail']
    assert digest(rec['filepath']) == before and quarantined(svc) == [] and entry(svc, rec['id'])['cut'] == {}
    assert c.post('/api/history/999/trim', json={'start': 1, 'end': 5}).status_code == 404
    assert c.get('/api/history/999/trim').status_code == c.get('/api/history/999/original').status_code == 404


@pytest.mark.parametrize('cut', [True, False])
@pytest.mark.parametrize('where', ['ffmpeg', 'tags', 'place', 'record'])
def test_failure_changes_nothing(tmp_path, audio, nas, monkeypatch, cut, where):  # noqa: F811
    svc, _, rec = record_lfr(tmp_path, audio, sec(10, 40) if cut else None)
    path = Path(rec['filepath'])
    state = lambda: (digest(path), [(p, digest(p)) for p in quarantined(svc)], svc.db.history_entry(rec['id']))  # noqa: E731
    before = state()

    def fail(*a, **kw):
        raise OSError('容量不足')
    with monkeypatch.context() as m:
        if where == 'ffmpeg':
            m.setattr(cut_mod.subprocess, 'run', fail)
        elif where == 'tags':
            m.setattr(cut_mod, 'copy_tags', fail)
        elif where == 'place':
            m.setattr(cut_mod.Moves, 'place', fail)
        else:
            m.setattr(svc.db, 'set_history_cut', fail)
        with pytest.raises(Invalid, match='容量不足'):
            svc.trim(rec['id'], 5, 30)
    assert state() == before and not list(Path(svc.cfg.tmp_dir).iterdir())
    svc.trim(rec['id'], 5, 30)
    assert length(path) == pytest.approx(25, abs=0.15)


def test_operated_while_trimming(tmp_path, audio, monkeypatch):  # noqa: F811
    """作っているあいだに別の画面でトリムされたら、後から終わった方は置き換えない。基準が変わった画面からの適用も断る。"""
    svc, _, rec = record_lfr(tmp_path, audio, None)
    real, base = cut_mod.Cutter._build, svc.trim_state(rec['id'])['base']

    def slow(self, *a):
        out = real(self, *a)
        monkeypatch.setattr(cut_mod.Cutter, '_build', real)
        svc.trim(rec['id'], 5, 30)
        return out
    monkeypatch.setattr(cut_mod.Cutter, '_build', slow)
    with pytest.raises(Invalid, match='操作された'):
        svc.trim(rec['id'], 40, 60)
    assert entry(svc, rec['id'])['cut']['trim'] == {'start': 5, 'end': 30} and len(quarantined(svc)) == 1
    with pytest.raises(Invalid, match='開き直す'):
        svc.trim(rec['id'], 40, 60, base)
    assert length(rec['filepath']) == pytest.approx(25, abs=0.15) and not list(Path(svc.cfg.tmp_dir).iterdir())


def test_original_state_follows_the_file(tmp_path, audio):  # noqa: F811
    """オリジナルの保存期間は最後に切り出した時から。消えたら再生できず、以後は今のファイルを基準にトリムできる。"""
    svc, clock, rec = record_lfr(tmp_path, audio, sec(10, 60))
    clock.set('20260120000000')
    svc.trim(rec['id'], 12, 58)
    clock.set('20260215000000')     # 録音から40日、トリムから26日
    assert svc.purge()['duplicates'] == 0 and entry(svc, rec['id'])['original']['available']
    clock.set('20260220000000')
    assert svc.purge()['duplicates'] == 1
    h = entry(svc, rec['id'])
    assert not h['original']['available'] and '削除済み' in h['original']['reason'] and h['audio']['available']
    with pytest.raises(Invalid):
        svc.original_file(rec['id'])
    # 46秒の切り出し版が新しい基準（オリジナル）になる
    t = svc.trim_state(rec['id'])
    assert not t['original'] and t['base'] == rec['filepath'] and t['end'] == t['seconds'] == pytest.approx(46, abs=0.15)
    before = digest(rec['filepath'])
    svc.trim(rec['id'], 1, 41)
    [orig] = quarantined(svc)
    h = entry(svc, rec['id'])
    assert digest(orig) == before and h['original']['available'] and 'original_deleted' not in h['cut']
    assert length(rec['filepath']) == pytest.approx(40, abs=0.15)
    # 期限によらず消えたとき（手で消した等）も、実際のファイルに合わせる
    orig.unlink()
    h = entry(svc, rec['id'])
    assert not h['original']['available'] and not h['uncut']['available'] and h['trim']['available']


def test_deleted_cut_file_still_has_original(tmp_path, audio):  # noqa: F811
    svc, _, rec = record_lfr(tmp_path, audio, sec(10, 40))
    svc.delete_file(rec['id'])
    h = entry(svc, rec['id'])
    assert not h['audio']['available'] and h['original']['available'] and svc.original_file(h['id']).is_file()
    assert not h['trim']['available'] and '先に切り出しを元に戻す' in h['trim']['reason']


def test_dedupe_group(tmp_path, audio):  # noqa: F811
    """重複を集約して残した録音はトリムでき、取り消せる。重複として移した録音は、集約を取り消してから。"""
    svc, clock = build(tmp_path, audio)
    record_both(svc, clock)
    h = by_station(svc)
    assert h['LFR']['dedupe']['state'] == 'kept' and h['LFR']['trim']['available']
    assert not h['SBC']['trim']['available'] and '先に集約を取り消す' in h['SBC']['trim']['reason']
    with pytest.raises(Invalid, match='集約'):
        svc.trim(h['SBC']['id'], 5, 30)
    before = digest(h['LFR']['filepath'])
    svc.trim(h['LFR']['id'], 5, 30)
    svc.undo_cut(h['LFR']['id'])
    assert digest(h['LFR']['filepath']) == before
    svc.trim(h['LFR']['id'], 5, 30)
    svc.restore_duplicate(h['SBC']['id'])       # 残した方をトリムしていても、集約は取り消せる
    assert Path(h['SBC']['filepath']).is_file() and by_station(svc)['SBC']['trim']['available']


def test_dedupe_does_not_merge_into_recording_trimmed_while_comparing(tmp_path, audio, monkeypatch):  # noqa: F811
    svc, clock = build(tmp_path, audio)
    compare = type(svc.deduper).compare

    def slow(self, h, c):
        ev = compare(self, h, c)
        svc.trim(c['id'], 5, 30)
        return ev
    monkeypatch.setattr(type(svc.deduper), 'compare', slow)
    record_both(svc, clock)
    h = by_station(svc)
    assert h['SBC']['dedupe']['comparisons'][0]['same'] and 'state' not in h['SBC']['dedupe']
    assert Path(h['SBC']['filepath']).is_file() and Path(h['LFR']['filepath']).is_file()


def test_concat_result_and_sources(tmp_path, audio):  # noqa: F811
    svc, clock = build(tmp_path, audio, sbc='other')
    lfr, sbc = record_both(svc, clock)
    r = svc.concat_history([lfr['id'], sbc['id']])
    with pytest.raises(Invalid, match='先に連結を取り消す'):
        svc.trim(lfr['id'], 5, 30)
    svc.trim(r['id'], 60, 100)      # 連結した結果は1つの録音としてトリムできる
    assert length(r['filepath']) == pytest.approx(40, abs=0.15) and entry(svc, r['id'])['original']['available']
    svc.undo_concat(r['id'])
    assert length(lfr['filepath']) == pytest.approx(75, abs=0.5) and Path(sbc['filepath']).is_file()
    with pytest.raises(Invalid):
        svc.undo_cut(r['id'])


def test_concat_refuses_recording_trimmed_while_joining(tmp_path, audio, monkeypatch):  # noqa: F811
    svc, clock = build(tmp_path, audio, sbc='other')
    lfr, sbc = record_both(svc, clock)
    build_ = type(svc.concatenator)._build

    def slow(self, *a):
        out = build_(self, *a)
        svc.trim(lfr['id'], 5, 30)
        return out
    monkeypatch.setattr(type(svc.concatenator), '_build', slow)
    with pytest.raises(Invalid, match='録音が変わった'):
        svc.concat_history([lfr['id'], sbc['id']])
    assert length(lfr['filepath']) == pytest.approx(25, abs=0.15)


def test_pending_failed_and_uncuttable_recordings(tmp_path, audio, monkeypatch):  # noqa: F811
    with monkeypatch.context() as m:
        m.setattr(cut_mod.Cutter, 'run', lambda self, i: {})
        svc, _, rec = record_lfr(tmp_path, audio, sec(10, 40))
    assert 'まだ終わっていない' in entry(svc, rec['id'])['trim']['reason']
    # ルールの範囲で切り出せなかった録音も、トリムで切り出せる（切り出せなかった記録は消える）
    svc.db.set_history_cut(rec['id'], {'range': sec(10, 400), 'failed_at': 'x', 'reason': '超える'})
    svc.trim(rec['id'], 10, 60)
    c = entry(svc, rec['id'])['cut']
    assert set(c) == {'range', 'trim', 'made_at', 'moved_to', 'seconds'}
    bad = svc.db.add_history({**rec, 'status': 'failed', 'filepath': '', 'cut': {}})
    assert not entry(svc, bad)['trim']['available'] and not entry(svc, bad)['original']['available']


def test_rule_change_does_not_touch_trimmed_file(tmp_path, audio):  # noqa: F811
    """起動時の続き（recover）やルールの変更は、トリムした録音に触らない。"""
    svc, _, rec = record_lfr(tmp_path, audio, sec(10, 40))
    svc.trim(rec['id'], 5, 30)
    before = digest(rec['filepath'])
    set_range(svc, sec(1, 9))
    svc.recover()
    assert digest(rec['filepath']) == before and entry(svc, rec['id'])['cut']['trim'] == {'start': 5, 'end': 30}
