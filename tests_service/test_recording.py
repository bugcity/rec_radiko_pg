import stat
import subprocess
from pathlib import Path

import pytest
from mutagen.mp4 import MP4

from radiko_service.models import Rule, RES_DONE, RES_FAILED, RES_RECORDING, RES_SCHEDULED
from radiko_service.scheduler import Scheduler

from .helpers import make_service, prog, title_rule

FAKE_REC = '''#!/bin/sh
# rec_radiko_ts の代わり: -o に短い m4a を作る。FAIL_FILE があれば失敗する。
while [ $# -gt 0 ]; do
  case "$1" in
    -u) URL="$2"; shift 2;;
    -o) OUT="$2"; shift 2;;
    *) shift;;
  esac
done
echo "$URL" >> "$(dirname "$0")/calls.txt"
if [ -e "$(dirname "$0")/FAIL" ]; then echo "auth failed" >&2; exit 1; fi
ffmpeg -nostdin -loglevel error -f lavfi -i sine=frequency=440:duration=1 -c:a aac "$OUT"
'''


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, subject, body):
        self.sent.append((subject, body))
        return True


@pytest.fixture
def env(tmp_path):
    sh = tmp_path / 'rec.sh'
    sh.write_text(FAKE_REC)
    sh.chmod(sh.stat().st_mode | stat.S_IEXEC)
    data = {'LFR': [
        prog(title='オードリーのオールナイトニッポン', pfm='オードリー', start='20260106010000', end='20260106030000',
             img=''),
        prog(title='ナイツ ザ・ラジオショー 1時台', pfm='ナイツ', start='20260106130000', end='20260106140000'),
        prog(title='ナイツ ザ・ラジオショー 2時台', pfm='ナイツ', start='20260106140000', end='20260106150000'),
    ]}
    svc, clock = make_service(tmp_path, data)
    svc.notifier = FakeNotifier()
    svc.fetch_programs()
    svc.add_rule(Rule.from_dict(title_rule('LFR', 'オードリー', template={
        'album': 'オードリーのANN', 'title': '%Y-%m-%d',
        'filename': 'オードリーのANN_%Y%m%d', 'storage_dir': 'オードリー/%Y'})))
    svc.add_rule(Rule.from_dict(title_rule('LFR', 'ナイツ ザ・ラジオショー', series_key='ナイツ', template={
        'album': 'ナイツ ザ・ラジオショー', 'title': '%Y-%m-%d',
        'filename': 'ナイツ_%Y%m%d', 'storage_dir': '{album}/%Y'})))
    return svc, clock, tmp_path


def test_not_due_before_end_plus_delay(env):
    svc, clock, _ = env
    clock.set('20260106030400')
    assert svc.run_due() == []


def test_record_single_with_tags(env):
    svc, clock, tmp = env
    clock.set('20260106030500')
    results = svc.run_due()
    assert [r['status'] for r in results] == ['success']
    path = Path(results[0]['filepath'])
    assert path == tmp / 'storage' / 'オードリー' / '2026' / 'オードリーのANN_20260106.m4a'
    tags = MP4(path).tags
    assert tags['\xa9ART'] == ['オードリー'] and tags['\xa9alb'] == ['オードリーのANN'] and tags['\xa9nam'] == ['2026-01-06']
    res = svc.db.reservations()
    assert {r.state for r in res if r.start == '20260106010000'} == {RES_DONE}
    h = svc.history()
    assert h[0]['status'] == 'success' and h[0]['rule_name'] == 'オードリー'
    # 設定したタグを履歴に記録する
    assert h[0]['tags'] == {'artist': 'オードリー', 'album': 'オードリーのANN', 'title': '2026-01-06',
                            'filename': 'オードリーのANN_20260106.m4a', 'storage_dir': 'オードリー/2026'}
    assert svc.list_rules()[0]['last_recorded_at'] == '20260106030500'
    assert (tmp / 'calls.txt').read_text().strip() == 'https://radiko.jp/#!/ts/LFR/20260106010000'
    assert svc.notifier.sent == []  # 成功通知は既定で送らない
    assert list((tmp / 'tmp').iterdir()) == []


def test_record_concat(env):
    svc, clock, tmp = env
    clock.set('20260106150500')
    results = svc.run_due()
    joined = [r for r in results if r['title'].startswith('ナイツ')][0]
    assert len(joined['parts']) == 2
    path = Path(joined['filepath'])
    assert path.name == 'ナイツ_20260113.m4a'.replace('13', '06')
    dur = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0',
                                str(path)], capture_output=True, text=True).stdout)
    assert 1.8 < dur < 2.3  # 1秒 × 2枠


def test_no_overwrite(env):
    svc, clock, tmp = env
    dst = tmp / 'storage' / 'オードリー' / '2026' / 'オードリーのANN_20260106.m4a'
    dst.parent.mkdir(parents=True)
    dst.write_bytes(b'existing')
    clock.set('20260106030500')
    r = svc.run_due()[0]
    assert dst.read_bytes() == b'existing'
    assert Path(r['filepath']).name == 'オードリーのANN_20260106_LFR_20260106010000.m4a'


def test_retry_then_success(env):
    svc, clock, tmp = env
    (tmp / 'FAIL').touch()
    clock.set('20260106030500')
    r = svc.run_due()[0]
    assert r['status'] == 'retry' and r['next_attempt_at'] == '20260106031500'
    res = svc.db.reservation_by_key(('LFR', '20260106010000', '20260106030000'))
    assert res.state == RES_SCHEDULED and res.attempts == 1 and 'auth failed' in res.last_error
    clock.set('20260106031000')
    assert svc.run_due() == []          # 再試行時刻前
    (tmp / 'FAIL').unlink()
    clock.set('20260106031500')
    assert svc.run_due()[0]['status'] == 'success'
    assert svc.history()[0]['attempts'] == 2
    assert svc.notifier.sent == []


def test_fail_after_deadline_notifies_and_keeps_reason(env):
    svc, clock, tmp = env
    (tmp / 'FAIL').touch()
    # 締め切り = 開始 + 7日 - 60分 = 2026-01-13 00:00。23:55 に失敗すると次の再試行（10分後）は締め切り後
    clock.set('20260112235500')
    r = svc.run_due()
    aud = [x for x in r if x.get('title', '').startswith('オードリー')][0]
    assert aud['status'] == 'failed' and 'auth failed' in aud['reason']
    res = svc.db.reservation_by_key(('LFR', '20260106010000', '20260106030000'))
    assert res.state == RES_FAILED
    subjects = [s for s, _ in svc.notifier.sent]
    assert '録音失敗: オードリーのオールナイトニッポン' in subjects
    body = dict(svc.notifier.sent)['録音失敗: オードリーのオールナイトニッポン']
    assert '理由: ' in body and 'auth failed' in body
    assert svc.history(status='failed')[0]['reason'] == aud['reason']
    assert svc.history(status='failed')[0]['tags']['album'] == 'オードリーのANN'   # 設定する予定だったタグ


def test_expire_when_service_was_down(env):
    svc, clock, _ = env
    clock.set('20260114000000')   # 録音されないまま締め切りを過ぎた
    svc.regenerate()
    assert {r.state for r in svc.db.reservations()} == {RES_FAILED}
    assert all(h['reason'].startswith('期限切れ') for h in svc.history())
    assert len(svc.notifier.sent) == 2


def test_recover_stuck_recording(env):
    svc, _, _ = env
    r = svc.db.reservations()[0]
    r.state = RES_RECORDING
    svc.db.save_reservation(r, svc.now_str())
    assert svc.recover() == 1
    assert svc.db.reservation(r.id).state == RES_SCHEDULED


def test_success_notification_when_enabled(env):
    svc, clock, _ = env
    svc.cfg.notify.on_success = True
    clock.set('20260106030500')
    svc.run_due()
    assert svc.notifier.sent[0][0] == '録音完了: オードリーのオールナイトニッポン'
    # 保存先の次の行から、ファイルに書いたタグが並ぶ
    h = svc.history(status='success')[0]
    lines = svc.notifier.sent[0][1].splitlines()
    i = lines.index(f'保存先: {h["filepath"]}')
    assert lines[i + 1:i + 4] == [f'album: {h["tags"]["album"]}', f'title: {h["tags"]["title"]}',
                                  f'artist: {h["tags"]["artist"]}']
    assert h['tags']['album'] == 'オードリーのANN'


def test_purge_history_retention(env):
    svc, clock, _ = env
    clock.set('20260106030500')
    svc.run_due()
    svc.cfg.history.retention_days = 30
    clock.set('20260201000000')
    out = svc.purge()
    assert out['history'] == 0 and out['reservations'] >= 1   # 確定済みの予約は番組表の範囲を外れたら消す
    clock.set('20260206040000')
    assert svc.purge()['history'] == 1
    assert svc.history() == []


def test_scheduler_tick_runs_fetch_and_jobs(env):
    svc, clock, _ = env
    clock.set('20260106030500')
    svc.db.set_health('fetch', {'finished_at': '20260106030000'})
    Scheduler(svc).tick()
    h = svc.health()
    assert h['scheduler']['ok'] and h['scheduler']['last_error'] is None
    assert h['reservations']['done'] == 1


def test_notification_failure_does_not_break_recording(env, monkeypatch):
    svc, clock, tmp = env
    from radiko_service.config import NotifyConfig
    from radiko_service.notifier import Notifier
    svc.notifier = Notifier(NotifyConfig(method='slack'))
    svc.notifier.cfg.slack.webhook_url = 'http://127.0.0.1:9/never'
    svc.cfg.notify.on_success = True
    clock.set('20260106030500')
    assert svc.run_due()[0]['status'] == 'success'
