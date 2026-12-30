"""録音後の内容による集約。

同じ放送回が複数の局で別の時間帯に放送される（時差ネット）と、予約・録音は放送ごとに別になる。
録音のあと、放送内容（先頭の音声指紋。fingerprint.py）で同じと判定したものを1つに集約する。

- 比べるのは保存先にあるファイル。残す範囲のあるルールの録音は切り出した後の音声（cut.py。切り出しは集約の前に行う）。
- 比べる相手: 録音に成功した履歴（連結の結果・連結した元は除く。concat.py）のうち、別の局で、放送開始が window_days 以内で、同じ番組
  （同じルールの録音、または連結キーが同じ番組名）のもの。集約済み・集約を取り消したものは除く。
- 同じの判定: 指紋の判定（fingerprint.compare）が同じ かつ 録音の長さの差が max_duration_diff_seconds 以内。
  比べられなかったもの（復号できない等）は同じとしない。
- 残す方: 局の順位（ルールの preferred_stations → 設定の station_priority → 局コード）、同じなら長い方、
  同じなら先の録音。代表局の決め方（予約・おすすめ）と同じ順位を使う。
- 集約（安全側）: 重複の方のファイルは削除せず quarantine_dir へ移す（action: report なら移さず記録だけ）。
  移したファイルは quarantine_days 後に削除する（0 なら削除しない）。それまでは取り消して元の場所に戻せる。
  利用者は保存期間を待たずに今すぐ削除もできる（録音ファイルの削除 delete_file。どの録音でも今のファイルを消す）。
  削除は期限による削除と同じで、履歴（history.deleted）に削除した時刻・きっかけ（by: quarantine_days / user）・
  削除したファイルを残す。削除した後は取り消せない。
- 集約は直接比べた組だけで行う。残す方が新しい録音でなければ、新しい録音だけを集約する。
- 履歴（history.dedupe）に、比べた相手と判定根拠（BER、一致ブロック率、ずれ、長さ、しきい値）、
  集約先、元の場所、移した先を残す。
- 手動の集約（merge_manual）: 録音履歴から選んだ録音を同じ内容として集約する。判定の根拠が「手動で指定」に
  なるだけで、集約（移す・記録・取り消し・削除）は自動の集約と同じ。残す方は指定がなければ同じ順位で決める。
"""
from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from mutagen import File as MutagenFile

from . import fingerprint, planner
from .concat import is_joined, is_result
from .files import Moves
from .models import TIME_FMT, parse_time
from .text import series_key as make_series_key

if TYPE_CHECKING:
    from .core import Service

logger = logging.getLogger(__name__)

MERGED = 'merged'          # 重複として集約し、ファイルを quarantine_dir へ移した
DUPLICATE = 'duplicate'    # 重複と判定した（action: report。ファイルは動かしていない）
KEPT = 'kept'              # 重複を集約して残した方
RESTORED = 'restored'      # 集約を取り消した（以後は比べない）
OUT_OF_SCOPE = (MERGED, DUPLICATE, RESTORED)

KEEP_ORDER = '局の順位（ルールの優先局 → station_priority → 局コード）→ 長い方 → 先の録音'
KEEP_MANUAL = '手動で指定'
MANUAL_EVIDENCE = {'method': 'manual', 'same': True, 'reason': '録音履歴から同じ内容として手動で集約'}


def in_concat(h: dict) -> bool:
    """連結の結果か連結した元。自動の比較はしない（連結は利用者の編集で、放送ごとの録音ではない）。"""
    return is_joined(h) or is_result(h)


def duration(path: Path) -> float | None:
    try:
        f = MutagenFile(path)
        return float(f.info.length) if f is not None and f.info else None
    except Exception:  # noqa: BLE001 長さが分からなければ同じとしない
        return None


def comparable(h: dict) -> bool:
    """自動の集約で比べる・集約する録音か。比べる前と、集約する直前（比べるあいだに変わりうる）の両方で使う。"""
    return (h['status'] == 'success' and not h['deleted'] and h['dedupe'].get('state') not in OUT_OF_SCOPE
            and not in_concat(h) and bool(h['filepath']) and Path(h['filepath']).is_file())


class Deduper:
    def __init__(self, svc: Service):
        self.svc = svc
        self.cfg = svc.cfg.dedupe

    @property
    def thresholds(self) -> fingerprint.Thresholds:
        c = self.cfg
        return fingerprint.Thresholds(compare_seconds=c.compare_seconds, max_offset_seconds=c.max_offset_seconds,
                                      max_ber=c.max_ber, block_ber=c.block_ber, min_match_ratio=c.min_match_ratio,
                                      min_overlap_seconds=c.min_overlap_seconds)

    def _series(self, title: str) -> str:
        return make_series_key(title, self.svc.cfg.key_strip_regex)

    def same_program(self, a: dict, b: dict) -> bool:
        if a.get('rule_id') is not None and a.get('rule_id') == b.get('rule_id'):
            return True
        return self._series(a['title']) == self._series(b['title'])

    def candidates(self, h: dict) -> list[dict]:
        s = parse_time(h['start'])
        w = timedelta(days=self.cfg.window_days)
        rows = self.svc.db.history_where(
            "WHERE status = 'success' AND id != ? AND station != ? AND start >= ? AND start <= ?",
            (h['id'], h['station'], (s - w).strftime(TIME_FMT), (s + w).strftime(TIME_FMT)))
        return [r for r in rows if comparable(r) and self.same_program(h, r)]

    def _keep_key(self, h: dict, durations: dict[int, float], preferred: list[str]):
        rank = planner.ranker(preferred + list(self.svc.settings.station_priority))
        return (rank(h['station']), h['station'], -(durations.get(h['id']) or 0), h['id'])

    def _preferred(self, a: dict, b: dict) -> list[str]:
        if a.get('rule_id') is not None and a.get('rule_id') == b.get('rule_id'):
            rule = next((r for r in self.svc.db.rules() if r.id == a['rule_id']), None)
            if rule is not None:
                return list(rule.preferred_stations)
        return []

    def compare(self, h: dict, c: dict) -> dict:
        """h と c を比べた判定と根拠。"""
        ev = fingerprint.compare_files(Path(h['filepath']), Path(c['filepath']), self.thresholds)
        dh, dc = duration(Path(h['filepath'])), duration(Path(c['filepath']))
        ev['durations_seconds'] = [None if dh is None else round(dh, 1), None if dc is None else round(dc, 1)]
        ev['max_duration_diff_seconds'] = self.cfg.max_duration_diff_seconds
        if dh is None or dc is None:
            ev['same'], ev['reason'] = False, '録音の長さが分からない'
        else:
            ev['duration_diff_seconds'] = round(abs(dh - dc), 1)
            if ev['same'] and abs(dh - dc) > self.cfg.max_duration_diff_seconds:
                ev['same'], ev['reason'] = False, '音声は一致したが録音の長さの差が大きい'
        if ev['same']:
            ev['reason'] = '先頭の音声指紋が一致'
        elif 'reason' not in ev:
            ev['reason'] = '先頭の音声指紋が一致しない'
        return ev

    def run(self, history_id: int) -> dict | None:
        """録音に成功した履歴 history_id を、比べる相手と比べて集約する。結果（その履歴の dedupe）を返す。"""
        if not self.cfg.enabled:
            return None
        db = self.svc.db
        h = db.history_entry(history_id)
        if h is None or not comparable(h):
            return None
        comparisons, matches, cut_before = [], [], h['cut']
        durations = {h['id']: duration(Path(h['filepath']))}
        for c in self.candidates(h):
            brief = {'with': c['id'], 'station': c['station'], 'start': c['start'], 'title': c['title']}
            try:
                ev = self.compare(h, c)
            except Exception as e:  # noqa: BLE001 比べられないものは同じとしない
                logger.warning(f'集約の比較に失敗（履歴 {h["id"]} と {c["id"]}）: {e}')
                comparisons.append({**brief, 'same': False, 'error': str(e)})
                continue
            comparisons.append({**brief, **ev})
            if ev['same']:
                durations[c['id']] = duration(Path(c['filepath']))
                matches.append((c, ev))
        with self.svc.lock:
            # 比べるあいだはロックを持たないので、その間に集約・連結・削除された録音は集約しない（ファイルを二重に動かさない）
            h = db.history_entry(history_id)
            if h is None:
                return None
            # 切り出し・トリムで中身が変わった録音も同じ（比べた音声ではなくなっている）
            now = [(c['cut'], db.history_entry(c['id']), ev) for c, ev in matches]
            matches = [(c, ev) for cut, c, ev in now if c is not None and comparable(c) and c['cut'] == cut
                       ] if comparable(h) and h['cut'] == cut_before else []
            d = {**h['dedupe'], 'checked_at': self.svc.now_str(), 'comparisons': comparisons}
            db.set_history_dedupe(h['id'], d)
            if matches:
                group = [h] + [c for c, _ in matches]
                keeper = min(group, key=lambda x: self._keep_key(x, durations, self._preferred(h, x)))
                if keeper['id'] == h['id']:
                    for c, ev in matches:
                        self._merge(c, h, ev)
                else:
                    self._merge(h, keeper, next(ev for c, ev in matches if c['id'] == keeper['id']))
            return db.history_entry(history_id)['dedupe']

    def group_head(self, h: dict) -> dict | None:
        """h が属する集約のまとまりの代表（残した録音）。集約済み（merged / duplicate）なら集約先、そうでなければ h 自身。

        集約先は付け替え（via）で常にまとまりの残した録音を指す。集約先の履歴が消えていれば None。
        """
        if h['dedupe'].get('state') in (MERGED, DUPLICATE):
            return self.svc.db.history_entry(h['dedupe']['into'])
        return h

    def mergeable(self, h: dict) -> str:
        """集約に選べない理由（選べるなら空）。選んだ録音はそのまとまりの代表（group_head）として集約する。

        代表は自動の比べる相手と同じ条件（成功・ファイルがある）を満たすこと。集約済みの録音を選ぶと、
        それを集約した先のまとまりごと集約する（重複ファイルを削除済みでも、代表のファイルがあれば選べる）。
        取り消したもの（restored）は自動では比べないが、手動では指定できる。
        """
        if is_joined(h):
            return f'連結した元（履歴 #{h["concat"]["into"]} に連結済み）'
        head = self.group_head(h)
        if head is None:
            return f'集約先の履歴 #{h["dedupe"].get("into")} がない'
        via = '' if head['id'] == h['id'] else f'集約先の #{head["id"]} の'
        if head['status'] != 'success':
            return f'{via}成功した録音ではない'
        if head['deleted']:
            return f'{via}録音ファイルは削除済み（{head["deleted"]["at"]}）'
        if not head['filepath'] or not Path(head['filepath']).is_file():
            return f'{via}ファイルがない: {head["filepath"]}'
        return ''

    def merge_manual(self, ids: list[int], keep: int | None = None) -> dict:
        """録音履歴 ids を同じ内容として集約する。keep を残し（省略時は自動と同じ順位で決める）、ほかを重複にする。

        集約済みの録音はそのまとまりの代表（group_head）に置き換えて扱う（まとまりごと集約する）。
        keep に集約済みの録音を指定したときも、その代表を残す。
        """
        db = self.svc.db
        ids = list(dict.fromkeys(int(i) for i in ids))
        if len(ids) < 2:
            raise ValueError('集約するには録音を2件以上選ぶ')
        if keep is not None and keep not in ids:
            raise ValueError(f'残す録音（#{keep}）が選んだ録音に含まれていない')
        with self.svc.lock:
            heads = {}
            for i in ids:
                h = db.history_entry(i)
                if h is None:
                    raise LookupError(f'history {i}')
                why = self.mergeable(h)
                if why:
                    raise ValueError(f'履歴 #{i} は集約できない: {why}')
                heads[i] = self.group_head(h)
            group = list({h['id']: h for h in heads.values()}.values())
            if len(group) < 2:
                raise ValueError(f'選んだ録音はすべて既に集約済み（履歴 #{group[0]["id"]} にまとまっている）')
            if keep is None:
                durations = {h['id']: duration(Path(h['filepath'])) for h in group}
                same_rule = all(h.get('rule_id') is not None and h['rule_id'] == group[0]['rule_id'] for h in group)
                preferred = self._preferred(group[0], group[0]) if same_rule else []
                keeper, order = min(group, key=lambda x: self._keep_key(x, durations, preferred)), KEEP_ORDER
            else:
                keeper, order = heads[keep], KEEP_MANUAL
            ev = {**MANUAL_EVIDENCE, 'selected': ids, 'by': 'user'}
            for h in group:
                if h['id'] != keeper['id']:
                    self._merge(h, keeper, ev, order)
            return {'kept': db.history_entry(keeper['id']),
                    'merged': [db.history_entry(h['id']) for h in group if h['id'] != keeper['id']]}

    def _merge(self, loser: dict, keeper: dict, ev: dict, keep_order: str = KEEP_ORDER) -> None:
        """loser を keeper に集約する。ファイルは移すだけで消さない。"""
        db = self.svc.db
        loser = db.history_entry(loser['id'])
        keeper = db.history_entry(keeper['id'])
        src = Path(loser['filepath'])
        with Moves() as mv:
            moved_to = ''
            if self.cfg.action == 'move':
                moved_to = str(mv.quarantine(src, Path(self.cfg.quarantine_dir), loser['id']))
            with db.tx():
                now = self.svc.now_str()
                into = {'into': keeper['id'], 'into_station': keeper['station'], 'into_start': keeper['start'],
                        'into_filepath': keeper['filepath']}
                db.set_history_dedupe(loser['id'], {
                    **loser['dedupe'], 'state': MERGED if moved_to else DUPLICATE, **into,
                    'evidence': ev, 'keep_order': keep_order, 'original_path': str(src), 'moved_to': moved_to, 'at': now})
                merged = [m for m in keeper['dedupe'].get('merged', []) if m['id'] != loser['id']]
                merged.append({'id': loser['id'], 'station': loser['station'], 'start': loser['start'], 'title': loser['title']})
                # loser に集約されていたものは keeper に付け替える（内容は loser と同じ = keeper と同じ）
                for m in loser['dedupe'].get('merged', []):
                    child = db.history_entry(m['id'])
                    if child is None:
                        continue
                    db.set_history_dedupe(child['id'], {**child['dedupe'], **into, 'via': loser['id']})
                    merged.append(m)
                db.set_history_dedupe(keeper['id'], {**keeper['dedupe'], 'state': KEPT, 'merged': merged})
                if loser['dedupe'].get('state') == KEPT:
                    d = db.history_entry(loser['id'])['dedupe']
                    d.pop('merged', None)
                    db.set_history_dedupe(loser['id'], d)
        logger.info(f'集約: 履歴 {loser["id"]}（{loser["station"]} {loser["start"]}）を {keeper["id"]}'
                    f'（{keeper["station"]} {keeper["start"]}）に。BER {ev.get("ber")} 一致 {ev.get("match_ratio")}')

    def restore(self, history_id: int) -> dict:
        """集約を取り消す。移したファイルを元の場所に戻し、以後この録音は比べない。"""
        db = self.svc.db
        with self.svc.lock:
            h = db.history_entry(history_id)
            if h is None:
                raise LookupError(f'history {history_id}')
            d = h['dedupe']
            if d.get('state') not in (MERGED, DUPLICATE):
                raise ValueError('集約した録音ではない')
            if h['deleted']:
                raise ValueError(f'移したファイルは削除済み（{h["deleted"]["at"]}）。集約は取り消せない')
            with Moves() as mv:
                if d.get('moved_to'):
                    src, dst = Path(d['moved_to']), Path(d['original_path'])
                    if not src.is_file():
                        raise ValueError(f'移したファイルがない: {src}')
                    try:
                        mv.relocate(src, dst)
                    except FileExistsError as e:
                        raise ValueError(f'元の場所に別のファイルがある: {dst}') from e
                with db.tx():
                    db.set_history_dedupe(h['id'], {**d, 'state': RESTORED, 'restored_at': self.svc.now_str()})
                    keeper = db.history_entry(d['into'])
                    if keeper is not None:
                        kd = keeper['dedupe']
                        kd['merged'] = [m for m in kd.get('merged', []) if m['id'] != h['id']]
                        if not kd['merged']:
                            kd.pop('merged')
                            kd.pop('state', None)
                        db.set_history_dedupe(keeper['id'], kd)
            return db.history_entry(history_id)

    def _delete(self, h: dict, path: str, by: str) -> None:
        """録音ファイル path を削除し、履歴に削除したことを残す（以後は取り消せない）。"""
        Path(path).unlink(missing_ok=True)
        self.svc.db.set_history_deleted(h['id'], {'at': self.svc.now_str(), 'by': by, 'path': path})

    @staticmethod
    def current_file(h: dict) -> tuple[str, str]:
        """録音ファイルの今の場所と、ないときの理由。重複として移したもの・連結した元は移した先（重複置き場）、削除したものはない。"""
        if h['status'] != 'success' or not h.get('filepath'):
            return '', '録音ファイルがない（録音に失敗した）'
        if h['deleted']:
            return '', f'録音ファイルは削除済み（{h["deleted"]["at"]}）'
        d = h['dedupe']
        if is_joined(h):
            path = h['concat']['moved_to']
        elif d.get('state') == MERGED and d.get('moved_to'):
            path = d['moved_to']
        else:
            path = h['filepath']
        if not Path(path).is_file():
            return '', f'ファイルが見つからない: {path}'
        return path, ''

    def delete_file(self, history_id: int) -> dict:
        """録音履歴の録音ファイル（今の場所。current_file）を削除する。履歴は残し、削除したことを記録する。

        重複として移した録音なら移した先（重複置き場）のファイルを消す（保存期間を待たずに消すのと同じ）。
        残した録音を消しても、それに集約した重複のファイルは重複置き場に残る（取り消せば元の場所に戻る）。
        """
        with self.svc.lock:
            h = self.svc.db.history_entry(history_id)
            if h is None:
                raise LookupError(f'history {history_id}')
            path, why = self.current_file(h)
            if not path:
                raise ValueError(why)
            self._delete(h, path, 'user')
            logger.info(f'録音ファイルを削除: 履歴 {h["id"]} {path}')
            return self.svc.db.history_entry(history_id)

    def purge(self) -> int:
        """quarantine_days を過ぎた、重複置き場のファイル（移した重複・連結した元・切り出し前の元）を削除する（履歴には削除したことを残す）。"""
        days = self.cfg.quarantine_days
        if days <= 0:
            return 0
        before = (self.svc.now() - timedelta(days=days)).strftime(TIME_FMT)
        n = 0
        with self.svc.lock:
            for h in self.svc.db.history_where(
                    "WHERE dedupe LIKE '%\"state\": \"merged\"%' OR json_extract(concat, '$.into') IS NOT NULL"):
                d, c = h['dedupe'], h['concat']
                if h['deleted']:
                    continue
                if is_joined(h):
                    path, at = c['moved_to'], c.get('joined_at', '')
                elif d.get('state') == MERGED and d.get('moved_to'):
                    path, at = d['moved_to'], d.get('at', '')
                else:
                    continue
                if at >= before:
                    continue
                self._delete(h, path, 'quarantine_days')
                n += 1
            n += self.svc.cutter.purge(before)
        return n

    def unchecked(self) -> list[int]:
        """まだ比べていない、比べる範囲内の成功した録音（古い順）。"""
        since = (self.svc.now() - timedelta(days=self.cfg.window_days + self.svc.cfg.recording.timefree_days)
                 ).strftime(TIME_FMT)
        return [h['id'] for h in self.svc.db.history_where("WHERE status = 'success' AND start >= ?", (since,))
                if 'checked_at' not in h['dedupe'] and h['dedupe'].get('state') not in OUT_OF_SCOPE and not in_concat(h)]
