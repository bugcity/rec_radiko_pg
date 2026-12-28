"""保存先とタグのテンプレート（現行版の方式を引き継ぐ）。

artist は放送ごとの出演者（radiko の pfm）で決まり、ルールでは設定しない
（ゲストが変わるため。2026-12-28 ユーザー決定）。テンプレートで設定できるのは
album / title / filename / storage_dir で、{artist} はその放送の出演者を指す。

各項目は datetime.strftime の書式を受け付け、録音開始時刻（最初の枠の開始）を埋め込む。
その後 {名前} を置き換える。評価は3段階:
  1. album               （{pfm} {radiko_title} {title_key} {station} {artist} を参照可）
  2. title               （1 に加えて {artist} {album}）
  3. filename, storage_dir（2 に加えて {title}）
strftime を先に適用するので、埋め込まれる値の中の % は書式として解釈されない。
埋め込まれる値の中の '/' は '／' に置き換える（意図しない階層を作らないため）。
テンプレート自体に書いた '/' は storage_dir の階層区切りとして扱う。

ルールで省略した項目は既定値を使う（現行版のワード検索と同じ結果になる）。
"""
from __future__ import annotations

from datetime import datetime

from .models import TEMPLATE_FIELDS

DEFAULT_TEMPLATE = {
    'album': '{title_key}',
    'title': '{title_key}',
    'filename': '{title_key}_%Y%m%d',
    'storage_dir': '{title_key}',
}


def _fill(template: str, start: datetime, values: dict[str, str]) -> str:
    out = start.strftime(template)
    for name, value in values.items():
        out = out.replace('{' + name + '}', (value or '').replace('/', '／'))
    return out


def render(template: dict, start: datetime, *, pfm: str, radiko_title: str, title_key: str, station: str) -> dict:
    t = {**DEFAULT_TEMPLATE, **{k: v for k, v in (template or {}).items() if v not in (None, '')}}
    values = {'pfm': pfm, 'radiko_title': radiko_title, 'title_key': title_key, 'station': station, 'artist': pfm}
    values['album'] = _fill(t['album'], start, values)
    values['title'] = _fill(t['title'], start, values)
    return {
        'artist': (pfm or '').replace('/', '／'),   # 埋め込みと同じ置換（以前の既定 '{pfm}' と同じ結果）
        'album': values['album'],
        'title': values['title'],
        'filename': _fill(t['filename'], start, values) + '.m4a',
        'storage_dir': _fill(t['storage_dir'], start, values),
    }


def validate(template: dict) -> None:
    if 'artist' in (template or {}):
        raise ValueError('artist はルールで設定できない（放送ごとの出演者で決まる。保存先などでは {artist} で参照できる）')
    unknown = set(template or {}) - set(TEMPLATE_FIELDS)
    if unknown:
        raise ValueError(f'未知のテンプレート項目: {sorted(unknown)}（使えるのは {", ".join(TEMPLATE_FIELDS)}）')
    for k, v in (template or {}).items():
        if v is not None and not isinstance(v, str):
            raise ValueError(f'template.{k} は文字列')


def without_artist(template: dict) -> dict:
    """固定の artist を外したテンプレート（以前の形式のルール・写しの変換用）。

    ほかの項目の {artist} は、外した値をその場に書いた形にして結果を変えない
    （例: artist 'オードリー'、storage_dir '{artist}/%Y' → storage_dir 'オードリー/%Y'）。
    埋め込み値と同じく '/' は '／' にする。
    """
    t = dict(template or {})
    artist = t.pop('artist', None)
    if artist in (None, ''):
        return t
    literal = str(artist).replace('/', '／')
    return {k: v.replace('{artist}', literal) if isinstance(v, str) else v for k, v in t.items()}
