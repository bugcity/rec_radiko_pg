"""録音履歴からの再生（重複として移した録音は移した先のファイル。Range でシークできる）。"""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from radiko_service.core import Invalid, NotFound
from radiko_service.server import create_app

from .test_dedupe import audio, build, by_station, record_both  # noqa: F401


def test_audio_follows_where_the_file_is(tmp_path, audio):
    svc, clock = build(tmp_path, audio)
    record_both(svc, clock)
    h = by_station(svc)
    # 残した録音は保存先、重複として移した録音は移した先
    assert h['LFR']['audio'] == {'available': True, 'path': h['LFR']['filepath'], 'reason': ''}
    assert h['SBC']['audio']['path'] == h['SBC']['dedupe']['moved_to']
    assert svc.audio_file(h['SBC']['id']) == Path(h['SBC']['dedupe']['moved_to'])
    # 取り消すと元の場所
    svc.restore_duplicate(h['SBC']['id'])
    assert by_station(svc)['SBC']['audio']['path'] == h['SBC']['filepath']
    assert svc.audio_file(h['SBC']['id']) == Path(h['SBC']['filepath'])


def test_audio_not_available_when_deleted_missing_or_failed(tmp_path, audio):
    svc, clock = build(tmp_path, audio)
    record_both(svc, clock)
    h = by_station(svc)
    svc.delete_duplicate(h['SBC']['id'])
    a = by_station(svc)['SBC']['audio']
    assert not a['available'] and '削除済み' in a['reason']
    with pytest.raises(Invalid):
        svc.audio_file(h['SBC']['id'])
    Path(h['LFR']['filepath']).unlink()
    a = by_station(svc)['LFR']['audio']
    assert not a['available'] and 'ファイルが見つからない' in a['reason']
    hid = svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': '20260107220000',
                              'end': '20260107223000', 'title': 'x', 'status': 'failed', 'reason': 'err',
                              'finished_at': '20260107223600'})
    assert not svc.history(status='failed')[0]['audio']['available']
    with pytest.raises(Invalid):
        svc.audio_file(hid)
    with pytest.raises(NotFound):
        svc.audio_file(999)


def test_api_audio_supports_range_and_token_in_query(tmp_path, audio):
    svc, clock = build(tmp_path, audio)
    record_both(svc, clock)
    c = TestClient(create_app(svc))
    h = {x['station']: x for x in c.get('/api/history').json()}
    for st in ('LFR', 'SBC'):   # SBC は重複として移したファイル
        path = Path(h[st]['audio']['path'])
        data = path.read_bytes()
        r = c.get(f'/api/history/{h[st]["id"]}/audio')
        assert r.status_code == 200 and r.content == data
        assert r.headers['content-type'] == 'audio/mp4' and r.headers['accept-ranges'] == 'bytes'
        assert r.headers['content-disposition'].startswith('inline')
        # シーク（ブラウザは途中のバイト範囲を要求する）
        r = c.get(f'/api/history/{h[st]["id"]}/audio', headers={'Range': 'bytes=1000-1999'})
        assert r.status_code == 206 and r.content == data[1000:2000]
        assert r.headers['content-range'] == f'bytes 1000-1999/{len(data)}'
    assert c.get('/api/history/999/audio').status_code == 404
    c.post(f'/api/history/{h["SBC"]["id"]}/delete-duplicate')
    assert c.get(f'/api/history/{h["SBC"]["id"]}/audio').status_code == 400
    # トークンを設定しているとき: <audio> はヘッダーを付けられないのでクエリでも受ける
    svc.cfg.server.api_token = 'secret'
    c = TestClient(create_app(svc))
    url = f'/api/history/{h["LFR"]["id"]}/audio'
    assert c.get(url).status_code == 401
    assert c.get(url, params={'token': 'wrong'}).status_code == 401
    assert c.get(url, params={'token': 'ひみつ'}).status_code == 401
    assert c.get(url, params={'token': 'secret'}).status_code == 200
    assert c.get(url, headers={'Authorization': 'Bearer secret'}).status_code == 200
