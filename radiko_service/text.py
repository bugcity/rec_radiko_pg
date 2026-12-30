"""文字列の正規化。

現行版 radiko.normalize_text の規則を複製し（現行版に依存しないため）、記号に # を加えている。
radiko の番組名は '# ラジぐぅ' 'パンサー向井の#ふらっと' '＃みちょパラ' のように # を飾りとして付けたり
付けなかったりするので、# も他の記号と同じく「表記の差」として消す（全角 ＃ は NFKC で # になる。
音楽記号の ♯ も同じ用途で使われるので含める）。現行版の動作は変えていない。
"""
import re
import unicodedata
from functools import lru_cache

import jaconv

_SYMBOLS = re.compile(r'[!！?？・･:：\-ー~〜_/／\(\)\[\]【】「」『』<>＜＞☆★♪＊*\.、。,#♯]')


@lru_cache(maxsize=1 << 18)
def normalize(text: str) -> str:
    """一致判定用の正規化。全角半角・大小文字・空白・一部記号の差を消す。

    同じ文字列には同じ結果を返す純粋関数なので、結果を覚えておく（ルールごと・dry-run ごとに
    番組表全体の番組名を正規化し直さない）。
    """
    if not text:
        return ''
    text = unicodedata.normalize('NFKC', text)
    text = jaconv.z2h(text, kana=False, ascii=True, digit=True)
    text = text.lower()
    text = re.sub(r'\s+', '', text)
    return _SYMBOLS.sub('', text)


# 同一放送回の判定で消す記号。区切りや飾りに使われ、局ごとに表記が揺れるもの。
# ~ は全角 ～ の NFKC 後の形。矢印・ダッシュは「2026→2027」「2026－2027」のような区切りの揺れ（全角 － は NFKC で -）。
_EPISODE_SYMBOLS = re.compile(r'[\s!！?？・･:：~～〜()\[\]【】「」『』#♯→←↔⇒⇔\-‐‑‒–—―−]')
# 末尾の分割表記（「～ Part2」「パート3」「その2」「第2部」）。一つの放送を枠ごとに分けて登録したときの番号で、
# 放送の中身ではなく枠の切り方の差。番組名の途中の番号や、末尾の単なる数字（「オールナイトニッポン0」）は消さない。
_PART_SUFFIX = re.compile(r'(?:(?:part|pt\.?|パート|その)(?:\d+|[ivx]+)|第\d+部)$')


@lru_cache(maxsize=1 << 18)
def episode_title(text: str) -> str:
    """同一放送回の判定用。語や回数は消さず、表記差だけを消す（現行版の規則に # を加えたもの。normalize と同じ理由）。

    全角の ～ は NFKC で半角の ~ になるので ~ も消す（～ を消す規則が NFKC の後では効いていなかった）。
    矢印・ダッシュの区切りの差と、末尾の分割表記（PartN など）も表記差として消す。
    """
    text = _EPISODE_SYMBOLS.sub('', unicodedata.normalize('NFKC', text or '').casefold())
    return _PART_SUFFIX.sub('', text)


_PERF_SPLIT = re.compile(r'[、,，/／（）()「」\n]')


def split_performers(pfm: str) -> list[str]:
    """出演者欄を名前に分ける。'・' と空白は名前の一部（例: リリー・フランキー）なので区切らない。"""
    return [x.strip() for x in _PERF_SPLIT.split(pfm or '') if len(x.strip()) >= 2]


def performer_keys(pfm: str) -> frozenset:
    """出演者の同一性の判定用（名前ごとに表記差を消したもの）。"""
    return frozenset(k for k in (normalize(x) for x in split_performers(pfm)) if k)


def strip_suffixes(text: str, patterns: list[str]) -> str:
    for pattern in patterns:
        text = re.sub(pattern, '', text)
    return text


def title_key(title: str, patterns: list[str]) -> str:
    """ファイル名などに使う番組キー（現行版 _title_key と同じ）。"""
    return strip_suffixes(jaconv.z2h(title, kana=False, ascii=True, digit=True), patterns)


def series_key(title: str, patterns: list[str]) -> str:
    """連結判定に使う同一番組キー（現行版 _series_key と同じ）。"""
    return strip_suffixes(normalize(title), patterns)
