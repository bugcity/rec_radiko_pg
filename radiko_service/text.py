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


def episode_title(text: str) -> str:
    """同一放送回の判定用。語や回数は消さず、表記差だけを消す（現行版の規則に # を加えたもの。normalize と同じ理由）。

    全角の ～ は NFKC で半角の ~ になるので ~ も消す（～ を消す規則が NFKC の後では効いていなかった）。
    """
    text = unicodedata.normalize('NFKC', text or '').casefold()
    return re.sub(r'[\s!！?？・･:：~～〜()\[\]【】「」『』#♯]', '', text)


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
