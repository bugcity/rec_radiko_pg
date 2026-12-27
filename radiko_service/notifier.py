"""通知。メールか Slack のどちらかを設定で選ぶ。"""
from __future__ import annotations

import logging
import smtplib
from email.mime.text import MIMEText

import requests

from .config import NotifyConfig

logger = logging.getLogger(__name__)


class Notifier:
    def __init__(self, cfg: NotifyConfig):
        self.cfg = cfg

    def send(self, subject: str, body: str) -> bool:
        """送れたら True。通知の失敗は録音を止めないので、例外は出さずログに残す。"""
        try:
            if self.cfg.method == 'email':
                return self._email(subject, body)
            if self.cfg.method == 'slack':
                return self._slack(subject, body)
        except Exception as e:  # noqa: BLE001
            logger.error(f'通知に失敗: {e}')
        return False

    def _email(self, subject: str, body: str) -> bool:
        c = self.cfg.email
        if not (c.sender and c.password and c.receiver):
            logger.warning('メール通知の設定が不足している')
            return False
        msg = MIMEText(body, 'plain', 'utf-8')
        msg['From'], msg['To'], msg['Subject'] = c.sender, c.receiver, subject
        with smtplib.SMTP(c.smtp_host, c.smtp_port, timeout=30) as s:
            s.ehlo()
            s.starttls()
            s.ehlo()
            s.login(c.sender, c.password)
            s.sendmail(c.sender, [c.receiver], msg.as_string())
        return True

    def _slack(self, subject: str, body: str) -> bool:
        url = self.cfg.slack.webhook_url
        if not url:
            logger.warning('Slack 通知の webhook_url がない')
            return False
        r = requests.post(url, json={'text': f'*{subject}*\n{body}'}, timeout=30)
        r.raise_for_status()
        return True
