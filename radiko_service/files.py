"""録音ファイルを移す処理。集約（dedupe.py）と連結（concat.py）の、移す・戻す操作はすべてここを通す。

保存先は NAS（CIFS）、重複置き場・作業用の場所はローカルのことがあり、移動は「写して元を消す」になる。
NAS のファイルの所有者はサービスのユーザーと違うことがあり、その場合は時刻などの属性を写せない。
shutil.move は属性を写せないと、写した後・元を消す前に失敗し、元と写しの両方を残す。そのため使わない。

- relocate: 1つのファイルを移す。終わったら移した先だけ、失敗したら元だけがある。上書きしない。属性は写せなくてもよい。
- quarantine: 重複置き場へ移す。名前は <履歴 id>_<元の名前>。あれば _2, _3 … を付ける（重複置き場にあるものには触らない）。
  移した先は履歴に記録するので、名前から探すことはない。
- Moves: いくつかの移動をまとめる。with の中で失敗したら、行った移動を逆の順に戻す。
"""
from __future__ import annotations

import itertools
import logging
import os
import shutil
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)


def relocate(src: Path, dst: Path) -> None:
    """src を dst へ移す。dst に何かあれば FileExistsError（移さない）。"""
    if not src.is_file():
        raise FileNotFoundError(f'移すファイルがない: {src}')
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.open('xb').close()      # 名前を先に取る（確認と移動の間に割り込まれない）
    try:
        try:
            os.rename(src, dst)
            return
        except OSError:         # 別のファイルシステム
            pass
        with src.open('rb') as r, dst.open('wb') as w:
            shutil.copyfileobj(r, w, 1024 * 1024)
            w.flush()
            os.fsync(w.fileno())
            if os.fstat(w.fileno()).st_size != os.fstat(r.fileno()).st_size:
                raise OSError(f'写した大きさが元と合わない: {src} → {dst}')
        try:
            shutil.copystat(src, dst)
        except OSError as e:
            logger.info(f'属性は写せない（中身は写した）: {dst}: {e}')
        src.unlink()
    except BaseException:
        # 元があるときだけ片付ける（元がなければ dst が唯一のファイル）
        if src.is_file():
            dst.unlink(missing_ok=True)
        raise


def quarantine(src: Path, qdir: Path, history_id: int) -> Path:
    """src を重複置き場へ移し、移した先を返す。"""
    qdir.mkdir(parents=True, exist_ok=True)
    for n in itertools.count(1):
        dst = qdir / f'{history_id}_{src.stem}{"" if n == 1 else f"_{n}"}{src.suffix}'
        try:
            relocate(src, dst)
            return dst
        except FileExistsError:
            continue
    raise AssertionError


class Moves:
    """まとめて行う移動。with の中で例外が出たら、行った移動を逆の順に戻して例外をそのまま出す。"""

    def __init__(self):
        self._undo: list[tuple[str, Callable[[], None]]] = []
        self.stuck = False      # 戻せなかったものがある（作業用の場所を消してはいけない）

    def __enter__(self) -> Moves:
        return self

    def relocate(self, src: Path, dst: Path) -> None:
        relocate(src, dst)
        self._undo.append((f'{dst} → {src}', lambda: relocate(dst, src)))

    def quarantine(self, src: Path, qdir: Path, history_id: int) -> Path:
        dst = quarantine(src, qdir, history_id)
        self._undo.append((f'{dst} → {src}', lambda: relocate(dst, src)))
        return dst

    def place(self, src: Path, dst: Path) -> None:
        """作ったファイルを置く。戻すときは消す（元の録音ではない）。"""
        relocate(src, dst)
        self._undo.append((f'{dst} を消す', dst.unlink))

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            for what, undo in reversed(self._undo):
                try:
                    undo()
                except OSError:
                    self.stuck = True
                    logger.exception(f'失敗した操作を戻せない: {what}')
        return False
