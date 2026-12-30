"""分割番組 (1)(2) の連結を、実例（2026-12-30 履歴 #79/#80）と同じ番組名・ルール・保存先で通す。

保存先は NAS と同じ条件にする: 重複置き場・作業用の場所とは別のファイルシステム（rename できない）で、
ファイルの所有者が違うので属性（時刻）を写せない（utime が EPERM）。
"""
import errno
import os
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mutagen.mp4 import MP4

from radiko_service import files
from radiko_service.core import Invalid
from radiko_service.models import Rule
from radiko_service.server import create_app

from .helpers import make_service, prog
from .test_concat import digest, length, listed, state_of
from .test_dedupe import FAKE_REC, audio, by_station, build, record_both  # noqa: F401

PFM = '向井慧（パンサー） / 三田寛子 ゲスト：松尾駿（チョコレートプラネット） / 楢原真樹（ヤーレンズ）'
T1, T2 = 'パンサー向井の#ふらっと (1)', 'パンサー向井の#ふらっと (2)'


@pytest.fixture
def nas(tmp_path, monkeypatch):
    """tmp_path/storage を NAS（CIFS、所有者が違う）と同じ条件にする。"""
    root = tmp_path / 'storage'
    inside = lambda p: root in Path(os.fspath(p)).parents  # noqa: E731
    rename, utime = os.rename, os.utime

    def cross_device(src, dst, **kw):
        if inside(src) != inside(dst):
            raise OSError(errno.EXDEV, 'Invalid cross-device link', str(src))
        return rename(src, dst, **kw)

    def not_owner(path, *a, **kw):
        if not isinstance(path, int) and inside(path):
            raise PermissionError(errno.EPERM, 'Operation not permitted', str(path))
        return utime(path, *a, **kw)
    monkeypatch.setattr(os, 'rename', cross_device)
    monkeypatch.setattr(os, 'utime', not_owner)
    return root


@pytest.fixture
def split(tmp_path, audio, nas):
    """(1) 08:30-10:00 と (2) 10:00-11:00 を、ルールから予約して録音した状態。"""
    sh = tmp_path / 'rec.sh'
    sh.write_text(FAKE_REC)
    sh.chmod(sh.stat().st_mode | stat.S_IEXEC)
    (tmp_path / 'audio').mkdir()
    for start, key in (('20261230083000', 'a'), ('20261230100000', 'other')):
        (tmp_path / 'audio' / f'TBS_{start}.m4a').write_bytes(audio[key].read_bytes())
    svc, clock = make_service(tmp_path, {'TBS': [
        prog(station='TBS', title=T1, pfm=PFM, start='20261230083000', end='20261230100000'),
        prog(station='TBS', title=T2, pfm=PFM, start='20261230100000', end='20261230110000')]}, now='20261229120000')
    svc.cfg.dedupe.quarantine_dir = tmp_path / 'service_data' / 'duplicates'
    svc.fetch_programs()
    svc.add_rule(Rule.from_dict({
        'name': 'ワード: チョコレートプラネット',
        'condition': {'field': 'pfm', 'op': 'contains', 'value': 'チョコレートプラネット'},
        'template': {'storage_dir': 'チョコレートプラネット/{title_key}'}}))
    clock.set('20261230100600')
    first = svc.run_due()
    clock.set('20261230110600')
    second = svc.run_due()
    assert [r['status'] for r in first + second] == ['success', 'success']
    one, two = first[0], second[0]
    # 実例と同じ場所・タグになっている（テストの前提の確認）
    base = nas / 'チョコレートプラネット'
    assert Path(one['filepath']) == base / T1 / f'{T1}_20261230.m4a'
    assert Path(two['filepath']) == base / T2 / f'{T2}_20261230.m4a'
    assert one['tags']['album'] == one['tags']['title'] == T1 and '／' in one['tags']['artist']
    return svc, one, two


def qdir(svc) -> Path:
    return Path(svc.cfg.dedupe.quarantine_dir)


def leave_residue(svc, *hs, content=None):
    """過去の失敗で重複置き場に残った写し。"""
    qdir(svc).mkdir(parents=True, exist_ok=True)
    out = {}
    for h in hs:
        p = qdir(svc) / f'{h["id"]}_{Path(h["filepath"]).name}'
        p.write_bytes(content or Path(h['filepath']).read_bytes())
        out[p] = digest(p)
    return out


@pytest.mark.parametrize('residue', [False, True])
def test_split_program_preview_concat_undo(split, residue):
    svc, one, two = split
    c = TestClient(create_app(svc))
    old = leave_residue(svc, one, two) if residue else {}
    before = {h['id']: digest(h['filepath']) for h in (one, two)}
    want = length(one['filepath']) + length(two['filepath'])
    ids = {'ids': [two['id'], one['id']]}

    p = c.post('/api/history/concat/preview', json=ids)
    assert p.status_code == 200
    p = p.json()
    assert p['filepath'] == one['filepath'] and [o['id'] for o in p['order']] == [one['id'], two['id']]
    r = c.post('/api/history/concat', json=ids)
    assert r.status_code == 200, r.text
    r = r.json()
    # プレビューの保存先・タグ・方法と、実際の結果（履歴・ファイル）が一致する
    assert (r['filepath'], r['tags'], r['concat']['method']) == (p['filepath'], p['tags'], p['method'])
    t = MP4(r['filepath'])
    assert [t.tags[k] for k in ('\xa9alb', '\xa9nam', '\xa9ART')] == [[p['tags'][k]] for k in ('album', 'title', 'artist')]
    assert abs(t.info.length - want) < 0.5
    assert not Path(two['filepath']).exists()
    # 元は重複置き場へ。残骸があれば別の名前になり、残骸には触らない
    moved = [Path(s['moved_to']) for s in r['concat']['sources']]
    assert [digest(m) for m in moved] == [before[one['id']], before[two['id']]]
    assert all(m.parent == Path(p['quarantine_dir']) for m in moved) and not set(moved) & set(old)
    assert {x: digest(x) for x in old} == old
    assert set(qdir(svc).iterdir()) == set(moved) | set(old)

    assert c.post(f'/api/history/{r["id"]}/undo-concat').status_code == 200
    assert set(listed(svc)) == {one['id'], two['id']}
    assert {h['id']: digest(h['filepath']) for h in (one, two)} == before
    assert set(qdir(svc).iterdir()) == set(old)
    # もう一度連結できる
    assert c.post('/api/history/concat', json=ids).status_code == 200


@pytest.mark.parametrize('n', [1, 2, 3, 'db'])
def test_failed_concat_leaves_nothing_and_can_retry(split, tmp_path, monkeypatch, n):
    """元1・元2 を移す、結果を置く、記録する、のどこで失敗しても、写しを残さず元に戻り、次は成功する。"""
    svc, one, two = split
    before, ids = state_of(svc, tmp_path), [one['id'], two['id']]
    with monkeypatch.context() as m:
        if n == 'db':
            def broken(*a, **k):
                raise RuntimeError('db down')
            m.setattr(svc.db, 'set_history_concat', broken)
        else:
            real, calls = files.shutil.copyfileobj, []

            def disk_full(r, w, *a):
                calls.append(1)
                if len(calls) == n:
                    w.write(r.read(1000))       # 途中まで写して失敗
                    raise OSError(errno.ENOSPC, 'No space left on device')
                real(r, w, *a)
            m.setattr(files.shutil, 'copyfileobj', disk_full)
        with pytest.raises((OSError, RuntimeError)):
            svc.concat_history(ids)
    assert state_of(svc, tmp_path) == before
    assert not list(qdir(svc).iterdir()) and not list((tmp_path / 'tmp').glob('concat_*'))
    assert svc.concat_history(ids)['filepath'] == one['filepath']


@pytest.mark.parametrize('n', [1, 2, 3])
def test_failed_undo_leaves_nothing_and_can_retry(split, tmp_path, monkeypatch, n):
    svc, one, two = split
    r = svc.concat_history([one['id'], two['id']])
    before = state_of(svc, tmp_path)
    real, calls = files.shutil.copyfileobj, []

    def disk_full(a, b, *x):
        calls.append(1)
        if len(calls) == n:
            raise OSError(errno.ENOSPC, 'No space left on device')
        real(a, b, *x)
    with monkeypatch.context() as m:
        m.setattr(files.shutil, 'copyfileobj', disk_full)
        with pytest.raises(OSError):
            svc.undo_concat(r['id'])
    assert state_of(svc, tmp_path) == before and not list((tmp_path / 'tmp').glob('unconcat_*'))
    svc.undo_concat(r['id'])
    assert not list(qdir(svc).iterdir())


def test_dedupe_on_nas_with_residue(tmp_path, audio, nas):
    """集約も同じ: 重複置き場の同名のファイルを上書きせず、取り消しで写しを残さない。"""
    svc, clock = build(tmp_path, audio, enabled=False)
    lfr, sbc = record_both(svc, clock)
    old, before = leave_residue(svc, lfr, sbc, content=b'other'), digest(sbc['filepath'])
    svc.merge_history([lfr['id'], sbc['id']])
    moved = Path(by_station(svc)['SBC']['dedupe']['moved_to'])
    assert moved not in old and digest(moved) == before and {p: digest(p) for p in old} == old
    svc.restore_duplicate(sbc['id'])
    assert digest(sbc['filepath']) == before and set(qdir(svc).iterdir()) == set(old)


@pytest.mark.parametrize('op', ['merge', 'restore'])
def test_dedupe_failure_changes_nothing(tmp_path, audio, nas, monkeypatch, op):
    """記録の途中（2件目）で失敗したら、ファイルも履歴も戻る。"""
    svc, clock = build(tmp_path, audio, enabled=False)
    lfr, sbc = record_both(svc, clock)
    ids = [lfr['id'], sbc['id']]
    if op == 'restore':
        svc.merge_history(ids)
    before = state_of(svc, tmp_path)
    real, calls = svc.db.set_history_dedupe, []

    def broken(*a):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError('db down')
        real(*a)
    monkeypatch.setattr(svc.db, 'set_history_dedupe', broken)
    with pytest.raises(RuntimeError):
        svc.merge_history(ids) if op == 'merge' else svc.restore_duplicate(sbc['id'])
    assert state_of(svc, tmp_path) == before


def test_relocate_does_not_overwrite_and_keeps_source_when_it_cannot_be_removed(tmp_path, nas, monkeypatch):
    src, dst = tmp_path / 'a.m4a', nas / 'x' / 'b.m4a'
    src.write_bytes(b'new')
    dst.parent.mkdir(parents=True)
    dst.write_bytes(b'old')
    with pytest.raises(FileExistsError):
        files.relocate(src, dst)
    assert (src.read_bytes(), dst.read_bytes()) == (b'new', b'old')
    dst.unlink()
    real = Path.unlink

    def cannot_remove(self, *a, **k):
        if self == src:
            raise PermissionError(errno.EACCES, 'Permission denied', str(self))
        return real(self, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(Path, 'unlink', cannot_remove)
        with pytest.raises(PermissionError):
            files.relocate(src, dst)
    assert src.read_bytes() == b'new' and not dst.exists()
    files.relocate(src, dst)
    assert not src.exists() and dst.read_bytes() == b'new'


def test_file_at_original_place_blocks_undo_with_reason(split):
    """取り消しで戻す場所に別のファイルがあれば、理由を出して何も変えない。"""
    svc, one, two = split
    r = svc.concat_history([one['id'], two['id']])
    Path(two['filepath']).write_bytes(b'x')
    with pytest.raises(Invalid, match='元の場所に別のファイルがある'):
        svc.undo_concat(r['id'])
    assert Path(two['filepath']).read_bytes() == b'x' and Path(r['filepath']).is_file()
