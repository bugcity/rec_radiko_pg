"""通知の設定画面（API）: service.yaml を初期値にし、保存した設定は再起動後も保持し、秘密情報は返さない。"""
import json

import pytest
from fastapi.testclient import TestClient

from radiko_service import config as config_mod
from radiko_service.core import Service
from radiko_service.db import Database
from radiko_service.notifier import Notifier
from radiko_service.server import create_app

from .helpers import Clock, FakeClient
from .test_core import stations_basic

YAML = '''
db_path: ./db.sqlite
storage_dir: ./storage
tmp_dir: ./tmp
rec_radiko_ts_sh: ./rec.sh
notify:
  method: email
  on_success: false
  email:
    smtp_host: smtp.example.com
    smtp_port: 587
    sender: me@example.com
    password: yaml-smtp-secret
    receiver: me@example.com
  slack:
    webhook_url: https://hooks.example/yaml-slack-secret
'''


class RecordingNotifier(Notifier):
    """送る代わりに記録する（send も deliver も通る）。"""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.sent = []
        self.fail = None

    def deliver(self, subject, body, cfg=None):
        cfg = cfg or self.cfg
        if self.fail:
            raise RuntimeError(self.fail)
        if cfg.method == 'none':
            return False
        self.sent.append((cfg.method, cfg.email.receiver, subject))
        return True


def start(tmp_path, env=None):
    """service.yaml から起動する（再起動はもう一度呼ぶ）。"""
    path = tmp_path / 'service.yaml'
    if not path.exists():
        path.write_text(YAML)
    cfg = config_mod.load(path, env=env or {})
    cfg.fetch.request_interval_seconds = 0
    svc = Service(cfg, Database(cfg.db_path), FakeClient(stations_basic()), Clock('20260105120000'))
    svc.notifier = RecordingNotifier(cfg.notify)
    return svc, TestClient(create_app(svc))


def test_initial_values_come_from_service_yaml(tmp_path):
    _, c = start(tmp_path)
    s = c.get('/api/settings/notify').json()
    assert s['saved'] is False
    assert s['settings'] == s['defaults'] == {
        'method': 'email', 'on_success': False, 'on_failure': True,
        'email': {'smtp_host': 'smtp.example.com', 'smtp_port': 587, 'sender': 'me@example.com',
                  'receiver': 'me@example.com'}}
    assert s['secrets'] == {'email.password': True, 'slack.webhook_url': True}


def test_secrets_never_returned(tmp_path):
    _, c = start(tmp_path, env={'SMTP_PASSWORD': 'env-smtp-secret'})
    texts = [c.get('/api/settings/notify').text,
             c.put('/api/settings/notify', json={'on_success': True}).text,
             c.delete('/api/settings/notify').text]
    for t in texts:
        assert 'env-smtp-secret' not in t and 'yaml-slack-secret' not in t and 'yaml-smtp-secret' not in t


def test_secrets_cannot_be_set_from_api(tmp_path):
    svc, c = start(tmp_path)
    for body in ({'email': {'password': 'x'}}, {'slack': {'webhook_url': 'https://x'}}):
        r = c.put('/api/settings/notify', json=body)
        assert r.status_code == 400 and '秘密情報' in r.json()['detail']
    assert svc.cfg.notify.email.password == 'yaml-smtp-secret'
    assert svc.db.setting('notify') is None


def test_save_persists_across_restart_and_keeps_secrets(tmp_path):
    svc, c = start(tmp_path)
    r = c.put('/api/settings/notify', json={
        'on_success': True, 'on_failure': False,
        'email': {'receiver': 'a@example.com, b@example.com', 'smtp_port': '465'}})
    assert r.status_code == 200
    s = r.json()
    assert s['saved'] is True
    assert s['settings']['on_success'] is True and s['settings']['on_failure'] is False
    assert s['settings']['email'] == {'smtp_host': 'smtp.example.com', 'smtp_port': 465,
                                      'sender': 'me@example.com', 'receiver': 'a@example.com, b@example.com'}
    assert s['defaults']['email']['receiver'] == 'me@example.com'   # service.yaml の値はそのまま
    # 保存先に秘密情報は入らない
    assert 'yaml-smtp-secret' not in json.dumps(svc.db.setting('notify'))
    assert 'yaml-slack-secret' not in json.dumps(svc.db.setting('notify'))
    # 実際に使う設定（Notifier が見ているもの）にも効いている
    assert svc.notifier.cfg.email.receiver == 'a@example.com, b@example.com'
    assert svc.notifier.cfg.email.password == 'yaml-smtp-secret'

    svc2, c2 = start(tmp_path)   # 再起動
    s2 = c2.get('/api/settings/notify').json()
    assert s2['saved'] is True and s2['settings'] == s['settings']
    assert svc2.cfg.notify.email.password == 'yaml-smtp-secret'
    assert svc2.cfg.notify.email.smtp_port == 465 and svc2.cfg.notify.on_failure is False


def test_reset_returns_to_service_yaml(tmp_path):
    svc, c = start(tmp_path)
    c.put('/api/settings/notify', json={'method': 'slack', 'on_success': True})
    s = c.delete('/api/settings/notify').json()
    assert s['saved'] is False and s['settings'] == s['defaults']
    assert svc.cfg.notify.method == 'email' and svc.cfg.notify.on_success is False
    _, c2 = start(tmp_path)
    assert c2.get('/api/settings/notify').json()['saved'] is False


@pytest.mark.parametrize('body, msg', [
    ({'method': 'fax'}, 'method'),
    ({'on_success': 'yes'}, 'on_success'),
    ({'email': {'smtp_port': 70000}}, 'smtp_port'),
    ({'email': {'smtp_port': 'abc'}}, 'smtp_port'),
    ({'email': {'receiver': 'a@example.com, not-an-address'}}, 'receiver'),
    ({'email': {'receiver': ''}}, 'receiver'),          # メール通知なのに宛先なし
    ({'unknown': 1}, '未知'),
    ({'email': {'smtp_user': 'x'}}, '未知'),
])
def test_invalid_settings_rejected_and_not_saved(tmp_path, body, msg):
    svc, c = start(tmp_path)
    r = c.put('/api/settings/notify', json=body)
    assert r.status_code == 400 and msg in r.json()['detail']
    assert svc.db.setting('notify') is None
    assert svc.cfg.notify.method == 'email' and svc.cfg.notify.email.receiver == 'me@example.com'


def test_none_method_allows_empty_receiver(tmp_path):
    _, c = start(tmp_path)
    assert c.put('/api/settings/notify', json={'method': 'none', 'email': {'receiver': ''}}).status_code == 200


def test_on_off_controls_notifications(tmp_path):
    svc, c = start(tmp_path)
    svc._notify('success', '録音完了: A', '')
    svc._notify('failure', '録音失敗: A', '')
    assert [x[2] for x in svc.notifier.sent] == ['録音失敗: A']   # 初期値: 成功はオフ、失敗はオン
    svc.notifier.sent.clear()
    c.put('/api/settings/notify', json={'on_success': True, 'on_failure': False})
    svc._notify('success', '録音完了: B', '')
    svc._notify('failure', '録音失敗: B', '')
    assert [x[2] for x in svc.notifier.sent] == ['録音完了: B']
    svc.notifier.sent.clear()
    c.put('/api/settings/notify', json={'method': 'none', 'on_failure': True})
    svc._notify('failure', '録音失敗: C', '')
    assert svc.notifier.sent == []


def test_fetch_error_follows_on_failure(tmp_path):
    svc, c = start(tmp_path)
    c.put('/api/settings/notify', json={'on_failure': False})
    svc.store.client.fail = {'LFR'}
    svc.fetch_programs()
    assert svc.notifier.sent == []


def test_test_send_uses_form_values_without_saving(tmp_path):
    svc, c = start(tmp_path)
    r = c.post('/api/settings/notify/test', json={'email': {'receiver': 'other@example.com'}}).json()
    assert r == {'ok': True}
    assert svc.notifier.sent == [('email', 'other@example.com', 'テスト通知')]
    assert svc.db.setting('notify') is None and svc.cfg.notify.email.receiver == 'me@example.com'
    svc.notifier.fail = 'SMTP 認証に失敗'
    assert c.post('/api/settings/notify/test').json() == {'ok': False, 'error': 'SMTP 認証に失敗'}
    r = c.post('/api/settings/notify/test', json={'method': 'none'})
    assert r.status_code == 400


def test_invalid_saved_settings_fall_back_to_yaml(tmp_path):
    svc, _ = start(tmp_path)
    svc.db.set_setting('notify', {'method': 'fax'})
    svc2, _ = start(tmp_path)
    assert svc2.cfg.notify.method == 'email'


def test_email_to_multiple_receivers(monkeypatch):
    from radiko_service import notifier as nm
    from radiko_service.config import NotifyConfig
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent['server'] = (host, port)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def ehlo(self):
            pass

        def starttls(self):
            pass

        def login(self, user, pw):
            sent['login'] = (user, pw)

        def sendmail(self, frm, to, msg):
            sent['to'] = to

    monkeypatch.setattr(nm.smtplib, 'SMTP', FakeSMTP)
    cfg = NotifyConfig(method='email')
    cfg.email.sender, cfg.email.password, cfg.email.receiver = 'me@example.com', 'pw', 'a@example.com, b@example.com'
    assert Notifier(cfg).send('件名', '本文') is True
    assert sent['to'] == ['a@example.com', 'b@example.com'] and sent['login'] == ('me@example.com', 'pw')
