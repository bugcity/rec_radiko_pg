"""録音の切り出し（ルールの「残す範囲」）。録音したファイルから範囲だけを残し、切り出し前の元ファイルは重複置き場へ移す。

残す範囲（Rule.keep_range）: {"start": 分, "end": 分}。未指定（None）なら全部残す。
- 分は録音ファイルの先頭（= 放送開始）から数える。連続する枠を1ファイルに連結して録音したときは、連結後のファイル全体の
  先頭（= 最初の枠の開始）から数える（枠の間に隙間があれば、隙間は録音に入らないので数えない）。
- 範囲は録音したルールの設定。ルールの写し（この回だけ・参照を切った予約・再録音）も同じ形で持つので、区別しない。

切り出し（Cutter.run）は録音に成功した直後、内容による集約（dedupe.py）の前に行う。
- 集約は「保存先にあるファイル」どうしを比べるので、範囲のある録音は切り出した後の音声で比べる。同じ範囲なら同じ放送回は
  これまでと同じく集約される。範囲が違うもの・切り出したものと全部残したものは、音声か長さが違うので集約されない
  （切り出した方を残して、全部残すはずの録音を重複置き場へ移すことはない）。
- 録音履歴の連結（concat.py）は利用者が選んだファイルをそのままつなぐ操作で、つないだ結果をもう一度切り出すことはない。

形式は変えず（再エンコードしない）、タグ（アートワークを含む）は元のファイルから写す。切り出したファイルは元と同じパスに置く。
「作業用の場所に作る → 元を重複置き場へ移す → 空いた場所に置く」の順で行い、失敗したら元のファイルをそのまま残す
（移す・戻すは files.py。集約・連結と同じ）。切り出せなくても録音は成功のままで、理由を履歴に残す。

記録（history.cut）。範囲のない録音は空。状態はキーの有無だけで決まる。
- range: 録音したルールの残す範囲。成功した録音でこれだけなら、まだ切り出していない（起動時の recover で続きを行う）。
  失敗した録音にも残し、再録音するときの範囲にする。
- 切り出した: made_at、moved_to（元のファイルの重複置き場での場所）、seconds（切り出し前・後の長さ）。
  元のファイルを保存期間（quarantine_days）で消したら original_deleted {at, by, path}（以後は元に戻せない）。
  元に戻したら undone_at。
- 切り出せなかった: failed_at、reason。

元に戻す（undo）: 元のファイルを元の場所に戻し、切り出したファイルを消す。連結・集約に入っている間は、連結と同じく
先にそちらを取り消す。切り出したファイルを削除した後でも、元のファイルがあれば戻せる（録音ファイルがある状態に戻る）。
"""
from __future__ import annotations

import logging
import math
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from .concat import DEDUPE_GROUP, LENGTH_TOLERANCE, copy_tags, is_joined, length
from .files import Moves

if TYPE_CHECKING:
    from .core import Service

logger = logging.getLogger(__name__)

# 範囲の終わりが録音の長さを超えてよい秒数。放送の終わりまでの範囲で、録音が数秒短い（配信の区切りは5秒）だけの分
END_TOLERANCE = 5.0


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
            work = self._workdir('cut_')
            try:
                out, seconds = self._build(Path(h['filepath']), h['cut']['range'], work)
                self._commit(h, out, seconds)
            finally:
                shutil.rmtree(work, ignore_errors=True)
        except Exception as e:  # noqa: BLE001 切り出しの失敗で録音を失敗にしない
            logger.warning(f'切り出せない: 履歴 {history_id}: {e}', exc_info=not isinstance(e, CutError))
            db.set_history_cut(history_id, {**h['cut'], 'failed_at': self.svc.now_str(), 'reason': str(e)})
        return db.history_entry(history_id)['cut']

    def _build(self, src: Path, r: dict, work: Path) -> tuple[Path, list[float]]:
        """作業用の場所に切り出したファイルを作り、長さとタグまで確かめる。"""
        total = length(src)
        why = outside(r, total)
        if why:
            raise CutError(why)
        start, want = r['start'] * 60, min(r['end'] * 60, total) - r['start'] * 60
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
        copy_tags(src, out)
        return out, [round(total, 1), round(got, 1)]

    def _commit(self, before: dict, out: Path, seconds: list[float]) -> None:
        """元のファイルを重複置き場へ移し、切り出したファイルを元の場所に置き、記録する。途中で失敗したら戻す。"""
        svc, db = self.svc, self.svc.db
        with svc.lock:
            h = db.history_entry(before['id'])
            # 作るあいだはロックを持たないので、その間に利用者が操作した録音は切り出さない
            if h is None or any(h[k] != before[k] for k in ('filepath', 'deleted', 'concat', 'dedupe', 'cut')):
                raise CutError('切り出しているあいだに録音が操作された')
            path = Path(h['filepath'])
            with Moves() as mv:
                moved_to = mv.quarantine(path, self.qdir, h['id'])
                mv.place(out, path)
                db.set_history_cut(h['id'], {**h['cut'], 'made_at': svc.now_str(), 'moved_to': str(moved_to),
                                             'seconds': seconds})
        logger.info(f'切り出し: 履歴 {h["id"]} {describe_range(h["cut"]["range"])} {path}（元: {moved_to}）')

    # ---------- 元に戻す ----------

    def undoable(self, h: dict) -> str:
        """切り出しを元に戻せない理由（戻せるなら空）。"""
        c = h['cut']
        if not is_cut(h):
            return '切り出した録音ではない'
        if is_joined(h):
            return f'この録音を連結した（履歴 #{h["concat"]["into"]}）。先に連結を取り消す'
        if h['dedupe'].get('state') in DEDUPE_GROUP:
            return '内容による集約のまとまりに入っている。先に集約を取り消す'
        if 'original_deleted' in c:
            return f'元のファイルは削除済み（{c["original_deleted"]["at"]}）'
        if not Path(c['moved_to']).is_file():
            return f'元のファイルがない: {c["moved_to"]}'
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
