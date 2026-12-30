"""履歴の整理（purge）での VACUUM と WAL の切り詰め。"""
import sqlite3
from pathlib import Path

import pytest

from radiko_service import config as config_mod
from radiko_service.models import RES_RECORDING, RES_SCHEDULED, Reservation
from radiko_service.scheduler import Scheduler

from .helpers import make_service, prog

OLD, NEW = '20240101000000', '20260101000000'


def fill(svc, old, new, size=4000):
    """保存期間を過ぎた履歴 old 件と、残る履歴 new 件。"""
    with svc.db.tx():
        for i in range(old + new):
            svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': OLD, 'end': OLD, 'title': f't{i}', 'pfm': 'x' * size,
                                'status': 'success', 'finished_at': OLD if i < old else NEW})


def sizes(svc):
    p = Path(svc.db.path)
    wal = Path(f'{p}-wal')
    return p.stat().st_size, wal.stat().st_size if wal.exists() else 0


def free(svc):
    return svc.db.q('PRAGMA freelist_count')[0][0]


def test_usecase_purge_shrinks_file(tmp_path):
    """古い履歴が多い DB: 整理で行が消え、空きページが閾値を超えるので VACUUM され、ファイルと WAL が縮む。残る履歴は変わらない。"""
    svc, _ = make_service(tmp_path)
    fill(svc, 900, 100)
    kept = svc.db.history_where("WHERE finished_at = ?", (NEW,))
    before = sum(sizes(svc))
    out = svc.purge()
    c = out['compact']
    assert out['history'] == 900 and c['vacuumed'] and c['free_ratio'] > 0.8 and 'error' not in c
    db, wal = sizes(svc)
    assert c['bytes'][1] == db < c['bytes'][0] * 0.2 and db + wal < before * 0.2 and free(svc) == 0
    assert wal < 100_000            # 残るのは、整理の結果を書いた分だけ
    assert svc.db.history_where() == kept and len(kept) == 100
    assert svc.db.q('PRAGMA integrity_check')[0][0] == 'ok' and svc.db.q('PRAGMA journal_mode')[0][0] == 'wal'
    h = svc.health()['database']
    assert h['vacuumed'] and h['at'] == svc.now_str()


def test_below_threshold_only_truncates_wal(tmp_path):
    svc, _ = make_service(tmp_path)
    fill(svc, 100, 900)
    assert sizes(svc)[1] > 1_000_000
    c = svc.purge()['compact']
    assert 0 < c['free_ratio'] < 0.25 and not c['vacuumed'] and 'skipped' not in c and free(svc) > 0
    assert c['wal_truncated'] and sizes(svc)[1] < 100_000
    # 閾値は設定で変えられる
    svc.cfg.vacuum_free_ratio = 0.05
    assert svc.purge()['compact']['vacuumed'] and free(svc) == 0


def test_not_while_recording_or_fetching(tmp_path):
    """録音中・番組表の取得中は VACUUM せず、終わった後の整理で行う。行の削除は止めない。"""
    svc, _ = make_service(tmp_path)
    fill(svc, 900, 100)
    r = Reservation(station='LFR', start='20260105100000', end='20260105110000', title='x', state=RES_RECORDING, snapshot={})
    svc.db.save_reservation(r, svc.now_str())
    out = svc.purge()
    assert out['history'] == 900 and out['compact']['skipped'] == '録音中' and not out['compact']['vacuumed'] and free(svc) > 0
    r.state = RES_SCHEDULED
    svc.db.save_reservation(r, svc.now_str())
    svc._fetching.append(svc.now_str())
    assert svc.purge()['compact']['skipped'] == '番組表の取得中' and free(svc) > 0
    svc._fetching.clear()
    assert svc.purge()['compact']['vacuumed'] and free(svc) == 0


@pytest.mark.parametrize('sql', ['VACUUM', 'PRAGMA wal_checkpoint(TRUNCATE)'])
def test_failure_does_not_fail_purge(tmp_path, sql):
    svc, _ = make_service(tmp_path)
    fill(svc, 900, 100)
    conn = svc.db._conn

    class Broken:
        def execute(self, q, *a):
            if q == sql:
                raise sqlite3.OperationalError('database or disk is full')
            return conn.execute(q, *a)
    svc.db._conn = Broken()
    out = svc.purge()
    assert out['history'] == 900 and 'disk is full' in out['compact']['error']
    assert svc.db.health()['purge']['history'] == 900 and 'disk is full' in svc.health()['database']['error']
    svc.db._conn = conn
    assert len(svc.db.history_where()) == 100 and svc.db.q('PRAGMA integrity_check')[0][0] == 'ok'
    assert free(svc) == 0 or svc.purge()['compact']['vacuumed']


def test_locked_by_another_process(tmp_path):
    """別の接続が読んでいるあいだは切り詰められないが、整理は成功し、次の整理で縮む。"""
    svc, _ = make_service(tmp_path)
    svc.db._conn.execute('PRAGMA busy_timeout = 50')
    fill(svc, 900, 100)
    other = sqlite3.connect(svc.db.path, isolation_level=None)
    other.execute('BEGIN')
    assert other.execute('SELECT COUNT(*) FROM history').fetchone()[0] == 1000
    out = svc.purge()
    assert out['history'] == 900 and not out['compact']['wal_truncated']
    assert other.execute('SELECT COUNT(*) FROM history').fetchone()[0] == 1000      # 読んでいる側の内容は変わらない
    other.execute('COMMIT')
    other.close()
    assert svc.purge()['compact']['wal_truncated'] and sum(sizes(svc)) < 1_500_000


def test_scheduler_runs_it_daily_and_keeps_working(tmp_path):
    svc, clock = make_service(tmp_path, {'LFR': [prog()]})
    fill(svc, 900, 100)
    s = Scheduler(svc)
    s.tick()
    h = svc.db.health()
    assert h['compact']['vacuumed'] and h['scheduler_error'] is None and svc.store.count() == 1
    clock.set('20260105130000')
    s.tick()
    assert svc.db.health()['compact']['at'] == '20260105120000'


@pytest.mark.parametrize('v, ok', [(0.25, True), (1, True), (0, False), (1.5, False), ('x', False), (True, False)])
def test_threshold_setting(tmp_path, v, ok):
    f = tmp_path / 'service.yaml'
    f.write_text(f'vacuum_free_ratio: {v}\n')
    if ok:
        assert config_mod.load(f, env={}).vacuum_free_ratio == v
    else:
        with pytest.raises(ValueError, match='vacuum_free_ratio'):
            config_mod.load(f, env={})
