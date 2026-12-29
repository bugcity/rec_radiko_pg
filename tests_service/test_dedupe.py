"""録音後の内容による集約（音声指紋で同じ放送回を判定し、重複を移す）。"""
import stat
import subprocess
from pathlib import Path

import numpy as np
import pytest

from radiko_service import fingerprint
from radiko_service.models import Rule

from .helpers import make_service, prog

SR = 16000


def synth(seed: int, seconds: float) -> np.ndarray:
    """話し声に似た音（音節ほどの長さの倍音の塊と短い無音）。seed ごとに内容が違う。"""
    rng = np.random.default_rng(seed)
    out, t = [], 0.0
    while t < seconds:
        d = rng.uniform(0.1, 0.4)
        tt = np.arange(int(d * SR)) / SR
        f0 = rng.uniform(100, 250)
        sig = sum(rng.uniform(0.2, 1) * np.sin(2 * np.pi * f0 * k * tt + rng.uniform(0, 6)) for k in range(1, 12))
        sig = sig * np.hanning(len(tt)) * rng.uniform(0.1, 1) * (0.02 if rng.random() < 0.15 else 1)
        out.append(sig)
        t += d
    x = np.concatenate(out)[:int(seconds * SR)]
    x = x + rng.normal(0, 0.01, len(x))
    return x / np.abs(x).max() * 0.8


def write_m4a(path: Path, x: np.ndarray) -> Path:
    pcm = (np.clip(x, -1, 1) * 32767).astype('<i2').tobytes()
    subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 's16le', '-ar', str(SR), '-ac', '1', '-i', '-',
                    '-c:a', 'aac', '-b:a', '48k', str(path)], input=pcm, check=True)
    return path


@pytest.fixture(scope='module')
def audio(tmp_path_factory):
    d = tmp_path_factory.mktemp('audio')
    a = synth(1, 75)
    # 同じ内容: 頭に局ごとの 4 秒（別の音）、音量違い、途中 6 秒の差し替え（CM など）
    b = np.concatenate([synth(9, 4), a * 0.6])
    b[30 * SR:36 * SR] = synth(10, 6)
    return {
        'a': write_m4a(d / 'a.m4a', a),
        'same': write_m4a(d / 'same.m4a', b),
        'other': write_m4a(d / 'other.m4a', synth(2, 75)),
        # 冒頭 10 秒（テーマ曲など）だけ同じで中身が違う
        'intro': write_m4a(d / 'intro.m4a', np.concatenate([a[:10 * SR], synth(3, 65)])),
        'short': write_m4a(d / 'short.m4a', a[:45 * SR]),
    }


SMALL = fingerprint.Thresholds(compare_seconds=40, max_offset_seconds=10, min_overlap_seconds=25)


def test_fingerprint_same_content_with_offset_and_replaced_part(audio):
    ev = fingerprint.compare_files(audio['a'], audio['same'], SMALL)
    assert ev['same'] and ev['ber'] < 0.35 and ev['match_ratio'] >= 0.7
    assert abs(ev['offset_seconds'] - 4) < 0.2           # 頭の 4 秒のずれを見つける
    ev = fingerprint.compare_files(audio['same'], audio['a'], SMALL)
    assert ev['same'] and abs(ev['offset_seconds'] + 4) < 0.2


def test_fingerprint_different_content(audio):
    ev = fingerprint.compare_files(audio['a'], audio['other'], SMALL)
    assert not ev['same'] and ev['ber'] > 0.4
    ev = fingerprint.compare_files(audio['a'], audio['intro'], SMALL)
    assert not ev['same'] and ev['match_ratio'] < 0.5    # 冒頭だけ同じものは同じとしない


def test_fingerprint_decode_error(tmp_path, audio):
    bad = tmp_path / 'bad.m4a'
    bad.write_bytes(b'not audio')
    with pytest.raises(fingerprint.FingerprintError):
        fingerprint.compare_files(audio['a'], bad, SMALL)


# ---------------- 録音から集約まで ----------------

FAKE_REC = '''#!/bin/sh
# rec_radiko_ts の代わり: 局と開始時刻ごとに用意した音声 (audio/<局>_<開始>.m4a) を -o に置く
while [ $# -gt 0 ]; do
  case "$1" in
    -u) URL="$2"; shift 2;;
    -o) OUT="$2"; shift 2;;
    *) shift;;
  esac
done
ST=$(echo "$URL" | cut -d/ -f6)
FT=$(echo "$URL" | cut -d/ -f7)
cp "$(dirname "$0")/audio/${ST}_${FT}.m4a" "$OUT"
'''

TITLE = 'ももクロくらぶxoxo'
LFR_START, SBC_START = '20260106220000', '20260106230000'


def build(tmp_path, audio, lfr='a', sbc='same', **dedupe):
    sh = tmp_path / 'rec.sh'
    sh.write_text(FAKE_REC)
    sh.chmod(sh.stat().st_mode | stat.S_IEXEC)
    (tmp_path / 'audio').mkdir()
    for st, start, key in (('LFR', LFR_START, lfr), ('SBC', SBC_START, sbc)):
        (tmp_path / 'audio' / f'{st}_{start}.m4a').write_bytes(audio[key].read_bytes())
    data = {
        'LFR': [prog(station='LFR', title=TITLE, start=LFR_START, end='20260106223000')],
        'SBC': [prog(station='SBC', title=TITLE, start=SBC_START, end='20260106233000')],
    }
    svc, clock = make_service(tmp_path, data)
    d = svc.cfg.dedupe
    d.compare_seconds, d.max_offset_seconds, d.min_overlap_seconds = 40, 10, 25
    d.quarantine_dir = tmp_path / 'quarantine'
    for k, v in dedupe.items():
        setattr(d, k, v)
    svc.fetch_programs()
    # 時差ネット: 同じ回を LFR 22:00 と SBC 23:00 で放送する（時間が重ならないので別々に予約される）
    svc.add_rule(Rule.from_dict({'name': 'ももクロ', 'condition': {'field': 'title', 'op': 'contains', 'value': 'ももクロ'},
                                 'template': {'album': 'ももクロ', 'title': '%Y-%m-%d', 'filename': 'momo_%Y%m%d_%H%M',
                                              'storage_dir': 'momo'}}))
    assert len(svc.upcoming()) == 2
    return svc, clock


def record_both(svc, clock):
    clock.set('20260106223600')
    lfr = svc.run_due()
    clock.set('20260106233600')
    sbc = svc.run_due()
    assert [r['status'] for r in lfr + sbc] == ['success', 'success']
    return lfr[0], sbc[0]


def by_station(svc):
    return {h['station']: h for h in svc.history()}


def test_same_episode_on_two_stations_is_merged(tmp_path, audio):
    svc, clock = build(tmp_path, audio)
    lfr, sbc = record_both(svc, clock)
    h = by_station(svc)
    d = h['SBC']['dedupe']
    # SBC（後の録音、キー局でない）を LFR に集約し、ファイルは消さずに移す
    assert d['state'] == 'merged' and d['into'] == h['LFR']['id'] and d['into_station'] == 'LFR'
    assert d['original_path'] == sbc['filepath'] and not Path(sbc['filepath']).exists()
    assert Path(d['moved_to']).is_file() and Path(d['moved_to']).parent == tmp_path / 'quarantine'
    assert Path(lfr['filepath']).is_file()
    # 判定根拠を残す
    ev = d['evidence']
    assert ev['method'] == 'spectral-bits-v1' and ev['same'] and ev['ber'] < 0.35 and ev['match_ratio'] >= 0.7
    assert ev['thresholds']['compare_seconds'] == 40 and len(ev['durations_seconds']) == 2
    assert 'station_priority' in d['keep_order']
    assert h['SBC']['dedupe']['comparisons'][0]['with'] == h['LFR']['id']
    assert h['LFR']['dedupe']['state'] == 'kept'
    assert h['LFR']['dedupe']['merged'] == [{'id': h['SBC']['id'], 'station': 'SBC', 'start': SBC_START, 'title': TITLE}]
    # 録音の結果（履歴の status）は成功のまま
    assert {x['status'] for x in h.values()} == {'success'}


def test_different_content_is_not_merged(tmp_path, audio):
    svc, clock = build(tmp_path, audio, sbc='other')
    _, sbc = record_both(svc, clock)
    h = by_station(svc)
    assert 'state' not in h['SBC']['dedupe'] and 'state' not in h['LFR']['dedupe']
    c = h['SBC']['dedupe']['comparisons']
    assert len(c) == 1 and c[0]['same'] is False and c[0]['reason'] == '先頭の音声指紋が一致しない'
    assert Path(sbc['filepath']).is_file()


def test_keeper_is_key_station_even_if_compared_later(tmp_path, audio):
    svc, clock = build(tmp_path, audio)
    # 集約を止めて両方録ってから、後で比べる（既存の録音に後から適用する CLI の dedupe と同じ）
    svc.cfg.dedupe.enabled = False
    record_both(svc, clock)
    svc.cfg.dedupe.enabled = True
    h = by_station(svc)
    # 比べる側が SBC でも LFR でも、残すのはキー局の LFR
    out = svc.dedupe(h['SBC']['id'])
    assert out['state'] == 'merged' and out['into'] == h['LFR']['id']
    # LFR はまだ比べていないので比べるが、相手はもう集約済みなので比べる相手がない。残した記録は変わらない
    assert [x['dedupe']['comparisons'] for x in svc.dedupe_unchecked()] == [[]]
    assert svc.dedupe_unchecked() == []
    h = by_station(svc)
    assert h['LFR']['dedupe']['state'] == 'kept' and not Path(h['SBC']['filepath']).exists()


def test_new_recording_keeps_and_moves_older(tmp_path, audio):
    svc, clock = build(tmp_path, audio)
    svc.cfg.dedupe.enabled = False
    record_both(svc, clock)
    svc.cfg.dedupe.enabled = True
    h = by_station(svc)
    # LFR の側から比べる: 残すのは自分（LFR）、比べた相手（SBC、既に置いてある録音）を移す
    out = svc.dedupe(h['LFR']['id'])
    assert out['state'] == 'kept' and out['merged'][0]['id'] == h['SBC']['id']
    assert by_station(svc)['SBC']['dedupe']['state'] == 'merged'


def test_station_priority_setting_decides_keeper(tmp_path, audio):
    svc, clock = build(tmp_path, audio)
    svc.settings.station_priority = ['SBC']
    record_both(svc, clock)
    h = by_station(svc)
    assert h['LFR']['dedupe']['state'] == 'merged' and h['LFR']['dedupe']['into_station'] == 'SBC'
    assert h['SBC']['dedupe']['state'] == 'kept'


def test_report_action_does_not_move(tmp_path, audio):
    svc, clock = build(tmp_path, audio, action='report')
    _, sbc = record_both(svc, clock)
    d = by_station(svc)['SBC']['dedupe']
    assert d['state'] == 'duplicate' and d['moved_to'] == '' and Path(sbc['filepath']).is_file()


def test_duration_difference_is_not_same(tmp_path, audio):
    svc, clock = build(tmp_path, audio, sbc='short', max_duration_diff_seconds=5)
    _, sbc = record_both(svc, clock)
    c = by_station(svc)['SBC']['dedupe']['comparisons'][0]
    assert c['same'] is False and c['reason'] == '音声は一致したが録音の長さの差が大きい'
    assert c['duration_diff_seconds'] > 5 and Path(sbc['filepath']).is_file()


def test_compare_error_is_not_same_and_recording_still_succeeds(tmp_path, audio, monkeypatch):
    svc, clock = build(tmp_path, audio)

    def broken(*a, **k):
        raise fingerprint.FingerprintError('復号できない: x')
    monkeypatch.setattr('radiko_service.dedupe.fingerprint.compare_files', broken)
    _, sbc = record_both(svc, clock)
    d = by_station(svc)['SBC']['dedupe']
    assert 'state' not in d and d['comparisons'][0]['same'] is False and '復号できない' in d['comparisons'][0]['error']
    assert Path(sbc['filepath']).is_file()


def test_unexpected_error_is_recorded_and_recording_still_succeeds(tmp_path, audio, monkeypatch):
    svc, clock = build(tmp_path, audio)

    def boom(self, h):
        raise RuntimeError('boom')
    monkeypatch.setattr('radiko_service.dedupe.Deduper.candidates', boom)
    _, sbc = record_both(svc, clock)
    h = by_station(svc)['SBC']
    assert h['status'] == 'success' and 'boom' in h['dedupe']['error'] and Path(sbc['filepath']).is_file()


def test_restore_moves_file_back_and_is_not_merged_again(tmp_path, audio):
    svc, clock = build(tmp_path, audio)
    _, sbc = record_both(svc, clock)
    hid = by_station(svc)['SBC']['id']
    out = svc.restore_duplicate(hid)
    assert out['dedupe']['state'] == 'restored' and Path(sbc['filepath']).is_file()
    assert not Path(out['dedupe']['moved_to']).exists()
    h = by_station(svc)
    assert 'state' not in h['LFR']['dedupe'] and 'merged' not in h['LFR']['dedupe']
    # 取り消したものは比べ直しても集約しない
    assert svc.dedupe(hid) is None and svc.dedupe(h['LFR']['id'])['comparisons'] == []
    assert Path(sbc['filepath']).is_file()


def test_quarantine_is_deleted_after_days_and_recorded(tmp_path, audio):
    svc, clock = build(tmp_path, audio, quarantine_days=30)
    record_both(svc, clock)
    moved = Path(by_station(svc)['SBC']['dedupe']['moved_to'])
    clock.set('20260201000000')
    assert svc.purge()['duplicates'] == 0 and moved.exists()
    clock.set('20260206000000')
    assert svc.purge()['duplicates'] == 1 and not moved.exists()
    s = by_station(svc)['SBC']
    assert s['deleted'] == {'at': '20260206000000', 'by': 'quarantine_days', 'path': str(moved)}
    assert s['dedupe']['state'] == 'merged'
    from radiko_service.core import Invalid
    with pytest.raises(Invalid, match='削除済み'):
        svc.restore_duplicate(by_station(svc)['SBC']['id'])


def test_api_restore_duplicate(tmp_path, audio):
    from fastapi.testclient import TestClient
    from radiko_service.server import create_app
    svc, clock = build(tmp_path, audio)
    record_both(svc, clock)
    c = TestClient(create_app(svc))
    h = {x['station']: x for x in c.get('/api/history').json()}
    assert h['SBC']['dedupe']['state'] == 'merged'
    assert c.post(f'/api/history/{h["SBC"]["id"]}/restore-duplicate').json()['dedupe']['state'] == 'restored'
    assert c.post(f'/api/history/{h["LFR"]["id"]}/restore-duplicate').status_code == 400


def test_disabled_does_nothing(tmp_path, audio):
    svc, clock = build(tmp_path, audio, enabled=False)
    _, sbc = record_both(svc, clock)
    assert by_station(svc)['SBC']['dedupe'] == {} and Path(sbc['filepath']).is_file()


def test_config_sample_and_invalid_values(tmp_path):
    from radiko_service import config
    root = Path(__file__).resolve().parent.parent
    cfg = config.load(root / 'service.sample.yaml', env={})
    assert cfg.dedupe.enabled and cfg.dedupe.action == 'move' and cfg.dedupe.compare_seconds == 180
    assert cfg.dedupe.quarantine_dir == (root / 'service_data' / 'duplicates').resolve()
    p = tmp_path / 's.yaml'
    p.write_text('dedupe:\n  action: delete\n')
    with pytest.raises(ValueError, match='dedupe.action'):
        config.load(p, env={})
    p.write_text('dedupe:\n  quarantine_dir: dup\n')
    assert config.load(p, env={}).dedupe.quarantine_dir == tmp_path / 'dup'


def test_delete_file_of_merged_removes_moved_file_and_cannot_restore(tmp_path, audio):
    from radiko_service.core import Invalid, NotFound
    svc, clock = build(tmp_path, audio, quarantine_days=30)
    lfr, _ = record_both(svc, clock)
    h = by_station(svc)
    moved = Path(h['SBC']['dedupe']['moved_to'])
    assert moved.is_file()
    clock.set('20260110000000')
    out = svc.delete_file(h['SBC']['id'])
    assert not moved.exists() and Path(lfr['filepath']).is_file()
    assert out['dedupe']['state'] == 'merged'
    assert out['deleted'] == {'at': '20260110000000', 'by': 'user', 'path': str(moved)}
    with pytest.raises(Invalid, match='削除済み'):
        svc.restore_duplicate(h['SBC']['id'])
    with pytest.raises(Invalid, match='削除済み'):
        svc.delete_file(h['SBC']['id'])
    with pytest.raises(NotFound):
        svc.delete_file(999)
    # 期限による削除では数えない・上書きしない
    clock.set('20260301000000')
    assert svc.purge()['duplicates'] == 0
    assert by_station(svc)['SBC']['deleted']['by'] == 'user'


def test_purge_records_deleted_by_quarantine(tmp_path, audio):
    svc, clock = build(tmp_path, audio, quarantine_days=30)
    record_both(svc, clock)
    clock.set('20260301000000')
    assert svc.purge()['duplicates'] == 1
    assert by_station(svc)['SBC']['deleted']['by'] == 'quarantine_days'


def test_delete_file_of_report_duplicate_removes_its_file(tmp_path, audio):
    # action: report の重複は元の場所にファイルがある。録音ファイルの削除はその今のファイルを消す
    svc, clock = build(tmp_path, audio, action='report')
    record_both(svc, clock)
    h = by_station(svc)['SBC']
    assert h['dedupe']['state'] == 'duplicate'
    out = svc.delete_file(h['id'])
    assert not Path(h['filepath']).exists() and out['deleted']['path'] == h['filepath']


def test_delete_file_of_restored(tmp_path, audio):
    svc, clock = build(tmp_path, audio)
    _, sbc = record_both(svc, clock)
    sid = by_station(svc)['SBC']['id']
    svc.restore_duplicate(sid)
    out = svc.delete_file(sid)
    assert not Path(sbc['filepath']).exists() and out['deleted']['path'] == sbc['filepath']
    assert out['dedupe']['state'] == 'restored'


def test_delete_file_of_kept_leaves_duplicates(tmp_path, audio):
    # 残した録音を消しても、集約した重複は重複置き場に残り、取り消せば元の場所に戻る
    svc, clock = build(tmp_path, audio)
    lfr, sbc = record_both(svc, clock)
    h = by_station(svc)
    moved = Path(h['SBC']['dedupe']['moved_to'])
    svc.delete_file(h['LFR']['id'])
    assert not Path(lfr['filepath']).exists() and moved.is_file()
    s = by_station(svc)
    assert s['LFR']['dedupe']['state'] == 'kept' and s['SBC']['audio']['available']
    assert not s['SBC']['mergeable']   # 集約先のファイルがないので選べない
    svc.restore_duplicate(h['SBC']['id'])
    assert Path(sbc['filepath']).is_file()


def test_api_delete_file(tmp_path, audio):
    from fastapi.testclient import TestClient
    from radiko_service.server import create_app
    svc, clock = build(tmp_path, audio)
    record_both(svc, clock)
    c = TestClient(create_app(svc))
    h = {x['station']: x for x in c.get('/api/history').json()}
    r = c.post(f'/api/history/{h["SBC"]["id"]}/delete-file')
    assert r.status_code == 200 and r.json()['deleted']['by'] == 'user'
    assert not Path(h['SBC']['dedupe']['moved_to']).exists()
    assert c.post(f'/api/history/{h["SBC"]["id"]}/delete-file').status_code == 400
    assert c.post(f'/api/history/{h["SBC"]["id"]}/restore-duplicate').status_code == 400
    assert c.post('/api/history/999/delete-file').status_code == 404
    assert c.get('/api/meta').json()['quarantine_days'] == svc.cfg.dedupe.quarantine_days
