"""録音履歴からの録音ファイルの削除。"""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from radiko_service.core import Invalid
from radiko_service.db import Database
from radiko_service.server import create_app

from .test_dedupe import audio, build, by_station, record_both  # noqa: F401


def recorded(tmp_path, audio):
    """自動の集約を止めて LFR / SBC の両方を録った状態（どちらも普通の録音）。"""
    svc, clock = build(tmp_path, audio)
    svc.cfg.dedupe.enabled = False
    record_both(svc, clock)
    return svc, clock, by_station(svc)


def test_delete_file_of_recording_keeps_history_and_records_it(tmp_path, audio):
    svc, clock, h = recorded(tmp_path, audio)
    lfr = h['LFR']
    assert lfr['audio']['available'] and lfr['deleted'] == {}
    clock.set('20260110120000')
    out = svc.delete_file(lfr['id'])
    assert not Path(lfr['filepath']).exists() and Path(h['SBC']['filepath']).is_file()
    assert out['deleted'] == {'at': '20260110120000', 'by': 'user', 'path': lfr['filepath']}
    # 履歴は残り、削除したことが分かる。再生・集約・二重の削除はできない
    s = by_station(svc)['LFR']
    assert s['status'] == 'success' and s['filepath'] == lfr['filepath'] and s['deleted']['at'] == '20260110120000'
    assert not s['audio']['available'] and '削除済み' in s['audio']['reason']
    assert not s['mergeable']
    with pytest.raises(Invalid, match='削除済み'):
        svc.delete_file(lfr['id'])
    with pytest.raises(Invalid, match='削除済み'):
        svc.audio_file(lfr['id'])
    # 期限による削除（重複の保存期間）の対象ではない
    clock.set('20270101000000')
    assert svc.purge()['duplicates'] == 0


def test_delete_file_not_for_failed_or_missing(tmp_path, audio):
    svc, _, h = recorded(tmp_path, audio)
    hid = svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': '20260107220000',
                              'end': '20260107223000', 'title': 'x', 'status': 'failed', 'reason': 'err',
                              'finished_at': '20260107223600'})
    with pytest.raises(Invalid, match='録音に失敗'):
        svc.delete_file(hid)
    Path(h['SBC']['filepath']).unlink()
    with pytest.raises(Invalid, match='ファイルが見つからない'):
        svc.delete_file(h['SBC']['id'])
    assert by_station(svc)['SBC']['deleted'] == {}


def test_api_delete_file(tmp_path, audio):
    svc, _, _ = recorded(tmp_path, audio)
    c = TestClient(create_app(svc))
    h = {x['station']: x for x in c.get('/api/history').json()}
    r = c.post(f'/api/history/{h["LFR"]["id"]}/delete-file')
    assert r.status_code == 200 and r.json()['deleted']['by'] == 'user'
    assert not Path(h['LFR']['filepath']).exists()
    after = {x['station']: x for x in c.get('/api/history').json()}
    assert after['LFR']['deleted']['path'] == h['LFR']['filepath'] and not after['LFR']['audio']['available']
    assert c.post(f'/api/history/{h["LFR"]["id"]}/delete-file').status_code == 400
    assert c.get(f'/api/history/{h["LFR"]["id"]}/audio').status_code == 400
    assert c.post('/api/history/999/delete-file').status_code == 404


def test_old_dedupe_deleted_record_is_moved_on_open(tmp_path):
    # 以前の形式（dedupe.deleted_at / deleted_by）の削除の記録は、起動時に history.deleted へ移す
    path = tmp_path / 'db.sqlite'
    db = Database(path)
    hid = db.add_history({'reservation_ids': [], 'station': 'SBC', 'start': '20260107220000',
                          'end': '20260107223000', 'title': 'x', 'status': 'success', 'filepath': '/r/x.m4a',
                          'finished_at': '20260107223600'})
    db.set_history_dedupe(hid, {'state': 'merged', 'into': 1, 'moved_to': '/q/1_x.m4a',
                                'deleted_at': '20260110000000', 'deleted_by': 'user'})
    db = Database(path)
    h = db.history_entry(hid)
    assert h['deleted'] == {'at': '20260110000000', 'by': 'user', 'path': '/q/1_x.m4a'}
    assert 'deleted_at' not in h['dedupe'] and h['dedupe']['state'] == 'merged'
    assert Database(path).history_entry(hid) == h   # 冪等
    assert json.loads(db.q('SELECT dedupe FROM history WHERE id = ?', [hid])[0]['dedupe']) == h['dedupe']
