"""おすすめの除外ワード: 登録した語を根拠（出演者・ジャンル）に数えない。保存すると再起動なしで反映する。"""
import pytest
from fastapi.testclient import TestClient

from radiko_service import config as config_mod
from radiko_service.core import Service
from radiko_service.db import Database
from radiko_service.server import create_app

from .helpers import Clock, FakeClient, prog
from .test_settings import YAML

URL = '/api/settings/recommend-exclude'


def start(tmp_path, extra=''):
    """service.yaml から起動する（再起動はもう一度呼ぶ）。役割表記「(出演)」だけが履歴と共通する特番と、同じ人が出る番組。"""
    path = tmp_path / 'service.yaml'
    if not path.exists():
        path.write_text(YAML + extra)
    cfg = config_mod.load(path, env={})
    cfg.fetch.request_interval_seconds = 0
    cfg.notify.method = 'none'
    data = {'LFR': [prog(title='年末特番', pfm='別人花子(出演)', start='20260106010000', end='20260106030000'),
                    prog(title='太郎の番組', pfm='出演太郎（出演）', start='20260107010000', end='20260107030000')]}
    svc = Service(cfg, Database(cfg.db_path), FakeClient(data), Clock('20260105120000'))
    svc.fetch_programs()
    if not svc.db.history():
        for i, pfm in enumerate(('出演太郎(出演)', '出演太郎(出演)', '次郎(出演)')):
            d = f'2025123{i % 2}0{i}0000'
            svc.db.add_history({'reservation_ids': [], 'station': 'LFR', 'start': d, 'end': d, 'title': f'過去の番組{"あいう"[i]}',
                                'pfm': pfm, 'genre': 'トーク', 'rule_name': 'x', 'status': 'success', 'finished_at': d})
    return svc, TestClient(create_app(svc))


def recs(c):
    return {r['program']['title']: r['reason'] for r in c.get('/api/recommendations').json()}


def test_excluded_word_is_not_counted_without_restart(tmp_path):
    svc, c = start(tmp_path)
    assert c.get(URL).json() == {'words': [], 'defaults': [], 'saved': False}
    assert recs(c) == {'年末特番': '出演者「出演」を3回録音している（特番）', '太郎の番組': '出演者「出演」を3回録音している'}
    before = c.get('/api/programs/search', params={'q': '出演'}).json()
    # 表記差（全角・括弧）は区別しない。語の一部が同じ「出演太郎」は残り、本来の根拠が出る
    assert c.put(URL, json={'words': ['（出演）']}).json() == {'words': ['（出演）'], 'defaults': [], 'saved': True}
    assert recs(c) == {'太郎の番組': '出演者「出演太郎」を2回録音している'}
    # 番組の表示・検索は変わらない
    assert c.get('/api/programs/search', params={'q': '出演'}).json() == before and len(before) == 2
    # 再起動後も保持する。外せば元に戻る
    _, c = start(tmp_path)
    assert c.get(URL).json()['words'] == ['（出演）'] and '年末特番' not in recs(c)
    c.put(URL, json={'words': []})
    assert '年末特番' in recs(c)


def test_service_yaml_is_initial_value_and_reset_returns_to_it(tmp_path):
    _, c = start(tmp_path, 'recommend_exclude_words: [出演]\n')
    assert c.get(URL).json() == {'words': ['出演'], 'defaults': ['出演'], 'saved': False} and '年末特番' not in recs(c)
    assert c.put(URL, json={'words': []}).json()['saved'] is True and '年末特番' in recs(c)
    assert c.delete(URL).json() == {'words': ['出演'], 'defaults': ['出演'], 'saved': False} and '年末特番' not in recs(c)


def test_genre_is_also_excluded(tmp_path):
    svc, c = start(tmp_path)
    svc.client.data['LFR'].append(prog(title='新番組 はじまる', pfm='新人', start='20260108010000', end='20260108020000'))
    svc.fetch_programs()
    assert recs(c)['新番組 はじまる'] == 'よく録るジャンル「トーク」の新番組'
    c.put(URL, json={'words': ['トーク']})
    assert '新番組 はじまる' not in recs(c)


def test_invalid_values_are_rejected_and_not_saved(tmp_path):
    _, c = start(tmp_path)
    c.put(URL, json={'words': ['出演']})
    for body in ({}, {'words': None}, {'words': '出演'}, {'words': [1]}, {'words': ['']}, {'words': ['（）']},
                 {'words': ['出演', '(出演)']}):
        assert c.put(URL, json=body).status_code == 400, body
    assert c.get(URL).json()['words'] == ['出演']


def test_invalid_yaml_is_rejected(tmp_path):
    (tmp_path / 'service.yaml').write_text(YAML + 'recommend_exclude_words: 出演\n')
    with pytest.raises(ValueError, match='recommend_exclude_words'):
        config_mod.load(tmp_path / 'service.yaml', env={})
