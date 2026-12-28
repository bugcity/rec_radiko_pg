"""ルールの条件木。

葉: {"field": フィールド, "op": 演算子, "value": 値}
節: {"and": [子...]} / {"or": [子...]} / {"not": 子}

フィールドはすべて文字列として評価する。演算子も全フィールド共通。
  title   番組名（置換設定の適用後）
  pfm     出演者
  desc    説明文（HTML タグを除いたもの）
  station 局コード（例: LFR）
  weekday 曜日（月 火 水 木 金 土 日。開始時刻の暦日で決める）
  time    時間帯（"HH:MM-HH:MM"。開始-終了、24時間表記）
演算子: exact（完全一致） / contains（部分一致） / prefix（前方一致） / regex（正規表現）
regex 以外は text.normalize で正規化してから比較する。regex は大文字小文字を区別せず re.search。
"""
from __future__ import annotations

import re
from typing import Any, Callable

from .text import normalize

FIELDS = ('title', 'pfm', 'desc', 'station', 'weekday', 'time')
OPS = ('exact', 'contains', 'prefix', 'regex')
WEEKDAYS = ('月', '火', '水', '木', '金', '土', '日')


class ConditionError(ValueError):
    pass


def validate(cond: Any, path: str = '$') -> None:
    """条件木の形を検査する。不正なら ConditionError。"""
    if not isinstance(cond, dict):
        raise ConditionError(f'{path}: 条件はオブジェクトで書く')
    keys = set(cond)
    if keys in ({'and'}, {'or'}):
        op = next(iter(keys))
        children = cond[op]
        if not isinstance(children, list) or not children:
            raise ConditionError(f'{path}.{op}: 1つ以上の子条件のリストが必要')
        for i, child in enumerate(children):
            validate(child, f'{path}.{op}[{i}]')
        return
    if keys == {'not'}:
        validate(cond['not'], f'{path}.not')
        return
    if keys == {'field', 'op', 'value'}:
        if cond['field'] not in FIELDS:
            raise ConditionError(f'{path}.field: {cond["field"]!r} は未知のフィールド（{", ".join(FIELDS)}）')
        if cond['op'] not in OPS:
            raise ConditionError(f'{path}.op: {cond["op"]!r} は未知の演算子（{", ".join(OPS)}）')
        if not isinstance(cond['value'], str) or not cond['value']:
            raise ConditionError(f'{path}.value: 空でない文字列が必要')
        if cond['op'] == 'regex':
            try:
                re.compile(cond['value'])
            except re.error as e:
                raise ConditionError(f'{path}.value: 正規表現が不正: {e}') from e
        elif not normalize(cond['value']):
            raise ConditionError(f'{path}.value: 正規化すると空になる値は使えない')
        return
    raise ConditionError(f'{path}: and / or / not / (field, op, value) のいずれかで書く')


def match_text(op: str, value: str, text: str) -> bool:
    if op == 'regex':
        return re.search(value, text or '', re.IGNORECASE) is not None
    v = normalize(value)
    t = normalize(text)
    if not v:
        return False
    if op == 'exact':
        return t == v
    if op == 'contains':
        return v in t
    if op == 'prefix':
        return t.startswith(v)
    raise ConditionError(f'unknown op: {op}')


def evaluate(cond: dict, fields: Callable[[str], str]) -> bool:
    """fields(name) がフィールド値を返す。"""
    if 'and' in cond:
        return all(evaluate(c, fields) for c in cond['and'])
    if 'or' in cond:
        return any(evaluate(c, fields) for c in cond['or'])
    if 'not' in cond:
        return not evaluate(cond['not'], fields)
    return match_text(cond['op'], cond['value'], fields(cond['field']))


def matched_leaves(cond: dict, fields: Callable[[str], str]) -> list[dict]:
    """一致した葉（NOT の下を除く）を返す。dry-run で一致理由を見せるため。"""
    if 'and' in cond or 'or' in cond:
        out = []
        for c in cond.get('and', cond.get('or', [])):
            out.extend(matched_leaves(c, fields))
        return out
    if 'not' in cond:
        return []
    return [cond] if match_text(cond['op'], cond['value'], fields(cond['field'])) else []


def describe(cond: dict) -> str:
    """人が読むための一行表現。"""
    if 'and' in cond:
        return '(' + ' AND '.join(describe(c) for c in cond['and']) + ')'
    if 'or' in cond:
        return '(' + ' OR '.join(describe(c) for c in cond['or']) + ')'
    if 'not' in cond:
        return 'NOT ' + describe(cond['not'])
    return f'{cond["field"]} {cond["op"]} {cond["value"]!r}'


# ---- SQL での絞り込み ----
# 条件の定義は evaluate（Python）だけ。SQL は候補を絞るためだけに使う。
# narrow_sql は「一致するものをすべて含む」条件（上界）を作る。候補をこれで絞ってから evaluate で判定する。
# regex 以外の葉は正規化済みの列（column(field) が返す列。列の値は normalize(フィールド値)）で
# match_text と同じ比較になるので、上界と下界が一致する。regex の葉は SQL にしない
# （上界は「すべて」、下界は「なし」）。NOT の下は子の下界を否定したものが上界になる。

_TRUE = ('1', [])
_FALSE = ('0', [])


def _leaf_sql(cond: dict, column: Callable[[str], str], upper: bool) -> tuple[str, list]:
    if cond['op'] == 'regex':
        return _TRUE if upper else _FALSE
    v = normalize(cond['value'])
    if not v:
        return _FALSE
    col = column(cond['field'])
    if cond['op'] == 'exact':
        return f'{col} = ?', [v]
    if cond['op'] == 'contains':
        return f'instr({col}, ?) > 0', [v]
    if cond['op'] == 'prefix':
        return f'substr({col}, 1, ?) = ?', [len(v), v]
    raise ConditionError(f'unknown op: {cond["op"]}')


def _bound_sql(cond: dict, column: Callable[[str], str], upper: bool) -> tuple[str, list]:
    if 'and' in cond or 'or' in cond:
        op = 'and' if 'and' in cond else 'or'
        parts = [_bound_sql(c, column, upper) for c in cond[op]]
        # 定数を畳む（regex だけの枝が絞り込みを消さないように）
        absorbing, neutral = (_FALSE, _TRUE) if op == 'and' else (_TRUE, _FALSE)
        if absorbing in parts:
            return absorbing
        parts = [p for p in parts if p != neutral]
        if not parts:
            return neutral
        if len(parts) == 1:
            return parts[0]
        return '(' + f' {op.upper()} '.join(f'({s})' for s, _ in parts) + ')', [x for _, ps in parts for x in ps]
    if 'not' in cond:
        s, ps = _bound_sql(cond['not'], column, not upper)
        if (s, ps) == _TRUE:
            return _FALSE
        if (s, ps) == _FALSE:
            return _TRUE
        return f'NOT ({s})', ps
    return _leaf_sql(cond, column, upper)


def narrow_sql(cond: dict, column: Callable[[str], str]) -> tuple[str, list]:
    """条件に一致する行をすべて含む SQL 条件（WHERE 句の式）とその引数。"""
    return _bound_sql(cond, column, True)
