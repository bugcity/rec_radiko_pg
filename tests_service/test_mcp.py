import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from radiko_service.mcp_server import build
from radiko_service.server import create_app

from .helpers import make_service
from .test_core import stations_basic

EXPECTED_TOOLS = {'search_programs', 'dry_run_rule', 'list_rules', 'add_rule', 'update_rule', 'remove_rule',
                  'list_upcoming', 'cancel_reservation', 'recording_history', 'recommendations',
                  'reserve_once'}


@pytest.fixture
def mcp(tmp_path):
    svc, clock = make_service(tmp_path, stations_basic())
    svc.fetch_programs()
    return build(TestClient(create_app(svc))), svc


def call(mcp, name, **args):
    r = asyncio.run(mcp.call_tool(name, args))
    if r.is_error:
        raise RuntimeError(r.content[0].text)
    if r.structured_content is not None:
        sc = r.structured_content
        return sc.get('result', sc) if isinstance(sc, dict) and set(sc) == {'result'} else sc
    return json.loads(r.content[0].text)


def test_tool_list_matches_plan_and_answers(mcp):
    m, _ = mcp
    assert {t.name for t in asyncio.run(m.list_tools())} == EXPECTED_TOOLS


def test_search_dryrun_add_upcoming_flow(mcp):
    m, _ = mcp
    found = call(m, 'search_programs', query='三四郎')
    assert {p['station'] for p in found} == {'LFR', 'OBC'}
    rule = {'name': '三四郎', 'condition': {'field': 'pfm', 'op': 'contains', 'value': '三四郎'},
            'preferred_stations': ['LFR'], 'active_from': '20260105120000'}
    dr = call(m, 'dry_run_rule', rule=rule)
    assert [x['status'] for x in dr['matches']].count('adopted') == 2
    assert any(x['status'] == 'station_not_selected' for x in dr['matches'])
    added = call(m, 'add_rule', rule=rule)
    assert [u['start'] for u in added['upcoming']] == ['20260106030000', '20260113030000']
    rid = added['rule']['id']
    assert call(m, 'list_rules')[0]['upcoming_count'] == 2
    # 変更（部分）: 曜日を月に → 2件消える、1件残す
    dr = call(m, 'dry_run_rule', rule_id=rid, rule={'condition': {'and': [
        {'field': 'pfm', 'op': 'contains', 'value': '三四郎'}, {'field': 'weekday', 'op': 'exact', 'value': '月'}]}})
    removed = dr['impact']['removed']
    assert len(removed) == 2
    upd = call(m, 'update_rule', rule_id=rid, changes={'condition': {'and': [
        {'field': 'pfm', 'op': 'contains', 'value': '三四郎'}, {'field': 'weekday', 'op': 'exact', 'value': '月'}]}},
        keep=[removed[0]['reservation_id']])
    assert upd['upcoming'] == []
    up = call(m, 'list_upcoming')
    assert len(up) == 1 and up[0]['detached']
    call(m, 'cancel_reservation', reservation_ids=up[0]['reservation_ids'])
    assert call(m, 'list_upcoming') == []
    assert call(m, 'remove_rule', rule_id=rid)['removed'] == rid
    assert call(m, 'recording_history') == []
    assert call(m, 'recommendations') == []


def test_invalid_rule_is_tool_error(mcp):
    m, _ = mcp
    from mcp.server.mcpserver.exceptions import ToolError
    with pytest.raises(ToolError, match='未知のフィールド'):
        asyncio.run(m.call_tool('dry_run_rule', {'rule': {'name': 'x', 'condition': {'field': 'nope', 'op': 'exact',
                                                                                         'value': 'a'}}}))
