"""HTTP API と Web UI。Web UI と MCP サーバーはこの API のクライアント。

公開範囲は LAN 内のみ。server.allow_networks に入らない送信元は 403 にする。
server.api_token を設定すると API に `Authorization: Bearer <token>` が必要になる。
ヘッダーを付けられないクライアント（ブラウザの音声プレーヤー）のために、`?token=<token>` でも渡せる。
"""
from __future__ import annotations

import hmac
import ipaddress
import logging
import mimetypes
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import config as config_mod
from .core import Invalid, NotFound, Service
from .db import Database
from .models import strip_html
from .scheduler import Scheduler

logger = logging.getLogger(__name__)
WEB_DIR = Path(__file__).resolve().parent / 'web'


def _key(station: str, start: str, end: str):
    return (station, start, end)


_AUDIO_TYPES = {'.m4a': 'audio/mp4', '.mp4': 'audio/mp4', '.aac': 'audio/aac', '.mp3': 'audio/mpeg'}


def _audio_type(path: Path) -> str:
    return _AUDIO_TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or 'application/octet-stream'


def _audio_response(path: Path) -> FileResponse:
    # 切り出し・トリムで中身が変わるので、古い音声を保存して使わせない（ETag は大きさと時刻から付く）
    return FileResponse(path, media_type=_audio_type(path), filename=path.name, content_disposition_type='inline',
                        headers={'Cache-Control': 'no-cache'})


def create_app(svc: Service, run_scheduler: bool = False) -> FastAPI:
    scheduler = Scheduler(svc)

    @asynccontextmanager
    async def lifespan(app):
        if run_scheduler:
            scheduler.start()
        yield
        if run_scheduler:
            scheduler.stop()

    app = FastAPI(title='rec_radiko_pg service', lifespan=lifespan)
    networks = [ipaddress.ip_network(n) for n in svc.cfg.server.allow_networks]
    token = svc.cfg.server.api_token

    @app.middleware('http')
    async def lan_only(request: Request, call_next):
        host = request.client.host if request.client else ''
        try:
            ip = ipaddress.ip_address(host)
            allowed = any(ip in n for n in networks)
        except ValueError:
            allowed = host == 'testclient'   # TestClient
        if not allowed:
            return JSONResponse({'detail': 'LAN 内からのみ利用できる'}, status_code=403)
        if token and request.url.path.startswith('/api/') and request.url.path != '/api/auth':
            given = (request.headers.get('authorization', '').removeprefix('Bearer ').strip()
                     or request.query_params.get('token', ''))
            if not hmac.compare_digest(given.encode(), token.encode()):
                return JSONResponse({'detail': 'token が必要'}, status_code=401)
        return await call_next(request)

    @app.exception_handler(NotFound)
    async def _nf(request, exc):
        return JSONResponse({'detail': str(exc)}, status_code=404)

    @app.exception_handler(Invalid)
    async def _inv(request, exc):
        return JSONResponse({'detail': str(exc)}, status_code=400)

    # ---- 番組表 ----
    @app.get('/api/auth')
    def auth():
        return {'token_required': bool(token)}

    @app.get('/api/meta')
    def meta():
        return {'favorites': svc.favorites, 'now': svc.now_str(),
                'timefree_days': svc.cfg.recording.timefree_days,
                'dedupe_action': svc.cfg.dedupe.action,
                'quarantine_days': svc.cfg.dedupe.quarantine_days,
                'fields': ['title', 'pfm', 'desc', 'station', 'weekday', 'time'],
                'ops': ['exact', 'contains', 'prefix', 'regex'],
                'weekdays': ['月', '火', '水', '木', '金', '土', '日']}

    @app.get('/api/stations')
    def stations():
        fav = set(svc.favorites)
        return [{**s, 'favorite': s['id'] in fav} for s in svc.db.stations()]

    @app.get('/api/guide')
    def guide(station: str, date: str):
        return svc.guide(station, date)

    @app.get('/api/programs/search')
    def search(q: str = '', fields: str = 'title,pfm', stations: str = '', limit: int = 200):
        return svc.search(q, [f for f in fields.split(',') if f], [s for s in stations.split(',') if s] or None,
                          limit=limit)

    @app.post('/api/programs/search')
    def search_condition(body: dict = Body(...)):
        return svc.search(body.get('q', ''), body.get('fields'), body.get('stations'), body.get('condition'),
                          body.get('limit', 200))

    @app.get('/api/program')
    def program(station: str, start: str, end: str):
        p = svc.program(_key(station, start, end))
        if p is None:
            raise NotFound('番組表にない放送')
        d = svc._with_reservation([p])[0]
        d['desc_text'] = strip_html(p.desc)
        d['info_text'] = strip_html(p.info)
        st = {s['id']: s for s in svc.db.stations()}.get(p.station, {})
        d['station_name'] = st.get('name', p.station)
        return d

    # ---- ルール ----
    @app.get('/api/rules')
    def rules():
        return svc.list_rules()

    @app.get('/api/rules/{rule_id}')
    def rule(rule_id: int):
        return svc.get_rule(rule_id).to_dict()

    @app.post('/api/rules/propose')
    def propose(body: dict = Body(...)):
        return svc.propose_rule(_key(body['station'], body['start'], body['end']))

    @app.post('/api/rules/dry-run')
    def dry_run(body: dict = Body(...)):
        rid = body.get('replace_id')
        remove = bool(body.get('remove'))
        rule = None
        if not remove:
            base = svc.get_rule(rid) if rid is not None and body.get('partial') else None
            rule = svc.rule_from_input(body.get('rule') or {}, base=base)
        return svc.dry_run(rule, replace_id=rid, remove=remove)

    @app.post('/api/rules')
    def add_rule(body: dict = Body(...)):
        return svc.add_rule(svc.rule_from_input(body.get('rule') or body))

    @app.put('/api/rules/{rule_id}')
    def update_rule(rule_id: int, body: dict = Body(...)):
        base = svc.get_rule(rule_id)
        rule = svc.rule_from_input(body.get('rule') or {}, base=base)
        return svc.update_rule(rule_id, rule, keep=body.get('keep'))

    @app.delete('/api/rules/{rule_id}')
    def remove_rule(rule_id: int, keep: str = ''):
        k: Any = 'all' if keep == 'all' else [int(x) for x in keep.split(',') if x]
        return svc.remove_rule(rule_id, keep=k)

    # ---- 予約 ----
    @app.get('/api/upcoming')
    def upcoming(days: int | None = None, include_cancelled: bool = False):
        return svc.upcoming(days, include_cancelled)

    @app.post('/api/reservations/once')
    def reserve_once(body: dict = Body(...)):
        return svc.reserve_once(_key(body['station'], body['start'], body['end']), body.get('template'),
                                body.get('name'))

    @app.post('/api/reservations/{res_id}/cancel')
    def cancel(res_id: int):
        return svc.cancel(res_id)

    @app.post('/api/reservations/{res_id}/restore')
    def restore(res_id: int):
        return svc.restore(res_id)

    # ---- 履歴・状態 ----
    @app.get('/api/history')
    def history(limit: int = Query(100, le=1000), offset: int = 0, status: str | None = None,
                rule_id: int | None = None):
        return svc.history(limit=limit, offset=offset, status=status, rule_id=rule_id)

    @app.post('/api/history/{history_id}/restore-duplicate')
    def restore_duplicate(history_id: int):
        """内容による集約を取り消す（移した重複のファイルを元の場所に戻す）。"""
        return svc.restore_duplicate(history_id)

    @app.post('/api/history/{history_id}/delete-file')
    def delete_file(history_id: int):
        """録音ファイルを削除する（重複として移したものは移した先）。履歴は残り、削除したことを記録する。"""
        return svc.delete_file(history_id)

    @app.get('/api/history/{history_id}/audio')
    def history_audio(history_id: int):
        """録音ファイルを返す（重複として移したものは移した先から）。Range に対応するのでシークできる。"""
        return _audio_response(svc.audio_file(history_id))

    @app.get('/api/history/{history_id}/original')
    def history_original(history_id: int):
        """切り出した録音のオリジナル（重複置き場の、切り出し前の元のファイル）を返す。Range に対応する。"""
        return _audio_response(svc.original_file(history_id))

    @app.post('/api/history/merge')
    def merge_history(body: dict = Body(...)):
        """選んだ録音（ids）を同じ内容として集約する。keep を残す（省略時は局の順位で決める）。"""
        ids = body.get('ids')
        if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
            raise Invalid('ids は履歴 id のリスト')
        keep = body.get('keep')
        if keep is not None and not isinstance(keep, int):
            raise Invalid('keep は履歴 id')
        return svc.merge_history(ids, keep)

    def _ids(body: dict) -> list[int]:
        ids = body.get('ids')
        if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
            raise Invalid('ids は履歴 id のリスト')
        return ids

    @app.post('/api/history/concat/preview')
    def concat_preview(body: dict = Body(...)):
        """選んだ録音（ids）を連結したときの順序・保存先・方法を返す（何も変えない）。"""
        return svc.concat_plan(_ids(body))

    @app.post('/api/history/concat')
    def concat_history(body: dict = Body(...)):
        """選んだ録音（ids）を開始時刻順に1つのファイルに連結する。元のファイルは重複置き場へ移す。"""
        return svc.concat_history(_ids(body))

    @app.post('/api/history/{history_id}/undo-concat')
    def undo_concat(history_id: int):
        """連結を取り消す（元のファイルを元の場所に戻し、連結したファイルを消す）。"""
        return svc.undo_concat(history_id)

    @app.post('/api/history/{history_id}/undo-cut')
    def undo_cut(history_id: int):
        """残す範囲への切り出しを元に戻す（重複置き場の元のファイルを元の場所に戻し、切り出したファイルを消す）。"""
        return svc.undo_cut(history_id)

    @app.get('/api/history/{history_id}/trim')
    def trim_state(history_id: int):
        """トリム画面の初期値。基準のファイル（base）の長さ（seconds）と今の範囲（start / end）。単位は秒。"""
        return svc.trim_state(history_id)

    @app.post('/api/history/{history_id}/trim')
    def trim(history_id: int, body: dict = Body(...)):
        """録音を start〜end（基準のファイルの先頭からの秒）に切り出す。base を渡すと、基準が変わっていたら断る。"""
        base = body.get('base')
        if base is not None and not isinstance(base, str):
            raise Invalid('base は文字列')
        return svc.trim(history_id, body.get('start'), body.get('end'), base)

    @app.post('/api/history/{history_id}/rerecord')
    def rerecord(history_id: int):
        """録音履歴の放送を再録音する（タイムフリーの聴取期限内のみ）。"""
        return svc.rerecord(history_id)

    @app.get('/api/recommendations')
    def recommendations(limit: int = 30):
        return svc.recommendations(limit)

    @app.get('/api/health')
    def health():
        return svc.health()

    fetch_thread: dict[str, threading.Thread | None] = {'t': None}
    fetch_lock = threading.Lock()   # 「取得中か」の確認と開始を1つにする（同時に押しても1回だけ始める）

    @app.post('/api/fetch')
    def fetch(wait: bool = False):
        """番組表をすぐ取得する。全局だと数分かかるので既定ではバックグラウンドで行う。"""
        if wait:
            return svc.fetch_programs()
        with fetch_lock:
            t = fetch_thread['t']
            if t is not None and t.is_alive():
                return {'started': False, 'detail': '取得中'}
            fetch_thread['t'] = threading.Thread(target=svc.fetch_programs, name='fetch', daemon=True)
            fetch_thread['t'].start()
            return {'started': True}

    # ---- 設定 ----
    @app.get('/api/settings/notify')
    def notify_settings():
        """通知設定。秘密情報（SMTP パスワード等）は値を返さず、設定済みかどうかだけを返す。"""
        return svc.notify_settings()

    @app.put('/api/settings/notify')
    def update_notify_settings(body: dict = Body(...)):
        """通知設定を保存する（一部の項目だけでもよい）。service.yaml の値より優先し、再起動後も保持する。"""
        return svc.update_notify_settings(body)

    @app.delete('/api/settings/notify')
    def reset_notify_settings():
        """保存した通知設定を消して service.yaml の値に戻す。"""
        return svc.reset_notify_settings()

    @app.post('/api/settings/notify/test')
    def test_notify(body: dict | None = Body(None)):
        """テスト通知を送る。body に設定を渡すと保存せずにその設定で送る。"""
        return svc.test_notify(body)

    @app.get('/api/settings/favorites')
    def favorites_settings():
        """お気に入り局（番組表の既定表示の局、並び順どおり）。defaults は service.yaml の値。"""
        return svc.favorites_settings()

    @app.put('/api/settings/favorites')
    def update_favorites(body: dict = Body(...)):
        """お気に入り局を並び順ごと保存する。再起動後も保持する。body は {"favorites": [局コード, ...]}。"""
        if 'favorites' not in body:
            raise Invalid('favorites が必要')
        return svc.update_favorites(body['favorites'])

    @app.delete('/api/settings/favorites')
    def reset_favorites():
        """保存したお気に入り局を消して service.yaml の値に戻す。"""
        return svc.reset_favorites()

    @app.get('/api/settings/station-priority')
    def station_priority_settings():
        """局の優先順位（同じ放送回が複数局にあるときの代表局の順）。defaults は service.yaml の値。"""
        return svc.station_priority_settings()

    @app.put('/api/settings/station-priority')
    def update_station_priority(body: dict = Body(...)):
        """局の優先順位を並び順ごと保存し、すぐ反映する（予約も作り直す）。body は {"station_priority": [局コード, ...]}。"""
        if 'station_priority' not in body:
            raise Invalid('station_priority が必要')
        return svc.update_station_priority(body['station_priority'])

    @app.delete('/api/settings/station-priority')
    def reset_station_priority():
        """保存した局の優先順位を消して service.yaml の値に戻し、すぐ反映する。"""
        return svc.reset_station_priority()

    @app.post('/api/settings/station-priority/preview')
    def preview_station_priority(body: dict = Body(...)):
        """保存せずに、予約への影響範囲を返す。station_priority を省くと service.yaml の値に戻したときの影響。"""
        return svc.station_priority_impact(body.get('station_priority'))

    @app.get('/api/settings/recommend-exclude')
    def recommend_exclude_settings():
        """おすすめの除外ワード（根拠の出演者・ジャンルとして数えない語）。defaults は service.yaml の値。"""
        return svc.recommend_exclude_settings()

    @app.put('/api/settings/recommend-exclude')
    def update_recommend_exclude(body: dict = Body(...)):
        """おすすめの除外ワードを保存し、すぐ反映する。再起動後も保持する。body は {"words": ["出演", ...]}。"""
        if 'words' not in body:
            raise Invalid('words が必要')
        return svc.update_recommend_exclude(body['words'])

    @app.delete('/api/settings/recommend-exclude')
    def reset_recommend_exclude():
        """保存したおすすめの除外ワードを消して service.yaml の値に戻す。"""
        return svc.reset_recommend_exclude()

    @app.get('/api/settings/once')
    def once_template_settings():
        """「この回だけ録音」の保存先とタグ（album/title/filename/storage_dir）。空の項目は既定値。"""
        return svc.once_template_settings()

    @app.put('/api/settings/once')
    def update_once_template(body: dict = Body(...)):
        """「この回だけ録音」の保存先とタグを保存する。再起動後も保持する。既に予約した回は変わらない。"""
        return svc.update_once_template(body.get('template', body))

    @app.delete('/api/settings/once')
    def reset_once_template():
        """「この回だけ録音」の保存先とタグを既定値に戻す。"""
        return svc.reset_once_template()

    @app.post('/api/settings/once/preview')
    def preview_once_template(body: dict = Body(...)):
        """保存せずに、そのテンプレートで録ったときの保存先とタグの例を返す。"""
        return svc.once_template_example(body.get('template', body))

    # ---- Web UI ----
    if WEB_DIR.exists():
        app.mount('/static', StaticFiles(directory=WEB_DIR), name='static')

        @app.get('/')
        def index():
            return FileResponse(WEB_DIR / 'index.html')

    return app


def serve(cfg_path: Path) -> int:
    import uvicorn
    cfg = config_mod.load(cfg_path)
    svc = Service(cfg, Database(cfg.db_path))
    app = create_app(svc, run_scheduler=True)
    uvicorn.run(app, host=cfg.server.host, port=cfg.server.port, log_level='info')
    return 0
