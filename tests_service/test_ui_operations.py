"""Web UI の操作ボタンを実ブラウザ（headless Chromium）で連打し、1回だけ実行されることを確かめる。

playwright と Chromium がある環境だけで動く（なければ skip）。音声は合成したものだけを使う。
"""
import re
import socket
import threading
import time

import pytest

from radiko_service.server import WEB_DIR, create_app

from .test_concat import recorded
from .test_dedupe import audio  # noqa: F401

# 画面のサーバーの状態を変えない POST
READ_ONLY = ('/preview', '/dry-run', '/propose', '/search')


def test_buttons_do_not_call_api_directly():
    """サーバーの状態を変えるボタンは opButton で作る（onclick に api を直接書かない）。"""
    js = (WEB_DIR / 'app.js').read_text(encoding='utf-8')
    assert 'busy(' not in js and not re.search(r'onclick[^\n]*\bapi\(', js)


@pytest.fixture(scope='module')
def browser():
    sync_api = pytest.importorskip('playwright.sync_api')
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except sync_api.Error as e:
            pytest.skip(f'Chromium を起動できない: {str(e).splitlines()[0]}')
        yield b
        b.close()


class Ui:
    def __init__(self, svc, page, url):
        self.svc, self.page, self.url = svc, page, url
        self.posts, self.errors = [], []
        page.on('request', lambda r: self.posts.append(f'{r.method} {r.url.removeprefix(url)}')
                if r.method != 'GET' and not r.url.endswith(READ_ONLY) else None)
        page.on('pageerror', lambda e: self.errors.append(str(e)))
        page.on('dialog', lambda d: d.accept())
        page.add_init_script("""window.toasts = []; addEventListener('DOMContentLoaded', () => new MutationObserver(
            () => toasts.push(document.getElementById('toast').textContent)).observe(document.getElementById('toast'), {childList: true}))""")

    def open(self, hash_):
        self.page.goto(f'{self.url}/{hash_}')
        self.page.wait_for_selector('h2')
        self.idle()

    def idle(self):
        self.page.wait_for_function("!document.querySelector('.loading') && RUNNING.size === 0")

    def button(self, text, root='body'):
        return self.page.locator(f'{root} button', has_text=re.compile('^' + re.escape(text))).first

    def hammer(self, text, root='body', mouse=True):
        """同じ瞬間の連打（DOM の click 5回）と、マウスの連打（ダイアログを開くボタンでは、2回目が枠の外を押して閉じるので DOM だけ）。"""
        b = self.button(text, root)
        box = b.bounding_box()
        b.evaluate('(b) => { for (let i = 0; i < 5; i++) b.click(); }')
        for _ in range(3 if mouse else 0):
            self.page.mouse.click(box['x'] + 5, box['y'] + 5)

    def take(self):
        self.idle()
        got, self.posts = self.posts, []
        assert self.errors == [] and not [t for t in self.page.evaluate('toasts') if t.startswith('エラー')]
        return got


def serve_ui(svc, browser):
    """svc を一時ポートで起動し、ブラウザで開く。"""
    import uvicorn
    app = create_app(svc)

    @app.middleware('http')
    async def slow(request, call_next):   # 連打が実行中に当たるように、変更の応答を遅らせる
        if request.method != 'GET' and not request.url.path.endswith(READ_ONLY):
            import asyncio
            await asyncio.sleep(0.4)
        return await call_next(request)
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    while not server.started:
        time.sleep(0.02)
    ctx = browser.new_context()
    ctx.set_default_timeout(10000)
    u = Ui(svc, ctx.new_page(), f'http://127.0.0.1:{port}')
    yield u
    ctx.close()
    server.should_exit = True
    t.join(5)


@pytest.fixture
def ui(tmp_path, audio, browser):  # noqa: F811
    svc, clock, lfr, sbc = recorded(tmp_path, audio, sbc='same')
    for u in serve_ui(svc, browser):
        u.ids = [lfr['id'], sbc['id']]
        yield u


def pick_all(ui):
    for cb in ui.page.locator('.card input[type=checkbox]').all():
        cb.check()


def test_concat_button_runs_once(ui):
    p = ui.page
    ui.open('#/history')
    pick_all(ui)
    ui.hammer('選んだ録音を連結', mouse=False)
    p.wait_for_selector('#modal-body h2')
    ui.idle()
    ui.hammer('2件を連結する', '#modal-body')
    # 実行中: 確定ボタンも一覧のボタンも押せず、実行中と分かる。閉じても、選択を変えても押せるようにならない
    confirm, opener = ui.button('2件を連結する', '#modal-body'), ui.button('選んだ録音を連結')
    assert confirm.is_disabled() and '実行中' in confirm.inner_text()
    ui.button('閉じる（実行は続く）', '#modal-body').click()
    cb = p.locator('.card input[type=checkbox]').first
    cb.uncheck()
    cb.check()
    assert opener.is_disabled() and '実行中' in opener.inner_text()
    # 連結する録音への別の操作も始められない
    assert ui.button('録音ファイルを削除').is_disabled()
    opener.evaluate('(b) => { b.click(); b.click(); }')
    assert ui.take() == ['POST /api/history/concat']
    assert [len(h['concat']['sources']) for h in ui.svc.history()] == [2]
    assert p.locator('#view .card', has_text='2件を連結').count() >= 1 and p.locator('button.running').count() == 0
    # 取り消しも1回だけ
    ui.button('連結を取り消す').click()
    ui.hammer('取り消す', '#modal-body')
    rid = max(ui.svc.db.latest_history_ids().values()) + 1
    assert ui.take() == [f'POST /api/history/{rid}/undo-concat']
    assert {h['id'] for h in ui.svc.history()} == set(ui.ids)


def test_failed_operation_can_be_retried(ui, monkeypatch):
    """失敗したら理由を出し、ボタンはまた押せる（実行中のまま残らない）。"""
    from radiko_service.concat import ConcatError
    real = ui.svc.concatenator._build

    def fail(plan, work):
        raise ConcatError('わざと失敗')
    monkeypatch.setattr(ui.svc.concatenator, '_build', fail)
    ui.open('#/history')
    pick_all(ui)
    ui.button('選んだ録音を連結').click()
    ui.button('2件を連結する', '#modal-body').click()
    ui.idle()
    assert any('わざと失敗' in t for t in ui.page.evaluate('toasts'))
    monkeypatch.setattr(ui.svc.concatenator, '_build', real)
    ui.button('2件を連結する', '#modal-body').click()
    ui.idle()
    assert len(ui.svc.history()) == 1


def test_history_buttons_run_once(ui):
    a, b = ui.ids
    ui.open('#/history')
    pick_all(ui)
    ui.hammer('選んだ録音を同じ内容として集約', mouse=False)
    ui.hammer('集約する', '#modal-body')
    assert ui.take() == ['POST /api/history/merge']
    ui.hammer('集約を取り消す')
    assert ui.take() == [f'POST /api/history/{b}/restore-duplicate']
    ui.button('再録音').click()
    ui.hammer('再録音を予約', '#modal-body')
    assert [re.sub(r'\d+', 'N', x) for x in ui.take()] == ['POST /api/history/N/rerecord']
    ui.button('録音ファイルを削除').click()
    ui.hammer('削除する', '#modal-body')
    assert [re.sub(r'\d+', 'N', x) for x in ui.take()] == ['POST /api/history/N/delete-file']
    assert sum(bool(h['deleted']) for h in ui.svc.history()) == 1


def test_reservation_rule_and_settings_buttons_run_once(ui):
    svc, p = ui.svc, ui.page
    # 予約: 再録音の予約を作って、予約予定で取り消す / 戻す
    svc.rerecord(ui.ids[0])
    rid = next(r.id for r in svc.db.reservations() if r.state == 'scheduled')
    ui.open('#/upcoming?cancelled=1')
    ui.hammer('取り消す', '#view')
    assert ui.take() == [f'POST /api/reservations/{rid}/cancel']
    ui.hammer('戻す', '#view')
    assert ui.take() == [f'POST /api/reservations/{rid}/restore']
    # ルールの追加
    n = len(svc.db.rules())
    ui.open('#/rules/new?station=LFR&start=20260106220000&end=20260106223000')
    p.wait_for_selector('text=一致する放送')   # dry-run の結果が出てから確定できる
    ui.hammer('確定して追加')
    assert ui.take() == ['POST /api/rules'] and len(svc.db.rules()) == n + 1
    # 削除: 確認ダイアログを枠の外で閉じたら中止（実行中のまま残らない）。確定したら1回だけ
    new = max(r.id for r in svc.db.rules())
    ui.open(f'#/rules/{new}')
    p.wait_for_selector('text=ルールの編集')
    ui.button('ルールを削除').click()
    p.wait_for_selector('#modal-body h2')
    p.mouse.click(3, 700)
    ui.idle()
    assert ui.posts == [] and ui.button('ルールを削除').is_enabled()
    ui.button('ルールを削除').click()
    ui.hammer('確定', '#modal-body')
    assert [x.split('?')[0] for x in ui.take()] == [f'DELETE /api/rules/{new}'] and len(svc.db.rules()) == n
    # 設定・番組表の取得
    ui.open('#/settings')
    for i, path in ((0, 'favorites'), (1, 'station-priority'), (2, 'once'), (3, 'notify')):
        card = f'#view > div > .card:nth-of-type({i + 1})'
        if i in (0, 1):
            for b in p.locator(f'{card} .fav button.danger').all()[::-1]:   # 局一覧にない初期値を外す
                b.click()
            p.locator(f'{card} .station-q').fill('SBC')
            p.locator(f'{card} .cand').first.click()
        ui.hammer('保存', card)
        assert ui.take() == [f'PUT /api/settings/{path}']
    ui.hammer('service.yaml の値に戻す', '#favorites')
    assert ui.take() == ['DELETE /api/settings/favorites']
    ui.hammer('service.yaml の値に戻す', '#station-priority')
    assert ui.take() == ['DELETE /api/settings/station-priority']
    ui.open('#/status')
    ui.hammer('今すぐ番組表を取得')
    assert ui.take()[:1] == ['POST /api/fetch']


@pytest.fixture
def prio_ui(tmp_path, browser):
    """4局で同じ番組を枠・表記違いで流し、おすすめに出る履歴と、1局を予約するルールがあるサービス。"""
    from .helpers import make_service, prog
    pfm, d = '三四郎（小宮浩信、相田周二）', '20260106'
    sp = '三四郎のオールナイトニッポン 新春初笑い'
    data = {'LFR': [prog('LFR', d + '000000', d + '043000', sp + 'SP 2026→2027', pfm)],
            'SBC': [prog('SBC', d + '000000', d + '043000', sp + 'ＳＰ　２０２６－２０２７', pfm)],
            'BSN': [prog('BSN', d + '010000', d + '030000', sp, pfm)],
            'HBC': [prog('HBC', d + '220000', d + '233000', sp, pfm)]}
    for st in ('LFR', 'SBC'):
        data[st].append(prog(st, '20260107010000', '20260107020000', '予約する番組'))
    svc, _ = make_service(tmp_path, data, station_priority=['LFR', 'BSN'])
    svc.fetch_programs()
    for s in ('20251230030000', '20260102030000'):
        svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': s, 'end': s, 'title': '過去の番組',
                            'pfm': pfm, 'rule_name': 'x', 'status': 'success', 'finished_at': s})
    svc.add_rule(svc.rule_from_input({'name': '予約', 'condition': {'field': 'title', 'op': 'exact', 'value': '予約する番組'}}))
    yield from serve_ui(svc, browser)


def test_edit_station_priority_then_recommendations_follow(prio_ui):
    """設定画面で追加・並び替え・削除して保存 → 再起動なしで、おすすめの束ねの代表局と予約の局が変わる。"""
    ui, p = prio_ui, prio_ui.page
    dialogs = []
    p.on('dialog', lambda d: dialogs.append(d.message))
    cards = lambda: [c.inner_text() for c in p.locator('#view .card').all()]
    card = '#station-priority'

    def rows():
        return [re.search(r'（(\w+)）', x).group(1) for x in p.locator(f'{card} .fav').all_inner_texts()]

    ui.open('#/recommend')
    first, shifted = cards()   # 枠・表記の違う3局は1件、時差ネットの HBC は別
    assert '00:00-04:30' in first and '同じ放送回' in first and 'BSN' in first and 'SBC' in first and 'HBC' not in first
    assert 'HBC' in shifted and '同じ放送回' not in shifted
    ui.open('#/settings')
    assert rows() == ['LFR', 'BSN'] and ui.button('保存', card).is_disabled()
    p.locator(f'{card} .station-q').fill('SBC')
    p.locator(f'{card} .cand').first.click()
    for _ in range(2):
        p.locator(f'{card} .fav').nth(rows().index('SBC')).locator('button[title="上へ"]').click()
    p.locator(f'{card} .fav').nth(2).locator('button.danger').click()
    assert rows() == ['SBC', 'LFR']
    ui.button('保存', card).click()
    assert ui.take() == ['PUT /api/settings/station-priority']
    assert len(dialogs) == 1 and '採用局が変わる 1件' in dialogs[0] and 'LFR → SBC' in dialogs[0]
    assert rows() == ['SBC', 'LFR'] and 'サービスに保存した値' in p.locator(card).inner_text()
    ui.open('#/recommend')
    first, _ = cards()
    assert re.search(r'同じ放送回: LFR .* / BSN ', first)
    assert [r.station for r in ui.svc.db.reservations()] == ['SBC']
