"""コアサービス。Web UI と MCP はこのクラスを HTTP API 経由で使う。"""
from __future__ import annotations

import copy
import logging
import re
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from . import conditions, cut, planner, templates
from .concat import ConcatError, Concatenator, is_result
from .dedupe import DUPLICATE, MERGED, Deduper
from .config import Config
from .db import Database
from .models import (BroadcastKey, Program, Reservation, Rule, RES_CANCELLED, RES_DONE, RES_FAILED,
                     RES_OPEN_STATES, RES_RECORDING, RES_SCHEDULED, TIME_FMT, parse_time, strip_html)
from . import notifier as notify_mod
from .notifier import FAILURE, SUCCESS, Notifier
from .programs import ProgramStore
from .radiko_api import RadikoClient
from .text import normalize, series_key as make_series_key, split_performers, title_key as make_title_key
from .recorder import Recorder, RecordError

logger = logging.getLogger(__name__)


class NotFound(LookupError):
    pass


class Invalid(ValueError):
    pass


def key_dict(k: BroadcastKey) -> dict:
    return {'station': k[0], 'start': k[1], 'end': k[2]}


class Service:
    def __init__(self, cfg: Config, db: Database, client: RadikoClient | None = None,
                 clock: Callable[[], datetime] | None = None, notifier: Notifier | None = None):
        self.cfg = cfg
        self.db = db
        self.notifier = notifier or Notifier(cfg.notify)
        # 通知設定の初期値（service.yaml）。画面で保存した設定はこの上に重ねて cfg.notify に入れる
        self.notify_base = copy.deepcopy(cfg.notify)
        self._load_notify_settings()
        # 番組表（取得・保持・キャッシュ）はこのレイヤーに任せる。番組表はすべてここから読む
        self.store = ProgramStore(cfg, db, client)
        tz = ZoneInfo(cfg.timezone)
        self.clock = clock or (lambda: datetime.now(tz).replace(tzinfo=None))
        self.settings = planner.Settings(
            key_strip_regex=cfg.key_strip_regex,
            station_priority=self.station_priority,
            timefree_days=cfg.recording.timefree_days,
            deadline_margin_minutes=cfg.recording.deadline_margin_minutes,
            start_delay_minutes=cfg.recording.start_delay_minutes,
            multi_part_max_gap_minutes=cfg.recording.multi_part_max_gap_minutes,
        )
        # ルール変更と予約生成を直列にする
        self.lock = threading.RLock()
        # 実行中の番組表取得の開始時刻（定期と手動が重なれば複数）。このプロセスの状態なので DB には置かない
        self._fetching: list[str] = []
        self.deduper = Deduper(self)
        self.concatenator = Concatenator(self)
        self.cutter = cut.Cutter(self)

    def now(self) -> datetime:
        return self.clock()

    def now_str(self) -> str:
        return self.now().strftime(TIME_FMT)

    # ================= 番組表 =================

    @property
    def client(self) -> RadikoClient:
        return self.store.client

    def fetch_programs(self, stations: list[str] | None = None, sleep: Callable[[float], None] = time.sleep) -> dict:
        """番組表を取得して保存し、予約を作り直す。局ごとの失敗は他局を止めない。"""
        started = self.now_str()
        self._fetching.append(started)
        try:
            got = self.store.fetch(stations, sleep)
            ok, errors = got['ok'], got['errors']
            result = {'started_at': started, 'finished_at': self.now_str(), 'stations': got['stations'],
                      'ok': ok, 'errors': errors}
            self.db.set_health('fetch', result)
            if ok:
                self.db.set_health('fetch_last_success', result['finished_at'])
            self._notify_fetch_errors(errors)
            self.regenerate()
            return result
        finally:
            self._fetching.remove(started)

    def _notify_fetch_errors(self, errors: dict[str, str]) -> None:
        """取得エラーの局の顔ぶれが変わったときだけ通知する（毎回は送らない）。"""
        prev = self.db.health().get('fetch_error_notified', [])
        cur = sorted(errors)
        if cur and cur != prev:
            body = '\n'.join(f'[{st}] {msg}' for st, msg in sorted(errors.items()))
            self._notify(FAILURE, '番組表の取得エラー', body)
        if cur != prev:
            self.db.set_health('fetch_error_notified', cur)

    def fetch_due(self) -> bool:
        at = self._next_fetch_at(self.db.health())
        return at is None or at <= self.now()

    def _next_fetch_at(self, health: dict) -> datetime | None:
        """次に定期取得する時刻 = 前回の取得（成否を問わない）の終了 + 間隔。取得したことがなければ None（すぐ取得する）。"""
        last = (health.get('fetch') or {}).get('finished_at')
        return parse_time(last) + timedelta(minutes=self.cfg.fetch.interval_minutes) if last else None

    def _next_fetch(self, health: dict, now: datetime, sched_ok: bool, recording: bool) -> dict:
        """次回の番組表取得の予定（状態画面用）。定期取得の判定（fetch_due）と同じ時刻から決める。

        state: running=取得中（started_at から） / scheduled=at に取得する / due=予定を過ぎていて次の確認で取得する /
        waiting=録音中（録音と取得は同じスケジューラが順に行うので、録音が終わってから） / stopped=スケジューラが動いていない
        """
        at = self._next_fetch_at(health)
        running = min(self._fetching, default=None)
        if running:
            state = 'running'
        elif not sched_ok:
            state = 'stopped'
        elif at is not None and at > now:
            state = 'scheduled'
        else:
            state = 'waiting' if recording else 'due'
        return {'state': state, 'at': at.strftime(TIME_FMT) if at else None, 'started_at': running}

    def program(self, key: BroadcastKey) -> Program | None:
        return self.store.get(key)

    def guide(self, station: str, date: str) -> list[dict]:
        """番組表（局・日付）。radiko と同じく 5 時で日付を区切る。"""
        day = datetime.strptime(date, '%Y%m%d') + timedelta(hours=5)
        lo, hi = day.strftime(TIME_FMT), (day + timedelta(days=1)).strftime(TIME_FMT)
        progs = self.store.select('WHERE station = ? AND end > ? AND start < ?', (station, lo, hi))
        return self.program_dicts(progs)

    def search(self, query: str = '', fields: list[str] | None = None, stations: list[str] | None = None,
               condition: dict | None = None, limit: int = 200) -> list[dict]:
        """番組検索。query は fields（既定: 番組名・出演者）への部分一致。condition は条件木。"""
        if condition is not None:
            self._validate_condition(condition)
        fields = fields or ['title', 'pfm']
        now = self.now_str()
        # 検索の定義は「query がいずれかの fields に含まれる AND condition」。番組表サービスで候補を絞り、ここで判定する
        parts = ([{'or': [{'field': f, 'op': 'contains', 'value': query} for f in fields]}] if query else []) \
            + ([condition] if condition is not None else [])
        cond = {'and': parts} if parts else None
        window = self._window_start()
        cands = self.store.candidates(cond) if cond else self.store.all()
        out = [p for p in cands
               if p.end > window and (not stations or p.station in stations)
               and (cond is None or conditions.evaluate(cond, p.field))]
        out.sort(key=lambda p: (p.end <= now, p.start, p.station))
        return self.program_dicts(out[:limit])

    def _window_start(self) -> str:
        return (self.now() - timedelta(days=self.cfg.recording.timefree_days)).strftime(TIME_FMT)

    def program_dicts(self, progs: list[Program]) -> list[dict]:
        """API で返す番組。番組表の項目に recordable（今から録音できるか）と予約状態を付ける。

        番組を返す API（番組表・検索・番組の詳細・おすすめ）はすべてこれで作るので、項目は同じになる。
        """
        now = self.now()
        all_res = self.db.reservations()
        res = {r.key: r for r in all_res}
        # 束ねた元の放送 → 代わりに録る予約（取消・失敗確定は代わりにならないので除く）
        into = {(b['station'], b['start'], b['end']): r for r in all_res
                if r.state not in (RES_CANCELLED, RES_FAILED) for b in r.bundled}
        names = self._rule_names()
        out = []
        for p in progs:
            d = p.to_dict()
            r = res.get(p.key)
            d['recordable'] = self.settings.recordable(p.start, now)
            d['reservation'] = None if r is None else {
                'id': r.id, 'state': r.state, 'adopted_rule_id': r.adopted_rule_id,
                'adopted_rule_name': self._reservation_rule(r, names)['name'],
                'rule_ids': r.rule_ids, 'detached': r.snapshot is not None,
                'bundled': r.bundled}
            b = into.get(p.key) if r is None else None
            d['bundled_into'] = None if b is None else {
                'id': b.id, 'station': b.station, 'start': b.start, 'end': b.end, 'title': b.title, 'state': b.state}
            out.append(d)
        return out

    # ================= ルール名 =================
    # ルール名はルール（id）の表示名で、録音設定ではない。表示するときは常に id から今の名前を引く。
    # 写し（snapshot）で録る予約も、写しの元のルール（snapshot の id）が残っていればその今の名前を出す。
    # 元のルールがない（「この回だけ」や削除したルール）ときは写しに記録した名前を出す。

    def _rule_names(self) -> dict[int, str]:
        return {r.id: r.name for r in self.db.rules()}

    @staticmethod
    def _rule_ref(rule_id: int | None, recorded_name: str, names: dict[int, str]) -> dict:
        return {'id': rule_id, 'name': names.get(rule_id, recorded_name) if rule_id is not None else recorded_name}

    def _reservation_rule(self, r: Reservation, names: dict[int, str]) -> dict:
        """予約の採用ルール（id と表示名）。写しなら写しの元のルール。"""
        if r.snapshot is not None:
            return self._rule_ref(r.snapshot.get('id'), r.snapshot.get('name', ''), names)
        return self._rule_ref(r.adopted_rule_id, '', names)

    # ================= 予約生成 =================

    def matcher(self) -> planner.Matcher:
        """番組表サービスを番組表とするルールの一致と選択。1回の計算（予約生成・dry-run）ごとに作る。"""
        return planner.Matcher(self.store, self.now(), self.settings)

    def regenerate(self, rules: list[Rule] | None = None, keep: dict[BroadcastKey, dict] | None = None) -> dict:
        with self.lock:
            # 期限を過ぎた予約は生成より先に失敗として確定させる（黙って消さないため）
            self.expire()
            existing = self.db.reservations()
            entries = planner.plan(self.matcher(), rules if rules is not None else self.db.rules(), existing)
            save, delete = planner.apply(entries, existing, keep)
            now = self.now_str()
            with self.db.tx():
                for r in delete:
                    self.db.delete_reservation(r.id)
                for r in save:
                    self.db.save_reservation(r, now)
            self.db.set_health('regenerate', {'at': now, 'saved': len(save), 'deleted': len(delete),
                                              'reservations': len(entries)})
            return {'saved': len(save), 'deleted': len(delete)}

    # ================= ルール =================

    def _validate_condition(self, cond: dict) -> None:
        try:
            conditions.validate(cond)
        except conditions.ConditionError as e:
            raise Invalid(str(e)) from e

    def _validate_rule(self, rule: Rule) -> None:
        if not rule.name:
            raise Invalid('name が必要')
        self._validate_condition(rule.condition)
        try:
            templates.validate(rule.template)
        except ValueError as e:
            raise Invalid(str(e)) from e
        if rule.active_from:
            try:
                parse_time(rule.active_from)
            except ValueError as e:
                raise Invalid('active_from は YYYYMMDDHHMMSS') from e
        if not isinstance(rule.preferred_stations, list) or not all(isinstance(s, str) for s in rule.preferred_stations):
            raise Invalid('preferred_stations は局コードのリスト')
        if not isinstance(rule.priority, int) or isinstance(rule.priority, bool):
            raise Invalid('priority は整数')
        if not isinstance(rule.bundle_overlaps, bool):
            raise Invalid('bundle_overlaps は true / false')
        try:
            cut.validate_range(rule.keep_range)
        except ValueError as e:
            raise Invalid(str(e)) from e

    def rule_from_input(self, data: dict, base: Rule | None = None) -> Rule:
        data = {k: v for k, v in data.items() if k not in ('id', 'created_at', 'updated_at')}
        try:
            rule = replace(base, **data) if base else Rule.from_dict(data)
        except (TypeError, ValueError) as e:
            raise Invalid(str(e)) from e
        self._validate_rule(rule)
        return rule

    def list_rules(self) -> list[dict]:
        last = self.db.last_recorded()
        counts: dict[int, int] = {}
        nxt: dict[int, str] = {}
        for r in self.db.reservations('WHERE state = ?', (RES_SCHEDULED,)):
            if r.adopted_rule_id is not None:
                counts[r.adopted_rule_id] = counts.get(r.adopted_rule_id, 0) + 1
                nxt.setdefault(r.adopted_rule_id, r.start)
        out = []
        for rule in self.db.rules():
            d = rule.to_dict()
            d['description'] = conditions.describe(rule.condition)
            d['last_recorded_at'] = last.get(rule.id, '')
            d['upcoming_count'] = counts.get(rule.id, 0)
            d['next_start'] = nxt.get(rule.id, '')
            out.append(d)
        return out

    def get_rule(self, rule_id: int) -> Rule:
        rule = self.db.rule(rule_id)
        if rule is None:
            raise NotFound(f'rule {rule_id}')
        return rule

    def dry_run(self, rule: Rule | None, replace_id: int | None = None, remove: bool = False) -> dict:
        """ルールの追加・変更・削除を確定する前の結果。

        rule: 追加または変更後のルール（削除なら None）。replace_id: 変更・削除の対象。
        """
        with self.lock:
            current = self.db.rules()
            if replace_id is not None and not any(r.id == replace_id for r in current):
                raise NotFound(f'rule {replace_id}')
            if rule is not None:
                self._validate_rule(rule)
                rule = replace(rule, id=replace_id if replace_id is not None else self._next_rule_id(current))
            after_rules = [r for r in current if r.id != replace_id] + ([rule] if rule is not None and not remove else [])
            after_rules.sort(key=lambda r: r.id)
            existing_list = self.db.reservations()
            existing = {r.key: r for r in existing_list}
            # 変更前・変更後・一致一覧で同じ Matcher を使う（変わらないルールの一致は1回だけ求める）
            m = self.matcher()
            before = planner.plan(m, current, existing_list)
            after = planner.plan(m, after_rules, existing_list)
            rule_names = {r.id: r.name for r in after_rules} | {r.id: r.name for r in current}
            return {
                'rule': rule.to_dict() if rule is not None else None,
                'description': conditions.describe(rule.condition) if rule is not None else None,
                'matches': self._match_report(m, rule, after, existing, rule_names) if rule is not None else [],
                'impact': self._impact_dict(before, after, existing, rule_names),
                'duplicates': self._duplicates(after),
            }

    def _impact_dict(self, before: dict, after: dict, existing: dict, rule_names: dict) -> dict:
        """予約への影響範囲（変更前・変更後の予約の集合の差）。"""
        imp = planner.impact(before, after, existing)
        return {
            'added': [self._entry_brief(after[k], existing.get(k), rule_names) for k in imp.added],
            'removed': [self._entry_brief(before[k], existing.get(k), rule_names) for k in imp.removed],
            'adopted_changed': [
                {**self._entry_brief(after[k], existing.get(k), rule_names),
                 'adopted_before': {'id': b, 'name': rule_names.get(b)},
                 'adopted_after': {'id': a, 'name': rule_names.get(a)}}
                for k, b, a in imp.adopted_changed],
            # 同じ放送回で採用局だけが変わる予約（消える予約・増える予約には含めない）
            'station_changed': [
                {**self._entry_brief(after[ka], existing.get(ka), rule_names),
                 'station_before': kb[0], 'station_after': ka[0],
                 'before': self._entry_brief(before[kb], existing.get(kb), rule_names)}
                for kb, ka in imp.station_changed],
        }

    def _next_rule_id(self, rules: list[Rule]) -> int:
        rows = self.db.q("SELECT seq FROM sqlite_sequence WHERE name = 'rules'")
        return max([r.id for r in rules] + [rows[0]['seq'] if rows else 0]) + 1

    def _entry_brief(self, e: planner.Entry, res: Reservation | None, names: dict) -> dict:
        p = e.program
        return {**key_dict(e.key), 'title': p.title if p else (res.title if res else ''),
                'reservation_id': res.id if res else None,
                'adopted_rule': {'id': e.adopted_rule_id, 'name': e.adopted.name if e.adopted else None},
                'bundled': e.bundled}

    def _match_report(self, m: planner.Matcher, rule: Rule, after: dict, existing: dict, names: dict) -> list[dict]:
        """dry-run: このルールの一致一覧。保存先・連結・採用・局選択を添える。"""
        now = m.now
        selected = m.selection(rule)
        selected_keys = {x.program.key for x in selected}
        bundled_into = {b.key: (x.program, reason) for x in selected for b, reason in x.bundled}
        hits = m.hits(rule)
        groups = planner.group_items(planner.items_from_entries(after), self.settings)
        group_of = {it.key: g for g in groups for it in g}
        out = []
        for p in sorted(hits, key=lambda p: (p.start, p.station)):
            e = after.get(p.key)
            res = existing.get(p.key)
            d = {**key_dict(p.key), 'title': p.title, 'pfm': p.pfm, 'weekday': p.field('weekday'),
                 'past': p.end <= now.strftime(TIME_FMT), 'ts_ng': p.ts_ng,
                 'matched_by': [conditions.describe(l) for l in conditions.matched_leaves(rule.condition, p.field)],
                 'state': res.state if res else None}
            if p.key not in selected_keys:
                head, reason = bundled_into[p.key]
                # station_not_selected: 同じ放送回を別局で録る / bundled: 時間の重なる最長の放送に束ねた
                d['status'] = 'station_not_selected' if reason == planner.BUNDLE_SAME_EPISODE else 'bundled'
                d['bundled_into'] = {**key_dict(head.key), 'title': head.title}
                if e:   # ほかのルールや「この回だけ」で、この放送自体も予約される
                    d['reserved_by'] = {'id': e.adopted_rule_id, 'name': e.adopted.name if e.adopted else None}
                out.append(d)
                continue
            d['status'] = 'adopted' if e and e.adopted_rule_id == rule.id else 'other_rule_adopted'
            d['adopted_rule'] = {'id': e.adopted_rule_id, 'name': e.adopted.name} if e else None
            d['also_matched_by'] = [{'id': i, 'name': names.get(i)} for i in (e.rule_ids if e else []) if i != rule.id]
            d['bundled'] = e.bundled if e else []
            g = group_of.get(p.key)
            if g:
                tags = planner.render_group(g, self.settings)
                d['output'] = {**tags, 'path': f"{tags['storage_dir']}/{tags['filename']}"}
                d['keep_range'] = planner.group_cut(g)
                d['concat'] = [key_dict(it.key) | {'title': it.title} for it in g] if len(g) > 1 else None
                d['concat_head'] = g[0].key == p.key
            out.append(d)
        return out

    def _duplicates(self, entries: dict) -> list[dict]:
        """同じ放送回が複数局で予約されているもの（ルール間の競合）。"""
        by_ep: dict[tuple, list] = {}
        for e in entries.values():
            if e.program:
                by_ep.setdefault(planner.episode_key(e.program), []).append(e)
        return [{'title': es[0].program.title, 'start': es[0].key[1], 'end': es[0].key[2],
                 'stations': [{'station': e.key[0], 'adopted_rule': e.adopted.name} for e in es]}
                for es in by_ep.values() if len(es) > 1]

    def _keep_map(self, keep, rule_before: dict[int, Rule]) -> dict[BroadcastKey, dict]:
        """「予約は残すがルールは変える」: 残す予約と、予約側に記録する変更前ルール。"""
        if not keep:
            return {}
        out = {}
        for r in self.db.reservations('WHERE state = ?', (RES_SCHEDULED,)):
            if keep != 'all' and r.id not in set(keep):
                continue
            old = rule_before.get(r.adopted_rule_id) if r.snapshot is None else None
            out[r.key] = old.to_dict() if old else r.snapshot
        return {k: v for k, v in out.items() if v is not None}

    def add_rule(self, rule: Rule) -> dict:
        """ルールを追加する。まったく同じ内容のルールがすでにあれば増やさず、それを返す（二重の追加で同じルールを2つ作らない）。"""
        with self.lock:
            self._validate_rule(rule)
            same = next((r for r in self.db.rules() if replace(
                r, id=rule.id, created_at=rule.created_at, updated_at=rule.updated_at) == rule), None)
            if same is not None:
                return same.to_dict()
            rule_id = self.db.insert_rule(rule, self.now_str())
            self.regenerate()
            return self.db.rule(rule_id).to_dict()

    def update_rule(self, rule_id: int, rule: Rule, keep=None) -> dict:
        """keep: 由来がなくなる予約のうち残すもの（'all' または予約 id のリスト）。"""
        with self.lock:
            old = self.get_rule(rule_id)
            rule = replace(rule, id=rule_id)
            self._validate_rule(rule)
            keep_map = self._keep_map(keep, {rule_id: old})
            self.db.update_rule(rule, self.now_str())
            self.regenerate(keep=keep_map)
            return self.db.rule(rule_id).to_dict()

    def remove_rule(self, rule_id: int, keep=None) -> dict:
        with self.lock:
            old = self.get_rule(rule_id)
            keep_map = self._keep_map(keep, {rule_id: old})
            self.db.delete_rule(rule_id)
            result = self.regenerate(keep=keep_map)
            return {'removed': rule_id, **result}

    def propose_rule(self, key: BroadcastKey) -> dict:
        """番組から「毎回」ルールの下書きを作る（UI と MCP の出発点。確定前に dry-run する）。"""
        p = self.program(key)
        if p is None:
            raise NotFound('番組表にない放送')
        base = make_title_key(p.title, self.cfg.key_strip_regex).strip() or p.title
        rule = Rule(
            name=base,
            condition={'and': [
                {'field': 'station', 'op': 'exact', 'value': p.station},
                {'field': 'title', 'op': 'prefix', 'value': base},
                {'field': 'weekday', 'op': 'exact', 'value': p.field('weekday')},
            ]},
            template={'album': base, 'title': '%Y-%m-%d',
                      'filename': f'{base}_%Y%m%d', 'storage_dir': '{album}/%Y'},
            series_key=base, priority=10, active_from=self.now_str())
        return rule.to_dict()

    # ================= レコメンド =================

    def recommendations(self, limit: int = 30) -> list[dict]:
        """録音履歴から、まだ予約していない放送回を根拠つきで提案する。

        - performer: よく録る出演者（2回以上）が出る番組。特番らしい名前なら special とする
        - genre_new: よく録るジャンルで、番組名・説明に「新番組」とある番組
        同じ番組（連結キーが同じ）を録ったことがあるものは、録り逃しではなく別枠の再放送などとみなして除く。
        提案の単位は同一放送回（planner.same_broadcast: 放送時間が重なり、番組名が表記差を除いて同じか、片方が片方の
        先頭部分で出演者が共通。局・開始・終了は問わない）。予約済みの除外と束ねは、どちらもこの判定で行う。
        - 予約済み（取消以外。束ねた元を含む）の放送と同一放送回なら出さない。
        - 残りを1件に束ね（planner.bundle_broadcasts）、代表局を出す。代表局は予約の局選択と同じ順位
          （設定の station_priority → 局コード）。ほかの局・枠は other_stations に出す。代表と同一放送回のものだけを
          束ねるので、代表を予約すると束ねたものはすべて予約済みになる。
        - 時間の重ならない時差ネットは別の放送として出す。
        内容による集約で重複とした録音は、同じ録音を2回数えないよう根拠から除く。
        除外ワード（recommend_exclude_words）と表記差を除いて同じ語は、出演者・ジャンルとして数えない。
        """
        hist = [h for h in self.db.history(limit=100000, status='success')
                if h['dedupe'].get('state') not in (MERGED, DUPLICATE)]
        if not hist:
            return []
        excluded = {normalize(w) for w in self.recommend_exclude_words}
        perf: dict[str, list[dict]] = {}
        genres: dict[str, list[dict]] = {}
        recorded_series = set()
        for h in hist:
            recorded_series.add(make_series_key(h['title'], self.cfg.key_strip_regex))
            for name in split_performers(h['pfm']):
                if normalize(name) not in excluded:
                    perf.setdefault(name, []).append(h)
            for g in [x.strip() for x in (h.get('genre') or '').split('/') if x.strip()]:
                if normalize(g) not in excluded:
                    genres.setdefault(g, []).append(h)
        frequent = {k: v for k, v in perf.items() if len(v) >= 2}
        top_genres = {k: v for k, v in sorted(genres.items(), key=lambda kv: -len(kv[1]))[:3] if len(v) >= 2}
        # 予約済みの放送（予約した放送と、その予約が代わりに録る束ねた元）。
        # 束ねた元は出演者を持たないので番組表から引く（番組表になければ出演者なしとして扱う）
        reserved: list[tuple] = []
        for r in self.db.reservations():
            if r.state == RES_CANCELLED:
                continue
            reserved.append(planner.broadcast_of(r.title, r.start, r.end, r.pfm))
            for b in r.bundled:
                bp = self.store.get((b['station'], b['start'], b['end']))
                reserved.append(planner.broadcast_of(b['title'], b['start'], b['end'], bp.pfm if bp else ''))

        now = self.now_str()

        def evidence(rows):
            seen, ev = set(), []
            for h in rows:
                if h['title'] in seen:
                    continue
                seen.add(h['title'])
                ev.append({'history_id': h['id'], 'title': h['title'], 'start': h['start'], 'station': h['station']})
            return ev[:5]

        def suggest(p: Program) -> dict | None:
            hits = [name for name in frequent if conditions.match_text('contains', name, p.pfm)]
            if hits:
                name = max(hits, key=lambda n: len(frequent[n]))
                special = re.search(r'特番|特別番組|スペシャル|SP\b|SP$', p.title, re.IGNORECASE) is not None
                return {'kind': 'special' if special else 'performer',
                        'reason': f'出演者「{name}」を{len(frequent[name])}回録音している' + ('（特番）' if special else ''),
                        'evidence': evidence(frequent[name])}
            pg = [g for g in (x.strip() for x in p.genre.split('/')) if g in top_genres]
            if pg and ('新番組' in p.title or '新番組' in strip_html(p.desc)):
                return {'kind': 'genre_new', 'reason': f'よく録るジャンル「{pg[0]}」の新番組',
                        'evidence': evidence(top_genres[pg[0]])}
            return None

        episodes: dict[tuple, list[Program]] = {}
        for p in self.store.select('WHERE start > ?', (now,)):
            episodes.setdefault(planner.episode_key(p), []).append(p)
        out = []
        free = [ps for ps in episodes.values() if not planner.any_same_broadcast(planner.broadcasts(ps), reserved)]
        for progs in planner.bundle_broadcasts(free, self.settings.station_priority):
            if any(make_series_key(p.title, self.cfg.key_strip_regex) in recorded_series for p in progs):
                continue
            # 根拠は代表局の放送から。代表局で出なければ（出演者欄の差など）ほかの局の放送から
            found = next(((p, s) for p in progs if (s := suggest(p)) is not None), None)
            if found is None:
                continue
            out.append((found[1], progs))
        order = {'special': 0, 'performer': 1, 'genre_new': 2}
        out = sorted(out, key=lambda x: (order[x[0]['kind']], x[1][0].start))[:limit]
        dicts = {(d['station'], d['start'], d['end']): d for d in self.program_dicts([p for _, ps in out for p in ps])}
        # ほかの局・枠は放送の指定（局・開始・終了）と recordable だけを返す
        return [{**found, 'program': dicts[ps[0].key],
                 'other_stations': [{k: dicts[p.key][k] for k in ('station', 'start', 'end', 'recordable')}
                                    for p in ps[1:]]} for found, ps in out]

    # ================= 予約 =================

    def reserve_once(self, key: BroadcastKey, template: dict | None = None, name: str | None = None) -> dict:
        """「この回だけ」。ルールの写しを予約側に持つ予約を作る。"""
        with self.lock:
            p = self.program(key)
            if p is None:
                raise NotFound('番組表にない放送')
            if not self.settings.recordable(p.start, self.now()):
                raise Invalid('タイムフリーの期限を過ぎている')
            res = self.db.reservation_by_key(key)
            if res is not None and res.state != RES_CANCELLED:
                return self.reservation_dict(res)
            snap = Rule(name=name or f'この回だけ: {p.title}',
                        condition={'and': [{'field': 'station', 'op': 'exact', 'value': p.station},
                                           {'field': 'title', 'op': 'exact', 'value': p.title}]},
                        template=self.once_template(template))
            self._validate_rule(snap)
            if res is None:
                res = Reservation(station=p.station, start=p.start, end=p.end, title=p.title, pfm=p.pfm, img=p.img)
            # 写しは常に持たせ、参照に戻すかは予約生成の定義に任せる（由来のルールが選べばそのルールの参照に戻り、
            # 選ばなければ写しの予約として残る。予約し直した放送が予約生成で消えることはない）
            res.state = RES_SCHEDULED
            res.snapshot = snap.to_dict()
            self.db.save_reservation(res, self.now_str())
            self.regenerate()
            return self.reservation_dict(self.db.reservation_by_key(key))

    # 「この回だけ」の保存先とタグ。設定（画面で保存し再起動後も保持）を写しのテンプレートの元にする。
    # 予約時に写しへ書き込むので、設定を変えても既に予約した回は変わらない（写しは予約側の記録）。
    def once_template(self, template: dict | None = None) -> dict:
        """「この回だけ」予約の写しに使うテンプレート。設定に、呼び出しで指定した項目を重ねる（空の項目は使わない）。"""
        saved = self.db.setting('once_template') or {}
        return {k: v for k, v in {**saved, **(template or {})}.items() if v not in (None, '')}

    def once_template_settings(self) -> dict:
        """「この回だけ」の保存先とタグの設定。defaults は省略した項目に使う既定値。example は設定で録ったときの例。"""
        saved = self.db.setting('once_template') or {}
        return {'template': saved, 'defaults': dict(templates.DEFAULT_TEMPLATE), 'saved': bool(saved),
                'example': self.once_template_example(saved)}

    def once_template_example(self, template: dict | None = None) -> dict:
        """テンプレートで録ったときの保存先とタグの例（固定の例の放送で評価する）。"""
        t = self._normalize_once_template(template)
        title = 'オードリーのオールナイトニッポン'
        return {'program': {'station': 'LFR', 'start': '20260106010000', 'title': title, 'pfm': 'オードリー'},
                **templates.render(t, datetime(2026, 1, 6, 1, 0), pfm='オードリー', radiko_title=title,
                                   title_key=make_title_key(title, self.cfg.key_strip_regex), station='LFR')}

    @staticmethod
    def _normalize_once_template(data: dict | None) -> dict:
        if data is not None and not isinstance(data, dict):
            raise Invalid('テンプレートは項目名と値の組')
        t = {k: (v.strip() if isinstance(v, str) else v) for k, v in (data or {}).items()}
        t = {k: v for k, v in t.items() if v not in (None, '')}
        try:
            templates.validate(t)
        except ValueError as e:
            raise Invalid(str(e)) from e
        return t

    def update_once_template(self, data: dict) -> dict:
        """「この回だけ」の保存先とタグを保存する（空の項目は既定値）。再起動後も保持する。"""
        t = self._normalize_once_template(data)
        with self.lock:
            self.db.set_setting('once_template', t or None)
        return self.once_template_settings()

    def reset_once_template(self) -> dict:
        with self.lock:
            self.db.set_setting('once_template', None)
        return self.once_template_settings()

    def cancel(self, res_id: int) -> dict:
        with self.lock:
            r = self.db.reservation(res_id)
            if r is None:
                raise NotFound(f'reservation {res_id}')
            if r.state != RES_SCHEDULED:
                raise Invalid(f'取り消せるのは予約中のみ（現在: {r.state}）')
            r.state = RES_CANCELLED
            self.db.save_reservation(r, self.now_str())
            return self.reservation_dict(r)

    def restore(self, res_id: int) -> dict:
        with self.lock:
            r = self.db.reservation(res_id)
            if r is None:
                raise NotFound(f'reservation {res_id}')
            if r.state != RES_CANCELLED:
                raise Invalid('取り消した予約のみ戻せる')
            r.state = RES_SCHEDULED
            self.db.save_reservation(r, self.now_str())
            return self.reservation_dict(r)

    def reservation_dict(self, r: Reservation, names: dict[int, str] | None = None) -> dict:
        d = r.to_dict()
        d['adopted_rule_name'] = self._reservation_rule(r, self._rule_names() if names is None else names)['name']
        d['detached'] = r.snapshot is not None
        d['record_at'] = self.settings.record_at(r.end).strftime(TIME_FMT)
        d['deadline'] = self.settings.deadline(r.start).strftime(TIME_FMT)
        return d

    def jobs(self, states=(RES_SCHEDULED,)) -> list[dict]:
        """録音ジョブ（連結まとまり）。予約は放送ごと、ジョブはファイルごと。

        連結まとまりは同じ状態の予約どうしで作る（予約中の枠と取消の枠は連結しない）。予約中のまとまりが
        録音するファイルで、ほかの状態のまとまりも同じ定義で作るので、表示と録音が一致する。開始順。
        """
        rules = {r.id: r for r in self.db.rules()}
        out = []
        for st in dict.fromkeys(states):
            res = self.db.reservations('WHERE state = ?', (st,))
            by_key = {r.key: r for r in res}
            for g in planner.group_items(planner.items_from_reservations(res, rules), self.settings):
                parts = [by_key[it.key] for it in g]
                out.append({'parts': parts, 'rule': g[0].rule, 'tags': planner.render_group(g, self.settings),
                            'keep_range': planner.group_cut(g),
                            'record_at': self.settings.record_at(parts[-1].end),
                            'deadline': self.settings.deadline(parts[0].start)})
        out.sort(key=lambda j: (j['parts'][0].start, j['parts'][0].station))
        return out

    def upcoming(self, days: int | None = None, include_cancelled: bool = False) -> list[dict]:
        """予約予定（録音ジョブの単位）。まとまりの枠はすべて同じ状態（jobs）なので、表示する状態と
        「取り消す / 戻す」の対象が録音と一致する。"""
        states = (RES_SCHEDULED, RES_RECORDING, RES_CANCELLED) if include_cancelled else (RES_SCHEDULED, RES_RECORDING)
        limit = (self.now() + timedelta(days=days)).strftime(TIME_FMT) if days else None
        names = self._rule_names()
        out = []
        for j in self.jobs(states):
            first = j['parts'][0]
            if limit and first.start > limit:
                continue
            out.append({
                **key_dict((first.station, first.start, j['parts'][-1].end)),
                'title': first.title, 'pfm': first.pfm,
                'state': first.state,
                'rule': self._rule_ref(j['rule'].id, j['rule'].name, names),
                'detached': first.snapshot is not None,
                'output': {**j['tags'], 'path': f"{j['tags']['storage_dir']}/{j['tags']['filename']}"},
                'keep_range': j['keep_range'],
                'record_at': j['record_at'].strftime(TIME_FMT),
                'deadline': j['deadline'].strftime(TIME_FMT),
                'attempts': first.attempts, 'last_error': first.last_error, 'next_attempt_at': first.next_attempt_at,
                'parts': [self.reservation_dict(p, names) for p in j['parts']],
                # 束ねた元（この録音1件で代わりに録る放送）。枠ごとの bundled をまとめたもの
                'bundled': [b for p in j['parts'] for b in p.bundled],
            })
        return out

    # ================= 録音実行 =================

    def recorder(self) -> Recorder:
        c = self.cfg
        return Recorder(c.rec_radiko_ts_sh, c.tmp_dir, c.storage_dir, c.radiko_email, c.radiko_pw,
                        c.recording.timeout_minutes, c.fetch.timeout_seconds)

    def recover(self) -> int:
        """起動時: 録音中のまま止まった予約を予約中に戻す（再試行される）。録音後の切り出しの前に止まったものは切り出す。"""
        with self.lock:
            stuck = self.db.reservations('WHERE state = ?', (RES_RECORDING,))
            for r in stuck:
                r.state = RES_SCHEDULED
                r.last_error = r.last_error or 'サービス停止で録音が中断された'
                self.db.save_reservation(r, self.now_str())
        for hid in self.cutter.pending():
            self.cutter.run(hid)
        return len(stuck)

    def expire(self) -> int:
        """聴取期限（再試行の締め切り）を過ぎた予約を失敗として確定する。"""
        with self.lock:
            now = self.now()
            n = 0
            for job in self.jobs():
                if job['deadline'] <= now:
                    reason = job['parts'][0].last_error or '録音されないまま聴取期限を過ぎた'
                    self._fail(job, f'期限切れ: {reason}')
                    n += 1
            return n

    def due_jobs(self) -> list[dict]:
        now = self.now()
        now_s = now.strftime(TIME_FMT)
        return [j for j in self.jobs()
                if j['record_at'] <= now < j['deadline']
                and all(p.next_attempt_at <= now_s for p in j['parts'])]

    def run_due(self, recorder: Recorder | None = None) -> list[dict]:
        """実行時刻を過ぎたジョブを順に録音する。"""
        recorder = recorder or self.recorder()
        self.expire()
        results = []
        for job in self.due_jobs():
            results.append(self.run_job(job, recorder))
        return results

    def run_job(self, job: dict, recorder: Recorder) -> dict:
        parts: list[Reservation] = job['parts']
        with self.lock:
            fresh = [self.db.reservation(p.id) for p in parts]
            if any(f is None or f.state != RES_SCHEDULED for f in fresh):
                return {'status': 'skipped'}
            for p in fresh:
                p.state = RES_RECORDING
                p.attempts += 1
                self.db.save_reservation(p, self.now_str())
            parts = fresh
        job = {**job, 'parts': parts}
        try:
            path = recorder.record(parts, job['tags'], parts[0].img)
        except RecordError as e:
            return self._attempt_failed(job, str(e))
        except Exception as e:  # noqa: BLE001 想定外でも予約を録音中のまま放置しない
            logger.exception('録音で想定外のエラー')
            return self._attempt_failed(job, f'想定外のエラー: {e}')
        h = self._succeeded(job, path)
        h['dedupe'] = self.dedupe(h['id'])
        return h

    # ================= 内容による集約 =================

    def dedupe(self, history_id: int) -> dict | None:
        """録音後の内容による集約（dedupe.py）。集約の失敗は録音の成功を変えない。"""
        try:
            return self.deduper.run(history_id)
        except Exception as e:  # noqa: BLE001
            logger.exception('内容による集約で想定外のエラー')
            h = self.db.history_entry(history_id)
            if h is not None:
                self.db.set_history_dedupe(history_id, {**h['dedupe'], 'checked_at': self.now_str(),
                                                        'error': f'想定外のエラー: {e}'})
            return None

    def dedupe_unchecked(self) -> list[dict]:
        """まだ比べていない録音を比べる（既存の録音に後から適用する）。"""
        out = []
        for hid in self.deduper.unchecked():
            out.append({'history_id': hid, 'dedupe': self.dedupe(hid)})
        return out

    def restore_duplicate(self, history_id: int) -> dict:
        try:
            return self.deduper.restore(history_id)
        except LookupError as e:
            raise NotFound(str(e)) from e
        except ValueError as e:
            raise Invalid(str(e)) from e

    def delete_file(self, history_id: int) -> dict:
        """録音履歴の録音ファイルを削除する（dedupe.Deduper.delete_file）。履歴は残り、削除したことを記録する。

        重複として移した録音なら移した先のファイル（保存期間を待たずに消す）。以後は集約を取り消せない。
        """
        try:
            return self.deduper.delete_file(history_id)
        except LookupError as e:
            raise NotFound(str(e)) from e
        except ValueError as e:
            raise Invalid(str(e)) from e

    def audio_file(self, history_id: int) -> Path:
        """録音履歴の録音ファイル（重複として移したものは移した先。dedupe.Deduper.current_file）。"""
        h = self.db.history_entry(history_id)
        if h is None:
            raise NotFound(f'history {history_id}')
        path, why = self.deduper.current_file(h)
        if not path:
            raise Invalid(why)
        return Path(path)

    def merge_history(self, ids: list[int], keep: int | None = None) -> dict:
        """録音履歴から選んだ録音を同じ内容として手動で集約する（dedupe.Deduper.merge_manual）。"""
        try:
            return self.deduper.merge_manual(ids, keep)
        except LookupError as e:
            raise NotFound(str(e)) from e
        except ValueError as e:
            raise Invalid(str(e)) from e

    # ================= 連結（concat.py。集約とは別の操作） =================

    def _concat_call(self, f, *a):
        try:
            return f(*a)
        except LookupError as e:
            raise NotFound(str(e)) from e
        except (ValueError, ConcatError) as e:
            raise Invalid(str(e)) from e

    def concat_plan(self, ids: list[int]) -> dict:
        """選んだ録音を連結したときの順序・保存先・方法（確認ダイアログ用。何も変えない）。"""
        return self._concat_call(self.concatenator.plan, ids)

    def concat_history(self, ids: list[int]) -> dict:
        """選んだ録音を開始時刻順に連結する。元のファイルは重複置き場へ移す。結果の履歴を返す。"""
        return self._concat_call(self.concatenator.join, ids)

    def undo_concat(self, history_id: int) -> dict:
        """連結を取り消す（元のファイルを元の場所に戻し、連結したファイルを消す）。"""
        return self._concat_call(self.concatenator.undo, history_id)

    # ================= 切り出し（cut.py。ルールの残す範囲・トリム） =================

    def undo_cut(self, history_id: int) -> dict:
        """切り出しを元に戻す（切り出し前の元のファイルを元の場所に戻し、切り出したファイルを消す）。"""
        return self._cut_call(self.cutter.undo, history_id)

    def trim_state(self, history_id: int) -> dict:
        """トリム画面の初期値（基準のファイルの長さと今の範囲）。"""
        return self._cut_call(self.cutter.trim_state, history_id)

    def trim(self, history_id: int, start: float, end: float, base: str | None = None) -> dict:
        """録音を start〜end 秒に切り出す・切り出し直す。元のファイルは重複置き場に残る。"""
        return self._cut_call(self.cutter.trim, history_id, start, end, base)

    def original_file(self, history_id: int) -> Path:
        """切り出した録音のオリジナル（重複置き場の、切り出し前の元のファイル）。"""
        h = self.db.history_entry(history_id)
        if h is None:
            raise NotFound(f'history {history_id}')
        path, why = self.cutter.original(h)
        if not path:
            raise Invalid(why)
        return Path(path)

    @staticmethod
    def _cut_call(f, *a):
        try:
            return f(*a)
        except LookupError as e:
            raise NotFound(str(e)) from e
        except (ValueError, cut.CutError) as e:
            raise Invalid(str(e)) from e

    # ================= 再録音 =================
    # 録音履歴の放送をもう一度録音する。予約（放送ごと）を予約中に戻すだけで、録音・再試行・締め切り・
    # 履歴・集約は通常の予約と同じ。由来は「この回だけ」と同じく写しで持たせ、予約生成で一致するルールが
    # あれば参照に戻る。前の録音（ファイル・履歴）はそのまま残す（保存先は上書きしない）。

    def _rerecord_state(self, h: dict, latest: dict, now: datetime) -> dict:
        deadline = self.settings.deadline(h['start'])
        out = {'available': False, 'pending': False, 'reason': '', 'deadline': deadline.strftime(TIME_FMT)}
        if is_result(h):
            # 再録音は放送ごと。連結の結果は放送ごとの録音ではない
            out['reason'] = '連結した録音は再録音できない（連結を取り消せば元の録音から再録音できる）'
            return out
        newer = latest.get((h['station'], h['start'], h['end']))
        if newer is not None and newer != h['id']:
            out['reason'] = f'この放送は後で録音し直した（履歴 #{newer}）'
            return out
        parts = h['parts'] or [h]
        open_ = [r for r in (self.db.reservation_by_key((p['station'], p['start'], p['end'])) for p in parts)
                 if r is not None and r.state in (RES_SCHEDULED, RES_RECORDING)]
        if open_:
            out['pending'] = True
            out['reason'] = '再録音を予約済み'
            out['record_at'] = max(self.settings.record_at(r.end).strftime(TIME_FMT) for r in open_)
            out['next_attempt_at'] = max(r.next_attempt_at for r in open_)
            return out
        if not self.settings.recordable(h['start'], now):
            out['reason'] = 'タイムフリーの聴取期限を過ぎた'
            return out
        out['available'] = True
        return out

    def rerecord(self, history_id: int) -> dict:
        """録音履歴 history_id の放送（連結した枠すべて）を再録音の予約にする。"""
        with self.lock:
            h = self.db.history_entry(history_id)
            if h is None:
                raise NotFound(f'history {history_id}')
            st = self._rerecord_state(h, self.db.latest_history_ids(), self.now())
            if not st['available']:
                raise Invalid(f'再録音できない: {st["reason"]}')
            # 写し: 前回と同じ保存先・タグ・残す範囲（記録した値をそのまま使う。% は strftime で解釈されないようにする）
            t = h.get('tags') or {}
            lit = lambda v: (v or '').replace('%', '%%')  # noqa: E731
            template = {k: lit(t.get(k)) for k in ('album', 'title', 'storage_dir') if t.get(k)}
            if t.get('filename'):
                template['filename'] = lit(t['filename'].removesuffix('.m4a'))
            snap = Rule(name=f'再録音: {h["rule_name"] or h["title"]}',
                        condition={'and': [{'field': 'station', 'op': 'exact', 'value': h['station']},
                                           {'field': 'title', 'op': 'exact', 'value': h['title']}]},
                        template=template, series_key=h['title'], keep_range=h['cut'].get('range'))
            self._validate_rule(snap)
            now = self.now_str()
            parts = h['parts'] or [{'station': h['station'], 'start': h['start'], 'end': h['end'], 'title': h['title']}]
            for part in parts:
                key = (part['station'], part['start'], part['end'])
                res = self.db.reservation_by_key(key)
                if res is None:
                    p = self.program(key)
                    res = Reservation(station=key[0], start=key[1], end=key[2], title=part.get('title', h['title']),
                                      pfm=h.get('pfm', ''), img=p.img if p else '')
                res.state, res.attempts, res.last_error, res.next_attempt_at = RES_SCHEDULED, 0, '', ''
                res.snapshot = snap.to_dict()
                self.db.save_reservation(res, now)
            self.regenerate()
            first = (parts[0]['station'], parts[0]['start'])
            job = next((u for u in self.upcoming() if (u['station'], u['start']) == first), None)
            logger.info(f'再録音を予約: 履歴 #{h["id"]} {h["station"]} {h["start"]} {h["title"]}')
            return {'history_id': h['id'], 'job': job}

    def _history(self, job: dict, status: str, reason: str = '', filepath: str = '') -> dict:
        parts = job['parts']
        rule = job['rule']
        prog = self.program(parts[0].key)
        return {
            'reservation_ids': [p.id for p in parts], 'station': parts[0].station,
            'start': parts[0].start, 'end': parts[-1].end, 'title': parts[0].title, 'pfm': parts[0].pfm,
            'genre': prog.genre if prog else '',
            'rule_id': rule.id, 'rule_name': rule.name, 'status': status, 'reason': reason,
            'filepath': filepath, 'attempts': max(p.attempts for p in parts),
            'parts': [{'station': p.station, 'start': p.start, 'end': p.end, 'title': p.title} for p in parts],
            # 設定したタグと保存先（失敗なら設定する予定だったもの）
            'tags': {k: job['tags'][k] for k in ('artist', 'album', 'title', 'filename', 'storage_dir')},
            # 録音に成功したら、この範囲に切り出す（cut.Cutter.run）
            'cut': {'range': rule.keep_range} if rule.keep_range else {},
            'finished_at': self.now_str(),
        }

    def _succeeded(self, job: dict, path) -> dict:
        with self.lock:
            for p in job['parts']:
                p.state, p.last_error, p.next_attempt_at = RES_DONE, '', ''
                self.db.save_reservation(p, self.now_str())
            h = self._history(job, 'success', filepath=str(path))
            h['id'] = self.db.add_history(h)
        h['cut'] = self.cutter.run(h['id'])
        self._notify(SUCCESS, f'録音完了: {h["title"]}', self._describe(h))
        return h

    def _attempt_failed(self, job: dict, reason: str) -> dict:
        """失敗。締め切り前に再試行できれば予約中に戻し、できなければ失敗を確定する。"""
        intervals = self.cfg.recording.retry_intervals_minutes
        attempts = max(p.attempts for p in job['parts'])
        nxt = self.now() + timedelta(minutes=intervals[min(attempts - 1, len(intervals) - 1)])
        if nxt >= job['deadline']:
            return self._fail(job, reason)
        with self.lock:
            for p in job['parts']:
                p.state, p.last_error, p.next_attempt_at = RES_SCHEDULED, reason, nxt.strftime(TIME_FMT)
                self.db.save_reservation(p, self.now_str())
        logger.warning(f'録音失敗（{attempts}回目、{nxt:%m/%d %H:%M} に再試行）: {reason}')
        return {'status': 'retry', 'reason': reason, 'next_attempt_at': nxt.strftime(TIME_FMT)}

    def _fail(self, job: dict, reason: str) -> dict:
        with self.lock:
            for p in job['parts']:
                p.state, p.last_error, p.next_attempt_at = RES_FAILED, reason, ''
                self.db.save_reservation(p, self.now_str())
            h = self._history(job, 'failed', reason=reason)
            self.db.add_history(h)
        self._notify(FAILURE, f'録音失敗: {h["title"]}', self._describe(h))
        return h

    # ---- お気に入り局 ----
    # お気に入り = 番組表の既定表示の局の並び。画面で保存した値があればそれ、なければ service.yaml の favorites
    # （初期値。読むだけで書き換えない）。保存は通知設定と同じくサービスの DB で、再起動後も保持する。
    @property
    def favorites(self) -> list[str]:
        saved = self.db.setting('favorites')
        return list(saved) if saved is not None else list(self.cfg.favorites)

    def favorites_settings(self) -> dict:
        """お気に入り局の設定。defaults は service.yaml の値、saved は画面で保存した値を使っているか。"""
        return {'favorites': self.favorites, 'defaults': list(self.cfg.favorites),
                'saved': self.db.setting('favorites') is not None}

    def _station_list(self, data, name: str) -> list[str]:
        """画面から受け取った局の並びを確かめる（局一覧にある局だけ。重複なし。空でもよい）。"""
        if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
            raise Invalid(f'{name} は局コードのリスト')
        ids = [x.strip() for x in data]
        if len(set(ids)) != len(ids):
            raise Invalid('同じ局が2回ある')
        known = {s['id'] for s in self.db.stations()}
        unknown = [x for x in ids if x not in known]
        if unknown:
            raise Invalid(f'局一覧にない局: {", ".join(unknown)}')
        return ids

    def update_favorites(self, data) -> dict:
        """お気に入り局を並び順ごと保存する。局一覧にある局コードのリスト（重複なし。空でもよい）。"""
        ids = self._station_list(data, 'favorites')
        with self.lock:
            self.db.set_setting('favorites', ids)
        return self.favorites_settings()

    def reset_favorites(self) -> dict:
        """保存したお気に入り局を消して service.yaml の値に戻す。"""
        with self.lock:
            self.db.set_setting('favorites', None)
        return self.favorites_settings()

    # ---- 局の優先順位 ----
    # 代表局評価（station_priority → 局コード）に使う局の並び。お気に入り局と同じく、画面で保存した値があればそれ、
    # なければ service.yaml の station_priority。使うところ（予約の局選択・おすすめの代表局・録音の集約）はすべて
    # self.settings から読むので、保存したらそこを置き換え、予約を作り直す（再起動は要らない）。
    @property
    def station_priority(self) -> list[str]:
        saved = self.db.setting('station_priority')
        return list(saved) if saved is not None else list(self.cfg.station_priority)

    def station_priority_settings(self) -> dict:
        """局の優先順位の設定。defaults は service.yaml の値、saved は画面で保存した値を使っているか。"""
        return {'station_priority': self.station_priority, 'defaults': list(self.cfg.station_priority),
                'saved': self.db.setting('station_priority') is not None}

    def station_priority_impact(self, data) -> dict:
        """この優先順位にしたときの予約への影響範囲（保存しない）。data が None なら service.yaml の値に戻したとき。"""
        ids = list(self.cfg.station_priority) if data is None else self._station_list(data, 'station_priority')
        with self.lock:
            rules, existing = self.db.rules(), self.db.reservations()
            after = planner.Matcher(self.store, self.now(), replace(self.settings, station_priority=ids))
            return {'impact': self._impact_dict(
                planner.plan(self.matcher(), rules, existing), planner.plan(after, rules, existing),
                {r.key: r for r in existing}, {r.id: r.name for r in rules})}

    def update_station_priority(self, data) -> dict:
        """局の優先順位を並び順ごと保存し、すぐに代表局評価へ反映する。空なら局コード順だけで決まる。"""
        with self.lock:
            self._save_station_priority(self._station_list(data, 'station_priority'))
        return self.station_priority_settings()

    def reset_station_priority(self) -> dict:
        """保存した優先順位を消して service.yaml の値に戻す。"""
        with self.lock:
            self._save_station_priority(None)
        return self.station_priority_settings()

    def _save_station_priority(self, ids: list[str] | None) -> None:
        self.db.set_setting('station_priority', ids)
        self.settings.station_priority = self.station_priority
        self.regenerate()

    # ---- おすすめの除外ワード ----
    # おすすめの根拠として数えない語（出演者欄の「(出演)」のような役割表記など）。保存の作法はお気に入り局と同じ。
    # おすすめは呼ばれるたびにここを読むので、保存すると再起動なしで反映される。番組の表示・検索・予約には使わない。
    @property
    def recommend_exclude_words(self) -> list[str]:
        saved = self.db.setting('recommend_exclude_words')
        return list(saved) if saved is not None else list(self.cfg.recommend_exclude_words)

    def recommend_exclude_settings(self) -> dict:
        """おすすめの除外ワードの設定。defaults は service.yaml の値、saved は画面で保存した値を使っているか。"""
        return {'words': self.recommend_exclude_words, 'defaults': list(self.cfg.recommend_exclude_words),
                'saved': self.db.setting('recommend_exclude_words') is not None}

    def update_recommend_exclude(self, data) -> dict:
        """除外ワードを保存する。文字列のリスト（表記差を除いて重複なし。空でもよい）。"""
        if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
            raise Invalid('words は文字列のリスト')
        words = [x.strip() for x in data]
        seen: dict[str, str] = {}
        for w in words:
            key = normalize(w)
            if not key:
                raise Invalid(f'文字のない除外ワードは登録できない: 「{w}」')
            if key in seen:
                raise Invalid(f'同じ除外ワードが2回ある: 「{seen[key]}」と「{w}」')
            seen[key] = w
        with self.lock:
            self.db.set_setting('recommend_exclude_words', words)
        return self.recommend_exclude_settings()

    def reset_recommend_exclude(self) -> dict:
        """保存した除外ワードを消して service.yaml の値に戻す。"""
        with self.lock:
            self.db.set_setting('recommend_exclude_words', None)
        return self.recommend_exclude_settings()

    # ---- 通知 ----
    def _notify(self, event: str, subject: str, body: str) -> None:
        if notify_mod.wants(self.cfg.notify, event):
            self.notifier.send(subject, body)

    def _load_notify_settings(self) -> None:
        saved = self.db.setting('notify')
        if not saved:
            return
        try:
            notify_mod.assign(self.cfg.notify, notify_mod.merged(self.notify_base, saved))
        except ValueError as e:
            logger.error(f'保存した通知設定を使えないので service.yaml の値で動く: {e}')

    def notify_settings(self) -> dict:
        """通知設定（秘密情報は設定済みかどうかだけ）。defaults は service.yaml の値。"""
        saved = self.db.setting('notify')
        return {
            'settings': notify_mod.editable(self.cfg.notify),
            'defaults': notify_mod.editable(self.notify_base),
            'saved': bool(saved),
            'secrets': notify_mod.secrets_set(self.cfg.notify),
        }

    def _notify_candidate(self, data: dict) -> tuple[dict, object]:
        """今の設定に data を重ねた、保存する内容と設定。"""
        try:
            change = notify_mod.normalize(data)
            current = notify_mod.editable(self.cfg.notify)
            new = {**current, **{k: v for k, v in change.items() if k != 'email'},
                   'email': {**current['email'], **change.get('email', {})}}
            return new, notify_mod.merged(self.notify_base, new)
        except ValueError as e:
            raise Invalid(str(e)) from e

    def update_notify_settings(self, data: dict) -> dict:
        """通知設定を変えて保存する（一部の項目だけでもよい）。再起動後も保持する。"""
        new, cfg = self._notify_candidate(data)
        with self.lock:
            self.db.set_setting('notify', new)
            notify_mod.assign(self.cfg.notify, cfg)
        return self.notify_settings()

    def reset_notify_settings(self) -> dict:
        """保存した通知設定を消して service.yaml の値に戻す。"""
        with self.lock:
            self.db.set_setting('notify', None)
            notify_mod.assign(self.cfg.notify, self.notify_base)
        return self.notify_settings()

    def test_notify(self, data: dict | None = None) -> dict:
        """テスト通知を送る。data を渡すと保存せずにその設定で送る。"""
        _, cfg = self._notify_candidate(data or {})
        if cfg.method == 'none':
            raise Invalid('通知方法が「なし」なので送らない')
        try:
            self.notifier.deliver('テスト通知', f'rec_radiko_pg からのテスト通知（{self.now_str()}）', cfg)
        except Exception as e:  # noqa: BLE001
            return {'ok': False, 'error': str(e)}
        return {'ok': True}

    @staticmethod
    def _describe(h: dict) -> str:
        s, e = parse_time(h['start']), parse_time(h['end'])
        lines = [f'番組: {h["title"]}', f'局: {h["station"]}', f'放送: {s:%Y-%m-%d %H:%M}-{e:%H:%M}',
                 f'ルール: {h["rule_name"]}', f'試行回数: {h["attempts"]}']
        if h.get('pfm'):
            lines.append(f'出演者: {h["pfm"]}')
        if h.get('filepath'):
            lines.append(f'保存先: {h["filepath"]}')
            # 保存先の次の行から、ファイルに書いたタグ（Recorder._tag で書く項目）
            tags = h.get('tags') or {}
            lines += [f'{k}: {tags.get(k, "")}' for k in ('album', 'title', 'artist')]
        c = h.get('cut') or {}
        if 'made_at' in c:
            lines.append(f'残した範囲: {cut.describe_range(c["range"])}（元の録音: {c["moved_to"]}）')
        elif 'reason' in c:
            lines.append(f'切り出していない（全部残した）: {c["reason"]}')
        if h.get('reason'):
            lines.append(f'理由: {h["reason"]}')
        return '\n'.join(lines)

    # ================= 履歴・健全性 =================

    def history(self, **kw) -> list[dict]:
        """録音履歴。rule_name は録音時の名前を記録し、ルールが残っていれば今の名前で表示する。"""
        names = self._rule_names()
        latest, now = self.db.latest_history_ids(), self.now()
        return [{**h, 'rule_name': self._rule_ref(h['rule_id'], h['rule_name'], names)['name'],
                 'rerecord': self._rerecord_state(h, latest, now),
                 'mergeable': not self.deduper.mergeable(h),
                 'join': self._join_state(h),
                 'uncut': self._uncut_state(h),
                 'trim': self._trim_state(h),
                 'audio': self._audio_state(h),
                 'original': self._original_state(h)}
                for h in self.db.history(**kw)]

    def _join_state(self, h: dict) -> dict:
        """連結に選べるか（reason: 選べない理由）と、連結の結果なら取り消せるか（undo）。"""
        why = self.concatenator.joinable(h)
        out = {'available': not why, 'reason': why}
        if is_result(h):
            undo = self.concatenator.undoable(h)
            out['undo'] = {'available': not undo, 'reason': undo}
        return out

    def _uncut_state(self, h: dict) -> dict:
        why = self.cutter.undoable(h)
        return {'available': not why, 'reason': why}

    def _trim_state(self, h: dict) -> dict:
        why = self.cutter.trimmable(h)
        return {'available': not why, 'reason': why}

    def _original_state(self, h: dict) -> dict:
        """オリジナル（切り出し前の元のファイル）を再生できるか。"""
        path, why = self.cutter.original(h)
        return {'available': bool(path), 'path': path, 'reason': why}

    def _audio_state(self, h: dict) -> dict:
        path, why = self.deduper.current_file(h)
        return {'available': bool(path), 'path': path, 'reason': why}

    def purge(self) -> dict:
        """保存期間を過ぎた履歴と、番組表の範囲を外れた確定済みの予約と、移した重複の保存期間を過ぎたファイルを消す。"""
        before = (self.now() - timedelta(days=self.cfg.history.retention_days)).strftime(TIME_FMT)
        old = (self.now() - timedelta(days=self.cfg.recording.timefree_days + 1)).strftime(TIME_FMT)
        q = self.deduper.purge()
        with self.lock, self.db.tx() as c:
            h = self.db.purge_history(before)
            r = c.execute("DELETE FROM reservations WHERE state IN ('done', 'failed', 'cancelled') AND start < ?",
                          (old,)).rowcount
        self.db.set_health('purge', {'at': self.now_str(), 'history': h, 'reservations': r, 'duplicates': q})
        return {'history': h, 'reservations': r, 'duplicates': q, 'compact': self.compact()}

    def compact(self) -> dict:
        """DB のファイルを縮める（db.Database.compact）。履歴の整理の後に行い、結果は健全性（database）に残す。

        VACUUM は DB の読み書きを止めるので、録音中（別プロセスの run-due も含む）と番組表の取得中は行わず、次の整理に回す。
        確かめてから終わるまで lock を持つので、そのあいだにこのプロセスの録音は始まらない。
        """
        with self.lock:
            blocked = ('録音中' if self.db.reservations('WHERE state = ?', (RES_RECORDING,))
                       else '番組表の取得中' if self._fetching else '')
            out = self.db.compact(self.cfg.vacuum_free_ratio, blocked)
        if 'error' in out:
            logger.warning(f'DB を縮められない（履歴の整理は済んでいる）: {out["error"]}')
        elif out['vacuumed']:
            logger.info(f'DB を VACUUM した: 空き {out["free_ratio"]:.0%}、{out["bytes"][0]} → {out["bytes"][1]} バイト')
        self.db.set_health('compact', {'at': self.now_str(), **out})
        return out

    def health(self) -> dict:
        h = self.db.health()
        now = self.now()
        last = h.get('fetch_last_success')
        fetch_ok = bool(last) and parse_time(last) > now - timedelta(minutes=self.cfg.fetch.interval_minutes * 2 + 30)
        beat = h.get('scheduler_heartbeat')
        # 録音中は1ジョブの間ハートビートが止まるので、その分の猶予を足す
        recording = self.db.q("SELECT COUNT(*) AS n FROM reservations WHERE state = 'recording'")[0]['n']
        grace = timedelta(seconds=self.cfg.scheduler_interval_seconds * 5)
        if recording:
            grace += timedelta(minutes=self.cfg.recording.timeout_minutes * 2)
        sched_ok = bool(beat) and parse_time(beat) > now - grace
        counts = {s: 0 for s in (RES_SCHEDULED, RES_RECORDING, RES_DONE, RES_FAILED, RES_CANCELLED)}
        for r in self.db.q('SELECT state, COUNT(*) AS n FROM reservations GROUP BY state'):
            counts[r['state']] = r['n']
        stale = []
        last_rec = self.db.last_recorded()
        for rule in self.db.rules():
            if rule.enabled and not counts_for(rule.id, self.db) and rule.id in last_rec \
                    and parse_time(last_rec[rule.id]) < now - timedelta(days=14):
                stale.append({'id': rule.id, 'name': rule.name, 'last_recorded_at': last_rec[rule.id]})
        return {
            'now': now.strftime(TIME_FMT),
            'fetch': {'ok': fetch_ok, 'last_success': last, 'last': h.get('fetch'),
                      'next': self._next_fetch(h, now, sched_ok, bool(recording))},
            'scheduler': {'ok': sched_ok, 'heartbeat': beat, 'last_error': h.get('scheduler_error')},
            'regenerate': h.get('regenerate'),
            'database': h.get('compact'),
            'reservations': counts,
            'programs': self.store.count(),
            'stale_rules': stale,
        }


def counts_for(rule_id: int, db: Database) -> int:
    return db.q("SELECT COUNT(*) AS n FROM reservation_rules rr JOIN reservations r ON r.id = rr.reservation_id"
                " WHERE rr.rule_id = ? AND r.state = 'scheduled'", (rule_id,))[0]['n']
