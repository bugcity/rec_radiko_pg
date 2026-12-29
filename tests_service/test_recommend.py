"""おすすめ: 同じ放送回を束ね、どれかの局で予約済みの放送回は出さない。代表局は station_priority の順。"""
from radiko_service.models import RES_SCHEDULED, Reservation

from .helpers import make_service, prog

TITLE = '三四郎のオールナイトニッポン0'
PFM = '三四郎（小宮浩信、相田周二）'
S, E = '20260106030000', '20260106043000'


def build(tmp_path):
    data = {
        'OBC': [prog(station='OBC', title=TITLE, pfm=PFM, start=S, end=E)],
        # 表記差（全角・空白）は同じ放送回
        'HBC': [prog(station='HBC', title='三四郎の オールナイトニッポン０', pfm='', start=S, end=E)],
        'LFR': [prog(station='LFR', title=TITLE, pfm=PFM, start=S, end=E),
                prog(station='LFR', title=TITLE, pfm=PFM, start='20260113030000', end='20260113043000')],
    }
    svc, clock = make_service(tmp_path, data)
    svc.fetch_programs()
    for start in ('20251230030000', '20260102030000'):
        svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': start, 'end': start,
                            'title': '三四郎の特番 過去', 'pfm': PFM, 'rule_name': 'x', 'status': 'success',
                            'finished_at': start})
    return svc


def recs(svc):
    return [(r['program']['station'], r['program']['start'], [o['station'] for o in r['other_stations']])
            for r in svc.recommendations()]


def test_same_episode_is_one_recommendation_with_key_station(tmp_path):
    svc = build(tmp_path)
    assert recs(svc) == [('LFR', S, ['HBC', 'OBC']), ('LFR', '20260113030000', [])]


def test_station_priority_setting_decides_representative(tmp_path):
    svc = build(tmp_path)
    svc.settings.station_priority = ['OBC']
    assert recs(svc)[0] == ('OBC', S, ['HBC', 'LFR'])
    # どちらにもない局だけなら局コード順。代表局の出演者欄が空でも、ほかの局の放送から根拠を出す
    svc.settings.station_priority = []
    r = svc.recommendations()[0]
    assert (r['program']['station'], r['kind']) == ('HBC', 'performer') and '三四郎' in r['reason']


def test_episode_reserved_on_other_station_is_not_recommended(tmp_path):
    svc = build(tmp_path)
    res = svc.reserve_once(('OBC', S, E))
    assert recs(svc) == [('LFR', '20260113030000', [])]
    # 取り消せば予約済みではない
    svc.cancel(res['id'])
    assert recs(svc)[0] == ('LFR', S, ['HBC', 'OBC'])


def test_episode_bundled_into_reservation_is_not_recommended(tmp_path):
    svc = build(tmp_path)
    # 別の放送の予約が、この放送回（HBC の表記）を束ねた元として代わりに録る
    r = Reservation(station='SBC', start='20260106010000', end=E, title='三四郎 新春特番', state=RES_SCHEDULED,
                    bundled=[{'station': 'HBC', 'start': S, 'end': E, 'title': '三四郎の オールナイトニッポン０',
                              'reason': '時間が重なる', 'rule_id': None}])
    svc.db.save_reservation(r, svc.now_str())
    assert recs(svc) == [('LFR', '20260113030000', [])]


def test_merged_duplicate_recording_is_not_evidence(tmp_path):
    svc = build(tmp_path)
    rows = svc.db.history_where()
    svc.db.set_history_dedupe(rows[0]['id'], {'state': 'merged', 'into': rows[1]['id']})
    # 同じ録音を2回数えないので、よく録る出演者（2回以上）にならない
    assert svc.recommendations() == []


# ---- 同一放送回（番組名が表記差を除いて同じで、放送時間が重なる）は他局・枠違いでも予約済み ----
# 実データ: 2027-01-01 三四郎の新春特番。LFR は 00:00-04:30、STV は 00:00-01:00、BSS ほかは 01:00-03:00 で、
# 番組名の表記（～・空白・全角空白）も局ごとに違う。
SP_LFR = '三四郎のオールナイトニッポン ～新春初笑いSP 2026→2027～'
SP_STV = '三四郎のオールナイトニッポン  新春初笑いSP 2026 →2027'
SP_BSS = '三四郎のオールナイトニッポン　新春初笑いSP 2026→2027'
D = '20270101'


def build_sp(tmp_path, extra=None):
    data = {
        'LFR': [prog(station='LFR', title=SP_LFR, pfm=PFM, start=D + '000000', end=D + '043000')],
        'STV': [prog(station='STV', title=SP_STV, pfm=PFM, start=D + '000000', end=D + '010000')],
        'BSS': [prog(station='BSS', title=SP_BSS, pfm=PFM, start=D + '010000', end=D + '030000')],
        'RKB': [prog(station='RKB', title=SP_BSS, pfm=PFM, start=D + '010000', end=D + '030000')],
    }
    for st, ps in (extra or {}).items():
        data.setdefault(st, []).extend(ps)
    svc, _ = make_service(tmp_path, data, now='20261230120000')
    svc.fetch_programs()
    for start in ('20261201030000', '20261208030000'):
        svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': start, 'end': start,
                            'title': '三四郎の特番 過去', 'pfm': PFM, 'rule_name': 'x', 'status': 'success',
                            'finished_at': start})
    return svc


def test_same_broadcast_on_other_stations_with_other_slots_is_not_recommended(tmp_path):
    svc = build_sp(tmp_path)
    # 予約前は局・枠ごとに出る（開始・終了の違う放送は1件にまとめない）
    assert recs(svc) == [('LFR', D + '000000', []), ('STV', D + '000000', []), ('BSS', D + '010000', ['RKB'])]
    res = svc.reserve_once(('LFR', D + '000000', D + '043000'))
    assert recs(svc) == []
    svc.cancel(res['id'])
    assert len(recs(svc)) == 3


def test_same_broadcast_bundled_into_reservation_is_not_recommended(tmp_path):
    svc = build_sp(tmp_path)
    # 別の放送の予約の束ねた元に LFR の放送がある。STV・BSS もその束ねた元と時間が重なるので予約済み
    r = Reservation(station='SBC', start=D + '000000', end=D + '003000', title='別の番組', state=RES_SCHEDULED,
                    bundled=[{'station': 'LFR', 'start': D + '000000', 'end': D + '043000', 'title': SP_LFR,
                              'reason': '時間が重なる', 'rule_id': None}])
    svc.db.save_reservation(r, svc.now_str())
    assert recs(svc) == []


def test_time_shifted_broadcast_is_still_recommended(tmp_path):
    # 時差ネット: 同じ番組名でも時間が重ならない放送は別の放送。予約済みにしない
    svc = build_sp(tmp_path, {'HBC': [prog(station='HBC', title=SP_STV, pfm=PFM, start=D + '220000', end=D + '233000')],
                              'LFR': [prog(station='LFR', title=SP_LFR, pfm=PFM, start=D + '043000', end=D + '050000')]})
    svc.reserve_once(('LFR', D + '000000', D + '043000'))
    # 終了と開始が接するだけ（04:30）は重ならない
    assert recs(svc) == [('LFR', D + '043000', []), ('HBC', D + '220000', [])]


def test_different_title_overlapping_is_still_recommended(tmp_path):
    # 時間が重なっても番組名が違えば別の放送回
    svc = build_sp(tmp_path, {'OBC': [prog(station='OBC', title='三四郎の新春特番 Part2', pfm=PFM,
                                           start=D + '010000', end=D + '020000')]})
    svc.reserve_once(('LFR', D + '000000', D + '043000'))
    assert recs(svc) == [('OBC', D + '010000', [])]
