"""予約スケジューラ。番組表の定期取得、予約生成、録音ジョブの起動、履歴の整理を行う。"""
from __future__ import annotations

import logging
import threading
from datetime import timedelta

from .core import Service
from .models import TIME_FMT, parse_time

logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, svc: Service):
        self.svc = svc
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def tick(self) -> None:
        svc = self.svc
        svc.db.set_health('scheduler_heartbeat', svc.now_str())
        try:
            if svc.fetch_due():
                svc.fetch_programs()
            svc.run_due()
            last = (svc.db.health().get('purge') or {}).get('at')
            if not last or parse_time(last) <= svc.now() - timedelta(days=1):
                svc.purge()
            svc.db.set_health('scheduler_error', None)
        except Exception as e:  # noqa: BLE001 ループは止めない。健全性に出す
            logger.exception('scheduler tick failed')
            svc.db.set_health('scheduler_error', {'at': svc.now().strftime(TIME_FMT), 'error': str(e)})

    def run(self) -> None:
        self.svc.recover()
        # 予約はルールと番組表から決まる。一致の定義が変わった版で起動しても、次の取得を待たずに揃える
        self.svc.regenerate()
        while not self._stop.is_set():
            self.tick()
            self._stop.wait(self.svc.cfg.scheduler_interval_seconds)

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name='scheduler', daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
