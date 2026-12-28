"""番組表サービスレイヤー。番組表の取得・保持・キャッシュを受け持つ。

ほかのレイヤー（予約生成、dry-run、検索、番組表表示）は番組表をここから読む。DB の programs 表を
直接読まない。

- 取得: radiko から局一覧と週間番組表を取り、局ごとに取得結果で置き換える（保持範囲を radiko に合わせる）。
- 保持: programs 表。条件判定のための索引列 n_<フィールド>（= normalize(フィールド値)）を一緒に持つ。
  索引列はフィールド値の決め方（置換設定 title_replace と正規化の規則）から作るので、それが変われば
  起動時に作り直す（meta の program_index に、作ったときの決め方の指紋を記録する）。
- キャッシュ: 番組（Program）はメモリに1組だけ持ち、番組表の版（meta の programs_version、
  書き込みのたびに上げる）が変わったときだけ読み直す。別プロセス（CLI の fetch）が書いても版で気付く。
- 参照: どの読み方も「SQL で放送の同一性 (局, 開始, 終了) を絞り、キャッシュの番組を返す」で同じ。
  条件木での絞り込み（candidates）は conditions.narrow_sql の上界で絞る。一致の判定（定義）は
  呼び出し側が conditions.evaluate で行う。
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Callable, Iterable

from . import conditions, text
from .config import Config
from .db import Database
from .models import BroadcastKey, Program
from .radiko_api import RadikoClient, apply_replace

logger = logging.getLogger(__name__)

# 索引列の作り方を変えたら上げる（既存の DB の索引列は起動時に作り直される）
INDEX_VERSION = 1
INDEX_FIELDS = conditions.FIELDS


def index_column(field: str) -> str:
    if field not in INDEX_FIELDS:
        raise conditions.ConditionError(f'unknown field: {field}')
    return f'n_{field}'


def index_values(p: Program) -> list[str]:
    """条件判定の索引列の値。conditions.match_text が比べる normalize(フィールド値) と同じもの。"""
    return [text.normalize(p.field(f)) for f in INDEX_FIELDS]


_COLUMNS = ('station', 'start', 'end', 'raw_title', 'pfm', 'desc', 'info', 'url', 'img', 'genre', 'ts_ng')


class ProgramStore:
    def __init__(self, cfg: Config, db: Database, client: RadikoClient | None = None):
        self.cfg = cfg
        self.db = db
        self.client = client or RadikoClient(timeout=cfg.fetch.timeout_seconds)
        self._version: str | None = None
        self._all: list[Program] = []
        self._by_key: dict[BroadcastKey, Program] = {}
        self.loads = 0   # キャッシュを読み直した回数（確認用）
        self.ensure_index()

    # ================= 取得 =================

    def refresh_stations(self) -> int:
        rows = self.client.station_list()
        self.db.upsert_stations(rows)
        return len(rows)

    def fetch_targets(self) -> list[str]:
        if self.cfg.fetch.stations == 'all':
            return [s['id'] for s in self.db.stations()]
        return list(self.cfg.fetch.stations)

    def fetch(self, stations: list[str] | None = None, sleep: Callable[[float], None] = time.sleep) -> dict:
        """局ごとに週間番組表を取得して置き換える（既定は設定の取得対象）。局ごとの失敗は他局を止めない。"""
        if not self.db.stations():
            try:
                self.refresh_stations()
            except Exception as e:  # noqa: BLE001 局一覧が取れなくても指定の局は取りに行く
                logger.error(f'局一覧の取得に失敗: {e}')
        if stations is None:
            stations = self.fetch_targets()
        errors: dict[str, str] = {}
        ok = 0
        for i, st in enumerate(stations):
            if i and self.cfg.fetch.request_interval_seconds:
                sleep(self.cfg.fetch.request_interval_seconds)
            try:
                progs = self.client.weekly(st, {})
            except Exception as e:  # noqa: BLE001 ネットワーク・XML 不正など、局単位で記録して続ける
                logger.error(f'[{st}] 番組表取得エラー: {e}')
                errors[st] = str(e)
                continue
            self.replace_station(st, progs)
            ok += 1
        return {'stations': len(stations), 'ok': ok, 'errors': errors}

    # ================= 保持 =================

    def _program(self, row) -> Program:
        return Program(station=row['station'], start=row['start'], end=row['end'],
                       title=apply_replace(row['raw_title'], self.cfg.title_replace), raw_title=row['raw_title'],
                       pfm=row['pfm'], desc=row['desc'], info=row['info'], url=row['url'], img=row['img'],
                       genre=row['genre'], ts_ng=row['ts_ng'])

    def _bump(self, c) -> None:
        c.execute("INSERT INTO meta (key, value) VALUES ('programs_version', '1')"
                  " ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)")

    def replace_station(self, station: str, programs: list[Program]) -> None:
        """局の番組表を取得結果で置き換える。"""
        rows = []
        for p in programs:
            row = {'station': p.station, 'start': p.start, 'end': p.end, 'raw_title': p.raw_title or p.title,
                   'pfm': p.pfm, 'desc': p.desc, 'info': p.info, 'url': p.url, 'img': p.img, 'genre': p.genre,
                   'ts_ng': p.ts_ng}
            rows.append([row[k] for k in _COLUMNS] + index_values(self._program(row)))
        cols = list(_COLUMNS) + [index_column(f) for f in INDEX_FIELDS]
        with self.db.tx() as c:
            c.execute('DELETE FROM programs WHERE station = ?', (station,))
            c.executemany(f'INSERT OR REPLACE INTO programs ({", ".join(cols)}) VALUES ({", ".join("?" * len(cols))})',
                          rows)
            self._bump(c)

    def index_fingerprint(self) -> str:
        """索引列の値を決めるもの（置換設定・正規化の規則・索引の作り方）の指紋。"""
        src = json.dumps({'version': INDEX_VERSION, 'fields': INDEX_FIELDS, 'symbols': text._SYMBOLS.pattern,
                          'title_replace': self.cfg.title_replace}, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(src.encode()).hexdigest()

    def ensure_index(self) -> bool:
        """索引列が今の決め方で作られていなければ作り直す。作り直したら True。"""
        fp = self.index_fingerprint()
        rows = self.db.q("SELECT value FROM meta WHERE key = 'program_index'")
        if rows and rows[0]['value'] == fp:
            return False
        sets = ', '.join(f'{index_column(f)} = ?' for f in INDEX_FIELDS)
        with self.db.tx() as c:
            progs = [self._program(r) for r in c.execute('SELECT * FROM programs').fetchall()]
            c.executemany(f'UPDATE programs SET {sets} WHERE station = ? AND start = ? AND end = ?',
                          [index_values(p) + list(p.key) for p in progs])
            c.execute("INSERT INTO meta (key, value) VALUES ('program_index', ?)"
                      " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (fp,))
            self._bump(c)
        logger.info(f'番組表の索引を作り直した（{len(progs)} 件）')
        return True

    # ================= キャッシュと参照 =================

    def _sync(self, c) -> None:
        """キャッシュを DB の版に合わせる（db.snapshot の中で呼ぶ）。"""
        rows = c.execute("SELECT value FROM meta WHERE key = 'programs_version'").fetchall()
        version = rows[0]['value'] if rows else '0'
        if version == self._version:
            return
        progs = [self._program(r) for r in c.execute(f'SELECT {", ".join(_COLUMNS)} FROM programs'
                                                     ' ORDER BY start, station').fetchall()]
        self._all = progs
        self._by_key = {p.key: p for p in progs}
        self._version = version
        self.loads += 1

    def select(self, where: str = '', params: Iterable = ()) -> list[Program]:
        """SQL（programs 表の WHERE 句）で絞った番組。開始・局の順。"""
        with self.db.snapshot() as c:
            self._sync(c)
            if not where:
                return list(self._all)
            keys = c.execute(f'SELECT station, start, end FROM programs {where} ORDER BY start, station',
                             tuple(params)).fetchall()
            return [self._by_key[tuple(k)] for k in keys]

    def all(self) -> list[Program]:
        return self.select()

    def get(self, key: BroadcastKey) -> Program | None:
        with self.db.snapshot() as c:
            self._sync(c)
            return self._by_key.get(tuple(key))

    def candidates(self, condition: dict, since: str = '') -> list[Program]:
        """条件木に一致しうる番組（開始が since 以降）。一致するものはすべて含む。判定は呼び出し側で行う。"""
        sql, params = conditions.narrow_sql(condition, index_column)
        return self.select(f'WHERE start >= ? AND ({sql})', [since, *params])

    def count(self) -> int:
        return self.db.q('SELECT COUNT(*) AS n FROM programs')[0]['n']
