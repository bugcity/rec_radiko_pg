"""通知。メールか Slack のどちらかを設定で選ぶ。

通知の設定は2層で決まる:
  - 初期値: service.yaml の notify（認証情報は環境変数が優先）
  - 保存した設定: Web UI の設定画面で保存したもの（DB の meta に保存し、再起動後も保持する）
保存した設定は初期値の上に重ねる。重ねられるのは EDITABLE の項目だけで、
秘密情報（SMTP パスワード、Slack の webhook URL）は service.yaml / 環境変数でのみ設定し、
画面・API には「設定済みかどうか」だけを返す。
"""
from __future__ import annotations

import copy
import logging
import re
import smtplib
from email.mime.text import MIMEText

import requests

from .config import NotifyConfig

logger = logging.getLogger(__name__)

METHODS = ('none', 'email', 'slack')
SUCCESS, FAILURE = 'success', 'failure'
# 画面・API から変更できる項目（ここにない項目は保存した設定にも入らない）
EDITABLE = {
    'method': str, 'on_success': bool, 'on_failure': bool,
    'email': {'smtp_host': str, 'smtp_port': int, 'sender': str, 'receiver': str},
}
SECRETS = {'email': ('password',), 'slack': ('webhook_url',)}
_ADDR = re.compile(r'^[^@\s,]+@[^@\s,]+$')


def receivers(value: str) -> list[str]:
    """宛先（カンマ区切りで複数可）を分ける。"""
    return [x.strip() for x in (value or '').split(',') if x.strip()]


def editable(cfg: NotifyConfig) -> dict:
    """設定のうち、画面・API から見て変えられる部分。"""
    return {'method': cfg.method, 'on_success': cfg.on_success, 'on_failure': cfg.on_failure,
            'email': {k: getattr(cfg.email, k) for k in EDITABLE['email']}}


def secrets_set(cfg: NotifyConfig) -> dict:
    """秘密情報は値を返さず、設定済みかどうかだけを返す。"""
    return {f'{sec}.{name}': bool(getattr(getattr(cfg, sec), name)) for sec, names in SECRETS.items() for name in names}


def normalize(data: dict) -> dict:
    """画面・API から受けた設定（一部でもよい）を検査し、型をそろえて返す。不正なら ValueError。"""
    if not isinstance(data, dict):
        raise ValueError('通知の設定はオブジェクト')
    out: dict = {}
    for key, value in data.items():
        if key == 'slack' or key == 'email' and isinstance(value, dict) and set(value) & set(SECRETS['email']):
            raise ValueError('秘密情報（SMTP パスワード・Slack の webhook URL）は画面から設定できない。'
                             'service.yaml か環境変数（SMTP_PASSWORD / SLACK_WEBHOOK_URL）で設定する')
        if key not in EDITABLE:
            raise ValueError(f'未知の通知設定: {key}')
        spec = EDITABLE[key]
        if isinstance(spec, dict):
            if not isinstance(value, dict):
                raise ValueError(f'{key} はオブジェクト')
            unknown = set(value) - set(spec)
            if unknown:
                raise ValueError(f'未知の通知設定: {", ".join(f"{key}.{k}" for k in sorted(unknown))}')
            out[key] = {k: _coerce(f'{key}.{k}', spec[k], v) for k, v in value.items()}
        else:
            out[key] = _coerce(key, spec, value)
    return out


def _coerce(name: str, typ, value):
    if typ is bool:
        if not isinstance(value, bool):
            raise ValueError(f'{name} は true / false')
        return value
    if typ is int:
        if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).strip().isdigit():
            raise ValueError(f'{name} は整数')
        return int(value)
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValueError(f'{name} は文字列')
    return value.strip()


def merged(base: NotifyConfig, overrides: dict | None) -> NotifyConfig:
    """初期値に保存した設定を重ねた設定（base は変えない）。結果を検査して不正なら ValueError。"""
    cfg = copy.deepcopy(base)
    o = normalize(overrides or {})
    for key, value in o.items():
        if key == 'email':
            for k, v in value.items():
                setattr(cfg.email, k, v)
        else:
            setattr(cfg, key, value)
    check(cfg)
    return cfg


def check(cfg: NotifyConfig) -> None:
    if cfg.method not in METHODS:
        raise ValueError(f'method は {" / ".join(METHODS)}: {cfg.method}')
    if not 1 <= int(cfg.email.smtp_port) <= 65535:
        raise ValueError('email.smtp_port は 1〜65535')
    if cfg.email.sender and not _ADDR.match(cfg.email.sender):
        raise ValueError(f'email.sender がメールアドレスの形でない: {cfg.email.sender}')
    bad = [a for a in receivers(cfg.email.receiver) if not _ADDR.match(a)]
    if bad:
        raise ValueError(f'email.receiver にメールアドレスの形でないものがある: {", ".join(bad)}')
    if cfg.method == 'email':
        missing = [n for n in ('smtp_host', 'sender', 'receiver') if not str(getattr(cfg.email, n)).strip()]
        if missing:
            raise ValueError(f'メール通知には email.{" / email.".join(missing)} が必要')


def assign(target: NotifyConfig, source: NotifyConfig) -> None:
    """target の中身を source に置き換える（target を参照しているところにもそのまま効く）。"""
    for name in ('method', 'on_success', 'on_failure'):
        setattr(target, name, getattr(source, name))
    for sub in ('email', 'slack'):
        for name in getattr(source, sub).__dataclass_fields__:
            setattr(getattr(target, sub), name, getattr(getattr(source, sub), name))


def wants(cfg: NotifyConfig, event: str) -> bool:
    """この出来事（SUCCESS / FAILURE）を通知するか。通知方法（method が none なら送らない）は Notifier が見る。"""
    return cfg.on_success if event == SUCCESS else cfg.on_failure


class Notifier:
    def __init__(self, cfg: NotifyConfig):
        self.cfg = cfg

    def send(self, subject: str, body: str) -> bool:
        """送れたら True。通知の失敗は録音を止めないので、例外は出さずログに残す。"""
        try:
            return self.deliver(subject, body)
        except Exception as e:  # noqa: BLE001
            logger.error(f'通知に失敗: {e}')
        return False

    def deliver(self, subject: str, body: str, cfg: NotifyConfig | None = None) -> bool:
        """送る。送れなければ例外を出す（テスト送信で理由を返すため）。method が none なら送らず False。"""
        cfg = cfg or self.cfg
        if cfg.method == 'email':
            return self._email(cfg, subject, body)
        if cfg.method == 'slack':
            return self._slack(cfg, subject, body)
        return False

    @staticmethod
    def _email(cfg: NotifyConfig, subject: str, body: str) -> bool:
        c = cfg.email
        to = receivers(c.receiver)
        if not (c.sender and c.password and to):
            raise ValueError('メール通知の設定が不足している（送信元・宛先・SMTP パスワード）')
        msg = MIMEText(body, 'plain', 'utf-8')
        msg['From'], msg['To'], msg['Subject'] = c.sender, ', '.join(to), subject
        with smtplib.SMTP(c.smtp_host, c.smtp_port, timeout=30) as s:
            s.ehlo()
            s.starttls()
            s.ehlo()
            s.login(c.sender, c.password)
            s.sendmail(c.sender, to, msg.as_string())
        return True

    @staticmethod
    def _slack(cfg: NotifyConfig, subject: str, body: str) -> bool:
        url = cfg.slack.webhook_url
        if not url:
            raise ValueError('Slack 通知の webhook_url がない')
        r = requests.post(url, json={'text': f'*{subject}*\n{body}'}, timeout=30)
        r.raise_for_status()
        return True
