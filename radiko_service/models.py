"""データモデル。

時刻はすべて radiko と同じ 'YYYYMMDDHHMMSS'（日本時間）の文字列で持つ。
放送の同一性は (局, 開始, 終了)。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from datetime import datetime
from html import unescape

from .conditions import WEEKDAYS

TIME_FMT = '%Y%m%d%H%M%S'

BroadcastKey = tuple[str, str, str]   # (station, start, end)


def parse_time(s: str) -> datetime:
    """'YYYYMMDDHHMMSS' を datetime にする（strptime と同じ結果。番組数ぶん呼ぶので strptime を使わない）。"""
    if len(s) != 14 or not (s.isascii() and s.isdigit()):
        raise ValueError(f'time data {s!r} does not match format {TIME_FMT!r}')
    return datetime(int(s[0:4]), int(s[4:6]), int(s[6:8]), int(s[8:10]), int(s[10:12]), int(s[12:14]))


def strip_html(text: str) -> str:
    text = re.sub(r'<br\s*/?>', '\n', text or '', flags=re.IGNORECASE)
    return unescape(re.sub(r'<[^>]+>', '', text)).strip()


@dataclass(frozen=True)
class Program:
    """番組表の1放送。番組表サービスのキャッシュを皆で共有するので変更できない。"""
    station: str
    start: str
    end: str
    title: str                 # 置換設定の適用後
    pfm: str = ''
    desc: str = ''             # radiko の desc（HTML）
    info: str = ''             # radiko の info（HTML）
    url: str = ''
    img: str = ''
    genre: str = ''
    ts_ng: int = 0             # radiko の ts_in_ng。0 以外はタイムフリー不可の可能性
    raw_title: str = ''        # radiko の元タイトル

    @property
    def key(self) -> BroadcastKey:
        return (self.station, self.start, self.end)

    @property
    def duration(self) -> int:
        return int((parse_time(self.end) - parse_time(self.start)).total_seconds())

    def field(self, name: str) -> str:
        """条件木の評価に使うフィールド値。"""
        if name == 'title':
            return self.title
        if name == 'pfm':
            return self.pfm
        if name == 'desc':
            return strip_html(self.desc)
        if name == 'station':
            return self.station
        if name == 'weekday':
            return WEEKDAYS[parse_time(self.start).weekday()]
        if name == 'time':
            return f'{self.start[8:10]}:{self.start[10:12]}-{self.end[8:10]}:{self.end[10:12]}'
        raise KeyError(name)

    def to_dict(self) -> dict:
        d = asdict(self)
        d['duration'] = self.duration
        d['weekday'] = self.field('weekday')
        return d


# artist は放送ごとの出演者で決まるのでルールのテンプレート項目ではない
TEMPLATE_FIELDS = ('album', 'title', 'filename', 'storage_dir')


@dataclass
class Rule:
    """録音ルール。予約の由来。

    「この回だけ」の予約が持つ設定も同じ形（予約側の snapshot）で表す。
    """
    name: str
    condition: dict
    template: dict = field(default_factory=dict)       # album/title/filename/storage_dir（artist は出演者）
    series_key: str = ''                               # 連結判定用。空なら番組名から作る
    preferred_stations: list[str] = field(default_factory=list)
    priority: int = 0                                  # 複数ルールが一致したときの採用順（大きいほど優先）
    bundle_overlaps: bool = False                      # 時間が重なり同じ語に一致した放送を最長の1件に束ねる
    keep_range: dict | None = None                     # 残す範囲（分）{start, end}。None なら全部残す（cut.py）
    enabled: bool = True
    active_from: str = ''                              # これより前に始まる放送は予約しない（空なら制限なし）
    id: int | None = None
    created_at: str = ''
    updated_at: str = ''

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> 'Rule':
        known = set(cls.__dataclass_fields__)
        unknown = set(d) - known
        if unknown:
            raise ValueError(f'未知のルール項目: {sorted(unknown)}')
        return cls(**d)


RES_SCHEDULED = 'scheduled'
RES_RECORDING = 'recording'
RES_DONE = 'done'
RES_FAILED = 'failed'
RES_CANCELLED = 'cancelled'
# 予約生成で内容（由来・採用ルール）を更新してよい状態
RES_OPEN_STATES = (RES_SCHEDULED, RES_CANCELLED)


@dataclass
class Reservation:
    station: str
    start: str
    end: str
    state: str = RES_SCHEDULED
    rule_ids: list[int] = field(default_factory=list)  # 現行ルールへの参照（由来）
    snapshot: dict | None = None                       # 参照を切ったときのルールの写し（Rule.to_dict 形式）
    adopted_rule_id: int | None = None                 # 採用ルール。snapshot 採用なら None
    bundled: list[dict] = field(default_factory=list)  # 束ねた元の放送（station/start/end/title/reason/rule_id）
    title: str = ''
    pfm: str = ''
    img: str = ''
    attempts: int = 0
    next_attempt_at: str = ''
    last_error: str = ''
    id: int | None = None
    created_at: str = ''
    updated_at: str = ''

    @property
    def key(self) -> BroadcastKey:
        return (self.station, self.start, self.end)

    def to_dict(self) -> dict:
        return asdict(self)
