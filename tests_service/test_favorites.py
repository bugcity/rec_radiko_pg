"""お気に入り局の編集: service.yaml の favorites を初期値にし、画面で保存した並びは再起動後も保持し、番組表の既定表示に使う。"""
from . import test_settings


def start(tmp_path, favorites='[LFR, TBS, QRR]'):
    """favorites を書いた service.yaml から起動する（再起動はもう一度呼ぶ）。局一覧は番組表の取得で入る。"""
    path = tmp_path / 'service.yaml'
    if not path.exists():
        path.write_text(test_settings.YAML + (f'favorites: {favorites}\n' if favorites is not None else ''))
    svc, c = test_settings.start(tmp_path)
    svc.fetch_programs()
    return svc, c


def fav(c):
    return c.get('/api/settings/favorites').json()


def test_initial_value_is_service_yaml(tmp_path):
    _, c = start(tmp_path)
    assert fav(c) == {'favorites': ['LFR', 'TBS', 'QRR'], 'defaults': ['LFR', 'TBS', 'QRR'], 'saved': False}
    assert c.get('/api/meta').json()['favorites'] == ['LFR', 'TBS', 'QRR']


def test_no_favorites_in_yaml(tmp_path):
    _, c = start(tmp_path, favorites=None)
    assert fav(c) == {'favorites': [], 'defaults': [], 'saved': False}


def test_save_keeps_order_and_applies_to_guide_default_and_persists(tmp_path):
    _, c = start(tmp_path)
    r = c.put('/api/settings/favorites', json={'favorites': ['OBC', 'LFR']}).json()
    assert r == {'favorites': ['OBC', 'LFR'], 'defaults': ['LFR', 'TBS', 'QRR'], 'saved': True}
    # 番組表の既定表示（/api/meta の favorites）に保存直後から並び順どおり反映する
    assert c.get('/api/meta').json()['favorites'] == ['OBC', 'LFR']
    st = {s['id']: s['favorite'] for s in c.get('/api/stations').json()}
    assert st == {'LFR': True, 'OBC': True}
    # 再起動後も保持し、service.yaml は書き換えない
    _, c = start(tmp_path)
    assert fav(c)['favorites'] == ['OBC', 'LFR'] and fav(c)['saved'] is True
    assert c.get('/api/meta').json()['favorites'] == ['OBC', 'LFR']
    assert 'favorites: [LFR, TBS, QRR]' in (tmp_path / 'service.yaml').read_text()


def test_reorder_and_remove(tmp_path):
    _, c = start(tmp_path)
    c.put('/api/settings/favorites', json={'favorites': ['LFR', 'OBC']})
    c.put('/api/settings/favorites', json={'favorites': ['OBC', 'LFR']})
    assert c.get('/api/meta').json()['favorites'] == ['OBC', 'LFR']
    c.put('/api/settings/favorites', json={'favorites': ['OBC']})
    assert c.get('/api/meta').json()['favorites'] == ['OBC']


def test_empty_list_is_saved_not_reverted_to_yaml(tmp_path):
    _, c = start(tmp_path)
    assert c.put('/api/settings/favorites', json={'favorites': []}).json()['saved'] is True
    _, c = start(tmp_path)
    assert fav(c)['favorites'] == [] and c.get('/api/meta').json()['favorites'] == []


def test_reset_returns_to_yaml(tmp_path):
    _, c = start(tmp_path)
    c.put('/api/settings/favorites', json={'favorites': ['OBC']})
    r = c.delete('/api/settings/favorites').json()
    assert r == {'favorites': ['LFR', 'TBS', 'QRR'], 'defaults': ['LFR', 'TBS', 'QRR'], 'saved': False}
    _, c = start(tmp_path)
    assert c.get('/api/meta').json()['favorites'] == ['LFR', 'TBS', 'QRR']


def test_invalid_values_are_rejected_and_not_saved(tmp_path):
    _, c = start(tmp_path)
    c.put('/api/settings/favorites', json={'favorites': ['LFR']})
    for body in ({'favorites': 'LFR'}, {'favorites': [1]}, {'favorites': ['LFR', 'LFR']},
                 {'favorites': ['LFR', 'NOPE']}, {}):
        r = c.put('/api/settings/favorites', json=body)
        assert r.status_code == 400, body
    assert 'NOPE' in c.put('/api/settings/favorites', json={'favorites': ['NOPE']}).json()['detail']
    assert fav(c)['favorites'] == ['LFR']


def test_yaml_value_with_unknown_station_is_shown_as_is(tmp_path):
    # service.yaml の TBS / QRR は局一覧（偽の番組表では LFR / OBC）にないが、読むときは壊さずそのまま返す
    _, c = start(tmp_path)
    assert fav(c)['favorites'] == ['LFR', 'TBS', 'QRR']
