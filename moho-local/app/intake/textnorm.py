"""Text helpers: literal normalization, Chinese numerals, homophone comparison."""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

try:
    from pypinyin import Style, pinyin
except ImportError:  # pragma: no cover - pypinyin is in requirements
    pinyin = None

_KEEP = re.compile(r"[一-鿿A-Za-z0-9]")


def nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "")


def clean(s: str) -> str:
    """Level-0 normalization: full/half width, drop spaces and punctuation."""
    return "".join(ch for ch in nfkc(s) if _KEEP.match(ch))


_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "兩": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9}
_UNITS = {"十": 10, "百": 100, "千": 1000}
CN_NUM_CHARS = "".join(_DIGITS) + "".join(_UNITS)
_CN_RUN = re.compile(f"[{CN_NUM_CHARS}]+")


def cn_to_int(s: str) -> int | None:
    """'十'->10, '二十五'->25, '兩'->2, '三百'->300, '一百零五'->105. None if not a numeral."""
    if not s or any(ch not in _DIGITS and ch not in _UNITS for ch in s):
        return None
    total, cur = 0, 0
    for ch in s:
        if ch in _DIGITS:
            cur = _DIGITS[ch]
        else:
            unit = _UNITS[ch]
            total += (cur if cur else 1) * unit
            cur = 0
    return total + cur


def cn_numbers_to_digits(text: str) -> str:
    def rep(m: re.Match) -> str:
        v = cn_to_int(m.group(0))
        return str(v) if v is not None else m.group(0)
    return _CN_RUN.sub(rep, text)


def numbers_in(text: str) -> set[int]:
    t = cn_numbers_to_digits(nfkc(text))
    return {int(x) for x in re.findall(r"\d+", t)}


@lru_cache(maxsize=4096)
def readings(ch: str) -> frozenset[str]:
    if pinyin is None or not ("一" <= ch <= "鿿"):
        return frozenset({ch})
    return frozenset(pinyin(ch, style=Style.NORMAL, heteronym=True)[0])


@lru_cache(maxsize=4096)
def usual_reading(ch: str) -> str:
    if pinyin is None or not ("一" <= ch <= "鿿"):
        return ch
    return pinyin(ch, style=Style.NORMAL, heteronym=False)[0][0]


def same_sound(a: str, b: str) -> bool:
    """a 是客戶打的字、b 是品名裡的字。客戶用注音打 b 的一般讀音時打成 a，才算同音；
    罕見讀音不算（包也讀 fu，但「豆腐」不是「豆包」）。"""
    return a == b or usual_reading(b) in readings(a)


def lcs_sound(a: str, b: str) -> int:
    """Longest common subsequence of written text a and item name b; homophones (tone ignored) count as equal."""
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    for ca in a:
        cur = [0] * (len(b) + 1)
        for j, cb in enumerate(b, 1):
            cur[j] = prev[j - 1] + 1 if same_sound(ca, cb) else max(prev[j], cur[j - 1])
        prev = cur
    return prev[-1]


def is_subsequence(short: str, long: str) -> bool:
    it = iter(long)
    return all(ch in it for ch in short)
