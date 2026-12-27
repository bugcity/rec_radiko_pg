import json
import re
from pathlib import Path

from radiko_service import conditions
from radiko_service.mcp_server import build

SKILL = Path(__file__).resolve().parent.parent / 'skills' / 'rec-radiko' / 'SKILL.md'


def test_skill_frontmatter():
    text = SKILL.read_text(encoding='utf-8')
    m = re.match(r'---\nname: (.+)\ndescription: (.+)\n---\n', text)
    assert m and m.group(1) == 'rec-radiko'


def test_skill_condition_examples_are_valid():
    blocks = re.findall(r'```json\n(.*?)```', SKILL.read_text(encoding='utf-8'), re.S)
    assert len(blocks) == 2
    for b in blocks:
        conditions.validate(json.loads(b))


def test_skill_mentions_only_existing_tools():
    import asyncio
    import httpx
    tools = {t.name for t in asyncio.run(build(httpx.Client(base_url='http://x')).list_tools())}
    used = set(re.findall(r'`([a-z_]+)\(', SKILL.read_text(encoding='utf-8')))
    assert used and used <= tools, used - tools
