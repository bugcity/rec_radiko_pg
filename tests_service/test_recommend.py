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
    # 予約前は枠・表記の違う局も1件に束ねる（予約済みの除外と同じ同一放送回の定義）
    assert recs(svc) == [('LFR', D + '000000', ['BSS', 'RKB', 'STV'])]
    res = svc.reserve_once(('LFR', D + '000000', D + '043000'))
    assert recs(svc) == []
    svc.cancel(res['id'])
    assert len(recs(svc)) == 1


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


# ---- 実データ（LXC 124）: LFR は3分割で予約、ネット局は枠も表記も違う ----
LFR1 = '三四郎のオールナイトニッポン ～新春初笑いSP 2026→2027～'
LFR2 = '三四郎のオールナイトニッポン ～新春初笑いSP 2026→2027～ Part2'
LFR3 = '三四郎のオールナイトニッポン ～新春初笑いSP 2026→2027～ Part3'
BSS = '三四郎のオールナイトニッポン　新春初笑いSP 2026→2027'
RNB = '三四郎のオールナイトニッポン 新春初笑いSP 2026→2027'
BSN = '三四郎のオールナイトニッポン　新春初笑い'
SBC = '三四郎のオールナイトニッポン　新春初笑いＳＰ　２０２６－２０２７'
T0, T1, T3, T45 = D + '000000', D + '010000', D + '030000', D + '043000'


def build_split(tmp_path, bsn_pfm=PFM, extra=None):
    data = {
        'LFR': [prog(station='LFR', title=LFR1, pfm=PFM, start=T0, end=D + '005800'),
                prog(station='LFR', title=LFR2, pfm=PFM, start=T1, end=T3),
                prog(station='LFR', title=LFR3, pfm=PFM, start=T3, end=T45)],
        'BSS': [prog(station='BSS', title=BSS, pfm=PFM, start=T1, end=T3),
                prog(station='BSS', title=BSS, pfm=PFM, start=T3, end=T45)],
        'RNB': [prog(station='RNB', title=RNB, pfm=PFM, start=T1, end=T45)],
        'BSN': [prog(station='BSN', title=BSN, pfm=bsn_pfm, start=T1, end=T3),
                prog(station='BSN', title=BSN, pfm=bsn_pfm, start=T3, end=T45)],
        'SBC': [prog(station='SBC', title=SBC, pfm=PFM, start=T1, end=T45)],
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


def reserve_split(svc):
    return [svc.reserve_once(('LFR', s, e))['id'] for s, e in ((T0, D + '005800'), (T1, T3), (T3, T45))]


def test_split_reservation_hides_other_stations_notation(tmp_path):
    svc = build_split(tmp_path)
    assert len(recs(svc)) > 0
    reserve_split(svc)
    # Part2/Part3（末尾の分割表記）、→ と －、～ と空白の差、短い表記（BSN、出演者が共通）もすべて同じ放送
    assert recs(svc) == []


def test_each_split_part_hides_only_overlapping_slots(tmp_path):
    svc = build_split(tmp_path)
    # Part2（01:00-03:00）だけ予約: 時間の重なる BSS/BSN の 01:00、RNB/SBC の 01:00-04:30 は消え、
    # LFR の Part1・Part3 は残り、03:00 の BSS/BSN（短い表記、出演者が共通）は Part3 に束ねる
    svc.reserve_once(('LFR', T1, T3))
    assert recs(svc) == [('LFR', T0, []), ('LFR', T3, ['BSN', 'BSS'])]


def test_short_title_without_common_performer_is_still_recommended(tmp_path):
    # 先頭部分が一致しても出演者が共通でなければ同じ放送としない（BSN の出演者が別人）。
    # 出演者の一致で提案される別の番組（同じ時間の「三四郎のオールナイトニッポン」で始まる別人の番組）は消さない
    other = 'ゲスト（別の人）'
    svc = build_split(tmp_path, bsn_pfm=other + '、三四郎ファン')
    svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': '20261215030000', 'end': '20261215030000',
                        'title': '別の番組 過去', 'pfm': '三四郎ファン', 'rule_name': 'x', 'status': 'success',
                        'finished_at': '20261215030000'})
    svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': '20261216030000', 'end': '20261216030000',
                        'title': '別の番組 過去2', 'pfm': '三四郎ファン', 'rule_name': 'x', 'status': 'success',
                        'finished_at': '20261216030000'})
    reserve_split(svc)
    assert recs(svc) == [('BSN', T1, []), ('BSN', T3, [])]


def test_prefix_needs_overlap_and_is_not_applied_to_time_shifted(tmp_path):
    # 時差ネット: 短い表記・分割表記でも時間が重ならなければ別の放送として出す
    svc = build_split(tmp_path, extra={
        'HBC': [prog(station='HBC', title=BSN, pfm=PFM, start=D + '220000', end=D + '233000')],
        'OBC': [prog(station='OBC', title=LFR2, pfm=PFM, start='20270102010000', end='20270102030000')]})
    reserve_split(svc)
    # 並びは種類（特番が先）→ 開始
    assert recs(svc) == [('OBC', '20270102010000', []), ('HBC', D + '220000', [])]


# ---- 束ね: 予約済みの除外と同じ同一放送回の定義 ----
def test_bundle_uses_same_broadcast_and_keeps_time_shifted_apart(tmp_path):
    svc = build_split(tmp_path, extra={
        'HBC': [prog(station='HBC', title=BSN, pfm=PFM, start=D + '220000', end=D + '233000')]})
    r = svc.recommendations()
    # RNB・SBC の 01:00-04:30 は Part2・Part3 の両方と重なる。先に始まる Part2 に束ね、2回は出さない
    assert recs(svc) == [('LFR', T0, []), ('LFR', T1, ['BSN', 'BSS', 'RNB', 'SBC']), ('LFR', T3, ['BSN', 'BSS']),
                         ('HBC', D + '220000', [])]
    assert {'station': 'RNB', 'start': T1, 'end': T45, 'recordable': True} in r[1]['other_stations']


def test_reserving_representative_hides_exactly_its_bundle(tmp_path):
    svc = build_split(tmp_path)
    before = recs(svc)
    svc.reserve_once(('LFR', T1, T3))
    assert recs(svc) == [x for x in before if x[1] != T1]


def test_bundled_slots_all_overlap_representative(tmp_path):
    # 代表が短い枠（STV 00:00-01:00）なら、代表と重ならない枠（BSS 01:00-03:00）は間の LFR が重なっていても束ねない
    svc = build_sp(tmp_path)
    svc.settings.station_priority = ['STV']
    assert recs(svc) == [('STV', D + '000000', ['LFR']), ('BSS', D + '010000', ['RKB'])]


def test_short_title_without_common_performer_is_not_bundled(tmp_path):
    svc = build_split(tmp_path, bsn_pfm='三四郎ファン')
    for start in ('20261215030000', '20261216030000'):
        svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': start, 'end': start,
                            'title': f'別の番組 {start}', 'pfm': '三四郎ファン', 'rule_name': 'x', 'status': 'success',
                            'finished_at': start})
    got = recs(svc)
    assert ('BSN', T1, []) in got and ('LFR', T1, ['BSS', 'RNB', 'SBC']) in got


def test_episode_title_absorbs_part_and_separators():
    from radiko_service.text import episode_title as e
    assert e(LFR1) == e(LFR2) == e(LFR3) == e(BSS) == e(RNB) == e(SBC)
    assert e('番組 パート2') == e('番組 その2') == e('番組 第2部') == e('番組 PartⅡ') == e('番組')
    # 末尾の単なる数字・途中の番号は消さない
    assert e('三四郎のオールナイトニッポン0') != e('三四郎のオールナイトニッポン')
    assert e('Part2 の番組') != e('の番組')
