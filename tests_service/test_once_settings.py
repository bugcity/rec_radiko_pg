"""「この回だけ録音」の保存先とタグの設定: サービスに保存して再起動後も保持し、予約の写しに使う。"""
from radiko_service.models import Rule

from . import test_settings


def start(tmp_path):
    svc, c = test_settings.start(tmp_path)
    svc.fetch_programs()
    return svc, c

KEY = ('LFR', '20260106010000', '20260106030000')
BODY = {'station': 'LFR', 'start': '20260106010000', 'end': '20260106030000'}


def output(c, start='20260106010000'):
    return next(u for u in c.get('/api/upcoming').json() if u['start'] == start)['output']


def test_default_is_the_template_default(tmp_path):
    _, c = start(tmp_path)
    s = c.get('/api/settings/once').json()
    assert s['saved'] is False and s['template'] == {}
    assert s['defaults'] == {'album': '{title_key}', 'title': '{title_key}', 'filename': '{title_key}_%Y%m%d',
                             'storage_dir': '{title_key}'}
    c.post('/api/reservations/once', json=BODY)
    assert output(c)['path'] == 'オードリーのオールナイトニッポン/オードリーのオールナイトニッポン_20260106.m4a'


def test_saved_settings_apply_to_once_and_persist_across_restart(tmp_path):
    _, c = start(tmp_path)
    t = {'storage_dir': '単発/{station}', 'filename': '{title_key}_%Y%m%d_%H%M', 'album': '単発録音', 'title': '{title_key} %m/%d'}
    r = c.put('/api/settings/once', json={'template': {**t, 'album': ' 単発録音 '}}).json()
    assert r['saved'] is True and r['template'] == t
    assert r['example']['storage_dir'] == '単発/LFR' and r['example']['album'] == '単発録音'
    _, c = start(tmp_path)    # 再起動
    assert c.get('/api/settings/once').json()['template'] == t
    res = c.post('/api/reservations/once', json=BODY).json()
    assert res['detached'] is True
    o = output(c)
    assert o['path'] == '単発/LFR/オードリーのオールナイトニッポン_20260106_0100.m4a'
    assert (o['artist'], o['album'], o['title']) == ('オードリー', '単発録音', 'オードリーのオールナイトニッポン 01/06')


def test_explicit_template_overrides_settings_per_field(tmp_path):
    svc, c = start(tmp_path)
    c.put('/api/settings/once', json={'template': {'storage_dir': '単発', 'album': '単発録音'}})
    svc.reserve_once(KEY, template={'album': '指定'})
    o = output(c)
    assert o['storage_dir'] == '単発' and o['album'] == '指定'


def test_changing_settings_does_not_change_reserved_once(tmp_path):
    _, c = start(tmp_path)
    c.put('/api/settings/once', json={'template': {'storage_dir': '前'}})
    c.post('/api/reservations/once', json=BODY)
    c.put('/api/settings/once', json={'template': {'storage_dir': '後'}})
    assert output(c)['storage_dir'] == '前'
    c.post('/api/reservations/once', json={**BODY, 'start': '20260106030000', 'end': '20260106043000'})
    assert output(c, '20260106030000')['storage_dir'] == '後'


def test_settings_do_not_affect_rules(tmp_path):
    svc, c = start(tmp_path)
    c.put('/api/settings/once', json={'template': {'storage_dir': '単発'}})
    svc.add_rule(Rule.from_dict({'name': 'オードリー', 'condition': {'field': 'title', 'op': 'contains', 'value': 'オードリー'}}))
    assert output(c)['storage_dir'] == 'オードリーのオールナイトニッポン'


def test_reset_and_empty_fields_return_to_default(tmp_path):
    _, c = start(tmp_path)
    c.put('/api/settings/once', json={'template': {'storage_dir': '単発', 'album': ''}})
    assert c.get('/api/settings/once').json()['template'] == {'storage_dir': '単発'}
    assert c.put('/api/settings/once', json={'template': {'storage_dir': ' '}}).json()['saved'] is False
    c.put('/api/settings/once', json={'template': {'storage_dir': '単発'}})
    r = c.delete('/api/settings/once').json()
    assert r['saved'] is False and r['template'] == {}
    _, c = start(tmp_path)
    assert c.get('/api/settings/once').json()['saved'] is False


def test_invalid_rejected_and_not_saved(tmp_path):
    _, c = start(tmp_path)
    for t, msg in (({'artist': 'x'}, 'artist'), ({'genre': 'x'}, '未知'), ({'album': 1}, '文字列')):
        r = c.put('/api/settings/once', json={'template': t})
        assert r.status_code == 400 and msg in r.json()['detail']
    assert c.get('/api/settings/once').json()['saved'] is False


def test_preview_does_not_save(tmp_path):
    _, c = start(tmp_path)
    e = c.post('/api/settings/once/preview', json={'template': {'storage_dir': '%Y/{station}'}}).json()
    assert e['storage_dir'] == '2026/LFR' and e['filename'] == 'オードリーのオールナイトニッポン_20260106.m4a'
    assert c.get('/api/settings/once').json()['saved'] is False
