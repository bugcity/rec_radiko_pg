"""現行 radio.yaml をサービスのルールへ移す。並行運用の比較も行う。

  python -m radiko_service.migrate convert radio.yaml            # ルールに変換して表示（何も書き込まない）
  python -m radiko_service.migrate import  radio.yaml [--apply]  # サービスに dry-run（--apply で追加）
  python -m radiko_service.migrate import  radio.yaml --redo [--apply]  # 移行済みのワードルールを置き換える
  python -m radiko_service.migrate compare radio.yaml            # 現行版とサービスの予約予定を比べる
  python -m radiko_service.migrate compare-files 現行storage サービスstorage --since YYYYMMDD

写し方（PLAN の決定どおり）:
  番組決め打ち  → AND(局, 番組名[radiko_title と radiko_aliases の OR], 曜日)。演算子は title_match_mode。
                  保存先・タグはそのまま（ただし artist は移さない。放送ごとの出演者で決まる。
                  ほかの項目の {artist} は固定の値に置き換える）。series_key は連結キーへ。priority 10（現行は決め打ちがワードに優先）。
  ワード検索    → ワードごとに1ルール: AND(局の OR, 番組名 OR 出演者)。名前は「ワード: {ワード}」。
                  演算子は words_by_mode のキー（同じワードが複数の演算子にあれば、その葉をすべて OR に入れる）。priority 0。
  preferred_station_by_word → 条件ではなく局選択。そのワードのルールの preferred_stations に入れる。
                  ワードルールには bundle_overlaps を付ける（現行の「同日・同一ワードで最長1件」の後継。
                  時間が重なり同じワードに一致した放送だけを最長の1件に束ねる）。
  移行のやり直し（import --redo）: 移行済みのワードルール（名前が「ワード: 」で始まるもの。以前の版が
                  複数ワードを1つにまとめたものを含む）を、今の変換結果のワードルールに置き換える。
                  決め打ちルールは同名があれば触らない。置き換えは「新しいルールを足す → 同名は更新 →
                  残りの古いルールを消す」の順で行い、予約は参照が移るだけで消えない（取消も残る）。
                  新しいワードルールの active_from・enabled は、そのワードを含んでいた古いルールから引き継ぐ。
  key_strip_regex / replace → サービスの設定（service.yaml の key_strip_regex / title_replace）。変換結果に表示する。
  active_from   → 既定は変換時刻（今後の放送だけ）。--last-record-at を渡すと、決め打ちルールは
                  last_record_at.yaml の最終録音より後から。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import yaml

from .config import DEFAULT_KEY_STRIP_REGEX
from .models import TIME_FMT, parse_time
from .templates import without_artist
from .text import series_key as make_series_key

WORD_RULE_PREFIX = 'ワード: '   # 移行で作るワードルールの名前（やり直しで置き換える対象の目印）
WEEKDAY = {'月曜日': '月', '火曜日': '火', '水曜日': '水', '木曜日': '木', '金曜日': '金', '土曜日': '土', '日曜日': '日'}


def _or(nodes: list[dict]) -> dict:
    return nodes[0] if len(nodes) == 1 else {'or': nodes}


def _and(nodes: list[dict]) -> dict:
    return nodes[0] if len(nodes) == 1 else {'and': nodes}


def global_settings(radio: list[dict]) -> dict:
    """現行版と同じ規則で共通設定を拾う（最初の key_strip_regex、最初のワードルールの replace）。"""
    key_strip = next((cf['key_strip_regex'] for cf in radio if 'key_strip_regex' in cf), list(DEFAULT_KEY_STRIP_REGEX))
    replace = {}
    for cf in radio:
        if 'words_by_mode' in cf:
            replace = cf.get('replace', {}) or {}
            break
    return {'key_strip_regex': key_strip, 'title_replace': replace}


def _word_leaves(words_by_mode: dict, only: set[str] | None = None) -> list[dict]:
    out = []
    for mode, words in words_by_mode.items():
        for w in words:
            if only is not None and str(w) not in only:
                continue
            out += [{'field': 'title', 'op': mode, 'value': str(w)}, {'field': 'pfm', 'op': mode, 'value': str(w)}]
    return out


def convert(radio: list[dict], now: str, last_record_at: dict | None = None) -> tuple[list[dict], list[str]]:
    """radio.yaml をルール（API に渡す dict）のリストにする。戻り値は (ルール, 注意書き)。"""
    settings = global_settings(radio)
    # 現行版は正規化した連結キーで記録している。表記の差で引き損ねないよう同じ規則で正規化して引く
    latest = {make_series_key(str(k), settings['key_strip_regex']): str(v) for k, v in (last_record_at or {}).items()}
    rules, notes = [], []
    names: set[str] = set()
    dropped_artist = 0
    for i, cf in enumerate(radio):
        if 'words_by_mode' in cf:
            stations = cf.get('stations', [])
            pref_by_word = {str(w): st for w, st in (cf.get('preferred_station_by_word') or {}).items()}
            for w, st in pref_by_word.items():
                if st not in stations:
                    notes.append(f'#{i}: 優先局 {st} が stations にない（現行版と同じく優先局として扱う）')
            st_cond = _or([{'field': 'station', 'op': 'exact', 'value': s} for s in stations])
            words = list(dict.fromkeys(str(w) for ws in cf['words_by_mode'].values() for w in ws))
            for word in words:
                pref = [pref_by_word[word]] if word in pref_by_word else []
                name = WORD_RULE_PREFIX + word
                if name in names:
                    name += f' #{i}'
                names.add(name)
                rules.append({'name': name, 'condition': _and([st_cond, _or(_word_leaves(cf['words_by_mode'], {word}))]),
                              'template': {}, 'series_key': '', 'preferred_stations': pref, 'priority': 0,
                              'bundle_overlaps': True, 'active_from': now})
            continue
        if 'station' not in cf:
            notes.append(f'#{i}: words_by_mode も station もないので移さない')
            continue
        mode = cf.get('title_match_mode', 'prefix')
        titles = [cf['radiko_title']] + list(cf.get('radiko_aliases', []))
        nodes = [{'field': 'station', 'op': 'exact', 'value': cf['station']},
                 _or([{'field': 'title', 'op': mode, 'value': str(t)} for t in titles])]
        if 'radiko_dayw' in cf:
            if cf['radiko_dayw'] not in WEEKDAY:
                notes.append(f'#{i}: radiko_dayw {cf["radiko_dayw"]!r} を解釈できない')
            else:
                nodes.append({'field': 'weekday', 'op': 'exact', 'value': WEEKDAY[cf['radiko_dayw']]})
        series = str(cf.get('series_key', cf['radiko_title']))
        active_from = now
        key = make_series_key(series, settings['key_strip_regex'])
        if key in latest:
            active_from = (parse_time(latest[key]) + timedelta(seconds=1)).strftime(TIME_FMT)
        if 'artist' in cf:
            dropped_artist += 1
        rules.append({
            'name': str(cf['radiko_title']),
            'condition': _and(nodes),
            # artist は放送ごとの出演者で決まるので移さない（固定の値は保存先などの {artist} にだけ書き込む）
            'template': without_artist({k: str(cf[k]) for k in ('artist', 'album', 'title', 'filename', 'storage_dir')
                                        if k in cf}),
            'series_key': series, 'preferred_stations': [], 'priority': 10, 'active_from': active_from,
        })
    if dropped_artist:
        notes.append(f'artist を固定していた {dropped_artist} 件は artist を移さない（放送ごとの出演者になる。'
                     '保存先などの {artist} は固定の値に置き換えた）')
    return rules, notes


# ---------------- HTTP ----------------

def client(url: str, token: str | None) -> httpx.Client:
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    return httpx.Client(base_url=url, headers=headers, timeout=120)


def call(c: httpx.Client, method: str, path: str, **kw):
    r = c.request(method, path, **kw)
    if r.status_code >= 400:
        raise SystemExit(f'{method} {path}: {r.status_code} {r.text}')
    return r.json()


def _leaf_values(node: dict) -> set[str]:
    """条件木の番組名・出演者の葉の値。"""
    if 'field' in node:
        return {str(node['value'])} if node['field'] in ('title', 'pfm') else set()
    children = node['not'] if 'not' in node else node.get('and', node.get('or', []))
    return set().union(*(_leaf_values(n) for n in (children if isinstance(children, list) else [children])))


def _is_word_rule(r: dict) -> bool:
    return r['name'].startswith(WORD_RULE_PREFIX)


def plan_redo(rules: list[dict], existing: list[dict]) -> tuple[list[dict], list[tuple[int, dict]], list[dict], list[str]]:
    """移行のやり直し。戻り値は (追加するルール, (更新するルール id, ルール), 消すルール, 触らない決め打ちの名前)。

    置き換え対象は既存の移行ワードルール（名前が WORD_RULE_PREFIX で始まる）。新しいワードルールは、
    そのワードを番組名・出演者の値に含む古いルールから active_from（最も早いもの）と enabled（どれかが有効なら有効）
    を引き継ぐ。決め打ちルールは同名があればそのまま。
    """
    old = [r for r in existing if _is_word_rule(r)]
    by_name = {r['name']: r for r in existing}
    add, update, untouched = [], [], []
    for r in rules:
        if not _is_word_rule(r):
            if r['name'] in by_name:
                untouched.append(r['name'])
            else:
                add.append(r)
            continue
        words = _leaf_values(r['condition'])
        src = [o for o in old if words & _leaf_values(o['condition'])]
        if src:
            r = {**r, 'active_from': min(o['active_from'] for o in src), 'enabled': any(o['enabled'] for o in src)}
        same = by_name.get(r['name'])
        if same is not None and _is_word_rule(same):
            update.append((same['id'], r))
        else:
            add.append(r)
    updated = {i for i, _ in update}
    remove = [o for o in old if o['id'] not in updated]
    return add, update, remove, untouched


def _reserved_keys(matches: list[dict]) -> set[tuple]:
    """dry-run の一致のうち、このルールが由来になる放送（採用されるか、ほかのルールが採用）。"""
    return {(m['station'], m['start'], m['end']) for m in matches if m['status'] in ('adopted', 'other_rule_adopted')}


def _print_dry_run(r: dict, d: dict, out, label: str = '') -> None:
    adopted = [m for m in d['matches'] if m['status'] == 'adopted']
    print(f'- {label}{r["name"]}: 一致 {len(d["matches"])} / このルールで録る {len(adopted)}', file=out)
    for m in adopted[:3]:
        print(f'    {m["start"][:8]} {m["start"][8:12]} [{m["station"]}] {m["title"]} -> {m["output"]["path"]}', file=out)


def do_import(c: httpx.Client, rules: list[dict], apply: bool, out=sys.stdout, redo: bool = False) -> int:
    existing = call(c, 'GET', '/api/rules')
    if redo:
        return _do_redo(c, rules, existing, apply, out)
    names = {r['name'] for r in existing}
    dup = [r['name'] for r in rules if r['name'] in names]
    if dup and apply:
        print(f'同名のルールがすでにある（二重取り込み防止のため中止。移行のやり直しは --redo）: {dup}', file=out)
        return 1
    for r in rules:
        _print_dry_run(r, call(c, 'POST', '/api/rules/dry-run', json={'rule': r}), out)
    if apply:
        for r in rules:
            call(c, 'POST', '/api/rules', json={'rule': r})
        print(f'{len(rules)} 件のルールを追加した', file=out)
    else:
        print('（dry-run のみ。追加するには --apply）', file=out)
    return 0


def _do_redo(c: httpx.Client, rules: list[dict], existing: list[dict], apply: bool, out) -> int:
    add, update, remove, untouched = plan_redo(rules, existing)
    old_ids = {r['id'] for r in existing if _is_word_rule(r)}
    print(f'移行のやり直し: 古いワードルール {len(old_ids)} 件 → 新しいワードルール '
          f'{sum(_is_word_rule(r) for r in add) + len(update)} 件', file=out)
    for o in remove:
        print(f'- 消す: {o["name"]}', file=out)
    for n in untouched:
        print(f'- 触らない（同名の決め打ちがある）: {n}', file=out)
    kept: set[tuple] = set()
    for r in add:
        d = call(c, 'POST', '/api/rules/dry-run', json={'rule': r})
        kept |= _reserved_keys(d['matches'])
        _print_dry_run(r, d, out, '追加: ')
    for rid, r in update:
        d = call(c, 'POST', '/api/rules/dry-run', json={'rule': r, 'replace_id': rid})
        kept |= _reserved_keys(d['matches'])
        _print_dry_run(r, d, out, '更新: ')
    # 影響範囲: 由来が古いワードルールだけの予約のうち、新しいルールのどれにも一致しないものは消える
    lost = []
    for u in call(c, 'GET', '/api/upcoming', params={'include_cancelled': True}):
        for part in u['parts']:
            key = (part['station'], part['start'], part['end'])
            if part['rule_ids'] and set(part['rule_ids']) <= old_ids and key not in kept:
                lost.append(part)
    print(f'消える予約 {len(lost)} 件', file=out)
    for p in lost:
        print(f'    {p["start"][:8]} {p["start"][8:12]} [{p["station"]}] {p["title"]}', file=out)
    if not apply:
        print('（dry-run のみ。置き換えるには --apply）', file=out)
        return 0
    # 足してから消す: 予約は新しいルールへ参照が移り、行（取消の状態を含む）はそのまま残る
    for r in add:
        call(c, 'POST', '/api/rules', json={'rule': r})
    for rid, r in update:
        call(c, 'PUT', f'/api/rules/{rid}', json={'rule': r})
    for o in remove:
        call(c, 'DELETE', f'/api/rules/{o["id"]}')
    print(f'{len(add)} 件追加、{len(update)} 件更新、{len(remove)} 件削除した', file=out)
    return 0


# ---------------- 並行運用の比較 ----------------

def current_upcoming(radio: list[dict], last_record_at: Path | None, now: datetime, days: int) -> tuple[dict, list]:
    """現行版のロジックで予約予定を作る（現行版のモジュールを読むだけで、動作は変えない）。"""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from latest import Latest   # 現行版
    from radiko import Radiko   # 現行版
    rad = Radiko(Path('rec.sh'), '', '', Path('/tmp'), Path('.'))
    programs = rad.get_programs(radio)
    latest = Latest(last_record_at or Path('/nonexistent/last_record_at.yaml'))
    now_s, limit = now.strftime(TIME_FMT), (now + timedelta(days=days)).strftime(TIME_FMT)
    out = {}
    for program in programs.values():
        parts = program if isinstance(program, list) else [program]
        first, last = parts[0], parts[-1]
        if not (now_s < first.start_time <= limit) or first.start_time <= latest.get(first):
            continue
        out[(first.station, first.start_time)] = {
            'end': last.end_time, 'title': first.radiko_title, 'parts': len(parts),
            'path': f'{first.storage_dir}/{first.filename}', 'by': first.found_by}
    return out, rad.fetch_errors


def service_upcoming(c: httpx.Client, now: datetime, days: int) -> dict:
    now_s, limit = now.strftime(TIME_FMT), (now + timedelta(days=days)).strftime(TIME_FMT)
    out = {}
    for u in call(c, 'GET', '/api/upcoming'):
        if now_s < u['start'] <= limit:
            out[(u['station'], u['start'])] = {'end': u['end'], 'title': u['title'], 'parts': len(u['parts']),
                                               'path': u['output']['path'], 'by': u['rule']['name']}
    return out


def compare(cur: dict, svc: dict, out=sys.stdout) -> dict:
    both = sorted(set(cur) & set(svc))
    only_cur = sorted(set(cur) - set(svc))
    only_svc = sorted(set(svc) - set(cur))
    diff = [k for k in both if (cur[k]['end'], cur[k]['parts'], cur[k]['path']) != (svc[k]['end'], svc[k]['parts'], svc[k]['path'])]

    def line(k, d):
        return f'  {k[1][:8]} {k[1][8:12]}-{d["end"][8:12]} [{k[0]}] {d["title"]} ({d["parts"]}枠) -> {d["path"]}  <{d["by"]}>'
    print(f'一致 {len(both) - len(diff)} / 内容差 {len(diff)} / 現行のみ {len(only_cur)} / サービスのみ {len(only_svc)}', file=out)
    if diff:
        print('内容差（上: 現行、下: サービス）:', file=out)
        for k in diff:
            print(line(k, cur[k]), file=out)
            print(line(k, svc[k]), file=out)
    if only_cur:
        print('現行のみ:', file=out)
        for k in only_cur:
            print(line(k, cur[k]), file=out)
    if only_svc:
        print('サービスのみ:', file=out)
        for k in only_svc:
            print(line(k, svc[k]), file=out)
    return {'match': len(both) - len(diff), 'diff': diff, 'only_current': only_cur, 'only_service': only_svc}


def compare_files(cur_dir: Path, svc_dir: Path, since: str, out=sys.stdout) -> dict:
    """録音結果の比較。since 以降に作られた m4a の相対パスを比べる。"""
    t = datetime.strptime(since, '%Y%m%d').timestamp()

    def files(d):
        return {str(p.relative_to(d)): p.stat().st_size for p in d.rglob('*.m4a') if p.stat().st_mtime >= t}
    a, b = files(cur_dir), files(svc_dir)
    only_a, only_b = sorted(set(a) - set(b)), sorted(set(b) - set(a))
    print(f'両方 {len(set(a) & set(b))} / 現行のみ {len(only_a)} / サービスのみ {len(only_b)}', file=out)
    for p in only_a:
        print(f'  現行のみ: {p}', file=out)
    for p in only_b:
        print(f'  サービスのみ: {p}', file=out)
    return {'both': sorted(set(a) & set(b)), 'only_current': only_a, 'only_service': only_b}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='radiko_service.migrate')
    sub = ap.add_subparsers(dest='cmd', required=True)
    for name in ('convert', 'import', 'compare'):
        p = sub.add_parser(name)
        p.add_argument('radio_yaml', type=Path)
        p.add_argument('--last-record-at', type=Path)
        p.add_argument('--url', default='http://127.0.0.1:8765')
        p.add_argument('--token')
        if name == 'import':
            p.add_argument('--apply', action='store_true')
            p.add_argument('--redo', action='store_true', help='移行済みのワードルールを今の変換結果に置き換える')
        if name == 'compare':
            p.add_argument('--days', type=int, default=7)
    p = sub.add_parser('compare-files')
    p.add_argument('current_storage', type=Path)
    p.add_argument('service_storage', type=Path)
    p.add_argument('--since', required=True)
    args = ap.parse_args(argv)

    if args.cmd == 'compare-files':
        compare_files(args.current_storage, args.service_storage, args.since)
        return 0
    radio = yaml.safe_load(args.radio_yaml.read_text(encoding='utf-8')) or []
    last = yaml.safe_load(args.last_record_at.read_text(encoding='utf-8')) if args.last_record_at else None
    now = datetime.now()
    if args.cmd == 'convert':
        rules, notes = convert(radio, now.strftime(TIME_FMT), last)
        print('# service.yaml に入れる共通設定')
        print(yaml.safe_dump(global_settings(radio), allow_unicode=True, sort_keys=False))
        print('# ルール')
        print(json.dumps(rules, ensure_ascii=False, indent=2))
        for n in notes:
            print('注意:', n, file=sys.stderr)
        return 0
    c = client(args.url, args.token)
    if args.cmd == 'import':
        rules, notes = convert(radio, now.strftime(TIME_FMT), last)
        for n in notes:
            print('注意:', n)
        return do_import(c, rules, args.apply, redo=args.redo)
    meta = call(c, 'GET', '/api/meta')
    snow = parse_time(meta['now'])
    cur, errors = current_upcoming(radio, args.last_record_at, snow, args.days)
    for e in errors:
        print('現行版の番組表取得エラー:', e)
    compare(cur, service_upcoming(c, snow, args.days))
    return 0


if __name__ == '__main__':
    sys.exit(main())
