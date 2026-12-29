"""取消の後の再予約・戻す（指示25）。

取消した予約を「この回だけ録音」や「戻す」で予約し直すと予約中になり、録音ジョブ（jobs）に入り、
予約予定・番組表の表示もそれと一致すること。経路ごとに確かめる。
"""
from fastapi.testclient import TestClient

from radiko_service.models import Rule, RES_CANCELLED, RES_SCHEDULED
from radiko_service.server import create_app

from .helpers import make_service, prog, title_rule
from .test_bundle import stations_sanshiro, word_cond
from .test_core import stations_basic

AUDREY = ('LFR', '20260106010000', '20260106030000')
FURATTO = [('TBS', f'20260106{h:02d}0000', f'20260106{h + 1:02d}0000') for h in (8, 9, 10)]


def job_keys(svc) -> list[list[tuple]]:
    return [[p.key for p in j['parts']] for j in svc.jobs()]


def recorded(svc, key) -> bool:
    return any(key in g for g in job_keys(svc))


def assert_consistent(svc):
    """予約中の予約はすべて録音ジョブに入り、予約予定のまとまりは枠がすべて同じ状態で、予約中のまとまりは録音ジョブと同じ。"""
    scheduled = {r.key for r in svc.db.reservations('WHERE state = ?', (RES_SCHEDULED,))}
    assert scheduled == {k for g in job_keys(svc) for k in g}
    up = svc.upcoming(include_cancelled=True)
    for u in up:
        assert {p['state'] for p in u['parts']} == {u['state']}
    assert [[(p['station'], p['start'], p['end']) for p in u['parts']] for u in up if u['state'] == RES_SCHEDULED] \
        == job_keys(svc)


# ---------------- 経路1: ルール由来の予約 → 取消 → この回だけ録音 ----------------

def test_rule_reservation_cancel_then_once_is_scheduled_and_recorded(tmp_path):
    svc, _ = make_service(tmp_path, stations_basic())
    svc.fetch_programs()
    rid = svc.add_rule(Rule.from_dict(title_rule('LFR', 'オードリー')))['id']
    res = svc.db.reservation_by_key(AUDREY)
    svc.cancel(res.id)
    assert not recorded(svc, AUDREY)
    r = svc.reserve_once(AUDREY)
    assert r['state'] == RES_SCHEDULED and r['id'] == res.id
    # 由来のルールが選ぶ放送なので、ルールの参照に戻る（写しは持たない）
    assert r['rule_ids'] == [rid] and r['adopted_rule_id'] == rid and not r['detached']
    assert recorded(svc, AUDREY)
    g = {p['start']: p for p in svc.guide('LFR', '20260105')}
    assert g[AUDREY[1]]['reservation']['state'] == RES_SCHEDULED
    assert_consistent(svc)


def test_once_on_cancelled_rule_reservation_survives_when_rule_no_longer_selects_it(tmp_path):
    """取消済みのルール由来の予約の由来（rule_ids）が、ルールの今の選択と食い違っていても、予約し直した放送は消えない。

    以前は rule_ids があると写しを付けずに予約生成し、ルールが選ばない放送の予約を削除していた
    （戻り値の作成でも落ちていた）。写しを常に付け、参照に戻すかは予約生成の定義に任せる。
    """
    svc, _ = make_service(tmp_path, stations_basic())
    svc.fetch_programs()
    rid = svc.add_rule(Rule.from_dict(title_rule('LFR', 'オードリー')))['id']
    res = svc.db.reservation_by_key(AUDREY)
    svc.cancel(res.id)
    # 予約生成の前にルールが変わった状態（由来の記録がルールの今の選択と食い違う）
    rule = svc.get_rule(rid)
    rule.enabled = False
    svc.db.update_rule(rule, svc.now_str())
    r = svc.reserve_once(AUDREY)
    assert r['state'] == RES_SCHEDULED and r['detached'] and r['rule_ids'] == []
    assert recorded(svc, AUDREY)
    assert_consistent(svc)


# ---------------- 経路2: 束ねた元の番組 ----------------

OBC_0100 = ('OBC', '20260106010000', '20260106030000')
SBC_0100 = ('SBC', '20260106010000', '20260106043000')


def bundle_service(tmp_path):
    svc, _ = make_service(tmp_path, stations_sanshiro())
    svc.fetch_programs()
    svc.add_rule(Rule.from_dict({'name': 'ワード', 'condition': word_cond(), 'bundle_overlaps': True}))
    return svc


def guide_entry(svc, key):
    return {p['start']: p for p in svc.guide(key[0], '20260105')}[key[1]]   # 05時前の放送は前日の番組表


def test_bundled_source_once_cancel_once(tmp_path):
    svc = bundle_service(tmp_path)
    assert guide_entry(svc, OBC_0100)['bundled_into']['station'] == 'SBC'
    r = svc.reserve_once(OBC_0100)
    svc.cancel(r['id'])
    assert not recorded(svc, OBC_0100)
    assert guide_entry(svc, OBC_0100)['reservation']['state'] == RES_CANCELLED
    r = svc.reserve_once(OBC_0100)
    assert r['state'] == RES_SCHEDULED and r['detached']
    assert recorded(svc, OBC_0100)
    assert guide_entry(svc, OBC_0100)['reservation']['state'] == RES_SCHEDULED
    assert_consistent(svc)


def test_bundle_head_cancel_then_once_and_restore(tmp_path):
    svc = bundle_service(tmp_path)
    head = svc.db.reservation_by_key(SBC_0100)
    svc.cancel(head.id)
    # 取消した代表は束ねた元の代わりにならない
    assert guide_entry(svc, OBC_0100)['bundled_into'] is None
    assert svc.reserve_once(SBC_0100)['state'] == RES_SCHEDULED
    assert recorded(svc, SBC_0100)
    assert guide_entry(svc, OBC_0100)['bundled_into']['station'] == 'SBC'
    svc.cancel(head.id)
    assert svc.restore(head.id)['state'] == RES_SCHEDULED
    assert recorded(svc, SBC_0100)
    assert_consistent(svc)


# ---------------- 経路3: 連結（複数枠）の一部だけ取消 ----------------

def furatto_service(tmp_path):
    data = stations_basic()
    data['TBS'] = [prog(station='TBS', start=s, end=e, title='ふらっと') for _, s, e in FURATTO]
    svc, _ = make_service(tmp_path, data)
    svc.fetch_programs()
    svc.add_rule(Rule.from_dict(title_rule('TBS', 'ふらっと')))
    return svc


def tbs_upcoming(c, include_cancelled=True):
    up = c.get('/api/upcoming', params={'include_cancelled': include_cancelled}).json()
    return [(u['state'], [p['start'][8:10] for p in u['parts']]) for u in up if u['station'] == 'TBS']


def press(c, start_hh):
    """予約予定画面の「取り消す / 戻す」（app.js と同じく、まとまりの枠すべてに投げる）。"""
    u = next(u for u in c.get('/api/upcoming', params={'include_cancelled': True}).json()
             if u['station'] == 'TBS' and u['parts'][0]['start'][8:10] == start_hh)
    action = {'scheduled': 'cancel', 'cancelled': 'restore'}[u['state']]
    for p in u['parts']:
        assert c.post(f'/api/reservations/{p["id"]}/{action}').status_code == 200


def test_partial_cancel_of_connected_parts_shows_state_per_part_group(tmp_path):
    svc = furatto_service(tmp_path)
    c = TestClient(create_app(svc))
    assert tbs_upcoming(c) == [('scheduled', ['08', '09', '10'])]
    first = svc.db.reservation_by_key(FURATTO[0])
    # 番組詳細から先頭枠だけ取消: 残りの2枠は録音される。表示も先頭枠の状態に引きずられない
    c.post(f'/api/reservations/{first.id}/cancel')
    assert [g for g in job_keys(svc) if g[0][0] == 'TBS'] == [FURATTO[1:]]
    assert tbs_upcoming(c) == [('cancelled', ['08']), ('scheduled', ['09', '10'])]
    assert tbs_upcoming(c, include_cancelled=False) == [('scheduled', ['09', '10'])]
    assert_consistent(svc)
    # 「戻す」は取消の枠だけに投げるので途中で止まらない。戻すと3枠が1つのジョブに戻る
    press(c, '08')
    assert tbs_upcoming(c) == [('scheduled', ['08', '09', '10'])]
    assert [g for g in job_keys(svc) if g[0][0] == 'TBS'] == [FURATTO]
    assert_consistent(svc)


def test_cancel_middle_part_then_group_buttons_and_once(tmp_path):
    svc = furatto_service(tmp_path)
    c = TestClient(create_app(svc))
    mid = svc.db.reservation_by_key(FURATTO[1])
    c.post(f'/api/reservations/{mid.id}/cancel')
    assert tbs_upcoming(c) == [('scheduled', ['08']), ('cancelled', ['09']), ('scheduled', ['10'])]
    # 予約中のまとまりの「取り消す」はその枠だけに投げる（取消済みの枠で Invalid にならない）
    press(c, '08')
    press(c, '10')
    assert tbs_upcoming(c) == [('cancelled', ['08', '09', '10'])]
    assert not [g for g in job_keys(svc) if g[0][0] == 'TBS']
    # 1枠だけ「この回だけ録音」で予約し直すと、その枠が予約中として録音され、表示も予約中になる
    r = c.post('/api/reservations/once', json=dict(zip(('station', 'start', 'end'), FURATTO[1]))).json()
    assert r['state'] == RES_SCHEDULED
    assert tbs_upcoming(c) == [('cancelled', ['08']), ('scheduled', ['09']), ('cancelled', ['10'])]
    assert [g for g in job_keys(svc) if g[0][0] == 'TBS'] == [[FURATTO[1]]]
    assert_consistent(svc)
    press(c, '08')
    press(c, '10')
    assert tbs_upcoming(c) == [('scheduled', ['08', '09', '10'])]
    assert_consistent(svc)


# ---------------- 経路4: 写しも由来もない予約が生まれない ----------------

def test_no_orphan_reservation_after_cancel_and_rereserve_sequences(tmp_path):
    """どの順で取消・この回だけ・戻す・ルール変更をしても、予約中の予約は写しか今あるルールの参照を持ち、録音ジョブに入る。"""
    svc = furatto_service(tmp_path)
    keys = FURATTO + [AUDREY]
    rid = svc.list_rules()[0]['id']
    for step, k in enumerate(keys * 3):
        r = svc.db.reservation_by_key(k)
        if r is not None and r.state == RES_SCHEDULED:
            svc.cancel(r.id)
        elif r is not None and step % 2:
            svc.restore(r.id)
        else:
            svc.reserve_once(k)
        if step == 5:
            svc.update_rule(rid, svc.rule_from_input({'enabled': False}, svc.get_rule(rid)), keep='all')
        if step == 9:
            svc.update_rule(rid, svc.rule_from_input({'enabled': True}, svc.get_rule(rid)))
        rules = {x.id for x in svc.db.rules()}
        for x in svc.db.reservations('WHERE state = ?', (RES_SCHEDULED,)):
            assert x.snapshot is not None or x.adopted_rule_id in rules
        assert_consistent(svc)
