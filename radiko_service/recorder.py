"""録音実行。rec_radiko_ts を呼び、連結・タグ付け・保存を行う（録音エンジンは現行と同じ）。"""
from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

import requests
from mutagen.mp4 import MP4, MP4Cover

from .models import Reservation

logger = logging.getLogger(__name__)


class RecordError(RuntimeError):
    """録音の失敗。メッセージは履歴に残す理由。"""


def mask(args: list[str]) -> list[str]:
    out = list(args)
    for i, v in enumerate(out[:-1]):
        if v in ('-m', '-p'):
            out[i + 1] = '***'
    return out


class Recorder:
    def __init__(self, rec_radiko_ts_sh: Path, tmp_dir: Path, storage_dir: Path,
                 radiko_email: str = '', radiko_pw: str = '', timeout_minutes: int = 45,
                 http_timeout: int = 30):
        self.sh = Path(rec_radiko_ts_sh)
        self.tmp_dir = Path(tmp_dir)
        self.storage_dir = Path(storage_dir)
        self.email = radiko_email
        self.pw = radiko_pw
        self.timeout = timeout_minutes * 60
        self.http_timeout = http_timeout

    def record(self, parts: list[Reservation], tags: dict, img: str) -> Path:
        """放送（複数なら連結）を録音して保存先に置く。戻り値は保存したファイル。"""
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        dst = self.destination(tags)
        work = Path(tempfile.mkdtemp(prefix='rec_', dir=self.tmp_dir))
        try:
            files = [self._rec_one(p, work / f'part{i}.m4a') for i, p in enumerate(parts)]
            if len(files) > 1:
                out = work / 'joined.m4a'
                self._concat(files, out)
            else:
                out = files[0]
            try:
                self._tag(out, tags, self._artwork(img))
            except Exception as e:  # noqa: BLE001
                raise RecordError(f'タグ設定でエラー: {e}') from e
            try:
                return self._place(out, dst, parts[0])
            except OSError as e:
                raise RecordError(f'保存先への移動でエラー: {e}') from e
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def destination(self, tags: dict) -> Path:
        base = self.storage_dir.resolve()
        dst = (base / tags['storage_dir'] / tags['filename']).resolve()
        if base not in dst.parents:
            raise RecordError(f'保存先が storage_dir の外になる: {tags["storage_dir"]}/{tags["filename"]}')
        return dst

    def _rec_one(self, p: Reservation, out: Path) -> Path:
        url = f'https://radiko.jp/#!/ts/{p.station}/{p.start}'
        args = [str(self.sh), '-u', url, '-o', str(out)]
        if self.email and self.pw:
            args += ['-m', self.email, '-p', self.pw]
        logger.info(f'rec: {mask(args)}')
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=self.timeout)
        except subprocess.TimeoutExpired as e:
            raise RecordError(f'[{p.station} {p.start}] rec_radiko_ts がタイムアウト（{self.timeout // 60}分）') from e
        except OSError as e:
            raise RecordError(f'rec_radiko_ts を起動できない: {e}') from e
        if r.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            detail = (r.stderr or r.stdout or '').strip().splitlines()[-3:]
            raise RecordError(f'[{p.station} {p.start}] rec_radiko_ts が失敗（終了コード {r.returncode}）: '
                              + ' / '.join(detail))
        return out

    def _concat(self, files: list[Path], out: Path) -> None:
        lst = out.with_suffix('.txt')
        lst.write_text(''.join(f"file '{f}'\n" for f in files), encoding='utf-8')
        r = subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 'concat', '-safe', '0',
                            '-i', str(lst), '-c', 'copy', str(out)], capture_output=True, text=True)
        if r.returncode != 0:
            raise RecordError(f'結合でエラー: {r.stderr.strip()[-300:]}')

    def _artwork(self, img: str) -> bytes | None:
        if not img:
            return None
        try:
            r = requests.get(img, timeout=self.http_timeout)
        except requests.RequestException as e:
            logger.warning(f'アートワーク取得失敗: {e}')
            return None
        return r.content if r.status_code == 200 else None

    def _tag(self, path: Path, tags: dict, artwork: bytes | None) -> None:
        mp4 = MP4(path)
        if mp4.tags is None:
            mp4.add_tags()
        mp4.tags['\xa9alb'] = tags['album']
        mp4.tags['\xa9nam'] = tags['title']
        mp4.tags['\xa9ART'] = tags['artist']
        if artwork:
            mp4.tags['covr'] = [MP4Cover(artwork)]
        mp4.save()

    def _place(self, src: Path, dst: Path, first: Reservation) -> Path:
        """既存の録音は上書きしない。同名があれば局コードと開始時刻を付ける（現行と同じ付け方）。"""
        dst.parent.mkdir(parents=True, exist_ok=True)
        candidate, index = dst, 0
        while True:
            try:
                target = candidate.open('xb')
                break
            except FileExistsError:
                index += 1
                suffix = f'_{first.station}_{first.start}' + (f'_{index}' if index > 1 else '')
                candidate = dst.with_name(f'{dst.stem}{suffix}{dst.suffix}')
        try:
            with target, src.open('rb') as reader:
                shutil.copyfileobj(reader, target)
        except BaseException:
            candidate.unlink(missing_ok=True)
            raise
        return candidate
