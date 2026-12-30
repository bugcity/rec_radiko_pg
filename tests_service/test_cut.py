"""残す範囲（ルールの keep_range）: 録音後にその範囲だけを切り出し、元のファイルは重複置き場へ移す。

音声はすべて合成。分は小数でも指定できるので、短い音声では秒を 60 で割って指定する。
"""
import sqlite3
import stat
import subprocess
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from mutagen.mp4 import MP4

from radiko_service import cut as cut_mod
from radiko_service import planner
from radiko_service.concat import probe
from radiko_service.db import Database
from radiko_service.models import Reservation, Rule
from radiko_service.recorder import Recorder
from radiko_service.server import create_app

from .helpers import make_service, prog, title_rule
from .test_concat import digest, length
from .test_concat_usecase import nas  # noqa: F401
from .test_dedupe import FAKE_REC, LFR_START, audio, build, record_both  # noqa: F401

SR = 8000


def sec(a, b) -> dict:
    return {'start': a / 60, 'end': b / 60}


def decode(path, start=0.0, seconds=None) -> np.ndarray:
    args = ['ffmpeg', '-nostdin', '-v', 'error', '-ss', str(start), '-i', str(path)]
    args += ['-t', str(seconds)] if seconds else []
    r = subprocess.run([*args, '-ac', '1', '-ar', str(SR), '-f', 's16le', '-'], capture_output=True, check=True)
    return np.frombuffer(r.stdout, dtype='<i2').astype(float)


def offset_in(part, whole, near: float) -> float:
    """part の先頭が whole の何秒目か（near の前後1秒から、波形の相関が最大の位置）。"""
    a = decode(part, 1, 5)          # near ちょうどなら、b の 1 秒目に現れる
    b = decode(whole, near, 7)
    c = np.correlate(b, a, 'valid')
    i = int(np.argmax(c))
    assert c[i] / (np.linalg.norm(a) * np.linalg.norm(b[i:i + len(a)])) > 0.9
    return near - 1 + i / SR


def quarantined(svc) -> list[Path]:
    q = Path(svc.cfg.dedupe.quarantine_dir)
    return sorted(q.iterdir()) if q.exists() else []


def set_range(svc, r, rule_id=None):
    rule = svc.get_rule(rule_id or svc.db.rules()[0].id)
    return svc.update_rule(rule.id, svc.rule_from_input({'keep_range': r}, base=rule))


def setup_recorder(tmp_path, files: dict):
    sh = tmp_path / 'rec.sh'
    sh.write_text(FAKE_REC)
    sh.chmod(sh.stat().st_mode | stat.S_IEXEC)
    (tmp_path / 'audio').mkdir()
    for name, src in files.items():
        (tmp_path / 'audio' / f'{name}.m4a').write_bytes(Path(src).read_bytes())


def record_lfr(tmp_path, audio, r, **kw):
    """LFR の1回だけを範囲 r で録った状態。"""
    svc, clock = build(tmp_path, audio, **kw)
    if r is not None:
        set_range(svc, r)
    clock.set('20260106223600')
    [h] = svc.run_due()
    return svc, clock, h


# ---------- ユースケース ----------

@pytest.fixture(scope='module')
def hour(tmp_path_factory):
    """60分の合成音声。1分ごとに高さが変わる（n 分目は 300 + 20n Hz）ので、どの分が残ったかが分かる。"""
    p = tmp_path_factory.mktemp('hour') / 'hour.m4a'
    subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                    'aevalsrc=0.5*sin(2*PI*(300+20*floor(t/60))*t):s=16000:d=3600', '-c:a', 'aac', '-b:a', '32k', str(p)],
                   check=True)
    return p


def minute_at(path, t) -> int:
    x = decode(path, t, 1)
    return round((np.argmax(np.abs(np.fft.rfft(x * np.hanning(len(x))))) * SR / len(x) - 300) / 20)


def test_usecase_morning_story(tmp_path, hour, nas, monkeypatch):  # noqa: F811
    """ルールに 43〜52 分を設定 → 録音 → 9分のファイルが保存先に、元のファイルが重複置き場にある。"""
    setup_recorder(tmp_path, {'802_20260111100000': hour})
    monkeypatch.setattr(Recorder, '_artwork', lambda self, img: b'\xff\xd8cover')
    svc, clock = make_service(tmp_path, {'802': [
        prog(station='802', title='SUPERFINE SUNDAY(10時台)', pfm='DJ', start='20260111100000', end='20260111110000')]})
    svc.cfg.dedupe.quarantine_dir = tmp_path / 'duplicates'
    svc.cfg.notify.method, svc.cfg.notify.on_success = 'slack', True
    sent = []
    svc.notifier.send = lambda subject, body: sent.append((subject, body))
    svc.fetch_programs()
    c = TestClient(create_app(svc))
    rule = title_rule('802', 'SUPERFINE SUNDAY', template={'album': 'MORNING STORY', 'title': '%Y-%m-%d',
                                                          'filename': 'story_%Y%m%d', 'storage_dir': 'story'},
                      keep_range={'start': 43, 'end': 52})
    # 確定の前（dry-run）と予約予定で、範囲が分かる
    [m] = c.post('/api/rules/dry-run', json={'rule': rule}).json()['matches']
    assert m['keep_range'] == {'start': 43, 'end': 52, 'warning': ''}
    rid = c.post('/api/rules', json={'rule': rule}).json()['id']
    assert [r['keep_range'] for r in c.get('/api/rules').json()] == [{'start': 43, 'end': 52}]
    [u] = c.get('/api/upcoming').json()
    assert u['keep_range'] == {'start': 43, 'end': 52, 'warning': ''}

    clock.set('20260111110600')
    [r] = svc.run_due()
    assert r['status'] == 'success'
    [h] = c.get('/api/history').json()
    kept = tmp_path / 'storage' / 'story' / 'story_20260111.m4a'
    assert h['filepath'] == str(kept) and h['rule_id'] == rid
    # 保存先: 9分。43分目の頭から51分目の終わりまで。形式は元のまま（再エンコードしない）
    assert length(kept) == pytest.approx(540, abs=0.2)
    assert [minute_at(kept, t) for t in (0.3, 58, 62, 538)] == [43, 43, 44, 51]
    [orig] = quarantined(svc)
    assert probe(kept)['codec'] == probe(orig)['codec'] and probe(kept)['sample_rate'] == probe(orig)['sample_rate']
    # タグとアートワークは切り出した後にも付いている
    t = MP4(kept).tags
    assert (t['\xa9alb'], t['\xa9nam'], t['\xa9ART']) == (['MORNING STORY'], ['2026-01-11'], ['DJ'])
    assert [bytes(x) for x in t['covr']] == [b'\xff\xd8cover']
    # 重複置き場: 元の60分（タグつき）
    assert length(orig) == pytest.approx(3600, abs=1) and MP4(orig).tags['\xa9alb'] == ['MORNING STORY']
    assert h['cut']['range'] == {'start': 43, 'end': 52} and h['cut']['moved_to'] == str(orig)
    assert h['cut']['seconds'] == [pytest.approx(3600, abs=1), pytest.approx(540, abs=0.2)]
    assert '残した範囲: 43分〜52分' in sent[-1][1]
    assert not list(Path(svc.cfg.tmp_dir).iterdir())

    # 履歴から元に戻せる（もう一度は戻せない）
    assert h['uncut']['available']
    before = digest(orig)
    assert c.post(f'/api/history/{h["id"]}/undo-cut').status_code == 200
    assert digest(kept) == before and quarantined(svc) == [] and not list(Path(svc.cfg.tmp_dir).iterdir())
    [h] = c.get('/api/history').json()
    assert h['cut']['undone_at'] and not h['uncut']['available'] and h['audio']['path'] == str(kept)
    assert c.post(f'/api/history/{h["id"]}/undo-cut').status_code == 400
    assert c.post('/api/history/999/undo-cut').status_code == 404


# ---------- ルールの検査 ----------

@pytest.mark.parametrize('bad', [
    {'start': 52, 'end': 43}, {'start': 43, 'end': 43}, {'start': -1, 'end': 5}, {'start': 1}, {'start': 1, 'end': None},
    {'start': '1', 'end': 5}, {'start': True, 'end': 5}, {'start': 1, 'end': 5, 'x': 1}, {}, [43, 52], 43])
def test_invalid_range_is_rejected(tmp_path, bad):
    svc, _ = make_service(tmp_path, {'LFR': [prog()]})
    svc.fetch_programs()
    c = TestClient(create_app(svc))
    rule = title_rule('LFR', '番組')
    assert c.post('/api/rules', json={'rule': {**rule, 'keep_range': bad}}).status_code == 400
    assert c.post('/api/rules/dry-run', json={'rule': {**rule, 'keep_range': bad}}).status_code == 400
    assert svc.db.rules() == []
    rid = c.post('/api/rules', json={'rule': {**rule, 'keep_range': {'start': 0, 'end': 5.5}}}).json()['id']
    assert c.put(f'/api/rules/{rid}', json={'rule': {'keep_range': bad}}).status_code == 400
    assert svc.get_rule(rid).keep_range == {'start': 0, 'end': 5.5}
    # null で指定なしに戻る
    assert c.put(f'/api/rules/{rid}', json={'rule': {'keep_range': None}}).json()['keep_range'] is None


def test_range_beyond_program_is_warned_before_recording(tmp_path):
    parts = [prog(title='ラジオショー 1時台', start='20260106130000', end='20260106140000'),
             prog(title='ラジオショー 2時台', start='20260106140000', end='20260106150000')]
    svc, _ = make_service(tmp_path, {'LFR': parts})
    svc.fetch_programs()
    rule = Rule.from_dict(title_rule('LFR', 'ラジオショー', series_key='ラジオショー', keep_range={'start': 70, 'end': 130}))
    m = svc.dry_run(rule)['matches']
    assert '長さ（120.0分）を超える' in m[0]['keep_range']['warning']     # 連結した全体の長さと比べる
    rule.keep_range = {'start': 70, 'end': 120}
    assert [x['keep_range']['warning'] for x in svc.dry_run(rule)['matches']] == ['', '']


# ---------- 切り出せないとき ----------

@pytest.mark.parametrize('r, ok', [(sec(30, 79), True), (sec(30, 90), False), (sec(100, 200), False)])
def test_range_beyond_recording_keeps_original(tmp_path, audio, r, ok):  # noqa: F811
    """75秒の録音。録音の長さを超える範囲は切り出さない（終わりの数秒の不足は録音の終わりまで）。"""
    svc, _, h = record_lfr(tmp_path, audio, r)
    assert h['status'] == 'success' and svc.db.reservations('WHERE id = ?', h['reservation_ids'])[0].state == 'done'
    [x] = svc.history()
    if ok:
        assert length(x['filepath']) == pytest.approx(45, abs=0.5) and len(quarantined(svc)) == 1
        return
    assert length(x['filepath']) == pytest.approx(75, abs=0.5) and quarantined(svc) == []
    assert '録音の長さ' in x['cut']['reason'] and 'made_at' not in x['cut'] and x['reason'] == ''
    assert MP4(x['filepath']).tags['\xa9alb'] == ['ももクロ'] and x['audio']['available']


@pytest.mark.parametrize('where', ['ffmpeg', 'place', 'record'])
def test_failure_keeps_original_and_leaves_nothing(tmp_path, audio, nas, monkeypatch, where):  # noqa: F811
    svc, clock = build(tmp_path, audio)
    set_range(svc, sec(10, 40))

    def fail(*a, **kw):
        raise OSError('容量不足')
    if where == 'ffmpeg':
        monkeypatch.setattr(cut_mod.subprocess, 'run',
                            lambda a, **kw: subprocess.CompletedProcess(a, 1, '', 'broken'))
        monkeypatch.setattr(svc.recorder().__class__, 'record', lambda self, parts, tags, img: placed(self, tags))
    elif where == 'place':
        monkeypatch.setattr(cut_mod.Moves, 'place', fail)
    else:
        real = svc.db.set_history_cut
        monkeypatch.setattr(svc.db, 'set_history_cut', lambda i, c: fail() if 'made_at' in c else real(i, c))

    def placed(rec, tags):      # ffmpeg だけを失敗させるので、録音は用意した音声を置くだけにする
        dst = rec.destination(tags)
        dst.parent.mkdir(parents=True)
        dst.write_bytes((tmp_path / 'audio' / f'LFR_{LFR_START}.m4a').read_bytes())
        return dst
    clock.set('20260106223600')
    [h] = svc.run_due()
    [x] = svc.history()
    assert h['status'] == x['status'] == 'success' and x['cut']['reason']
    assert length(x['filepath']) == pytest.approx(75, abs=0.5)
    assert quarantined(svc) == [] and not list(Path(svc.cfg.tmp_dir).glob('*'))


# ---------- 範囲のないルール ----------

def test_rule_without_range_is_unchanged(tmp_path, audio, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cut_mod.Cutter, '_build', lambda *a: pytest.fail('切り出してはいけない'))
    svc, _, h = record_lfr(tmp_path, audio, None)
    [x] = svc.history()
    assert x['cut'] == {} and quarantined(svc) == [] and length(x['filepath']) == pytest.approx(75, abs=0.5)
    assert '切り出し' not in svc._describe(h) and '残した範囲' not in svc._describe(h)
    assert [u['keep_range'] for u in svc.upcoming()] == [None]


def test_existing_db_and_snapshots_without_range(tmp_path):
    """以前の DB（列がない）と、以前の写し（項目がない）がそのまま使える。"""
    svc, _ = make_service(tmp_path)
    svc.add_rule(Rule.from_dict(title_rule('LFR', '番組')))
    svc.db._conn.close()
    con = sqlite3.connect(tmp_path / 'db.sqlite')
    con.execute('ALTER TABLE rules DROP COLUMN keep_range')
    con.execute('ALTER TABLE history DROP COLUMN cut')
    con.commit()
    con.close()
    db = Database(tmp_path / 'db.sqlite')
    assert [r.keep_range for r in db.rules()] == [None]
    db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': LFR_START, 'end': LFR_START, 'title': 'x',
                    'status': 'failed', 'finished_at': LFR_START})
    assert db.history()[0]['cut'] == {}
    # 項目のない以前の写しと、同じ設定の今の写しは、同じ採用元として連結される
    new = Rule.from_dict(title_rule('LFR', '番組', series_key='番組')).to_dict()
    old = {k: v for k, v in new.items() if k != 'keep_range'}
    res = [Reservation(station='LFR', start=s, end=e, title='番組', snapshot=snap) for s, e, snap in (
        ('20260106130000', '20260106140000', old), ('20260106140000', '20260106150000', new))]
    assert len(planner.group_items(planner.items_from_reservations(res, {}), svc.settings)) == 1


# ---------- 連結との関係 ----------

def test_range_applies_to_whole_of_joined_parts(tmp_path, audio):  # noqa: F811
    """2枠（75秒ずつ）を連結して録る。範囲 60〜100 秒は連結後の全体の先頭から数え、枠の境目をまたいで残す。"""
    setup_recorder(tmp_path, {'LFR_20260106130000': audio['a'], 'LFR_20260106140000': audio['other']})
    svc, clock = make_service(tmp_path, {'LFR': [
        prog(title='ラジオショー 1時台', start='20260106130000', end='20260106140000'),
        prog(title='ラジオショー 2時台', start='20260106140000', end='20260106150000')]})
    svc.cfg.dedupe.quarantine_dir = tmp_path / 'quarantine'
    svc.fetch_programs()
    svc.add_rule(Rule.from_dict(title_rule('LFR', 'ラジオショー', series_key='ラジオショー', keep_range=sec(60, 100))))
    clock.set('20260106150600')
    [h] = svc.run_due()
    assert h['status'] == 'success' and len(h['parts']) == 2
    [orig] = quarantined(svc)       # 重複置き場には連結後の元のファイルが1つ
    assert length(orig) == pytest.approx(150, abs=0.5) and length(h['filepath']) == pytest.approx(40, abs=0.2)
    assert offset_in(h['filepath'], orig, 60) == pytest.approx(60, abs=0.15)
    assert offset_in(h['filepath'], audio['a'], 60) == pytest.approx(60, abs=0.15)


def test_manual_concat_joins_cut_files_as_they_are(tmp_path, audio):  # noqa: F811
    """録音履歴の連結は切り出した後のファイルをつなぐ。取り消すと切り出した後に戻り、さらに元に戻せる。"""
    svc, clock = build(tmp_path, audio, sbc='other')
    set_range(svc, sec(10, 40))
    lfr, sbc = record_both(svc, clock)
    assert len(quarantined(svc)) == 2
    cut_files = [digest(h['filepath']) for h in (lfr, sbc)]
    r = svc.concat_history([lfr['id'], sbc['id']])
    assert length(r['filepath']) == pytest.approx(60, abs=0.5) and r['cut'] == {}
    assert len(quarantined(svc)) == 4       # 切り出し前の元と、連結した元（切り出した後）
    with pytest.raises(ValueError, match='先に連結を取り消す'):
        svc.undo_cut(lfr['id'])
    svc.undo_concat(r['id'])
    assert [digest(h['filepath']) for h in (lfr, sbc)] == cut_files and len(quarantined(svc)) == 2
    svc.undo_cut(lfr['id'])
    assert length(lfr['filepath']) == pytest.approx(75, abs=0.5) and len(quarantined(svc)) == 1


# ---------- 集約との関係 ----------

def test_same_episode_is_merged_by_cut_audio(tmp_path, audio):  # noqa: F811
    """同じ範囲で録った同じ放送回（時差ネット）は、切り出した後の音声で比べて集約される。"""
    svc, clock = build(tmp_path, audio)
    set_range(svc, sec(12, 66))
    record_both(svc, clock)
    h = {x['station']: x for x in svc.history()}
    d = h['SBC']['dedupe']
    assert d['state'] == 'merged' and d['into'] == h['LFR']['id'] and h['LFR']['dedupe']['state'] == 'kept'
    assert d['evidence']['durations_seconds'] == [pytest.approx(54, abs=0.2)] * 2     # 切り出した後どうし
    assert length(h['LFR']['filepath']) == pytest.approx(54, abs=0.2) and not Path(h['SBC']['filepath']).exists()
    assert len(quarantined(svc)) == 3       # 切り出し前の元2つと、集約した SBC
    # 重複として移したあいだは元に戻せない（残した方はファイルが元の場所にあるので戻せる）。
    # 集約を取り消せば、切り出した後のファイルが戻り、元にも戻せる
    assert not h['SBC']['uncut']['available'] and '集約' in h['SBC']['uncut']['reason'] and h['LFR']['uncut']['available']
    svc.restore_duplicate(h['SBC']['id'])
    assert length(h['SBC']['filepath']) == pytest.approx(54, abs=0.2)
    svc.undo_cut(h['SBC']['id'])
    assert length(h['SBC']['filepath']) == pytest.approx(79, abs=0.5)


def test_cut_and_whole_recordings_are_not_merged(tmp_path, audio):  # noqa: F811
    """範囲のあるルールとないルールで同じ放送回を録ったら、全部残す方を重複置き場へ移さない。"""
    svc, clock = build(tmp_path, audio)
    first = svc.db.rules()[0]
    set_range(svc, sec(12, 66))
    svc.add_rule(Rule.from_dict({**title_rule('SBC', 'ももクロ', priority=5), 'name': '全部残す'}))
    record_both(svc, clock)
    h = {x['station']: x for x in svc.history()}
    assert h['LFR']['rule_id'] == first.id != h['SBC']['rule_id']
    [c] = h['SBC']['dedupe']['comparisons']
    assert c['with'] == h['LFR']['id'] and not c['same']
    assert length(h['LFR']['filepath']) == pytest.approx(54, abs=0.2)
    assert length(h['SBC']['filepath']) == pytest.approx(79, abs=0.5) and h['SBC']['cut'] == {}


# ---------- 削除・保存期間・再録音・中断 ----------

def test_undo_after_cut_file_deleted(tmp_path, audio):  # noqa: F811
    svc, _, h = record_lfr(tmp_path, audio, sec(10, 40))
    svc.delete_file(h['id'])
    assert len(quarantined(svc)) == 1
    x = svc.undo_cut(h['id'])
    assert x['deleted'] == {} and length(x['filepath']) == pytest.approx(75, abs=0.5)
    # 元の場所に別のファイルがあるときは戻さない
    (tmp_path / 'b').mkdir()
    svc2, _, h2 = record_lfr(tmp_path / 'b', audio, sec(10, 40))
    svc2.delete_file(h2['id'])
    Path(h2['filepath']).write_bytes(b'x')
    with pytest.raises(ValueError, match='別のファイル'):
        svc2.undo_cut(h2['id'])
    assert Path(h2['filepath']).read_bytes() == b'x' and len(quarantined(svc2)) == 1


def test_original_is_purged_after_quarantine_days(tmp_path, audio):  # noqa: F811
    svc, clock, h = record_lfr(tmp_path, audio, sec(10, 40))
    clock.set('20260204223600')
    assert svc.purge()['duplicates'] == 0 and len(quarantined(svc)) == 1
    clock.set('20260206223600')
    assert svc.purge()['duplicates'] == 1 and quarantined(svc) == []
    [x] = svc.history()
    # 切り出したファイルは残り、録音の削除とは記録しない
    assert x['deleted'] == {} and Path(x['filepath']).is_file() and x['cut']['original_deleted']['by'] == 'quarantine_days'
    assert '削除済み' in x['uncut']['reason']
    assert svc.purge()['duplicates'] == 0


def test_rerecord_and_kept_reservation_use_recorded_range(tmp_path, audio):  # noqa: F811
    svc, clock, h = record_lfr(tmp_path, audio, sec(10, 40), sbc='other')
    rid = svc.db.rules()[0].id
    # ルールを消して、残した予約（SBC）と再録音（LFR）が変更前の範囲を引き継ぐ
    svc.remove_rule(rid, keep='all')
    svc.rerecord(h['id'])
    assert {u['station']: u['keep_range']['end'] for u in svc.upcoming()} == {'LFR': 40 / 60, 'SBC': 40 / 60}
    clock.set('20260106233600')
    out = svc.run_due()
    assert len(out) == 2 and all(length(r['filepath']) == pytest.approx(30, abs=0.2) for r in out)
    assert Path(h['filepath']).is_file()


def test_interrupted_before_cut_is_resumed_at_startup(tmp_path, audio, monkeypatch):  # noqa: F811
    with monkeypatch.context() as m:
        m.setattr(cut_mod.Cutter, 'run', lambda self, i: {})
        svc, _, h = record_lfr(tmp_path, audio, sec(10, 40))
    # 失敗した録音（範囲つき）は対象にしない
    svc.db.add_history({**h, 'status': 'failed', 'filepath': '', 'cut': {'range': sec(10, 40)}})
    assert svc.cutter.pending() == [h['id']]
    svc.recover()
    assert length(h['filepath']) == pytest.approx(30, abs=0.2) and svc.cutter.pending() == []
    svc.recover()
    assert length(h['filepath']) == pytest.approx(30, abs=0.2) and len(quarantined(svc)) == 1
