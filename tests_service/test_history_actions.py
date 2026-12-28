"""録音履歴からの手動の集約と再録音。"""
from pathlib import Path

import pytest

from radiko_service.core import Invalid
from radiko_service.dedupe import KEEP_MANUAL, KEEP_ORDER

from .test_dedupe import LFR_START, SBC_START, TITLE, audio, build, by_station, record_both  # noqa: F401


# ---------------- 手動の集約 ----------------

def recorded(tmp_path, audio, **kw):
    """自動の集約を止めて LFR / SBC の両方を録った状態。"""
    svc, clock = build(tmp_path, audio, **kw)
    svc.cfg.dedupe.enabled = False
    record_both(svc, clock)
    return svc, clock, by_station(svc)


def test_manual_merge_keeps_by_station_order(tmp_path, audio):
    svc, _, h = recorded(tmp_path, audio)
    assert h['LFR']['mergeable'] and h['SBC']['mergeable']
    out = svc.merge_history([h['SBC']['id'], h['LFR']['id']])
    assert out['kept']['id'] == h['LFR']['id'] and [m['id'] for m in out['merged']] == [h['SBC']['id']]
    d = by_station(svc)['SBC']['dedupe']
    # 集約そのものは自動と同じ（移す・集約先・元の場所）。根拠は手動
    assert d['state'] == 'merged' and d['into'] == h['LFR']['id'] and d['keep_order'] == KEEP_ORDER
    assert d['evidence']['method'] == 'manual' and d['evidence']['selected'] == [h['SBC']['id'], h['LFR']['id']]
    assert not Path(h['SBC']['filepath']).exists() and Path(d['moved_to']).is_file()
    assert by_station(svc)['LFR']['dedupe']['state'] == 'kept'
    assert not by_station(svc)['SBC']['mergeable']
    # 取り消しも自動の集約と同じ
    svc.restore_duplicate(h['SBC']['id'])
    assert Path(h['SBC']['filepath']).is_file() and 'state' not in by_station(svc)['LFR']['dedupe']


def test_manual_merge_with_chosen_keeper(tmp_path, audio):
    svc, _, h = recorded(tmp_path, audio)
    svc.merge_history([h['LFR']['id'], h['SBC']['id']], keep=h['SBC']['id'])
    d = by_station(svc)['LFR']['dedupe']
    assert d['state'] == 'merged' and d['into'] == h['SBC']['id'] and d['keep_order'] == KEEP_MANUAL
    assert not Path(h['LFR']['filepath']).exists() and Path(h['SBC']['filepath']).is_file()


def test_manual_merge_of_content_judged_different(tmp_path, audio):
    # 指紋では別と判定されたものも、手動なら集約できる（取り消した録音も指定できる）
    svc, clock = build(tmp_path, audio, sbc='other')
    record_both(svc, clock)
    h = by_station(svc)
    assert h['SBC']['dedupe']['comparisons'][0]['same'] is False
    svc.merge_history([h['LFR']['id'], h['SBC']['id']])
    assert by_station(svc)['SBC']['dedupe']['state'] == 'merged'
    svc.restore_duplicate(h['SBC']['id'])
    assert by_station(svc)['SBC']['dedupe']['state'] == 'restored' and by_station(svc)['SBC']['mergeable']
    svc.merge_history([h['LFR']['id'], h['SBC']['id']])
    assert by_station(svc)['SBC']['dedupe']['state'] == 'merged'


def test_manual_merge_report_action_does_not_move(tmp_path, audio):
    svc, _, h = recorded(tmp_path, audio, action='report')
    svc.merge_history([h['LFR']['id'], h['SBC']['id']])
    d = by_station(svc)['SBC']['dedupe']
    assert d['state'] == 'duplicate' and d['moved_to'] == '' and Path(h['SBC']['filepath']).is_file()


def test_manual_merge_invalid(tmp_path, audio):
    svc, _, h = recorded(tmp_path, audio)
    a, b = h['LFR']['id'], h['SBC']['id']
    with pytest.raises(Invalid, match='2件以上'):
        svc.merge_history([a, a])
    with pytest.raises(Invalid, match='含まれていない'):
        svc.merge_history([a, b], keep=999)
    svc.merge_history([a, b])
    with pytest.raises(Invalid, match='既に集約済み'):
        svc.merge_history([a, b])
    Path(h['LFR']['filepath']).unlink()
    svc.restore_duplicate(b)
    with pytest.raises(Invalid, match='ファイルがない'):
        svc.merge_history([a, b])


# ---------------- 再録音 ----------------

def one_station(tmp_path, audio):
    """LFR だけを録る（SBC の予約は取り消す）。"""
    svc, clock = build(tmp_path, audio)
    svc.cfg.dedupe.enabled = False
    sbc = next(u for u in svc.upcoming() if u['station'] == 'SBC')
    svc.cancel(sbc['parts'][0]['id'])
    return svc, clock


def test_rerecord_success_keeps_previous_and_links_history(tmp_path, audio):
    svc, clock = one_station(tmp_path, audio)
    clock.set('20260106223600')
    first = svc.run_due()[0]
    old = svc.history()[0]
    assert old['rerecord']['available'] and old['previous_id'] is None
    assert old['rerecord']['deadline'] == '20260113210000'
    clock.set('20260108120000')
    out = svc.rerecord(old['id'])
    assert out['job']['start'] == LFR_START and out['job']['state'] == 'scheduled'
    assert out['job']['output']['path'] == 'momo/momo_20260106_2200.m4a'
    st = svc.history()[0]['rerecord']
    assert st['pending'] and not st['available'] and st['reason'] == '再録音を予約済み'
    with pytest.raises(Invalid, match='予約済み'):
        svc.rerecord(old['id'])
    # 通常の予約と同じく次の実行で録音される
    second = svc.run_due()[0]
    assert second['status'] == 'success' and second['filepath'] != first['filepath']
    assert Path(first['filepath']).is_file() and Path(second['filepath']).is_file()   # 前の録音は残す
    new, prev = svc.history()[:2]
    assert new['previous_id'] == old['id'] and prev['id'] == old['id']
    assert not prev['rerecord']['available'] and f'#{new["id"]}' in prev['rerecord']['reason']
    assert new['rerecord']['available']
    # 前の録音と新しい録音は手動で集約できる（同じ局でも）
    svc.merge_history([old['id'], new['id']], keep=new['id'])
    assert not Path(first['filepath']).exists()


def test_rerecord_failed_recording(tmp_path, audio):
    svc, clock = one_station(tmp_path, audio)
    svc.cfg.recording.retry_intervals_minutes = [100000]   # 1回目の失敗で確定させる
    src = tmp_path / 'audio' / f'LFR_{LFR_START}.m4a'
    data = src.read_bytes()
    src.unlink()
    clock.set('20260106223600')
    assert svc.run_due()[0]['status'] == 'failed'
    failed = svc.history()[0]
    assert failed['status'] == 'failed' and failed['rerecord']['available']
    src.write_bytes(data)
    svc.rerecord(failed['id'])
    clock.set('20260107000000')
    r = svc.run_due()[0]
    assert r['status'] == 'success' and r['attempts'] == 1 and Path(r['filepath']).name == 'momo_20260106_2200.m4a'
    assert svc.history()[0]['previous_id'] == failed['id']


def test_rerecord_after_rule_removed_uses_recorded_tags(tmp_path, audio):
    svc, clock = one_station(tmp_path, audio)
    clock.set('20260106223600')
    first = svc.run_due()[0]
    Path(first['filepath']).unlink()      # 録音を消してしまった
    svc.remove_rule(svc.list_rules()[0]['id'])
    hid = svc.history()[0]['id']
    out = svc.rerecord(hid)
    # 一致するルールがないので、前回の保存先・タグを写しとして持つ（「この回だけ」と同じ）
    assert out['job']['detached'] and out['job']['output']['path'] == 'momo/momo_20260106_2200.m4a'
    assert out['job']['output']['title'] == '2026-01-06'
    svc.regenerate()                      # 予約生成をしても消えない
    assert [u['start'] for u in svc.upcoming()] == [LFR_START]
    r = svc.run_due()[0]
    assert r['status'] == 'success' and r['filepath'] == first['filepath']
    assert r['rule_name'].startswith('再録音: ')


def test_rerecord_after_deadline_is_rejected(tmp_path, audio):
    svc, clock = one_station(tmp_path, audio)
    clock.set('20260106223600')
    svc.run_due()
    clock.set('20260113210000')
    st = svc.history()[0]['rerecord']
    assert not st['available'] and st['reason'] == 'タイムフリーの聴取期限を過ぎた'
    with pytest.raises(Invalid, match='聴取期限'):
        svc.rerecord(svc.history()[0]['id'])


def test_api_merge_and_rerecord(tmp_path, audio):
    from fastapi.testclient import TestClient
    from radiko_service.server import create_app
    svc, clock, h = recorded(tmp_path, audio)
    c = TestClient(create_app(svc))
    assert c.post('/api/history/merge', json={'ids': 'x'}).status_code == 400
    assert c.post('/api/history/merge', json={'ids': [h['LFR']['id'], 999]}).status_code == 404
    r = c.post('/api/history/merge', json={'ids': [h['LFR']['id'], h['SBC']['id']], 'keep': h['LFR']['id']})
    assert r.status_code == 200 and r.json()['merged'][0]['dedupe']['state'] == 'merged'
    clock.set('20260108000000')
    r = c.post(f'/api/history/{h["LFR"]["id"]}/rerecord')
    assert r.status_code == 200 and r.json()['job']['station'] == 'LFR'
    assert c.post(f'/api/history/{h["LFR"]["id"]}/rerecord').status_code == 400
    assert c.post('/api/history/999/rerecord').status_code == 404
    lst = {x['id']: x for x in c.get('/api/history').json()}
    assert lst[h['LFR']['id']]['rerecord']['pending'] and lst[h['SBC']['id']]['rerecord']['available']
