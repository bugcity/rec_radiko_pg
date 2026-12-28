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
