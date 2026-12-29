"""Web UI の局の検索（stations.js）を Node のテストで確かめる。node がなければ飛ばす。"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(shutil.which('node') is None, reason='node がない')
def test_station_search_js():
    r = subprocess.run(['node', '--test', str(ROOT / 'tests_service' / 'station_search.test.js')],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.skipif(shutil.which('node') is None, reason='node がない')
def test_web_js_syntax():
    for f in ('app.js', 'stations.js'):
        r = subprocess.run(['node', '--check', str(ROOT / 'radiko_service' / 'web' / f)], capture_output=True, text=True)
        assert r.returncode == 0, f + r.stderr


def test_index_loads_stations_before_app():
    html = (ROOT / 'radiko_service' / 'web' / 'index.html').read_text()
    assert html.index('/static/stations.js') < html.index('/static/app.js')
