"""状態の「次回予定」: 前回取得の終了 + fetch.interval_minutes。定期取得の判定（fetch_due）と同じ時刻から出す。"""
import threading

import pytest
from fastapi.testclient import TestClient

from radiko_service.models import RES_RECORDING, Reservation
from radiko_service.scheduler import Scheduler
from radiko_service.server import create_app

from .helpers import make_service, prog


def start(tmp_path):
    svc, clock = make_service(tmp_path, {'LFR': [prog()]}, now='20261231024500')
    return svc, clock, TestClient(create_app(svc))


def nxt(c):
    return c.get('/api/health').json()['fetch']['next']


def beat(svc):
    svc.db.set_health('scheduler_heartbeat', svc.now_str())


def test_next_is_last_finish_plus_interval_and_matches_scheduler(tmp_path):
    svc, clock, c = start(tmp_path)
    Scheduler(svc).tick()
    want = {'state': 'scheduled', 'at': '20261231084500', 'started_at': None}
    assert nxt(c) == want
    # 予定の直前までは取得せず、予定の時刻になったら取得する。表示も同じ境目で変わる
    clock.set('20261231084459')
    beat(svc)
    assert nxt(c) == want and svc.fetch_due() is False
    clock.set('20261231084500')
    beat(svc)
    assert nxt(c) == {**want, 'state': 'due'} and svc.fetch_due() is True
    Scheduler(svc).tick()
    assert nxt(c) == {**want, 'at': '20261231144500'}


def test_interval_setting_is_used(tmp_path):
    svc, _, c = start(tmp_path)
    svc.cfg.fetch.interval_minutes = 30
    Scheduler(svc).tick()
    assert nxt(c)['at'] == '20261231031500'


def test_failed_fetch_also_moves_next(tmp_path):
    """全局失敗でも次の取得は間隔の後（最終成功は変わらない）。"""
    svc, clock, c = start(tmp_path)
    Scheduler(svc).tick()
    clock.set('20261231084500')
    svc.client.fail = {'LFR'}
    Scheduler(svc).tick()
    f = c.get('/api/health').json()['fetch']
    assert f['last_success'] == '20261231024500' and f['next']['at'] == '20261231144500'


def test_never_fetched_stopped_and_waiting_for_recording(tmp_path):
    svc, clock, c = start(tmp_path)
    assert nxt(c) == {'state': 'stopped', 'at': None, 'started_at': None}
    beat(svc)
    assert nxt(c) == {'state': 'due', 'at': None, 'started_at': None} and svc.fetch_due() is True
    svc.fetch_programs()
    clock.set('20261231090000')
    assert nxt(c)['state'] == 'stopped'
    # 録音と定期取得は同じスケジューラが順に行う
    beat(svc)
    svc.db.save_reservation(Reservation(station='LFR', start='20261231010000', end='20261231020000', title='x',
                                        state=RES_RECORDING), svc.now_str())
    assert nxt(c) == {'state': 'waiting', 'at': '20261231084500', 'started_at': None}


def test_running_while_fetching_and_cleared_on_error(tmp_path):
    svc, _, c = start(tmp_path)
    entered, release = threading.Event(), threading.Event()
    weekly = svc.client.weekly

    def slow(*a):
        entered.set()
        assert release.wait(10)
        return weekly(*a)
    svc.client.weekly = slow
    t = threading.Thread(target=svc.fetch_programs)
    t.start()
    assert entered.wait(10)
    assert nxt(c) == {'state': 'running', 'at': None, 'started_at': '20261231024500'}
    release.set()
    t.join(10)
    beat(svc)
    assert nxt(c)['state'] == 'scheduled'

    def broken(*a):
        raise RuntimeError('db error')
    svc.store.fetch = broken
    with pytest.raises(RuntimeError):
        svc.fetch_programs()
    assert nxt(c)['state'] == 'scheduled'
