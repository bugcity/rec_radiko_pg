"""radiko の番組表・局一覧の取得と解析。"""
from __future__ import annotations

import xml.etree.ElementTree as ET

import requests

from .models import Program

STATION_LIST_URL = 'https://radiko.jp/v3/station/region/full.xml'
WEEKLY_URL = 'https://radiko.jp/v3/program/station/weekly/{station}.xml'


def _text(elem: ET.Element, tag: str) -> str:
    child = elem.find(tag)
    return child.text if child is not None and child.text else ''


def parse_station_list(xml: str) -> list[dict]:
    root = ET.fromstring(xml)
    out = []
    for region in root.findall('stations'):
        for st in region.findall('station'):
            sid = _text(st, 'id')
            if not sid:
                continue
            logo = ''
            for lg in st.findall('logo'):
                if lg.get('width') == '224' and lg.get('align') == 'lrtrim':
                    logo = lg.text or ''
            out.append({
                'id': sid,
                'name': _text(st, 'name'),
                'ascii_name': _text(st, 'ascii_name'),
                'region_id': region.get('region_id', ''),
                'region_name': region.get('region_name', ''),
                'area_id': _text(st, 'area_id'),
                'logo': logo,
                'timefree': int(_text(st, 'timefree') or 1),
            })
    return out


def parse_weekly(xml: str, title_replace: dict[str, str]) -> tuple[str, list[Program]]:
    """週間番組表を解析する。戻り値は (局コード, 番組リスト)。"""
    root = ET.fromstring(xml)
    station_elem = root.find('.//station')
    if station_elem is None:
        return '', []
    station = station_elem.get('id', '')
    progs = []
    for prog in station_elem.findall('.//prog'):
        ft, to = prog.get('ft'), prog.get('to')
        raw_title = _text(prog, 'title')
        if not ft or not to or not raw_title:
            continue
        genres = [n.text for n in prog.findall('./genre/*/name') if n.text]
        progs.append(Program(
            station=station, start=ft, end=to,
            title=apply_replace(raw_title, title_replace), raw_title=raw_title,
            pfm=_text(prog, 'pfm').replace('　', ' '),
            desc=_text(prog, 'desc'), info=_text(prog, 'info'), url=_text(prog, 'url'), img=_text(prog, 'img'),
            genre=' / '.join(genres), ts_ng=int(_text(prog, 'ts_in_ng') or 0),
        ))
    return station, progs


def apply_replace(title: str, title_replace: dict[str, str]) -> str:
    for src, dst in title_replace.items():
        title = title.replace(src, dst)
    return title


class RadikoClient:
    def __init__(self, timeout: int = 30, session: requests.Session | None = None):
        self.timeout = timeout
        self.session = session or requests.Session()

    def _get(self, url: str) -> str:
        r = self.session.get(url, timeout=self.timeout)
        r.raise_for_status()
        r.encoding = 'utf-8'
        return r.text

    def station_list(self) -> list[dict]:
        return parse_station_list(self._get(STATION_LIST_URL))

    def weekly(self, station: str, title_replace: dict[str, str]) -> list[Program]:
        sid, progs = parse_weekly(self._get(WEEKLY_URL.format(station=station)), title_replace)
        if sid != station:
            raise ValueError(f'[{station}] 番組表の局コードが一致しない: {sid!r}')
        return progs
