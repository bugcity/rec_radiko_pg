from __future__ import annotations

from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

from radiko_service.config import Config
from radiko_service.core import Service
from radiko_service.db import Database
from radiko_service.models import Program


def weekly_xml(station: str, progs: list[dict]) -> str:
    items = []
    for p in progs:
        items.append(
            f'<prog id="1" ft="{p["start"]}" to="{p["end"]}">'
            f'<title>{escape(p["title"])}</title><pfm>{escape(p.get("pfm", ""))}</pfm>'
            f'<desc>{escape(p.get("desc", ""))}</desc><info></info><url></url>'
            f'<img>{escape(p.get("img", ""))}</img><ts_in_ng>{p.get("ts_ng", 0)}</ts_in_ng>'
            f'<genre><program id="P1"><name>トーク</name></program></genre></prog>')
    return (f'<?xml version="1.0" encoding="UTF-8"?><radiko><stations><station id="{station}"><name>{station}</name>'
            f'<progs><date>20260101</date>{"".join(items)}</progs></station></stations></radiko>')


class FakeClient:
    """radiko の代わり。stations: {局: [番組dict]}"""

    def __init__(self, stations: dict[str, list[dict]] | None = None, fail: set[str] | None = None):
        self.data = stations or {}
        self.fail = fail or set()

    def station_list(self):
        return [{'id': s, 'name': s, 'region_id': 'kanto', 'region_name': '関東', 'area_id': 'JP13'}
                for s in self.data]

    def weekly(self, station, title_replace):
        from radiko_service.radiko_api import parse_weekly
        if station in self.fail:
            raise ConnectionError('down')
        return parse_weekly(weekly_xml(station, self.data.get(station, [])), title_replace)[1]


class Clock:
    def __init__(self, t: str):
        self.t = datetime.strptime(t, '%Y%m%d%H%M%S')

    def __call__(self):
        return self.t

    def set(self, t: str):
        self.t = datetime.strptime(t, '%Y%m%d%H%M%S')


def make_service(tmp: Path, stations=None, now='20260105120000', **cfg_kw):
    cfg = Config(db_path=tmp / 'db.sqlite', storage_dir=tmp / 'storage', tmp_dir=tmp / 'tmp',
                 rec_radiko_ts_sh=tmp / 'rec.sh', **cfg_kw)
    cfg.fetch.stations = 'all'
    cfg.fetch.request_interval_seconds = 0
    clock = Clock(now)
    svc = Service(cfg, Database(cfg.db_path), FakeClient(stations), clock)
    return svc, clock


def prog(station='LFR', start='20260106010000', end='20260106030000', title='番組', pfm='', **kw) -> dict:
    return dict(station=station, start=start, end=end, title=title, pfm=pfm, **kw)


def program(**kw) -> Program:
    d = prog(**kw)
    return Program(station=d['station'], start=d['start'], end=d['end'], title=d['title'], pfm=d['pfm'],
                   desc=d.get('desc', ''))


def title_rule(station, title, mode='contains', **kw) -> dict:
    return {'name': title, 'condition': {'and': [
        {'field': 'station', 'op': 'exact', 'value': station},
        {'field': 'title', 'op': mode, 'value': title}]}, **kw}
