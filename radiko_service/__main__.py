"""使い方: python -m radiko_service [-c service.yaml] <コマンド>"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from . import config as config_mod
from .core import Service
from .db import Database


def build(cfg_path: Path) -> Service:
    cfg = config_mod.load(cfg_path)
    return Service(cfg, Database(cfg.db_path))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='radiko_service')
    ap.add_argument('-c', '--config', type=Path, default=Path('service.yaml'))
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('serve', help='常駐サービス（スケジューラ + Web UI / API）を起動')
    sub.add_parser('fetch', help='番組表を取得して予約を作り直す')
    up = sub.add_parser('upcoming', help='予約予定を表示')
    up.add_argument('--days', type=int, default=7)
    sub.add_parser('run-due', help='実行時刻を過ぎた録音ジョブを実行')
    sub.add_parser('health', help='健全性を表示')
    sub.add_parser('dedupe', help='まだ比べていない録音を内容で比べて集約する（既存の録音に後から適用する）')
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(name)s %(levelname)s %(message)s')

    if args.cmd == 'serve':
        from .server import serve
        return serve(args.config)
    svc = build(args.config)
    if args.cmd == 'fetch':
        print(json.dumps(svc.fetch_programs(), ensure_ascii=False, indent=2))
    elif args.cmd == 'upcoming':
        for u in svc.upcoming(args.days):
            print(f"{u['start'][:4]}-{u['start'][4:6]}-{u['start'][6:8]} {u['start'][8:10]}:{u['start'][10:12]}"
                  f"-{u['end'][8:10]}:{u['end'][10:12]} [{u['station']}] {u['title']}  ({u['rule']['name']})"
                  f" -> {u['output']['path']}")
            if len(u['parts']) > 1:
                for p in u['parts']:
                    print(f"    - {p['start'][8:12]}-{p['end'][8:12]} {p['title']}")
    elif args.cmd == 'run-due':
        print(json.dumps(svc.run_due(), ensure_ascii=False, indent=2, default=str))
    elif args.cmd == 'dedupe':
        print(json.dumps(svc.dedupe_unchecked(), ensure_ascii=False, indent=2))
    elif args.cmd == 'health':
        print(json.dumps(svc.health(), ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
