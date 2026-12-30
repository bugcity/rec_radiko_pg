"""録音履歴の連結。選んだ録音を開始時刻順に1つのファイルにつなぐ（内容による集約 dedupe.py とは別の操作）。

集約は「同じ内容の録音のうち1つを残す」、連結は「別の部分の録音をつないで1つにする」。どちらも元のファイルは
消さずに重複置き場（dedupe.quarantine_dir）へ移し、保存期間（quarantine_days）を過ぎたら削除する。それまでは取り消せる。

記録（history.concat）。1つの録音は「連結の結果」と「連結した元」の両方になれる（結果をさらに連結した場合）ので、
2つの役割を別のキーで持つ。状態はキーの有無だけで決まる。
- 連結の結果: sources（元の録音。開始順）、made_at、method（copy: そのままつないだ / reencode: 形式を揃えて再エンコード）。
  取り消したら undone_at を付ける（ファイルは消し、history.deleted に by: concat_undo で残す）。
- 連結した元: into（結果の履歴 id）、original_path（元の場所）、moved_to（重複置き場）、joined_at。
  取り消したら into 等を外し、returned に {into, joined_at, undone_at} を足す（元の場所に戻ったので普通の録音）。
- 録音履歴の一覧に出すのは「連結した元でも、取り消した結果でもない」録音（db.history）。連結の結果は1件として出る。

連結する（join）録音の条件（joinable）: 成功した録音で、ファイルが元の場所にあり（削除済み・重複置き場にない）、
連結した元ではなく、内容による集約のまとまりに入っていない（merged / duplicate / kept でない）。
集約と連結は同じ録音に重ねない（集約のまとまりの代表や集約先がつながった先で変わらないように）。
取り消し（undo）も同じ定義の逆向き: 結果が連結した元でなく、集約のまとまりに入っていないこと。
内容による集約の自動の比較は、連結の結果・連結した元を比べない（連結は利用者の編集で、放送ごとの録音ではない）。

連結後のタグ・保存先・ファイル名は先頭（最も早い開始）の録音のもの。ファイルは先頭の録音の場所に置く。
失敗したら元のファイル・履歴は変えない（作業用の場所で作って確かめてから入れ替え、入れ替えの途中の失敗は戻す）。

二重実行: 連結（join）は1つずつ行う（join_lock）。後から来た連結は先の連結が終わるのを待ち、同じ録音の組がすでに
1つに連結されていれば、何もせずその結果を返す（existing）。一部だけ重なる組は「連結した元」なので選べない（理由を返す）。
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from mutagen import File as MutagenFile

if TYPE_CHECKING:
    from .core import Service

logger = logging.getLogger(__name__)

COPY, REENCODE = 'copy', 'reencode'
UNDO_BY = 'concat_undo'
# 内容による集約のまとまりに入っている状態（dedupe.MERGED / DUPLICATE / KEPT）
DEDUPE_GROUP = ('merged', 'duplicate', 'kept')
ENCODERS = {'aac': 'aac', 'mp3': 'libmp3lame', 'opus': 'libopus', 'vorbis': 'libvorbis', 'flac': 'flac'}
# 連結した長さと元の長さの合計の差の許容（秒）。形式の境目で数フレームずれる分
LENGTH_TOLERANCE = 2.0


class ConcatError(RuntimeError):
    """連結・取り消しの失敗（元のファイル・履歴は変えていない）。"""


def is_joined(h: dict) -> bool:
    """連結した元（ファイルは重複置き場）。"""
    return 'into' in (h.get('concat') or {})


def is_result(h: dict) -> bool:
    """連結の結果（取り消していない）。"""
    c = h.get('concat') or {}
    return bool(c.get('sources')) and not c.get('undone_at')


def probe(path: Path) -> dict:
    r = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a:0', '-show_entries',
                        'stream=codec_name,sample_rate,channels,bit_rate', '-of', 'json', str(path)],
                       capture_output=True, text=True, timeout=120)
    streams = json.loads(r.stdout or '{}').get('streams') if r.returncode == 0 else None
    if not streams:
        raise ConcatError(f'音声として読めない: {path}: {(r.stderr or "").strip()[-200:]}')
    s = streams[0]
    return {'codec': s.get('codec_name', ''), 'sample_rate': int(s.get('sample_rate') or 0),
            'channels': int(s.get('channels') or 0), 'bit_rate': int(s.get('bit_rate') or 0)}


def length(path: Path) -> float:
    try:
        f = MutagenFile(path)
        if f is not None and f.info and f.info.length:
            return float(f.info.length)
    except Exception:  # noqa: BLE001
        pass
    raise ConcatError(f'録音の長さが分からない: {path}')


def copy_tags(src: Path, dst: Path) -> None:
    """src のタグ（アートワークを含む）をそのまま dst に写す。"""
    s, d = MutagenFile(src), MutagenFile(dst)
    if s is None or d is None:
        raise ConcatError('タグを写せない形式')
    if s.tags is None:
        return
    if d.tags is None:
        d.add_tags()
    for k, v in s.tags.items():
        d.tags[k] = v
    d.save()


def move(src: Path, dst: Path) -> None:
    """src を dst へ移す。dst に何かあれば移さない（上書きしない）。"""
    if dst.exists():
        raise ConcatError(f'移す先に別のファイルがある: {dst}')
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))


class Concatenator:
    def __init__(self, svc: Service):
        self.svc = svc
        # 連結を直列にする。作るあいだも持つので、ほかの操作を止めないよう svc.lock とは分ける（取る順は join_lock → svc.lock）
        self.join_lock = threading.Lock()

    @property
    def qdir(self) -> Path:
        return Path(self.svc.cfg.dedupe.quarantine_dir)

    # ---------- 条件 ----------

    @staticmethod
    def joinable(h: dict) -> str:
        """連結に選べない理由（選べるなら空）。"""
        if h['status'] != 'success' or not h.get('filepath'):
            return '成功した録音ではない'
        if h['deleted']:
            return f'録音ファイルは削除済み（{h["deleted"]["at"]}）'
        if is_joined(h):
            return f'連結した元（履歴 #{h["concat"]["into"]} に連結済み）'
        st = h['dedupe'].get('state')
        if st in DEDUPE_GROUP:
            return '重複として集約した録音' if st != 'kept' else '重複を集約して残した録音（集約を取り消してから）'
        if not Path(h['filepath']).is_file():
            return f'ファイルが見つからない: {h["filepath"]}'
        return ''

    def undoable(self, h: dict) -> str:
        """連結を取り消せない理由（取り消せるなら空）。"""
        if not is_result(h):
            return '連結した録音ではない'
        if is_joined(h):
            return f'この録音をさらに連結した（履歴 #{h["concat"]["into"]}）。先にそちらを取り消す'
        if h['dedupe'].get('state') in DEDUPE_GROUP:
            return '内容による集約のまとまりに入っている。先に集約を取り消す'
        result_file = '' if h['deleted'] else h['filepath']
        for s in h['concat']['sources']:
            src = self.svc.db.history_entry(s['id'])
            if src is None:
                return f'連結した元の履歴 #{s["id"]} がない'
            c = src.get('concat') or {}
            if c.get('into') != h['id']:
                return f'履歴 #{s["id"]} はこの録音に連結した元ではない'
            if src['deleted']:
                return f'連結した元 #{s["id"]} のファイルは削除済み（{src["deleted"]["at"]}）'
            if not Path(c['moved_to']).is_file():
                return f'連結した元 #{s["id"]} のファイルがない: {c["moved_to"]}'
            if Path(c['original_path']).exists() and c['original_path'] != result_file:
                return f'元の場所に別のファイルがある: {c["original_path"]}'
        return ''

    # ---------- 計画（確認ダイアログと実行で同じものを使う） ----------

    def plan(self, ids: list[int]) -> dict:
        """ids を連結したときの順序・保存先・方法。連結できなければ ValueError / LookupError。"""
        ids = list(dict.fromkeys(int(i) for i in ids))
        if len(ids) < 2:
            raise ValueError('連結するには録音を2件以上選ぶ')
        items = []
        for i in ids:
            h = self.svc.db.history_entry(i)
            if h is None:
                raise LookupError(f'history {i}')
            why = self.joinable(h)
            if why:
                raise ValueError(f'履歴 #{i} は連結できない: {why}')
            items.append(h)
        items.sort(key=lambda h: (h['start'], h['end'], h['id']))
        formats = [probe(Path(h['filepath'])) for h in items]
        same = all((f['codec'], f['sample_rate'], f['channels']) ==
                   (formats[0]['codec'], formats[0]['sample_rate'], formats[0]['channels']) for f in formats)
        first = items[0]
        return {
            'order': [{'id': h['id'], 'station': h['station'], 'start': h['start'], 'end': h['end'],
                       'title': h['title'], 'filepath': h['filepath'], 'format': f}
                      for h, f in zip(items, formats)],
            'filepath': first['filepath'], 'tags': first['tags'],
            'method': COPY if same else REENCODE, 'format': formats[0],
            'quarantine_dir': str(self.qdir), 'quarantine_days': self.svc.cfg.dedupe.quarantine_days,
        }

    # ---------- 連結 ----------

    def existing(self, ids: list[int]) -> dict | None:
        """ids（ちょうどこの組）をすでに連結した結果の履歴。なければ None。"""
        ids = {int(i) for i in ids}
        entries = [self.svc.db.history_entry(i) for i in ids]
        into = {h['concat']['into'] if h is not None and is_joined(h) else None for h in entries}
        if len(into) != 1 or None in into:
            return None
        r = self.svc.db.history_entry(into.pop())
        return r if r is not None and {s['id'] for s in r['concat'].get('sources', [])} == ids else None

    def _build(self, plan: dict, work: Path) -> Path:
        """作業用の場所に連結したファイルを作り、長さとタグまで確かめる。"""
        files = [Path(o['filepath']) for o in plan['order']]
        out = work / f'joined{files[0].suffix}'
        if plan['method'] == COPY:
            lst = work / 'list.txt'
            lst.write_text(''.join("file '{}'\n".format(str(f).replace("'", "'\\''")) for f in files), encoding='utf-8')
            args = ['ffmpeg', '-nostdin', '-v', 'error', '-f', 'concat', '-safe', '0', '-i', str(lst),
                    '-map', '0:a', '-c', 'copy', str(out)]
        else:
            f = plan['format']
            enc = ENCODERS.get(f['codec'])
            if enc is None:
                raise ConcatError(f'先頭の録音の形式（{f["codec"]}）で再エンコードできない')
            layout = 'mono' if f['channels'] == 1 else 'stereo'
            chains = ''.join(f'[{i}:a:0]aresample={f["sample_rate"]},aformat=sample_fmts=fltp:channel_layouts={layout}'
                             f'[a{i}];' for i in range(len(files)))
            graph = chains + ''.join(f'[a{i}]' for i in range(len(files))) + f'concat=n={len(files)}:v=0:a=1[out]'
            args = ['ffmpeg', '-nostdin', '-v', 'error', *sum((['-i', str(p)] for p in files), []),
                    '-filter_complex', graph, '-map', '[out]', '-c:a', enc, '-ar', str(f['sample_rate']),
                    '-ac', str(f['channels'])]
            if f['bit_rate'] and enc not in ('flac',):
                args += ['-b:a', str(f['bit_rate'])]
            args.append(str(out))
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=3600)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ConcatError(f'ffmpeg を実行できない: {e}') from e
        if r.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
            raise ConcatError(f'連結でエラー: {(r.stderr or "").strip()[-300:]}')
        want = sum(length(p) for p in files)
        got = length(out)
        if abs(got - want) > LENGTH_TOLERANCE + 0.01 * want:
            raise ConcatError(f'連結した長さ（{got:.1f}秒）が元の合計（{want:.1f}秒）と合わない')
        try:
            copy_tags(files[0], out)
        except ConcatError:
            raise
        except Exception as e:  # noqa: BLE001
            raise ConcatError(f'タグを写せない: {e}') from e
        return out

    def join(self, ids: list[int]) -> dict:
        """ids を開始時刻順に連結する。結果の履歴を返す（同じ組を連結済みならその結果）。"""
        with self.join_lock:
            return self._join(ids)

    def _join(self, ids: list[int]) -> dict:
        svc = self.svc
        with svc.lock:
            done = self.existing(ids)
            if done is not None:
                return done
            plan = self.plan(ids)
        tmp = Path(svc.cfg.tmp_dir)
        tmp.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix='concat_', dir=tmp))
        try:
            # 作るあいだは止めない（再エンコードは時間がかかる）。入れ替えの前に同じ計画のままか確かめる
            out = self._build(plan, work)
            with svc.lock:
                now = self.plan(ids)
                if [(o['id'], o['filepath']) for o in now['order']] != [(o['id'], o['filepath']) for o in plan['order']]:
                    raise ConcatError('連結しているあいだに録音が変わった。もう一度選ぶ')
                return self._commit(plan, out)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _commit(self, plan: dict, out: Path) -> dict:
        """元のファイルを重複置き場へ移し、連結したファイルを先頭の場所に置き、履歴を記録する。途中で失敗したら戻す。"""
        svc, db = self.svc, self.svc.db
        sources = [db.history_entry(o['id']) for o in plan['order']]
        moved: list[tuple[Path, Path]] = []
        dest = Path(plan['filepath'])
        placed = False
        try:
            for h in sources:
                src = Path(h['filepath'])
                dst = self.qdir / f'{h["id"]}_{src.name}'
                move(src, dst)
                moved.append((src, dst))
            move(out, dest)
            placed = True
            now = svc.now_str()
            first, last = sources[0], max(sources, key=lambda h: h['end'])
            parts = sorted((p for h in sources for p in (h['parts'] or [
                {'station': h['station'], 'start': h['start'], 'end': h['end'], 'title': h['title']}])),
                key=lambda p: (p['start'], p['end']))
            with db.tx():
                rid = db.add_history({
                    'reservation_ids': list(dict.fromkeys(i for h in sources for i in h['reservation_ids'])),
                    'station': first['station'], 'start': first['start'], 'end': last['end'],
                    'title': first['title'], 'pfm': first['pfm'], 'genre': first['genre'],
                    'rule_id': first['rule_id'], 'rule_name': first['rule_name'], 'status': 'success',
                    'filepath': str(dest), 'attempts': max(h['attempts'] for h in sources), 'parts': parts, 'tags': first['tags'],
                    'finished_at': now}, previous=False)
                db.set_history_concat(rid, {
                    'sources': [{'id': h['id'], 'station': h['station'], 'start': h['start'], 'end': h['end'],
                                 'title': h['title'], 'filepath': h['filepath'], 'moved_to': str(dst)}
                                for h, (_, dst) in zip(sources, moved)],
                    'method': plan['method'], 'made_at': now})
                for h, (src, dst) in zip(sources, moved):
                    db.set_history_concat(h['id'], {**(h.get('concat') or {}), 'into': rid,
                                                    'original_path': str(src), 'moved_to': str(dst), 'joined_at': now})
        except BaseException:
            if placed:
                dest.unlink(missing_ok=True)
            for src, dst in reversed(moved):
                try:
                    shutil.move(str(dst), str(src))
                except OSError:
                    logger.exception(f'連結の失敗を戻せない: {dst} → {src}')
            raise
        logger.info(f'連結: 履歴 {[h["id"] for h in sources]} → {rid}（{plan["method"]}）{dest}')
        return db.history_entry(rid)

    # ---------- 取り消し ----------

    def undo(self, history_id: int) -> dict:
        """連結を取り消す。元のファイルを元の場所に戻し、連結したファイルを消す。戻した元の録音を返す。"""
        svc, db = self.svc, self.svc.db
        with svc.lock:
            h = db.history_entry(history_id)
            if h is None:
                raise LookupError(f'history {history_id}')
            why = self.undoable(h)
            if why:
                raise ValueError(f'連結を取り消せない: {why}')
            sources = [db.history_entry(s['id']) for s in h['concat']['sources']]
            tmp = Path(svc.cfg.tmp_dir)
            tmp.mkdir(parents=True, exist_ok=True)
            work = Path(tempfile.mkdtemp(prefix='unconcat_', dir=tmp))
            result = Path(h['filepath'])
            aside = work / result.name
            had_result = not h['deleted'] and result.is_file()
            back: list[tuple[Path, Path]] = []
            try:
                if had_result:
                    shutil.move(str(result), str(aside))
                for s in sources:
                    c = s['concat']
                    move(Path(c['moved_to']), Path(c['original_path']))
                    back.append((Path(c['moved_to']), Path(c['original_path'])))
                now = svc.now_str()
                with db.tx():
                    db.set_history_concat(h['id'], {**h['concat'], 'undone_at': now})
                    if not h['deleted']:
                        db.set_history_deleted(h['id'], {'at': now, 'by': UNDO_BY, 'path': str(result)})
                    for s in sources:
                        c = dict(s['concat'])
                        rec = {'into': c.pop('into'), 'joined_at': c.pop('joined_at', ''), 'undone_at': now}
                        c.pop('original_path', None)
                        c.pop('moved_to', None)
                        c['returned'] = [*c.get('returned', []), rec]
                        db.set_history_concat(s['id'], c)
            except BaseException:
                for q, orig in reversed(back):
                    try:
                        shutil.move(str(orig), str(q))
                    except OSError:
                        logger.exception(f'取り消しの失敗を戻せない: {orig} → {q}')
                if had_result and aside.exists():
                    shutil.move(str(aside), str(result))
                raise
            finally:
                shutil.rmtree(work, ignore_errors=True)
            logger.info(f'連結を取り消した: 履歴 {h["id"]} → {[s["id"] for s in sources]}')
            return {'undone': db.history_entry(h['id']), 'restored': [db.history_entry(s['id']) for s in sources]}
