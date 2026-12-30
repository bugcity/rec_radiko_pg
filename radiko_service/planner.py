"""予約生成。番組表とルールから「録音すべき放送」の集合を作る（副作用なし）。

定義:
- 放送の同一性は (局, 開始, 終了)。予約は放送ごとに1件。
- ルールの一致: 有効なルールの条件木が番組に一致し、開始が active_from 以降で、
  タイムフリーの締め切り前であること。
- 局選択: 1つのルールの一致の中に、同じ放送回（表記差を除いた番組名・開始・終了が同じ）が
  複数局にあれば1局だけ残す。順位は、ルールの preferred_stations の順、次に設定の station_priority
  （既定は関東のキー局 LFR, TBS, QRR, FMT, FMJ）の順、どちらにもなければ局コード順。
  条件ではなく一致の後に行う選択なので、検索対象局は絞らない。
- 束ね（ルール属性 bundle_overlaps）: 局選択の後、同じルールの一致のうち、時間が重なり、
  一致した語（番組名・出演者・説明文の葉の値）を共有する放送を、最長の1件に束ねる。
  優先局（preferred_stations）の順、同じなら長い順、同じなら局選択と同じ局の順位（station_priority → 局コード）、
  同じなら開始順に見て、
  先に代表になった放送と重なるものをその代表に束ねる。
  代表だけが重なる相手になるので、束ねた元はすべて代表と時間が重なる。
  現行版の「同日・同一ワードで最長1件」の後継。時間の重ならない同日の別の回は束ねない。
- 束ねた元: 局選択と束ねで代表に寄せた放送。予約側に記録して表示する（bundled）。
  ほかのルールや「この回だけ」で予約されている放送は、束ねた元に数えない。
- 由来: 予約に一致したルールすべて（参照）。由来があるうちは参照で持つ。
- 写し: 由来のない予約は、予約側に持つルールの写し（snapshot）で録音する。
  「この回だけ」の予約と、ルール変更で参照を切って残した予約がこれにあたる。
  由来ができれば写しは捨てて参照に戻る。
- 採用: 由来が複数なら priority の大きいもの、同じなら id の小さいものを採用する。
  保存先・タグは採用ルールの設定を使う。
- 連結: 採用元（ルールまたは同じ写し）・局・連結キーが同じで、間隔が
  multi_part_max_gap 以内に続く放送を1ファイルにまとめる。

番組表は ProgramSource から読む。source.candidates は一致しうる番組（一致するものをすべて含む）を返し、
一致の判定（上の定義）はここで行う。番組表サービス（programs.ProgramStore）は SQL で絞った候補を、
ProgramList は持っている番組すべてを候補として返す。どちらでも結果は同じ。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable, Protocol

from . import conditions, cut
from .config import DEFAULT_STATION_PRIORITY
from .models import (BroadcastKey, Program, Reservation, Rule, RES_OPEN_STATES, RES_SCHEDULED,
                     TIME_FMT, parse_time)
from .templates import render
from .text import episode_title, normalize, performer_keys, series_key as make_series_key, title_key as make_title_key


@dataclass
class Settings:
    key_strip_regex: list[str]
    timefree_days: int = 7
    deadline_margin_minutes: int = 60
    start_delay_minutes: int = 5
    multi_part_max_gap_minutes: int = 10
    station_priority: list[str] = field(default_factory=lambda: list(DEFAULT_STATION_PRIORITY))

    def deadline(self, start: str) -> datetime:
        """再試行の締め切り（タイムフリー聴取期限 - 余裕）。"""
        return parse_time(start) + timedelta(days=self.timefree_days) - timedelta(minutes=self.deadline_margin_minutes)

    def recordable(self, start: str, now: datetime) -> bool:
        """start に始まる放送を今から録音できるか（締め切り前か）。"""
        return self.deadline(start) > now

    def recordable_after(self, now: datetime) -> str:
        """締め切り前の放送の開始の下限（これより後に始まる放送は recordable）。

        時刻は固定長の文字列なので、比較は文字列のままでよい（放送ごとに時刻を解析しない）。
        """
        return (now - timedelta(days=self.timefree_days) + timedelta(minutes=self.deadline_margin_minutes)).strftime(TIME_FMT)

    def record_at(self, end: str) -> datetime:
        return parse_time(end) + timedelta(minutes=self.start_delay_minutes)


@dataclass
class Entry:
    key: BroadcastKey
    program: Program | None
    rule_ids: list[int] = field(default_factory=list)
    snapshot: dict | None = None
    adopted: Rule | None = None
    bundled: list[dict] = field(default_factory=list)   # 束ねた元（bundled_dict）

    @property
    def adopted_rule_id(self) -> int | None:
        return None if self.snapshot is not None else (self.adopted.id if self.adopted else None)

    @property
    def source(self) -> tuple:
        """採用元の同一性。連結判定と採用変更の判定に使う。"""
        if self.snapshot is not None:
            return snapshot_source(self.snapshot)
        return ('rule', self.adopted.id if self.adopted else None)


def snapshot_source(snapshot: dict) -> tuple:
    """写しの同一性。後から足したルール項目がない以前の写しも、既定値を補って同じ設定なら同じとする。"""
    return ('snapshot', json.dumps(Rule.from_dict(snapshot).to_dict(), sort_keys=True, ensure_ascii=False))


def adoption_order(rule: Rule) -> tuple:
    return (-rule.priority, rule.id if rule.id is not None else 0)


def episode_key(p: Program) -> tuple:
    """同じ放送回の同一性（表記差を除いた番組名・開始・終了）。局を問わない。"""
    return episode_key_of(p.title, p.start, p.end)


def episode_key_of(title: str, start: str, end: str) -> tuple:
    return (episode_title(title), start, end)


def broadcast_of(title: str, start: str, end: str, pfm: str = '') -> tuple:
    """same_broadcast で比べる放送の値（表記差を除いた番組名・開始・終了・出演者）。"""
    return (episode_title(title), start, end, performer_keys(pfm))


def same_broadcast(a: tuple, b: tuple) -> bool:
    """同一放送回か（おすすめの予約済みの除外と束ねに使う）。a, b は broadcast_of の値。

    放送時間が重なることを必須とし（時間の重ならない時差ネットは別の放送）、そのうえで番組名が次のどちらかなら
    局や開始・終了が違っても同じ放送回とする（ネット局ごとに枠の切り方や番組名の表記が違う同じ放送）。
    - 表記差（episode_title。記号・空白・全角半角・末尾の PartN など）を除いて同じ
    - 片方がもう片方の先頭部分で、出演者が1人以上共通（「新春初笑い」と「新春初笑いSP 2026→2027」のように
      局が番組名を短く登録したもの）。同じ出演者が同じ時間に別の放送に出ることはないので、時間の重なりと
      出演者の共通で同じ放送と言える。出演者の分からない放送どうしは先頭部分だけでは同じとしない
      （「ニュース」と「ニュースワイド…」のような別番組を同じにしないため）。
    開始・終了・番組名が同じなら（episode_key が同じなら）必ず同一放送回になる。
    """
    if not (a[1] < b[2] and b[1] < a[2]):
        return False
    if a[0] == b[0]:
        return True
    short, long_ = sorted((a[0], b[0]), key=len)
    return bool(short) and long_.startswith(short) and bool(a[3] & b[3])


def broadcasts(progs: Iterable[Program]) -> list[tuple]:
    return [broadcast_of(p.title, p.start, p.end, p.pfm) for p in progs]


def any_same_broadcast(a: list[tuple], b: list[tuple]) -> bool:
    """a のどれかが b のどれかと同一放送回か（どちらも broadcast_of の値のリスト）。"""
    return any(same_broadcast(x, y) for x in a for y in b)


def hours_of(p: Program) -> list[str]:
    """放送中の1時間の枠（YYYYMMDDHH）。時間の重なる放送は必ず同じ枠を1つ以上持つ。"""
    t, end = parse_time(p.start).replace(minute=0, second=0), parse_time(p.end)
    out = []
    while t < end:
        out.append(t.strftime('%Y%m%d%H'))
        t += timedelta(hours=1)
    return out


def bundle_broadcasts(episodes: Iterable[list[Program]], stations: list[str]) -> list[list[Program]]:
    """同一放送回（same_broadcast）を1件に束ねる。各組の先頭が代表。

    episodes は episode_key が同じ放送の組。局の順位（stations の順 → 局コード）、同じ局なら開始順に見て、先に代表に
    なった放送と同一放送回ならその代表に束ねる。代表とだけ比べるので、束ねたものは必ず代表と時間が重なり、
    代表を予約したときに予約済みとして除かれるもの（any_same_broadcast）と一致する。
    """
    rank = ranker(stations)

    def order(p: Program) -> tuple:
        return (rank(p.station), p.station, p.start)
    # 同一放送回は時間が重なり番組名の先頭も同じなので、代表は（番組名（表記差を除く）の先頭1文字, 放送中の1時間）で引く
    heads: dict[tuple, list[int]] = {}
    values_of: list[tuple] = []      # 代表の値（out と同じ並び）
    out: list[list[Program]] = []
    for progs in sorted((sorted(ps, key=order) for ps in episodes), key=lambda ps: order(ps[0])):
        values = broadcasts(progs)
        slots = [(values[0][0][:1], hour) for hour in hours_of(progs[0])]
        near = sorted({i for k in slots for i in heads.get(k, ())})
        found = next((i for i in near if any_same_broadcast(values, [values_of[i]])), None)
        if found is not None:
            out[found].extend(progs)
            continue
        for k in slots:
            heads.setdefault(k, []).append(len(out))
        values_of.append(values[0])
        out.append(list(progs))
    return [b[:1] + sorted(b[1:], key=order) for b in out]


class ProgramSource(Protocol):
    def candidates(self, condition: dict, since: str = '') -> list[Program]:
        """条件に一致しうる番組（開始が since 以降）。一致するものはすべて含む。開始・局の順。"""

    def get(self, key: BroadcastKey) -> Program | None: ...


class ProgramList:
    """番組のリストを番組表として使う（絞り込まず、すべてを候補にする）。"""

    def __init__(self, programs: Iterable[Program]):
        self.programs = sorted(programs, key=lambda p: (p.start, p.station))
        self.by_key = {p.key: p for p in self.programs}

    def candidates(self, condition: dict, since: str = '') -> list[Program]:
        return [p for p in self.programs if p.start >= since]

    def get(self, key: BroadcastKey) -> Program | None:
        return self.by_key.get(key)


def rule_hits(rule: Rule, programs: Iterable[Program], now: datetime, s: Settings) -> list[Program]:
    """ルールの条件に一致する放送（局選択・束ねの前）。programs は候補（一致するものをすべて含む集合）。"""
    if not rule.enabled:
        return []
    after = s.recordable_after(now)
    return [p for p in programs
            if (not rule.active_from or p.start >= rule.active_from)
            and p.start > after
            and conditions.evaluate(rule.condition, p.field)]


def hits_since(rule: Rule, now: datetime, s: Settings) -> str:
    """一致しうる放送の開始の下限（rule_hits の時間の条件を含む、それより広い範囲）。"""
    return max(rule.active_from, s.recordable_after(now))


BUNDLE_SAME_EPISODE = 'same_episode'   # 同じ放送回が複数局にある（局選択）
BUNDLE_OVERLAP = 'overlap'             # 時間が重なり、同じ語に一致した（bundle_overlaps）


@dataclass
class Selected:
    """ルールが予約する放送と、それに束ねた放送（reason つき）。"""
    program: Program
    bundled: list[tuple[Program, str]] = field(default_factory=list)


def match_words(rule: Rule, p: Program) -> set[str]:
    """束ねの判定に使う、一致した語（番組名・出演者・説明文の葉の値）。"""
    return {leaf['value'] if leaf['op'] == 'regex' else normalize(leaf['value'])
            for leaf in conditions.matched_leaves(rule.condition, p.field)
            if leaf['field'] in ('title', 'pfm', 'desc')}


def overlaps(a: Program, b: Program) -> bool:
    return a.start < b.end and b.start < a.end


def rule_selection(rule: Rule, programs: Iterable[Program], now: datetime, s: Settings) -> list[Selected]:
    """ルールが予約する放送（局選択・束ねの後）と、束ねた元。開始順。programs は候補。"""
    return select(rule, rule_hits(rule, programs, now, s), s)


def ranker(stations: list[str]):
    """局の順位（小さいほど優先）。stations の順、ない局は同順位で最後。"""
    rank = {st: i for i, st in enumerate(dict.fromkeys(stations))}
    return lambda station: rank.get(station, len(rank))


def select(rule: Rule, hits: list[Program], s: Settings) -> list[Selected]:
    """一致した放送から、ルールが予約する放送（局選択・束ねの後）と束ねた元を決める。開始順。"""
    episode_rank = ranker(list(rule.preferred_stations) + list(s.station_priority))
    rank = ranker(rule.preferred_stations)

    def station_order(p: Program) -> tuple:
        return (episode_rank(p.station), p.station)

    best: dict[tuple, Selected] = {}
    for p in hits:
        k = episode_key(p)
        cur = best.get(k)
        if cur is None:
            best[k] = Selected(p)
        elif station_order(p) < station_order(cur.program):
            best[k] = Selected(p, cur.bundled + [(cur.program, BUNDLE_SAME_EPISODE)])
        else:
            cur.bundled.append((p, BUNDLE_SAME_EPISODE))
    selected = list(best.values())
    if rule.bundle_overlaps:
        words = {id(x): match_words(rule, x.program) for x in selected}
        selected.sort(key=lambda x: (rank(x.program.station), -x.program.duration,
                                     station_order(x.program), x.program.start))
        heads: list[Selected] = []
        for x in selected:
            head = next((h for h in heads if overlaps(h.program, x.program) and words[id(h)] & words[id(x)]), None)
            if head is None:
                heads.append(x)
            else:
                head.bundled.extend([(x.program, BUNDLE_OVERLAP)] + x.bundled)
        selected = heads
    for x in selected:
        x.bundled.sort(key=lambda b: (b[0].start, b[0].station))
    return sorted(selected, key=lambda x: (x.program.start, x.program.station))


def rule_matches(rule: Rule, programs: Iterable[Program], now: datetime, s: Settings) -> list[Program]:
    """ルールが予約する放送（局選択・束ねの後）。"""
    return [x.program for x in rule_selection(rule, programs, now, s)]


def bundled_dict(p: Program, reason: str, rule_id: int | None) -> dict:
    return {'station': p.station, 'start': p.start, 'end': p.end, 'title': p.title,
            'reason': reason, 'rule_id': rule_id}


class Matcher:
    """番組表に対するルールの一致と選択。同じ内容のルールは1回だけ計算する（dry-run の変更前・変更後・
    一致一覧で、変わらないルールを計算し直さない）。"""

    def __init__(self, source: ProgramSource, now: datetime, s: Settings):
        self.source, self.now, self.settings = source, now, s
        self._hits: dict[str, list[Program]] = {}
        self._selection: dict[str, list[Selected]] = {}

    @staticmethod
    def _key(rule: Rule) -> str:
        return json.dumps(rule.to_dict(), sort_keys=True, ensure_ascii=False)

    def hits(self, rule: Rule) -> list[Program]:
        k = self._key(rule)
        if k not in self._hits:
            cands = self.source.candidates(rule.condition, hits_since(rule, self.now, self.settings)) \
                if rule.enabled else []
            self._hits[k] = rule_hits(rule, cands, self.now, self.settings)
        return self._hits[k]

    def selection(self, rule: Rule) -> list[Selected]:
        k = self._key(rule)
        if k not in self._selection:
            self._selection[k] = select(rule, self.hits(rule), self.settings)
        return self._selection[k]


def plan(m: Matcher, rules: list[Rule], reservations: list[Reservation]) -> dict[BroadcastKey, Entry]:
    """録音すべき放送の集合。reservations は既存の予約（写しを持つものを拾うため）。"""
    rules_by_id = {r.id: r for r in rules}
    entries: dict[BroadcastKey, Entry] = {}
    for rule in rules:
        for x in m.selection(rule):
            e = entries.setdefault(x.program.key, Entry(key=x.program.key, program=x.program))
            e.rule_ids.append(rule.id)
            e.bundled.extend(bundled_dict(p, reason, rule.id) for p, reason in x.bundled)
    for res in reservations:
        if res.snapshot is None or res.key in entries or res.state not in RES_OPEN_STATES:
            continue
        entries[res.key] = Entry(key=res.key, program=m.source.get(res.key), snapshot=res.snapshot,
                                 adopted=Rule.from_dict(res.snapshot))
    for e in entries.values():
        if e.snapshot is None:
            e.rule_ids.sort()
            e.adopted = min((rules_by_id[i] for i in e.rule_ids), key=adoption_order)
        # 束ねた元: 自分で予約されている放送は除き、放送ごとに1件（複数ルールなら id の小さいもの）
        seen: dict[BroadcastKey, dict] = {}
        for b in sorted(e.bundled, key=lambda b: (b['start'], b['station'], b['rule_id'])):
            k = (b['station'], b['start'], b['end'])
            if k not in entries and k not in seen:
                seen[k] = b
        e.bundled = list(seen.values())
    return entries


# ---- 連結と保存先 ----

@dataclass
class Item:
    """連結判定と保存先計算の入力。予約と dry-run の両方から作る。"""
    key: BroadcastKey
    source: tuple
    rule: Rule
    title: str
    pfm: str


def item_series_key(it: Item, s: Settings) -> str:
    return make_series_key(it.rule.series_key or it.title, s.key_strip_regex)


def group_items(items: list[Item], s: Settings) -> list[list[Item]]:
    """連結される放送のまとまり。1件だけのまとまりも含む。開始順。"""
    buckets: dict[tuple, list[Item]] = {}
    for it in items:
        buckets.setdefault((it.source, it.key[0], item_series_key(it, s)), []).append(it)
    gap_max = s.multi_part_max_gap_minutes * 60
    groups: list[list[Item]] = []
    for bucket in buckets.values():
        bucket.sort(key=lambda it: it.key[1])
        cur = [bucket[0]]
        for it in bucket[1:]:
            gap = (parse_time(it.key[1]) - parse_time(cur[-1].key[2])).total_seconds()
            if 0 <= gap <= gap_max:
                cur.append(it)
            else:
                groups.append(cur)
                cur = [it]
        groups.append(cur)
    groups.sort(key=lambda g: (g[0].key[1], g[0].key[0]))
    return groups


def render_group(group: list[Item], s: Settings) -> dict:
    """まとまりの保存先とタグ。最初の枠の情報で決める（現行版と同じ）。"""
    first = group[0]
    return render(first.rule.template, parse_time(first.key[1]), pfm=first.pfm, radiko_title=first.title,
                  title_key=make_title_key(first.title, s.key_strip_regex), station=first.key[0])


def group_cut(group: list[Item]) -> dict | None:
    """まとまりの残す範囲（指定がなければ None）。範囲は連結後のファイル全体に対するもの（cut.py）なので、長さは枠の合計。"""
    seconds = sum((parse_time(it.key[2]) - parse_time(it.key[1])).total_seconds() for it in group)
    return cut.preview(group[0].rule.keep_range, seconds)


def items_from_entries(entries: dict[BroadcastKey, Entry]) -> list[Item]:
    return [Item(key=e.key, source=e.source, rule=e.adopted,
                 title=e.program.title if e.program else e.adopted.name,
                 pfm=e.program.pfm if e.program else '')
            for e in entries.values()]


def items_from_reservations(reservations: list[Reservation], rules_by_id: dict[int, Rule]) -> list[Item]:
    out = []
    for r in reservations:
        if r.snapshot is not None:
            rule, source = Rule.from_dict(r.snapshot), snapshot_source(r.snapshot)
        elif r.adopted_rule_id in rules_by_id:
            rule, source = rules_by_id[r.adopted_rule_id], ('rule', r.adopted_rule_id)
        else:
            continue
        out.append(Item(key=r.key, source=source, rule=rule, title=r.title, pfm=r.pfm))
    return out


# ---- 予約への反映 ----

@dataclass
class Impact:
    added: list[BroadcastKey] = field(default_factory=list)
    removed: list[BroadcastKey] = field(default_factory=list)
    adopted_changed: list[tuple[BroadcastKey, int | None, int | None]] = field(default_factory=list)
    station_changed: list[tuple[BroadcastKey, BroadcastKey]] = field(default_factory=list)   # (変更前, 変更後)


def impact(before: dict[BroadcastKey, Entry], after: dict[BroadcastKey, Entry],
           existing: dict[BroadcastKey, Reservation]) -> Impact:
    """ルール変更の影響。録音中・録音済み・失敗確定・取消済みの予約は変わらないので除く。

    消える予約と増える予約のうち、同じ放送回（episode_key: 表記差を除いた番組名・開始・終了）のものは
    「採用局が変わる」（station_changed）の組にする。同じ放送回が複数組あれば局コード順に組にする。
    """
    def open_(k):
        r = existing.get(k)
        return r is None or r.state == RES_SCHEDULED
    out = Impact()
    added = [k for k in sorted(set(after) - set(before)) if open_(k)]
    removed = [k for k in sorted(set(before) - set(after)) if open_(k)]
    added_by_episode: dict[tuple, list[BroadcastKey]] = {}
    for k in added:
        if after[k].program is not None:
            added_by_episode.setdefault(episode_key(after[k].program), []).append(k)
    paired: set[BroadcastKey] = set()
    for k in removed:
        p = before[k].program
        cands = added_by_episode.get(episode_key(p)) if p is not None else None
        if cands:
            to = cands.pop(0)
            out.station_changed.append((k, to))
            paired.update((k, to))
    out.added = [k for k in added if k not in paired]
    out.removed = [k for k in removed if k not in paired]
    for k in sorted(set(before) & set(after)):
        if open_(k) and before[k].source != after[k].source:
            out.adopted_changed.append((k, before[k].adopted_rule_id, after[k].adopted_rule_id))
    return out


def apply(entries: dict[BroadcastKey, Entry], existing: list[Reservation],
          keep: dict[BroadcastKey, dict] | None = None) -> tuple[list[Reservation], list[Reservation]]:
    """予約の集合を entries に合わせる。戻り値は (保存する予約, 削除する予約)。

    keep: 由来がなくなっても残す予約と、そのとき予約側に記録するルールの写し。
    録音中・録音済み・失敗確定の予約は変えない。
    """
    keep = keep or {}
    by_key = {r.key: r for r in existing}
    save, delete = [], []
    for k, e in entries.items():
        r = by_key.get(k)
        if r is None:
            r = Reservation(station=k[0], start=k[1], end=k[2])
        elif r.state not in RES_OPEN_STATES:
            continue
        before = (r.rule_ids, r.snapshot, r.adopted_rule_id, r.title, r.pfm, r.img, r.bundled)
        r.rule_ids = list(e.rule_ids)
        r.bundled = list(e.bundled)
        r.snapshot = e.snapshot
        r.adopted_rule_id = e.adopted_rule_id
        if e.program:
            r.title, r.pfm, r.img = e.program.title, e.program.pfm, e.program.img
        if r.id is None or before != (r.rule_ids, r.snapshot, r.adopted_rule_id, r.title, r.pfm, r.img, r.bundled):
            save.append(r)
    for r in existing:
        if r.key in entries or r.state not in RES_OPEN_STATES:
            continue
        if r.key in keep:
            r.snapshot, r.rule_ids, r.adopted_rule_id, r.bundled = keep[r.key], [], None, []
            save.append(r)
        else:
            delete.append(r)
    return save, delete


def now_str(now: datetime) -> str:
    return now.strftime(TIME_FMT)
