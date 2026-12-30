"""録音の切り出し。録音したファイルから範囲だけを残し、切り出し前の元ファイル（オリジナル）は重複置き場へ移す。

範囲の決め方は2つで、切り出し・記録・元に戻す・期限での削除は同じ。
- ルールの「残す範囲」: 録音の直後に自動で切り出す（run）
- トリム: 録音履歴から、聞きながら決めた範囲で切り出す・切り出し直す（trim）

残す範囲（Rule.keep_range）: {"start": 分, "end": 分}。未指定（None）なら全部残す。
- 分は録音ファイルの先頭（= 放送開始）から数える。連続する枠を1ファイルに連結して録音したときは、連結後のファイル全体の
  先頭（= 最初の枠の開始）から数える（枠の間に隙間があれば、隙間は録音に入らないので数えない）。
- 範囲は録音したルールの設定。ルールの写し（この回だけ・参照を切った予約・再録音）も同じ形で持つので、区別しない。

切り出し（Cutter.run）は録音に成功した直後、内容による集約（dedupe.py）の前に行う。
- 集約は「保存先にあるファイル」どうしを比べるので、範囲のある録音は切り出した後の音声で比べる。同じ範囲なら同じ放送回は
  これまでと同じく集約される。範囲が違うもの・切り出したものと全部残したものは、音声か長さが違うので集約されない
  （切り出した方を残して、全部残すはずの録音を重複置き場へ移すことはない）。
- 録音履歴の連結（concat.py）は利用者が選んだファイルをそのままつなぐ操作で、つないだ結果をもう一度切り出すことはない。

トリム（Cutter.trim）の範囲は、基準のファイル（base）の先頭からの秒。
- 基準は、オリジナルが残っていればオリジナル、なければ今の録音ファイル（切り出していない・元に戻した・オリジナルが期限で消えた）。
  だから、切り出した録音を今の範囲の外へ広げることもできる。
- 基準がオリジナルなら、切り出したファイルだけを作り直して置き換える（オリジナルは動かさない）。基準が今のファイルなら、
  ルールの切り出しと同じく、それをオリジナルとして重複置き場へ移す。
- 対象は、録音ファイルが元の場所にある録音。重複として移したもの・連結した元は、先に集約・連結を取り消す。
- 再録音には引き継がない（トリムはそのファイルの編集。再録音の範囲はルールの range）。

形式は変えず（再エンコードしない）、タグ（アートワークを含む）は置き換える前のファイルから写す。切り出したファイルは元と同じパスに置く。
「作業用の場所に作る → 元を重複置き場へ移す → 空いた場所に置く」の順で行い、失敗したら元のファイルをそのまま残す
（移す・戻すは files.py。集約・連結と同じ）。切り出せなくても録音は成功のままで、理由を履歴に残す。

記録（history.cut）。範囲のない録音は空。状態はキーの有無だけで決まる。
- range: 録音したルールの残す範囲（分）。ルールに範囲がなければない。成功した録音でこれだけなら、まだ切り出していない（起動時の recover で続きを行う）。
  失敗した録音にも残し、再録音するときの範囲にする。
- 切り出した: made_at（最後に切り出した時刻。オリジナルの保存期間はここから数える）、moved_to（元のファイルの重複置き場での場所）、
  seconds（切り出し前・後の長さ）。トリムしたら trim {start, end}（秒）。今の範囲は trim、なければ range（kept）。
  元のファイルを保存期間（quarantine_days）で消したら original_deleted {at, by, path}（以後は元に戻せない）。
  元に戻したら undone_at。
- 切り出せなかった: failed_at、reason。

元に戻す（undo）: 元のファイルを元の場所に戻し、切り出したファイルを消す。トリムを重ねていても、戻るのは切り出す前。
録音ファイルが元の場所にない間（連結した元・重複として移した）は、先に連結・集約を取り消す。切り出したファイルを削除した後でも、元のファイルがあれば戻せる（録音ファイルがある状態に戻る）。
"""
from __future__ import annotations

import logging
import math
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from .concat import LENGTH_TOLERANCE, ConcatError, copy_tags, is_joined, length
from .dedupe import MERGED
from .files import Moves

if TYPE_CHECKING:
    from .core import Service

logger = logging.getLogger(__name__)

# 範囲の終わりが録音の長さを超えてよい秒数。放送の終わりまでの範囲で、録音が数秒短い（配信の区切りは5秒）だけの分
END_TOLERANCE = 5.0
# トリムで残せる最短の秒数と、「全体」とみなす端の誤差（画面の表示は0.1秒単位）
MIN_TRIM = 1.0
WHOLE_TOLERANCE = 0.1


class CutError(RuntimeError):
    """切り出せない理由（元のファイルは変えていない）。"""


# ---------- 残す範囲 ----------

def validate_range(r) -> None:
    """残す範囲（None なら指定なし）。不正なら ValueError。"""
    if r is None:
        return
    if not isinstance(r, dict) or set(r) != {'start', 'end'}:
        raise ValueError('keep_range は {"start": 分, "end": 分}（指定しないなら null）')
    for k, label in (('start', '開始'), ('end', '終了')):
        v = r[k]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError(f'残す範囲の{label}（keep_range.{k}）は数（分）で指定する')
        if v < 0:
            raise ValueError(f'残す範囲の{label}（keep_range.{k}）は0以上')
    if r['start'] >= r['end']:
        raise ValueError(f'残す範囲は開始（{r["start"]:g}分）より終了（{r["end"]:g}分）を後にする')


def describe_range(r: dict) -> str:
    return f'{r["start"]:g}分〜{r["end"]:g}分'


def outside(r: dict, seconds: float) -> str:
    """長さ seconds の録音から範囲を切り出せない理由（切り出せるなら空）。"""
    if r['end'] * 60 > seconds + END_TOLERANCE or r['start'] * 60 >= seconds:
        return f'残す範囲（{describe_range(r)}）が録音の長さ（{seconds / 60:.1f}分）を超える'
    return ''


def preview(r: dict | None, seconds: float) -> dict | None:
    """録音する前の表示用（dry-run・予約予定）。seconds は放送の長さ。warning は切り出せない見込みの理由。"""
    return None if r is None else {**r, 'warning': outside(r, seconds)}


# ---------- 切り出し ----------

def is_cut(h: dict) -> bool:
    """切り出した録音（元に戻していない）。"""
    c = h['cut']
    return 'made_at' in c and 'undone_at' not in c


def kept(c: dict) -> tuple[float, float]:
    """切り出した録音の今の範囲（オリジナルの先頭からの秒）。"""
    if 'trim' in c:
        return c['trim']['start'], c['trim']['end']
    return c['range']['start'] * 60, c['range']['end'] * 60


def clock(seconds: float) -> str:
    """分:秒.0.1秒（画面のトリムと同じ書き方）。"""
    m, t = divmod(round(seconds * 10), 600)
    return f'{m}:{t // 10:02}.{t % 10}'


def validate_trim(start, end) -> None:
    for v, label in ((start, '開始'), (end, '終了')):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise ValueError(f'トリムの{label}は0以上の数（秒）で指定する')
    if end - start < MIN_TRIM:
        raise ValueError(f'トリムの終了（{clock(end)}）は開始（{clock(start)}）より{MIN_TRIM:g}秒以上後にする')


class Cutter:
    def __init__(self, svc: Service):
        self.svc = svc

    @property
    def qdir(self) -> Path:
        return Path(self.svc.cfg.dedupe.quarantine_dir)

    def _workdir(self, prefix: str) -> Path:
        tmp = Path(self.svc.cfg.tmp_dir)
        tmp.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=prefix, dir=tmp))

    def pending(self) -> list[int]:
        """切り出しの途中でサービスが止まった録音。"""
        return [h['id'] for h in self.svc.db.history_where("WHERE status = 'success' AND json_extract(cut, '$.range') IS NOT NULL")
                if set(h['cut']) == {'range'}]

    def run(self, history_id: int) -> dict:
        """録音 history_id を残す範囲に切り出す。切り出せなければ理由を記録する。履歴の cut を返す。"""
        db = self.svc.db
        h = db.history_entry(history_id)
        if set(h['cut']) != {'range'}:      # 範囲がない・もう済んだ
            return h['cut']
        try:
            src, r = Path(h['filepath']), h['cut']['range']
            why = outside(r, length(src))
            if why:
                raise CutError(why)
            self._cut(h, src, r['start'] * 60, r['end'] * 60, {'range': r})
        except Exception as e:  # noqa: BLE001 切り出しの失敗で録音を失敗にしない
            logger.warning(f'切り出せない: 履歴 {history_id}: {e}', exc_info=not isinstance(e, CutError))
            db.set_history_cut(history_id, {**h['cut'], 'failed_at': self.svc.now_str(), 'reason': str(e)})
        return db.history_entry(history_id)['cut']

    def _cut(self, h: dict, src: Path, start: float, end: float, record: dict) -> None:
        """src の start〜end 秒を切り出して録音 h のファイルにする。record は履歴の cut に残す範囲。"""
        work, mv = self._workdir('cut_'), Moves()
        try:
            out, seconds = self._build(src, start, end, Path(h['filepath']), work)
            self._commit(h, src, out, work, mv, {**record, 'seconds': seconds})
        finally:
            if not mv.stuck:        # 戻せなかった切り出したファイルが残っていれば消さない
                shutil.rmtree(work, ignore_errors=True)

    def _build(self, src: Path, start: float, end: float, tags_from: Path, work: Path) -> tuple[Path, list[float]]:
        """作業用の場所に切り出したファイルを作り、長さとタグまで確かめる。"""
        total = length(src)
        want = min(end, total) - start
        out = work / f'cut{src.suffix}'
        args = ['ffmpeg', '-nostdin', '-v', 'error', '-ss', f'{start:.3f}', '-i', str(src), '-t', f'{want:.3f}',
                '-map', '0:a:0', '-c', 'copy', str(out)]
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=3600)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise CutError(f'ffmpeg を実行できない: {e}') from e
        if p.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
            raise CutError(f'切り出しでエラー: {(p.stderr or "").strip()[-300:]}')
        got = length(out)
        if abs(got - want) > LENGTH_TOLERANCE:
            raise CutError(f'切り出した長さ（{got:.1f}秒）が残す範囲（{want:.1f}秒）と合わない')
        try:
            copy_tags(tags_from, out)
        except Exception as e:  # noqa: BLE001
            raise CutError(f'タグを写せない: {e}') from e
        return out, [round(total, 1), round(got, 1)]

    def _commit(self, before: dict, src: Path, out: Path, work: Path, mv: Moves, record: dict) -> None:
        """切り出したファイル out を録音の場所に置き、記録する。途中で失敗したら戻す。

        src が今の録音ファイルなら、それをオリジナルとして重複置き場へ移す。src がオリジナルなら、今の（切り出した）
        ファイルを作業用の場所へよけて、out と入れ替える。
        """
        svc, db = self.svc, self.svc.db
        with svc.lock:
            h = db.history_entry(before['id'])
            # 作るあいだはロックを持たないので、その間に利用者が操作した録音は切り出さない
            if h is None or any(h[k] != before[k] for k in ('filepath', 'deleted', 'concat', 'dedupe', 'cut')):
                raise CutError('切り出しているあいだに録音が操作された')
            path = Path(h['filepath'])
            with mv:
                if src == path:
                    moved_to = mv.quarantine(path, self.qdir, h['id'])
                else:
                    moved_to = src
                    mv.relocate(path, work / f'before{path.suffix}')
                mv.place(out, path)
                rec = {**record, 'made_at': svc.now_str(), 'moved_to': str(moved_to)}
                db.set_history_cut(h['id'], rec)
        logger.info(f'切り出し: 履歴 {h["id"]} {"〜".join(clock(t) for t in kept(rec))} {path}（元: {moved_to}）')

    # ---------- トリム ----------

    @staticmethod
    def original(h: dict) -> tuple[str, str]:
        """オリジナル（切り出し前の元のファイル）の場所と、ないときの理由。"""
        c = h['cut']
        if not is_cut(h):
            return '', '切り出した録音ではない'
        if 'original_deleted' in c:
            return '', f'元のファイルは削除済み（{c["original_deleted"]["at"]}）'
        if not Path(c['moved_to']).is_file():
            return '', f'元のファイルがない: {c["moved_to"]}'
        return c['moved_to'], ''

    @staticmethod
    def _away(h: dict) -> str:
        """録音ファイルが元の場所にない（置き換えられない）理由。"""
        if is_joined(h):
            return f'この録音を連結した（履歴 #{h["concat"]["into"]}）。先に連結を取り消す'
        if 'undone_at' in h['concat']:
            return '取り消した連結の結果'
        if h['dedupe'].get('state') == MERGED:
            return f'重複として集約した録音（残したのは履歴 #{h["dedupe"]["into"]}）。先に集約を取り消す'
        return ''

    def trimmable(self, h: dict) -> str:
        """トリムできない理由（できるなら空）。"""
        if h['status'] != 'success' or not h['filepath']:
            return '録音ファイルがない（録音に失敗した）'
        why = self._away(h)
        if why:
            return why
        if h['deleted']:
            return f'録音ファイルは削除済み（{h["deleted"]["at"]}）' + (
                '。先に切り出しを元に戻す' if self.original(h)[0] else '')
        if set(h['cut']) == {'range'}:
            return '録音後の切り出しがまだ終わっていない'
        if not Path(h['filepath']).is_file():
            return f'ファイルが見つからない: {h["filepath"]}'
        return ''

    def _trim_target(self, history_id: int) -> tuple[dict, Path]:
        """トリムする録音と、基準のファイル。"""
        h = self.svc.db.history_entry(history_id)
        if h is None:
            raise LookupError(f'history {history_id}')
        why = self.trimmable(h)
        if why:
            raise ValueError(f'トリムできない: {why}')
        return h, Path(self.original(h)[0] or h['filepath'])

    def trim_state(self, history_id: int) -> dict:
        """トリム画面の初期値。start / end / seconds（全体の長さ）は基準のファイルの先頭からの秒。"""
        h, base = self._trim_target(history_id)
        try:
            total = length(base)
        except ConcatError as e:
            raise CutError(str(e)) from e
        cut = str(base) != h['filepath']
        start, end = kept(h['cut']) if cut else (0.0, total)
        return {'id': h['id'], 'base': str(base), 'original': cut, 'seconds': total, 'start': start, 'end': min(end, total),
                'filepath': h['filepath'], 'quarantine_dir': str(self.qdir),
                'quarantine_days': self.svc.cfg.dedupe.quarantine_days}

    def trim(self, history_id: int, start: float, end: float, base: str | None = None) -> dict:
        """録音を基準のファイルの start〜end 秒にする。base は範囲を決めたときの基準（変わっていれば秒の意味が違うので断る）。"""
        validate_trim(start, end)
        h, src = self._trim_target(history_id)
        if base is not None and base != str(src):
            raise ValueError('範囲を決めているあいだに録音が変わった。トリムを開き直す')
        try:
            total = length(src)
            if end > total + END_TOLERANCE or start > total - MIN_TRIM:
                raise CutError(f'範囲（{clock(start)}〜{clock(end)}）が録音の長さ（{clock(total)}）を超える')
            end = min(end, total)
            if str(src) == h['filepath'] and start <= WHOLE_TOLERANCE / 2 and end >= total - WHOLE_TOLERANCE:
                raise ValueError('範囲が録音の全体なので、切り出すところがない')
            keep = {'range': h['cut']['range']} if 'range' in h['cut'] else {}
            self._cut(h, src, start, end, {**keep, 'trim': {'start': round(start, 3), 'end': round(end, 3)}})
        except (ConcatError, OSError) as e:
            raise CutError(f'トリムできない: {e}') from e
        return self.svc.db.history_entry(history_id)

    # ---------- 元に戻す ----------

    def undoable(self, h: dict) -> str:
        """切り出しを元に戻せない理由（戻せるなら空）。"""
        if not is_cut(h):
            return '切り出した録音ではない'
        why = self._away(h) or self.original(h)[1]
        if why:
            return why
        if h['deleted'] and Path(h['filepath']).exists():
            return f'元の場所に別のファイルがある: {h["filepath"]}'
        return ''

    def undo(self, history_id: int) -> dict:
        """切り出しを元に戻す。元のファイルを元の場所に戻し、切り出したファイルを消す。"""
        svc, db = self.svc, self.svc.db
        with svc.lock:
            h = db.history_entry(history_id)
            if h is None:
                raise LookupError(f'history {history_id}')
            why = self.undoable(h)
            if why:
                raise ValueError(f'切り出しを元に戻せない: {why}')
            path = Path(h['filepath'])
            work = self._workdir('uncut_')
            mv = Moves()
            try:
                with mv:
                    if path.is_file():
                        mv.relocate(path, work / path.name)
                    mv.relocate(Path(h['cut']['moved_to']), path)
                    with db.tx():
                        db.set_history_cut(h['id'], {**h['cut'], 'undone_at': svc.now_str()})
                        db.set_history_deleted(h['id'], {})
            except OSError as e:
                raise CutError(f'切り出しを元に戻せない: {e}') from e
            finally:
                if not mv.stuck:        # 戻せなかった切り出したファイルが残っていれば消さない
                    shutil.rmtree(work, ignore_errors=True)
            logger.info(f'切り出しを元に戻した: 履歴 {h["id"]} {path}')
            return db.history_entry(history_id)

    def purge(self, before: str) -> int:
        """before より前に切り出した録音の、重複置き場の元のファイルを削除する（dedupe.Deduper.purge から）。"""
        db, n = self.svc.db, 0
        for h in db.history_where("WHERE json_extract(cut, '$.made_at') < ?", (before,)):
            c = h['cut']
            if not is_cut(h) or 'original_deleted' in c:
                continue
            Path(c['moved_to']).unlink(missing_ok=True)
            db.set_history_cut(h['id'], {**c, 'original_deleted': {
                'at': self.svc.now_str(), 'by': 'quarantine_days', 'path': c['moved_to']}})
            n += 1
        return n
