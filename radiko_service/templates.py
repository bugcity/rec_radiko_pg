"""保存先とタグのテンプレート（現行版の方式を引き継ぐ）。

各項目は datetime.strftime の書式を受け付け、録音開始時刻（最初の枠の開始）を埋め込む。
その後 {名前} を置き換える。評価は3段階:
  1. artist, album       （{pfm} {radiko_title} {title_key} {station} を参照可）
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
    'artist': '{pfm}',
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
    values = {'pfm': pfm, 'radiko_title': radiko_title, 'title_key': title_key, 'station': station}
    values['artist'] = _fill(t['artist'], start, values)
    values['album'] = _fill(t['album'], start, values)
    values['title'] = _fill(t['title'], start, values)
    return {
        'artist': values['artist'],
        'album': values['album'],
        'title': values['title'],
        'filename': _fill(t['filename'], start, values) + '.m4a',
        'storage_dir': _fill(t['storage_dir'], start, values),
    }


def validate(template: dict) -> None:
    unknown = set(template or {}) - set(TEMPLATE_FIELDS)
    if unknown:
        raise ValueError(f'未知のテンプレート項目: {sorted(unknown)}（使えるのは {", ".join(TEMPLATE_FIELDS)}）')
    for k, v in (template or {}).items():
        if v is not None and not isinstance(v, str):
            raise ValueError(f'template.{k} は文字列')
