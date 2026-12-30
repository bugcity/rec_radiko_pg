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
    for i, path in ((0, 'favorites'), (1, 'station-priority'), (2, 'recommend-exclude'), (3, 'once'), (4, 'notify')):
        card = f'#view > div > .card:nth-of-type({i + 1})'
        if i == 2:
            p.locator(f'{card} input').fill('出演')
            ui.button('追加', card).click()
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


@pytest.fixture
def usecase_ui(tmp_path, browser):
    """全国37局が同じ特番を流してルールで1件に束ねる予約と、役割表記「(出演)」だけが履歴と共通する特番があるサービス。"""
    from .helpers import make_service, prog
    s, e = '20261231220000', '20261231233000'
    data = {f'ST{i:02}': [prog(f'ST{i:02}', s, e, '全国ネット特番', 'ネットの人')] for i in range(38)}
    data['LFR'] = [prog('LFR', '20270101010000', '20270101030000', '年末特番', '別人花子(出演)'),
                   prog('LFR', '20270102010000', '20270102030000', '太郎の番組', '出演太郎(出演)')]
    svc, clock = make_service(tmp_path, data, now='20261231024500')
    for i, d in enumerate(('20261220010000', '20261221010000', '20261222010000')):
        svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': d, 'end': d, 'title': f'過去の番組{"あいう"[i]}',
                            'pfm': '次郎(出演)' if i == 2 else '出演太郎(出演)', 'rule_name': 'x', 'status': 'success', 'finished_at': d})
    svc.add_rule(svc.rule_from_input({'name': 'ネット特番', 'bundle_overlaps': True,
                                      'condition': {'field': 'title', 'op': 'contains', 'value': '全国ネット'}}))
    for u in serve_ui(svc, browser):
        u.clock = clock
        yield u


def test_status_shows_next_fetch(usecase_ui):
    """未取得 → 取得中 → 次回予定と残り時間 → 予定を過ぎた、の表示。取得が終わると画面も自分で変わる。"""
    ui, svc, p = usecase_ui, usecase_ui.svc, usecase_ui.page
    release, weekly = threading.Event(), svc.client.weekly
    svc.client.weekly = lambda *a: (release.wait(20), weekly(*a))[1]

    def shown(now=None):
        if now:
            ui.clock.set(now)
            svc.db.set_health('scheduler_heartbeat', now)
            ui.open('#/guide')
            ui.open('#/status')
        return p.locator('#next-fetch').inner_text()
    assert shown('20261231024500') == '次回予定: まもなく（まだ取得していない）'
    ui.button('今すぐ番組表を取得').click()
    ui.idle()
    assert shown() == '次回予定: 取得中（12/31(木) 02:45 開始）'
    release.set()
    p.wait_for_function("document.querySelector('#next-fetch')?.textContent === '次回予定: 12/31(木) 08:45（あと約6時間）'")
    assert shown('20261231064500') == '次回予定: 12/31(木) 08:45（あと約2時間）'
    assert shown('20261231082000') == '次回予定: 12/31(木) 08:45（あと約25分）'
    assert shown('20261231084500') == '次回予定: まもなく（予定 12/31(木) 08:45）'
    ui.clock.set('20261231120000')   # スケジューラの最終動作が古い
    ui.open('#/guide')
    ui.open('#/status')
    assert shown() == '次回予定: 未定。スケジューラが動いていない（予定 12/31(木) 08:45）'
    assert ui.take() == ['POST /api/fetch']


def test_register_exclude_word_then_recommendations_follow(usecase_ui):
    """おすすめに「出演者『出演』」で出る特番が、設定画面で除外ワードを登録すると再起動なしで消え、削除すると戻る。"""
    ui, p = usecase_ui, usecase_ui.page
    ui.svc.fetch_programs()
    card = '#recommend-exclude'

    def cards():
        ui.open('#/recommend')
        return '\n'.join(p.locator('#view .card').all_inner_texts())
    text = cards()
    assert '年末特番' in text and '出演者「出演」を3回録音している' in text
    ui.open('#/settings')
    assert '除外ワードなし' in p.locator(card).inner_text() and ui.button('保存', card).is_disabled()
    p.locator(f'{card} input').fill('出演')
    p.locator(f'{card} input').press('Enter')
    ui.button('保存', card).click()
    assert ui.take() == ['PUT /api/settings/recommend-exclude']
    assert p.locator(f'{card} .fav').count() == 1 and 'サービスに保存した値' in p.locator(card).inner_text()
    text = cards()
    assert '年末特番' not in text and '出演者「出演太郎」を2回録音している' in text
    ui.open('#/settings')
    p.locator(f'{card} .fav button.danger').click()
    ui.button('保存', card).click()
    ui.take()
    assert '年末特番' in cards()


def test_upcoming_bundle_is_closed_and_toggles(usecase_ui):
    """「37件を束ねた」は見え、局の一覧は閉じている。押すと開き、もう一度押すと閉じる（スマホ幅でタップ）。"""
    ui, p = usecase_ui, usecase_ui.page
    ui.svc.fetch_programs()
    p.set_viewport_size({'width': 390, 'height': 800})
    ui.open('#/upcoming')
    card = p.locator('#view .card')
    assert card.count() == 1
    summary, rows = card.locator('details.bundled summary'), card.locator('details.bundled li')
    assert '37件を束ねた' in summary.inner_text() and rows.count() == 37
    assert not rows.first.is_visible() and card.bounding_box()['height'] < 400
    summary.click()
    assert rows.first.is_visible() and rows.last.is_visible() and '同じ放送回' in rows.first.inner_text()
    summary.click()
    assert not rows.first.is_visible()
    assert ui.take() == []


def test_keep_range_edit_record_and_undo(tmp_path, audio, browser):  # noqa: F811
    """残す範囲: 編集画面で設定（不正なら保存できない）→ dry-run・ルール一覧・予約予定に出る → 録音 → 履歴から元に戻す。"""
    from .test_dedupe import build
    svc, clock = build(tmp_path, audio)
    rid = svc.db.rules()[0].id
    for ui in serve_ui(svc, browser):
        p = ui.page
        ui.open(f'#/rules/{rid}')
        p.wait_for_selector('text=一致する放送')
        assert p.locator('.keep-range').count() == 0        # 範囲がなければ何も出さない
        start, end = p.locator('input[name=keep_start]'), p.locator('input[name=keep_end]')
        # 片方だけ・開始 >= 終了は dry-run がエラーになり、保存できない
        for a, b in (('0.5', ''), ('0.5', '0.2')):
            start.fill(a)
            end.fill(b)
            p.wait_for_selector('text=エラー')
            ui.idle()
            ui.button('確定して変更').click()
            ui.idle()
            assert ui.posts == [] and svc.get_rule(rid).keep_range is None
        end.fill('40')
        p.wait_for_selector('.keep-range >> text=切り出せない見込み')      # 放送は30分
        end.fill('1')
        p.wait_for_function("document.querySelector('.keep-range') && !document.body.innerText.includes('切り出せない見込み')")
        assert '残す範囲 0.5分〜1分' in p.locator('.keep-range').first.inner_text()
        p.evaluate('toasts.length = 0')
        ui.button('確定して変更').click()
        p.wait_for_selector('h2:text-is("ルール")')
        assert ui.take() == [f'PUT /api/rules/{rid}'] and svc.get_rule(rid).keep_range == {'start': 0.5, 'end': 1}
        assert '残す範囲 0.5分〜1分' in p.locator('#view .card').first.inner_text()
        ui.open('#/upcoming')
        assert p.locator('.keep-range').count() == 2
        # 開き直すと設定した値が入っている。両方空にすると指定なしに戻る
        ui.open(f'#/rules/{rid}')
        assert (start.input_value(), end.input_value()) == ('0.5', '1')
        clock.set('20260106223600')
        [h] = svc.run_due()
        ui.open('#/history')
        assert '残す範囲 0.5分〜1分 を切り出した（1.3分 → 0.5分）' in p.locator('#view').inner_text()
        ui.button('切り出しを元に戻す').click()
        ui.hammer('元に戻す', '#modal-body')
        assert ui.take() == [f'POST /api/history/{h["id"]}/undo-cut']
        assert '切り出しを元に戻した' in p.locator('#view').inner_text()
        assert ui.button('切り出しを元に戻す').count() == 0
        ui.open(f'#/rules/{rid}')
        start.fill('')
        end.fill('')
        p.wait_for_selector('text=一致する放送')
        p.wait_for_function("!document.querySelector('.keep-range')")
        ui.idle()
        ui.button('確定して変更').click()
        p.wait_for_selector('h2:text-is("ルール")')
        assert svc.get_rule(rid).keep_range is None


def test_trim_from_history(tmp_path, audio, browser):  # noqa: F811
    """履歴でオリジナル版を聞く → トリム画面を開く → 聞きながら範囲を決める → 適用で切り出し版が変わり、オリジナルも聞ける → 元に戻すとボタンが消える。"""
    from pathlib import Path
    from .test_concat import digest, length
    from .test_cut import offset_in, quarantined, record_lfr, sec
    svc, _, rec = record_lfr(tmp_path, audio, sec(10, 40))
    [orig] = quarantined(svc)
    before, url = digest(orig), f'/api/history/{rec["id"]}'
    for ui in serve_ui(svc, browser):
        p = ui.page
        p.set_viewport_size({'width': 390, 'height': 800})
        a, m = "document.querySelector('#view audio')", "document.querySelector('#modal-body audio')"

        def playing(el, seconds):
            """el が実際に鳴っていて、長さが seconds。"""
            p.wait_for_function(f'{el} && !{el}.paused && {el}.currentTime > 0.1')
            assert p.evaluate(f'{el}.duration') == pytest.approx(seconds, abs=0.5)
        ui.open('#/history')
        # 切り出し版とオリジナル版を聞き分ける。プレーヤーは1つ
        ui.button('再生').click()
        playing(a, 30)
        ui.button('オリジナル版再生').click()
        playing(a, 75)
        assert p.locator('#view audio').count() == 1 and '再生中: オリジナル版' in p.locator('#view').inner_text()

        # 今の範囲（10〜40秒）で開く。見せるのは範囲の前後だけで、全体にも広げられる。一覧の再生は止まる
        ui.button('トリム').click()
        p.wait_for_selector('#trim-pos')
        start, end = p.locator('input[name=trim_start]'), p.locator('input[name=trim_end]')
        assert (start.input_value(), end.input_value()) == ('0:10.0', '0:40.0') and p.evaluate(f'{a}.paused')
        p.wait_for_function(f'{m}.readyState >= 1')
        bounds = lambda: [float(p.locator('#trim-seek').get_attribute(k)) for k in ('min', 'max')]  # noqa: E731
        assert bounds() == [0, 70] and p.locator('#trim-pos').inner_text() == '0:10.0'
        ui.button('全体を表示', '#modal-body').click()
        assert bounds() == [0, pytest.approx(75, abs=0.5)]
        assert p.evaluate("document.getElementById('modal-body').scrollWidth <= document.getElementById('modal-body').clientWidth")

        # 終了の直前を聞くと、終了の位置で止まる
        ui.button('終了の直前', '#modal-body').click()
        playing(m, 75)
        assert p.evaluate(f'{m}.currentTime') == pytest.approx(35, abs=1.5)
        p.wait_for_function(f'{m}.paused')
        assert p.evaluate(f'{m}.currentTime') == pytest.approx(40, abs=0.05)
        # 再生しながら、いまの位置を終了に設定する（範囲の外へ広げる）
        p.locator('#trim-play').click()
        p.wait_for_function(f'{m}.currentTime > 41')
        ui.button('現在位置を終了に設定', '#modal-body').click()
        p.locator('#trim-play').click()
        p.wait_for_function(f'{m}.paused')
        assert 41 <= float(end.input_value().split(':')[1]) < 43
        # つまみで動かした位置を開始に設定し、0.1秒・1秒ずつ詰める
        p.locator('#trim-seek').evaluate("(e) => { e.value = 8; e.dispatchEvent(new Event('input')); }")
        assert p.locator('#trim-pos').inner_text() == '0:08.0'
        ui.button('現在位置を開始に設定', '#modal-body').click()
        p.locator('[data-nudge="start-1"]').click()
        for _ in range(3):
            p.locator('[data-nudge="start+0.1"]').click()
        assert start.input_value() == '0:07.3'
        # 数値でも入れられる。読めない値・逆の範囲・長さを超える範囲では適用できない
        apply = ui.button('この範囲で切り出す', '#modal-body')
        for bad in ('abc', '0:05', '9:00', '0:75', ''):
            end.fill(bad)
            assert apply.is_disabled() and p.locator('.trim-bad').count() == 1
        end.fill('42.5')
        assert apply.is_enabled() and '残す長さ 0:35.2' in p.locator('#trim-status').inner_text()
        end.press('Tab')
        assert end.input_value() == '0:42.5'
        # 枠の中から外へドラッグしても閉じない
        box = p.locator('#trim-seek').bounding_box()
        p.mouse.move(box['x'] + 20, box['y'] + box['height'] / 2)
        p.mouse.down()
        p.mouse.move(2, box['y'])
        p.mouse.up()
        assert p.locator('#trim-seek').is_visible()
        shot = tmp_path / 'trim.png'
        p.screenshot(path=shot)
        assert ui.posts == [] and digest(orig) == before
        ui.hammer('この範囲で切り出す', '#modal-body')
        assert ui.take() == [f'POST {url}/trim']

        # 切り出し版が変わり（読み直した新しい音が鳴る）、オリジナルはそのまま聞ける
        assert 'トリム 0:07.3〜0:42.5 を切り出した' in p.locator('#view').inner_text()
        assert length(rec['filepath']) == pytest.approx(35.2, abs=0.15)
        assert offset_in(rec['filepath'], orig, 7.3) == pytest.approx(7.3, abs=0.15) and digest(orig) == before
        ui.button('再生').click()
        playing(a, 35.2)
        ui.button('オリジナル版再生').click()
        playing(a, 75)
        # 開き直すと今の範囲。やめると何も変わらず、音も止まる
        ui.button('トリム').click()
        p.wait_for_selector('#trim-pos')
        assert (start.input_value(), end.input_value()) == ('0:07.3', '0:42.5')
        p.evaluate(f'window.kept = {m}')
        ui.button('開始から', '#modal-body').click()
        p.wait_for_function('!kept.paused')
        ui.button('やめる', '#modal-body').click()
        assert p.evaluate('kept.paused') and ui.take() == []

        # 元に戻すとオリジナル版のボタンはなくなり、全体からトリムできる
        ui.button('切り出しを元に戻す').click()
        ui.button('元に戻す', '#modal-body').click()
        assert ui.take() == [f'POST {url}/undo-cut'] and ui.button('オリジナル版再生').count() == 0
        ui.button('トリム').click()
        p.wait_for_selector('#trim-pos')
        assert start.input_value() == '0:00.0' and '範囲が録音の全体' in p.locator('#trim-status').inner_text()
        assert ui.button('この範囲で切り出す', '#modal-body').is_disabled()
        start.fill('20')
        ui.button('この範囲で切り出す', '#modal-body').click()
        assert ui.take() == [f'POST {url}/trim'] and length(rec['filepath']) == pytest.approx(55, abs=0.5)
        assert ui.button('オリジナル版再生').count() == 1

        # 表示した後でオリジナルが消えたら、押したときに一覧が今の状態になる
        for f in quarantined(svc):
            Path(f).unlink()
        ui.button('オリジナル版再生').click()
        p.wait_for_function("![...document.querySelectorAll('#view button')].some((b) => b.textContent === 'オリジナル版再生')")
        assert ui.button('再生').count() == 1
