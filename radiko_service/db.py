"""SQLite による状態保存。状態の正本はここだけ。"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator

from .models import Reservation, Rule, BroadcastKey
from .templates import without_artist

SCHEMA = """
CREATE TABLE IF NOT EXISTS stations (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    ascii_name TEXT NOT NULL DEFAULT '',
    region_id TEXT NOT NULL DEFAULT '',
    region_name TEXT NOT NULL DEFAULT '',
    area_id TEXT NOT NULL DEFAULT '',
    logo TEXT NOT NULL DEFAULT '',
    timefree INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS programs (
    station TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    raw_title TEXT NOT NULL,
    pfm TEXT NOT NULL DEFAULT '',
    desc TEXT NOT NULL DEFAULT '',
    info TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    img TEXT NOT NULL DEFAULT '',
    genre TEXT NOT NULL DEFAULT '',
    ts_ng INTEGER NOT NULL DEFAULT 0,
    -- 条件判定の索引列（normalize(フィールド値)）。作るのは programs.ProgramStore
    n_title TEXT NOT NULL DEFAULT '',
    n_pfm TEXT NOT NULL DEFAULT '',
    n_desc TEXT NOT NULL DEFAULT '',
    n_station TEXT NOT NULL DEFAULT '',
    n_weekday TEXT NOT NULL DEFAULT '',
    n_time TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (station, start, end)
);
CREATE INDEX IF NOT EXISTS programs_start ON programs(start);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    condition TEXT NOT NULL,
    template TEXT NOT NULL,
    series_key TEXT NOT NULL DEFAULT '',
    preferred_stations TEXT NOT NULL DEFAULT '[]',
    priority INTEGER NOT NULL DEFAULT 0,
    bundle_overlaps INTEGER NOT NULL DEFAULT 0,
    -- 残す範囲（JSON）。NULL なら全部残す。cut.py
    keep_range TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    active_from TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reservations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    state TEXT NOT NULL,
    snapshot TEXT,
    adopted_rule_id INTEGER,
    bundled TEXT NOT NULL DEFAULT '[]',
    title TEXT NOT NULL DEFAULT '',
    pfm TEXT NOT NULL DEFAULT '',
    img TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (station, start, end)
);
CREATE TABLE IF NOT EXISTS reservation_rules (
    reservation_id INTEGER NOT NULL REFERENCES reservations(id) ON DELETE CASCADE,
    rule_id INTEGER NOT NULL REFERENCES rules(id) ON DELETE CASCADE,
    PRIMARY KEY (reservation_id, rule_id)
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_ids TEXT NOT NULL,
    station TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    title TEXT NOT NULL,
    pfm TEXT NOT NULL DEFAULT '',
    genre TEXT NOT NULL DEFAULT '',
    rule_id INTEGER,
    rule_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    filepath TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    parts TEXT NOT NULL DEFAULT '[]',
    tags TEXT NOT NULL DEFAULT '{}',
    -- 内容による集約の記録（比較の根拠、残した / 集約した、移した先）。core.Service.dedupe
    dedupe TEXT NOT NULL DEFAULT '{}',
    -- 同じ放送（局・開始・終了）の1つ前の履歴（再録音したときの前回）。add_history が入れる
    previous_id INTEGER,
    -- 録音ファイルを削除した記録（at: 時刻、by: user / quarantine_days、path: 削除したファイル）。dedupe.Deduper.delete_file
    deleted TEXT NOT NULL DEFAULT '{}',
    -- 録音履歴の連結の記録（連結の結果: sources / 連結した元: into）。concat.Concatenator
    concat TEXT NOT NULL DEFAULT '{}',
    -- 残す範囲への切り出しの記録（範囲のない録音は空）。cut.Cutter
    cut TEXT NOT NULL DEFAULT '{}',
    finished_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS history_finished ON history(finished_at);
CREATE INDEX IF NOT EXISTS history_rule ON history(rule_id);
CREATE INDEX IF NOT EXISTS history_broadcast ON history(station, start, end);
CREATE TABLE IF NOT EXISTS health (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# 既存の DB に後から足した列（CREATE TABLE IF NOT EXISTS では足されないため）
ADDED_COLUMNS = (
    ('rules', 'bundle_overlaps', 'INTEGER NOT NULL DEFAULT 0'),
    ('rules', 'keep_range', 'TEXT'),
    ('reservations', 'bundled', "TEXT NOT NULL DEFAULT '[]'"),
    ('history', 'tags', "TEXT NOT NULL DEFAULT '{}'"),
    ('history', 'dedupe', "TEXT NOT NULL DEFAULT '{}'"),
    ('history', 'previous_id', 'INTEGER'),
    ('history', 'deleted', "TEXT NOT NULL DEFAULT '{}'"),
    ('history', 'concat', "TEXT NOT NULL DEFAULT '{}'"),
    ('history', 'cut', "TEXT NOT NULL DEFAULT '{}'"),
    *(('programs', f'n_{f}', "TEXT NOT NULL DEFAULT ''") for f in ('title', 'pfm', 'desc', 'station', 'weekday', 'time')),
)


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ':memory:':
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute('PRAGMA foreign_keys = ON')
        self._conn.execute('PRAGMA journal_mode = WAL')
        self._conn.executescript(SCHEMA)
        for table, column, decl in ADDED_COLUMNS:
            cols = {r['name'] for r in self._conn.execute(f'PRAGMA table_info({table})')}
            if column not in cols:
                self._conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {decl}')
        self._conn.execute('CREATE INDEX IF NOT EXISTS programs_n_station ON programs(n_station, start)')
        self._lock = threading.RLock()
        self._depth = 0
        self.drop_fixed_artist()
        self.move_dedupe_deleted()

    def move_dedupe_deleted(self) -> int:
        """以前の形式で集約の記録（dedupe.deleted_at / deleted_by）に残した削除を、録音ファイルの削除の記録（deleted）へ移す（起動時、冪等）。"""
        n = 0
        with self.tx() as c:
            for r in c.execute("SELECT id, dedupe FROM history WHERE dedupe LIKE '%\"deleted_at\"%'").fetchall():
                d = json.loads(r['dedupe'])
                if 'deleted_at' not in d:
                    continue
                deleted = {'at': d.pop('deleted_at'), 'by': d.pop('deleted_by', 'quarantine_days'),
                           'path': d.get('moved_to', '')}
                c.execute('UPDATE history SET dedupe = ?, deleted = ? WHERE id = ?',
                          (json.dumps(d, ensure_ascii=False), json.dumps(deleted, ensure_ascii=False), r['id']))
                n += 1
        return n

    def drop_fixed_artist(self) -> int:
        """以前の形式で固定の artist を持つルールと予約の写しから artist を外す（起動時、冪等）。

        artist は放送ごとの出演者で決まる。ほかの項目の {artist} は外した値に置き換えて保存先を変えない。
        """
        n = 0
        with self.tx() as c:
            for r in c.execute("SELECT id, template FROM rules").fetchall():
                t = json.loads(r['template'])
                if 'artist' in t:
                    c.execute('UPDATE rules SET template = ? WHERE id = ?',
                              (json.dumps(without_artist(t), ensure_ascii=False), r['id']))
                    n += 1
            for r in c.execute("SELECT id, snapshot FROM reservations WHERE snapshot IS NOT NULL").fetchall():
                snap = json.loads(r['snapshot'])
                if 'artist' in (snap.get('template') or {}):
                    snap['template'] = without_artist(snap['template'])
                    c.execute('UPDATE reservations SET snapshot = ? WHERE id = ?',
                              (json.dumps(snap, ensure_ascii=False), r['id']))
                    n += 1
        return n

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """書き込みはすべてこの中で行う（入れ子可）。"""
        with self._lock:
            if self._depth == 0:
                self._conn.execute('BEGIN IMMEDIATE')
            self._depth += 1
            try:
                yield self._conn
            except BaseException:
                self._depth -= 1
                if self._depth == 0:
                    self._conn.execute('ROLLBACK')
                raise
            self._depth -= 1
            if self._depth == 0:
                self._conn.execute('COMMIT')

    @contextmanager
    def snapshot(self) -> Iterator[sqlite3.Connection]:
        """読み取りを1つの版で揃える（WAL の読み取りトランザクション）。tx の中ならその tx を使う。"""
        with self._lock:
            if self._depth:
                yield self._conn
                return
            self._conn.execute('BEGIN')
            self._depth += 1
            try:
                yield self._conn
            finally:
                self._depth -= 1
                self._conn.execute('COMMIT')

    def q(self, sql: str, params: Iterable = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchall()

    def compact(self, min_free_ratio: float, blocked: str = '') -> dict:
        """空きページの割合が min_free_ratio を超えていれば VACUUM し、WAL を切り詰める。失敗しても例外は出さず error に残す。

        VACUUM は終わるまで読み書きを止める。blocked（今は止められない理由）があれば行わない。
        WAL の切り詰めは短いので、VACUUM をしないときも行う（VACUUM の後は、これでファイルが縮む）。
        """
        with self._lock:
            def pragma(name):
                return self._conn.execute(f'PRAGMA {name}').fetchone()[0]
            out: dict = {'vacuumed': False}
            try:
                pages, size = pragma('page_count'), pragma('page_size')
                out['free_ratio'] = round(pragma('freelist_count') / max(pages, 1), 3)
                out['bytes'] = [pages * size, pages * size]
                if out['free_ratio'] > min_free_ratio:
                    if blocked:
                        out['skipped'] = blocked
                    else:
                        self._conn.execute('VACUUM')
                        out['vacuumed'] = True
                        out['bytes'][1] = pragma('page_count') * size
            except sqlite3.Error as e:
                out['error'] = f'VACUUM: {e}'
            try:
                busy = self._conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]
                out['wal_truncated'] = not busy
            except sqlite3.Error as e:
                out['wal_truncated'] = False
                out['error'] = '、'.join(filter(None, [out.get('error'), f'wal_checkpoint: {e}']))
            return out

    # ---- stations ----
    def upsert_stations(self, rows: list[dict]) -> None:
        with self.tx() as c:
            for i, r in enumerate(rows):
                c.execute(
                    'INSERT INTO stations (id, name, ascii_name, region_id, region_name, area_id, logo, timefree, sort_order)'
                    ' VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,'
                    ' ascii_name=excluded.ascii_name, region_id=excluded.region_id, region_name=excluded.region_name,'
                    ' area_id=excluded.area_id, logo=excluded.logo, timefree=excluded.timefree, sort_order=excluded.sort_order',
                    (r['id'], r['name'], r.get('ascii_name', ''), r.get('region_id', ''), r.get('region_name', ''),
                     r.get('area_id', ''), r.get('logo', ''), int(r.get('timefree', 1)), i))

    def stations(self) -> list[dict]:
        return [dict(r) for r in self.q('SELECT * FROM stations ORDER BY sort_order, id')]

    # programs 表は programs.ProgramStore が読み書きする

    # ---- rules ----
    @staticmethod
    def _rule(row: sqlite3.Row) -> Rule:
        return Rule(
            id=row['id'], name=row['name'], condition=json.loads(row['condition']),
            template=json.loads(row['template']), series_key=row['series_key'],
            preferred_stations=json.loads(row['preferred_stations']), priority=row['priority'],
            bundle_overlaps=bool(row['bundle_overlaps']),
            keep_range=json.loads(row['keep_range']) if row['keep_range'] else None,
            enabled=bool(row['enabled']), active_from=row['active_from'],
            created_at=row['created_at'], updated_at=row['updated_at'])

    def rules(self) -> list[Rule]:
        return [self._rule(r) for r in self.q('SELECT * FROM rules ORDER BY id')]

    def rule(self, rule_id: int) -> Rule | None:
        rows = self.q('SELECT * FROM rules WHERE id = ?', (rule_id,))
        return self._rule(rows[0]) if rows else None

    def insert_rule(self, rule: Rule, now: str) -> int:
        with self.tx() as c:
            cur = c.execute(
                'INSERT INTO rules (name, condition, template, series_key, preferred_stations, priority, bundle_overlaps,'
                ' keep_range, enabled, active_from, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (rule.name, json.dumps(rule.condition, ensure_ascii=False), json.dumps(rule.template, ensure_ascii=False),
                 rule.series_key, json.dumps(rule.preferred_stations), rule.priority, int(rule.bundle_overlaps),
                 json.dumps(rule.keep_range) if rule.keep_range else None, int(rule.enabled),
                 rule.active_from, now, now))
            return int(cur.lastrowid)

    def update_rule(self, rule: Rule, now: str) -> None:
        with self.tx() as c:
            c.execute(
                'UPDATE rules SET name=?, condition=?, template=?, series_key=?, preferred_stations=?, priority=?,'
                ' bundle_overlaps=?, keep_range=?, enabled=?, active_from=?, updated_at=? WHERE id=?',
                (rule.name, json.dumps(rule.condition, ensure_ascii=False), json.dumps(rule.template, ensure_ascii=False),
                 rule.series_key, json.dumps(rule.preferred_stations), rule.priority, int(rule.bundle_overlaps),
                 json.dumps(rule.keep_range) if rule.keep_range else None, int(rule.enabled),
                 rule.active_from, now, rule.id))

    def delete_rule(self, rule_id: int) -> None:
        with self.tx() as c:
            c.execute('DELETE FROM rules WHERE id = ?', (rule_id,))

    # ---- reservations ----
    def _reservation(self, row: sqlite3.Row, links: dict[int, list[int]]) -> Reservation:
        return Reservation(
            id=row['id'], station=row['station'], start=row['start'], end=row['end'], state=row['state'],
            rule_ids=links.get(row['id'], []),
            snapshot=json.loads(row['snapshot']) if row['snapshot'] else None,
            adopted_rule_id=row['adopted_rule_id'], bundled=json.loads(row['bundled']), title=row['title'], pfm=row['pfm'], img=row['img'],
            attempts=row['attempts'], next_attempt_at=row['next_attempt_at'], last_error=row['last_error'],
            created_at=row['created_at'], updated_at=row['updated_at'])

    def reservations(self, where: str = '', params: Iterable = ()) -> list[Reservation]:
        with self._lock:
            rows = self.q(f'SELECT * FROM reservations {where} ORDER BY start, station', params)
            links: dict[int, list[int]] = {}
            for r in self.q('SELECT reservation_id, rule_id FROM reservation_rules ORDER BY rule_id'):
                links.setdefault(r['reservation_id'], []).append(r['rule_id'])
            return [self._reservation(r, links) for r in rows]

    def reservation(self, res_id: int) -> Reservation | None:
        found = self.reservations('WHERE id = ?', (res_id,))
        return found[0] if found else None

    def save_reservation(self, res: Reservation, now: str) -> int:
        """id があれば更新、なければ追加。由来ルールの参照も書き換える。"""
        snap = json.dumps(res.snapshot, ensure_ascii=False) if res.snapshot is not None else None
        bundled = json.dumps(res.bundled, ensure_ascii=False)
        with self.tx() as c:
            if res.id is None:
                cur = c.execute(
                    'INSERT INTO reservations (station, start, end, state, snapshot, adopted_rule_id, bundled, title, pfm,'
                    ' img, attempts, next_attempt_at, last_error, created_at, updated_at)'
                    ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (res.station, res.start, res.end, res.state, snap, res.adopted_rule_id, bundled, res.title, res.pfm, res.img,
                     res.attempts, res.next_attempt_at, res.last_error, now, now))
                res.id = int(cur.lastrowid)
                res.created_at = now
            else:
                c.execute(
                    'UPDATE reservations SET state=?, snapshot=?, adopted_rule_id=?, bundled=?, title=?, pfm=?, img=?,'
                    ' attempts=?, next_attempt_at=?, last_error=?, updated_at=? WHERE id=?',
                    (res.state, snap, res.adopted_rule_id, bundled, res.title, res.pfm, res.img, res.attempts,
                     res.next_attempt_at, res.last_error, now, res.id))
            c.execute('DELETE FROM reservation_rules WHERE reservation_id = ?', (res.id,))
            c.executemany('INSERT INTO reservation_rules (reservation_id, rule_id) VALUES (?, ?)',
                          [(res.id, rid) for rid in res.rule_ids])
            res.updated_at = now
            return res.id

    def delete_reservation(self, res_id: int) -> None:
        with self.tx() as c:
            c.execute('DELETE FROM reservations WHERE id = ?', (res_id,))

    def reservation_by_key(self, key: BroadcastKey) -> Reservation | None:
        found = self.reservations('WHERE station = ? AND start = ? AND end = ?', key)
        return found[0] if found else None

    # ---- history ----
    def add_history(self, h: dict, previous: bool = True) -> int:
        """previous: 同じ放送の1つ前の履歴を previous_id に入れる（録音の履歴。連結の結果は放送ごとの録音ではないので入れない）。"""
        with self.tx() as c:
            prev = c.execute('SELECT MAX(id) FROM history WHERE station = ? AND start = ? AND end = ?',
                             (h['station'], h['start'], h['end'])).fetchone()[0] if previous else None
            cur = c.execute(
                'INSERT INTO history (reservation_ids, station, start, end, title, pfm, genre, rule_id, rule_name, status,'
                ' reason, filepath, attempts, parts, tags, cut, previous_id, finished_at)'
                ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (json.dumps(h['reservation_ids']), h['station'], h['start'], h['end'], h['title'], h.get('pfm', ''),
                 h.get('genre', ''),
                 h.get('rule_id'), h.get('rule_name', ''), h['status'], h.get('reason', ''), h.get('filepath', ''),
                 h.get('attempts', 0), json.dumps(h.get('parts', []), ensure_ascii=False),
                 json.dumps(h.get('tags', {}), ensure_ascii=False),
                 json.dumps(h.get('cut', {}), ensure_ascii=False), prev, h['finished_at']))
            return int(cur.lastrowid)

    def history(self, limit: int = 100, offset: int = 0, status: str | None = None,
                rule_id: int | None = None) -> list[dict]:
        where, params = [], []
        if status:
            where.append('status = ?')
            params.append(status)
        if rule_id is not None:
            where.append('rule_id = ?')
            params.append(rule_id)
        # 一覧に出すのは、連結した元でも取り消した連結の結果でもない録音（concat.py）
        where.append("json_extract(concat, '$.into') IS NULL AND json_extract(concat, '$.undone_at') IS NULL")
        sql = 'SELECT * FROM history WHERE ' + ' AND '.join(where)
        sql += ' ORDER BY finished_at DESC, id DESC LIMIT ? OFFSET ?'
        return [self._history_row(r) for r in self.q(sql, [*params, limit, offset])]

    @staticmethod
    def _history_row(r) -> dict:
        d = dict(r)
        for k in ('reservation_ids', 'parts', 'tags', 'dedupe', 'deleted', 'concat', 'cut'):
            d[k] = json.loads(d[k])
        return d

    def history_where(self, where: str = '', params: Iterable = ()) -> list[dict]:
        return [self._history_row(r) for r in self.q(f'SELECT * FROM history {where} ORDER BY id', list(params))]

    def history_entry(self, history_id: int) -> dict | None:
        found = self.history_where('WHERE id = ?', (history_id,))
        return found[0] if found else None

    def latest_history_ids(self) -> dict[tuple[str, str, str], int]:
        """放送（局・開始・終了）ごとの最新の履歴 id。連結の結果は放送ごとの録音ではないので数えない。"""
        return {(r['station'], r['start'], r['end']): r['id']
                for r in self.q("SELECT station, start, end, MAX(id) AS id FROM history"
                                " WHERE json_extract(concat, '$.sources') IS NULL GROUP BY station, start, end")}

    def set_history_dedupe(self, history_id: int, dedupe: dict) -> None:
        with self.tx() as c:
            c.execute('UPDATE history SET dedupe = ? WHERE id = ?',
                      (json.dumps(dedupe, ensure_ascii=False), history_id))

    def set_history_concat(self, history_id: int, concat: dict) -> None:
        with self.tx() as c:
            c.execute('UPDATE history SET concat = ? WHERE id = ?',
                      (json.dumps(concat, ensure_ascii=False), history_id))

    def set_history_cut(self, history_id: int, cut: dict) -> None:
        with self.tx() as c:
            c.execute('UPDATE history SET cut = ? WHERE id = ?',
                      (json.dumps(cut, ensure_ascii=False), history_id))

    def set_history_deleted(self, history_id: int, deleted: dict) -> None:
        with self.tx() as c:
            c.execute('UPDATE history SET deleted = ? WHERE id = ?',
                      (json.dumps(deleted, ensure_ascii=False), history_id))

    def purge_history(self, before: str) -> int:
        with self.tx() as c:
            return c.execute('DELETE FROM history WHERE finished_at < ?', (before,)).rowcount

    def last_recorded(self) -> dict[int, str]:
        """ルールごとの最終録音（成功）日時。"""
        rows = self.q("SELECT rule_id, MAX(finished_at) AS t FROM history WHERE status = 'success'"
                      " AND rule_id IS NOT NULL GROUP BY rule_id")
        return {r['rule_id']: r['t'] for r in rows}

    # ---- 画面から変える設定（meta に JSON で保存） ----
    def setting(self, key: str):
        rows = self.q('SELECT value FROM meta WHERE key = ?', ('setting:' + key,))
        return json.loads(rows[0]['value']) if rows else None

    def set_setting(self, key: str, value) -> None:
        with self.tx() as c:
            if value is None:
                c.execute('DELETE FROM meta WHERE key = ?', ('setting:' + key,))
            else:
                c.execute('INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                          ('setting:' + key, json.dumps(value, ensure_ascii=False)))

    # ---- health ----
    def set_health(self, key: str, value) -> None:
        with self.tx() as c:
            c.execute('INSERT INTO health (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                      (key, json.dumps(value, ensure_ascii=False)))

    def health(self) -> dict:
        return {r['key']: json.loads(r['value']) for r in self.q('SELECT key, value FROM health')}
