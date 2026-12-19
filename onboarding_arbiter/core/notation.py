"""
Notation: what a file says about its numbers outside the cells that hold them.
A header such as ``Weight (lb)`` or ``Total (USD k)``, or a column that names
the currency, changes what a plain number means.

A unit that the field's parser declares is applied. Everything else that does
not fit the field, such as another currency, is a conflict: code has no rate to
convert with, so a person decides.

It also finds columns that could be read in two ways: ``02/10/2026`` when no
day is above 12, ``1.101`` when every point has three digits behind it, and
``1,234`` in a file with decimal commas.

Entry point: :func:`spec_for_column`, which everything that reads a column with
a field's parser goes through, and for plan validation :func:`header_conflict`,
:func:`find_foreign_currency`, and :func:`find_second_readings`.
"""

from __future__ import annotations

import datetime
import decimal
import functools
import re
import typing as T
import unicodedata

from . import header_words
from .field_spec import CAMEL_TOKEN_PATTERN, FieldSpec
from .parsers import PERCENT, DateParser, DatetimeParser, FloatParser, IntParser
from .read_table import RawTable
from .reading import format_as_reading

#: Units by what they measure: one name for each, and the ways to write it. A
#: header is held against a field only in what the field itself measures.
_UNITS: dict[str, dict[str, str]] = {
    "weight": {
        "mg": "mg, milligram, milligrams, 毫克",
        "g": "g, gr, gram, grams, 克",
        "kg": "kg, kgs, kilo, kilos, kilogram, kilograms, 公斤, 千克",
        "t": "t, mt, tonne, tonnes, metric ton, metric tons, 吨",
        "ton": "ton, tons, short ton, short tons",
        "lb": "lb, lbs, pound, pounds, 磅",
        "oz": "oz, ounce, ounces, 盎司",
        "st": "st, stone, stones",
        "cwt": "cwt",
        "jin": "斤",
    },
    "length": {
        "mm": "mm, millimetre, millimetres, millimeter, millimeters, 毫米",
        "cm": "cm, centimetre, centimetres, centimeter, centimeters, 厘米",
        "m": "m, metre, metres, meter, meters, 米",
        "km": "km, kilometre, kilometres, kilometer, kilometers, 公里, 千米",
        "in": "in, inch, inches, 英寸",
        "ft": "ft, foot, feet, 英尺",
        "yd": "yd, yds, yard, yards",
        "mi": "mi, mile, miles, 英里",
    },
    "area": {
        "sqm": "sqm, sq m, m2, square metres, square meters, 平方米",
        "sqft": "sqft, sq ft, ft2, square feet, 平方英尺",
        "sqyd": "sq yd, yd2, square yards",
        "km2": "km2, sq km, square kilometres, square kilometers, 平方公里",
        "cm2": "cm2, sq cm, square centimetres, square centimeters, 平方厘米",
        "ha": "ha, hectare, hectares, 公顷",
        "acre": "acre, acres, 英亩",
    },
    "volume": {
        "ml": "ml, millilitre, millilitres, milliliter, milliliters, 毫升",
        "cl": "cl",
        "l": "l, litre, litres, liter, liters, 升",
        "gal": "gal, gallon, gallons, us gal, us gallon, us gallons, 加仑",
        "imp gal": "imp gal, imperial gallon, imperial gallons",
        "m3": "m3, cbm, cu m, cubic metre, cubic metres, cubic meter, cubic meters, 立方米, 方",
        "cm3": "cm3, cc, cu cm, cubic centimetre, cubic centimetres, cubic centimeter, cubic centimeters",
        "ft3": "ft3, cu ft, cubic foot, cubic feet, 立方英尺",
        "fl oz": "fl oz, fluid ounce, fluid ounces",
    },
    "time": {
        "s": "s, sec, secs, second, seconds, 秒",
        "min": "min, mins, minute, minutes, 分钟, 分",
        "h": "h, hr, hrs, hour, hours, 小时",
        "day": "day, days, 天",
        "week": "week, weeks, wk, wks, 周",
        "month": "month, months, 月",
        "year": "year, years, yr, yrs, 年",
    },
    "scale": {
        "k": "k, thousand, thousands, thsd, tsd, 000, 000s, 1000, 千",
        "m": "m, mm, mn, mio, million, millions, 百万",
        # A million in English, a thousand in Spanish and Portuguese.
        "mil": "mil",
        "bn": "bn, billion, billions",
        "cent": "cent, cents, pence, 分",
        "dozen": "doz, dozen, dozens, 打",
        "万": "万",
        "十万": "十万",
        "千万": "千万",
        "亿": "亿",
    },
}
for _kind, _more in header_words.UNITS.items():
    for _unit, _spellings in _more.items():
        _known = _UNITS[_kind].get(_unit)
        _UNITS[_kind][_unit] = f"{_known}, {_spellings}" if _known else _spellings
#: Ways to write a scale that mean it only beside a currency or on their own.
_SHORT_SCALES = frozenset("k m mm mn mil bn 1000".split()) | header_words.SHORT_SCALES
#: Those that are just as well something else where no money is involved: metres.
_OTHER_THAN_MONEY = frozenset("m mm mil".split()) | header_words.OTHER_THAN_MONEY
#: Units that are also ordinary words: outside brackets they count at the end.
_ALSO_WORDS = (
    frozenset("min sec second st stone foot yard mt mi ha gr".split())
    | header_words.ALSO_WORDS
)
#: Outside brackets these say which period is meant: "Revenue this year".
_PERIODS = frozenset("day week month year wk yr".split()) | header_words.PERIODS
#: Words that may stand beside a unit in its brackets: "(in kg)", "(net, t)".
_FILLERS = (
    frozenset("in of the unit units net gross approx est total 单位".split())
    | header_words.FILLERS
)

#: The currencies that a header may name by code. The others are short words
#: too often; a column of codes may hold any of them.
_HEADER_CODES = (
    "USD EUR GBP JPY CNY CHF CAD AUD NZD HKD SGD SEK NOK DKK INR KRW BRL "
    "MXN ZAR PLN CZK HUF TWD THB AED SAR ILS IDR MYR PHP VND RUB RON BGN"
).split()
_OTHER_CODES = (
    "TRY ALL AMD ANG AOA ARS AWG AZN BAM BBD BDT BHD BIF BMD BND BOB BSD BTN BWP BYN "
    "BZD CDF CLP COP CRC CUP CVE DJF DOP DZD EGP ERN ETB FJD FKP GEL GHS GIP GMD GNF "
    "GTQ GYD HNL HRK HTG IQD IRR ISK JMD JOD KES KGS KHR KMF KPW KWD KYD KZT LAK LBP "
    "LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MZN NAD NGN NIO NPR "
    "OMR PAB PEN PGK PKR PYG QAR RSD RWF SBD SCR SDG SHP SLE SOS SRD SSP STN SVC SYP "
    "SZL TJS TMT TND TOP TTD TZS UAH UGX UYU UZS VES VUV WST XAF XCD XOF XPF YER ZMW ZWL"
).split()
_DOLLARS = frozenset("USD CAD AUD NZD HKD SGD".split())
#: Signs and names, to the currencies they can stand for.
_CURRENCY_SIGNS: dict[str, str] = {
    "$, dollar, dollars": "USD CAD AUD NZD HKD SGD",
    "us$, us dollar, us dollars, 美元, 美金": "USD",
    "c$, ca$, cdn$, can$, cdn, canadian dollar, canadian dollars, 加元": "CAD",
    "a$, au$, australian dollar, australian dollars, 澳元": "AUD",
    "nz$": "NZD",
    "hk$, 港元, 港币": "HKD",
    "s$, sg$, 新元": "SGD",
    "r$": "BRL",
    "mx$": "MXN",
    "nt$, 新台币": "TWD",
    "€, euro, euros, 欧元": "EUR",
    "£, pound, pounds, sterling, pound sterling, british pound, british pounds, 英镑": "GBP",
    "¥": "JPY CNY",
    "yen, 円, 日元": "JPY",
    "yuan, rmb, 元, 人民币": "CNY",
    "₹, rs": "INR",
    "₩": "KRW",
    "kr": "SEK NOK DKK",
} | header_words.CURRENCIES

_BRACKETS = re.compile(r"[(\[{【〔]([^)\]}】〕]*)[)\]}】〕]")
_CJK = re.compile(r"[\u3400-\u9fff]+")
_KANA_HANGUL = re.compile(
    r"[\u3040-\u30ff\u3130-\u318f\uac00-\ud7af]+|[^\u3040-\u30ff\u3130-\u318f\uac00-\ud7af]+"
)
_KOREAN = re.compile(
    f"({'|'.join(header_words.KOREAN_SCALES)})({'|'.join(header_words.KOREAN_CURRENCIES)})"
)
_PER_COUNT = re.compile(f"({'|'.join(header_words.KOREAN_COUNTS)})(당)")
#: A comma between words, not in a number such as 1,000.
_COMMA = re.compile(r"[,、](?!\d)")
_IN = header_words.IN


def _fold(text: str) -> str:
    """Latin letters without their accents: ``année`` is read as ``annee``."""
    if text.isascii():
        return text
    folded = []
    for char in text:
        parts = unicodedata.normalize("NFD", char)
        folded.append(parts[0] if len(parts) > 1 and parts[0].isascii() else char)
    return "".join(folded)


_TOKENS = re.compile(
    r"(?<![A-Za-z])(?:us|cdn|can|ca|c|au|a|nz|hk|sg|s|r|mx|nt)\$|[$€£¥₹₩%/&]"
    r"|(?P<thousands>(?<![\d.,])['’]?000(?:['’]?s)?(?!\d)"
    r"|(?<![^\W_])[x×]\s?1,?000(?!\d)|(?<![\d.,])1,?000['’]?s\b)"
    r"|(?P<thousand>(?<![\d.,])1,?000(?![\d.,]*\d))"
    r"|(?P<tsd>(?<![^\W\d_])t(?=€))"
    r"|\d+|[^\W\d_]+",
    re.IGNORECASE,
)


class _Token(T.NamedTuple):
    text: str  # lower case
    group: int  # 0 outside brackets, else which bracket
    part: int = 0  # which part of it, between commas


def _split_word(word: str) -> list[str]:
    """
    A word of a header in its parts: camelCase, a scale joined to a currency
    (``USDk``, ``TEUR``), and Chinese, which is written without spaces.
    """
    lower = word.lower()
    if not lower[0].isalnum():
        return [lower]
    if _CJK.search(word):
        parts: list[str] = []
        for piece in re.findall(
            r"[\u3400-\u9fff]+[\u3041-\u309f]*|[^\u3400-\u9fff]+", word
        ):
            chinese = _CJK.match(piece) is not None
            parts += _split_chinese(piece) if chinese else _split_word(piece)
        return parts
    joined = _JOINED.fullmatch(lower)
    if joined is not None:
        before = "thousand" if joined[1] == "t" else joined[1]
        return [part for part in (before, joined[2], joined[3]) if part]
    if not word.isascii():
        runs = _KANA_HANGUL.findall(lower)
        if len(runs) > 1:
            return [part for run in runs for part in _split_word(run)]
        korean = _KOREAN.fullmatch(lower) or _PER_COUNT.fullmatch(lower)
        return [part for part in korean.groups()] if korean else [lower]
    if (lower,) in _SPELLINGS or (lower,) in _CURRENCIES:
        return [lower]
    return [part.lower() for part in CAMEL_TOKEN_PATTERN.findall(word)]


def _split_chinese(text: str) -> list[str]:
    """
    ``金额千元`` is an amount, thousands, yuan. A single character at the end
    of a longer word, as in ``单元``, is not taken for a unit.
    """
    match = _CHINESE_ALONE.fullmatch(text)
    if match is None:
        match = _CHINESE_END.fullmatch(text)
    if match is None:
        match = _CHINESE_START.fullmatch(text)
    if match is None:
        return [text]
    return [part for part in match.groups() if part]


@functools.lru_cache(maxsize=4096)
def _read_header(header: str) -> tuple[_Token, ...]:
    """
    The words of a header with the brackets they stand in, without what follows
    a "per": a price per day is not in days.
    """
    header = _fold(unicodedata.normalize("NFKC", header))
    pieces = [(0, _BRACKETS.sub(" ; ", header))]
    pieces += enumerate(_BRACKETS.findall(header), start=1)
    tokens = []
    for group, piece in pieces:
        for part, text in enumerate(_COMMA.split(piece)):
            words: list[str] = []
            for match in _TOKENS.finditer(text):
                if match["thousands"]:
                    words.append("000")
                elif match["thousand"]:
                    words.append("1000")
                elif match["tsd"]:
                    words.append("thousand")  # T€, German for thousand euros
                else:
                    words += _split_word(match[0])
            tokens += [_Token(word, group, part) for word in _without_per(words)]
    return tuple(tokens)


#: What follows a "/" when it means "per": ``Hours/Day``, ``工时/天``.
_PER_WHAT = (
    frozenset(
        "day days week weeks month months year years wk yr unit units item items "
        "piece pieces person head 天 日 周 月 年 次 台 件 人 个 套".split()
    )
    | header_words.PER_WHAT
)
_PERCENT_PAIRS = {
    ("per", "cent"),
    ("per", "cento"),
    ("por", "ciento"),
    ("por", "cento"),
    ("pour", "cent"),
}


def _without_per(words: list[str]) -> list[str]:
    kept, index = [], 0
    while index < len(words):
        if (
            words[index] == "/"
            and words[index + 1 : index + 2]
            and (words[index + 1] in _PER_WHAT)
        ):
            index += 2
            continue
        pair = tuple(words[index : index + 2])
        if pair in _PERCENT_PAIRS:
            kept.append("percent")
            index += 2
            continue
        if words[index] in header_words.PER_AFTER:
            if kept:
                kept.pop()  # "kg当たり": per kg
            while kept and kept[-1].isdigit():
                kept.pop()  # "1000g当たり": per 1000 g
            index += 1
            continue
        if words[index] not in header_words.PER:
            kept.append(words[index])
            index += 1
            continue
        index += 1
        while index < len(words) and (
            words[index].isdigit() or words[index] in ("sq", "square", "short", "us")
        ):
            index += 1
        index += 1
    return kept


def _phrases(table: T.Iterable[tuple[str, T.Any]]) -> dict[tuple[str, ...], list]:
    """Every way to write something, as words, to what it can mean."""
    found: dict[tuple[str, ...], list] = {}
    for spellings, meaning in table:
        for spelling in _fold(spellings).split(", "):
            words = re.findall(r"\d+|[^\W\d_]+|[^\w\s]", spelling)
            if spelling.endswith("$"):
                words = [spelling]
            found.setdefault(tuple(words), []).append(meaning)
    return found


_SPELLINGS = _phrases(
    (spellings, (kind, unit))
    for kind, units in _UNITS.items()
    for unit, spellings in units.items()
)
_CURRENCIES: dict[tuple[str, ...], frozenset[str]] = {
    words: frozenset(codes[0].split())
    for words, codes in _phrases(_CURRENCY_SIGNS.items()).items()
} | {(code.lower(),): frozenset([code]) for code in _HEADER_CODES}
_JOINED = re.compile(
    rf"(k|t|m|mn|mm|bn|mio|mrd|mln|mld)?({'|'.join(_HEADER_CODES).lower()})"
    rf"(k|m|mn|mm|mio|bn|mrd|mln)?"
)


def _any_of(words: T.Iterable[str]) -> str:
    return "|".join(sorted(words, key=len, reverse=True))


_CHINESE_UNITS = [
    words[0] for words in (*_SPELLINGS, *_CURRENCIES) if _CJK.fullmatch(words[0])
]
_CHINESE_SCALES = ("百万", "千万", "十万", "十亿", "十億", "万", "萬", "千", "亿", "億")
_CHINESE_ALONE = re.compile(
    rf"(单位|単位)?(?:({_any_of(_CHINESE_UNITS)})|(人民币)?({_any_of(_CHINESE_SCALES)})"
    rf"({_any_of(_CHINESE_UNITS)}|[件个人台套箱只张份次户個枚本名回])?)"
)
_CHINESE_END = re.compile(
    rf"(.*?)(?:({_any_of(_CHINESE_SCALES)})?"
    rf"({_any_of(unit for unit in _CHINESE_UNITS if len(unit) > 1)})"
    rf"|({_any_of(_CHINESE_SCALES)})([元円]))"
)


_CHINESE_START = re.compile(
    rf"({_any_of(words[0] for words in _CURRENCIES if _CJK.fullmatch(words[0]) and len(words[0]) > 1)})(.+)"
)


def _is_money(parser: FloatParser | IntParser) -> bool:
    """Whether the field says which currency it is in."""
    return isinstance(parser, FloatParser) and bool(_accepted_currencies(parser))


def _words_of(unit: str) -> tuple[str, ...]:
    return tuple(token.text for token in _read_header(unit))


@functools.lru_cache(maxsize=256)
def _declared_units(units: tuple[str, ...], money: bool) -> dict[tuple[str, str], str]:
    """
    The units of a parser by how they are written and by what they are, as
    (kind, unit). What ``m`` is follows from the other units.
    """
    meanings = {unit: _SPELLINGS.get(_words_of(unit), []) for unit in units}
    kinds = {found[0][0] for found in meanings.values() if len(found) == 1}
    if money:
        kinds.add("scale")
    declared: dict[tuple[str, str], str] = {}
    for unit, found in meanings.items():
        fitting = [meaning for meaning in found if meaning[0] in kinds]
        for meaning in (fitting or found)[:1]:
            if meaning == ("time", "std"):
                meaning = ("time", "h")  # the field says that its Std are hours
            declared.setdefault(meaning, unit)
    return declared


class _Stated(T.NamedTuple):
    """What a header says about its numbers."""

    units: list[str]  # units that the parser declares
    foreign: list[str]  # other units and scales, as written
    currencies: list[frozenset[str]]  # one entry for each sign or name
    percent: bool


def _find_stated(parser: FloatParser | IntParser, header: str) -> _Stated:
    tokens = _read_header(header)
    units = tuple(parser.units) if isinstance(parser, FloatParser) else ()
    money = _is_money(parser)
    declared = _declared_units(units, money)
    written = {_words_of(unit): unit for unit in units}
    kinds = {kind for kind, _ in declared}
    stated: dict[str, str] = {}  # unit to its kind
    foreign: dict[str, str] = {}
    spans: dict[str, list[tuple[int, int]]] = {}  # where each was found
    currencies = _find_currencies(tokens, pounds_are_money="weight" not in kinds)
    beside = {
        near
        for start, end, _ in currencies
        for near in (start - 1, end)
        if 0 <= near < len(tokens) and tokens[near].group == tokens[start].group
    }
    unclear = _OTHER_THAN_MONEY | ({"k"} if isinstance(parser, FloatParser) else set())
    index = 0
    while index < len(tokens):
        for length in (3, 2, 1):
            run = tokens[index : index + length]
            words = tuple(token.text for token in run)
            if len(run) < length or len({token.group for token in run}) > 1:
                continue
            found = _SPELLINGS.get(words, [])
            if words not in written and not found:
                continue
            by_currency = index in beside and length == 1
            meant = [m for m in found if m[0] in kinds] or [
                meaning
                for meaning in found
                if meaning[0] == "scale"
                and (money or by_currency or len(words) > 1 or words[0] not in unclear)
                and (
                    money
                    or (words != ("分",) and words[0] not in header_words.MONEY_ONLY)
                )
            ]
            unit = written.get(words) or next(
                (declared[meaning] for meaning in meant if meaning in declared), None
            )
            kind = meant[0][0] if meant else ""
            if (unit or meant) and _counts(
                tokens, index, length, kind == "scale", unit is not None, by_currency
            ):
                name = unit or re.sub(r" (\d)$", r"\1", " ".join(words))
                (foreign if unit is None else stated).setdefault(name, kind)
                spans.setdefault(name, []).append((index, index + length))
            break
        else:
            length = 1
        index += length
    hours = declared.get(("time", "h"))

    def across(word: str) -> bool:
        """Whether a stated unit stands on the other side of a "/": "(h/min)"."""
        ends = {end for unit in stated for _, end in spans[unit]}
        starts = {start for unit in stated for start, _ in spans[unit]}
        return any(
            (end < len(tokens) and tokens[end].text == "/" and end + 1 in starts)
            or (start > 0 and tokens[start - 1].text == "/" and start - 1 in ends)
            for start, end in spans[word]
        )

    others = [
        word
        for word, kind in foreign.items()
        if kind not in stated.values()
        or across(word)
        # Std is hours or "standard": no question beside the field's hours.
        or (word in header_words.TWO_MEANINGS and hours not in stated)
    ]
    percent = any(
        t.text in ("%", "percent", "percentage", "pct")
        or t.text in header_words.PERCENT
        for t in tokens
    )
    return _Stated(list(stated), others, [found[2] for found in currencies], percent)


def _counts(
    tokens: T.Sequence[_Token],
    index: int,
    length: int,
    is_scale: bool,
    is_declared: bool,
    by_currency: bool,
) -> bool:
    """
    Whether the words at this place are meant as a unit. A single letter, or a
    word with another meaning, is one only where nothing else is likely.
    """
    group = tokens[index].group
    words = [token.text for token in tokens[index : index + length]]
    around = [i for i, token in enumerate(tokens) if token.group == group]
    if group:
        beside = [i for i in around if not index <= i < index + length]
        if all(tokens[i].text in _FILLERS for i in beside):
            return True
    before = tokens[index - 1] if index > around[0] else None
    after = tokens[index + length] if index + length - 1 < around[-1] else None
    if words[0] not in _IN and before is not None and before.text in _IN:
        return True
    if before is not None and before.text.isdigit() and not is_scale:
        return False  # "(1 Ton)" names a class of things, not the unit
    if is_scale and by_currency:
        return after is None or after.text != "&"
    word = words[0]
    if is_scale and length == 1 and word in header_words.IN_BRACKETS:
        behind = [token.text for token in tokens[around[0] : index]]
        while behind and behind[-1].isdigit():
            behind.pop()
        if behind and behind[-1] == "/":
            return False  # "($/ct)", "(USD/ct)": per carat
        if group > 0:
            return True  # "(ct/kg)", "(ct/Einheit)", "(miles de €)"
        if word not in header_words.MONEY_ONLY:
            return False  # "Miles Driven", "miles/hour": a distance
    across = None
    if after is not None and after.text == "/" and index + length + 1 < len(tokens):
        across = tokens[index + length + 1]
    elif before is not None and before.text == "/" and index >= 2:
        across = tokens[index - 2]
    if across is not None and across.group == group:
        # "(h/min)": two units side by side, but not "(S/M/T)", which are sizes.
        if is_declared and len(across.text) > 1:
            return across.text not in _FILLERS
        if word in header_words.TWO_MEANINGS and (across.text,) in _SPELLINGS:
            return True  # "(Std/Min)"
    if length > 1:
        return True
    if word in _IN or (len(word) == 1 and not _CJK.match(word)):
        return False
    if is_scale and word in header_words.IN_BRACKETS:
        return group > 0  # "Miles Driven" is a distance
    if is_scale and word in _SHORT_SCALES:
        return is_declared and not word.isdigit()
    # Outside brackets, or in brackets that say more: "(Week 1)", "(Mt. Vernon)".
    if word in _PERIODS:
        return False
    if word in _ALSO_WORDS:
        return index == around[-1] and before is not None
    return True


def _find_currencies(
    tokens: T.Sequence[_Token], *, pounds_are_money: bool
) -> list[tuple[int, int, frozenset[str]]]:
    """The currencies in a header: from which token to which, and what it can be."""
    found, index = [], 0
    while index < len(tokens):
        for length in (2, 1):
            run = tokens[index : index + length]
            words = tuple(token.text for token in run)
            codes = _CURRENCIES.get(words)
            if codes is None and length == 1 and _names_a_code(tokens, index):
                codes = frozenset([words[0].upper()])
            if codes is None or len({token.group for token in run}) > 1:
                continue
            if (
                words[0].startswith(header_words.POUNDS)
                and length == 1
                and not pounds_are_money
            ):
                continue
            if words[0] in header_words.SHORT_CURRENCIES and length == 1:
                own = [i for i, t in enumerate(tokens) if t.group == run[0].group]
                after = tokens[index + 1] if index != own[-1] else None
                # The word right before, in the same part: "천원", "(단위: 원 …)".
                prev = tokens[index - 1] if index - 1 in own else None
                prev_text = prev.text if prev and prev.part == run[0].part else ""
                original = (
                    words[0] == "원"  # 엔 is only the yen
                    and after is not None
                    and prev_text not in header_words.KOREAN_SCALES
                    and prev_text != "단위"
                    and (
                        run[0].group == 0
                        or (
                            after.part == run[0].part
                            and after.text in header_words.ORIGINAL_WHAT
                        )
                    )
                )
                if original:
                    index += 1
                    break  # "원 금액", "(원 가격)": the original amount, price
            found.append((index, index + length, codes))
            index += length
            break
        else:
            index += 1
    return found


def _names_a_code(tokens: T.Sequence[_Token], index: int) -> bool:
    """
    Whether a code that is also a short word, such as TRY, stands where only
    a currency would: alone in its brackets, or after "in".
    """
    token = tokens[index]
    if token.text.upper() not in _OTHER_CODES:
        return False
    if index and tokens[index - 1].text in _IN:
        return True
    group = [t for t in tokens if t.group == token.group and t is not token]
    return token.group > 0 and all(t.text in _FILLERS for t in group)


def _settle(currencies: T.Iterable[frozenset[str]]) -> set[str]:
    """
    The currencies that signs stand for together: beside CAD, ``$`` is the
    Canadian one. On its own it is taken for the US one.
    """
    currencies = list(currencies)
    settled = {code for codes in currencies if len(codes) == 1 for code in codes}
    for codes in currencies:
        if not codes & settled:
            settled |= {"USD"} if codes == _DOLLARS else codes
    return settled


def _accepted_currencies(parser: FloatParser) -> set[str]:
    """Those the field says it is in; none when it only has the default."""
    if "currency_symbols" not in parser.model_fields_set:
        return set()
    symbols = [symbol.strip(" .").lower() for symbol in parser.currency_symbols]
    known = [_CURRENCIES.get(_words_of(symbol)) for symbol in symbols]
    return _settle(codes for codes in known if codes)


def header_names_own_currency(parser: FloatParser, header: str) -> bool:
    """Whether the header names a currency the field is kept in: "(USD, EUR)"."""
    accepted = _accepted_currencies(parser)
    return any(
        codes & accepted for codes in _meant(_find_stated(parser, header).currencies)
    )


def _meant(currencies: list[frozenset[str]]) -> list[frozenset[str]]:
    """The currencies named, where a code settles a sign: CAD and ``$``."""
    clear = {code for codes in currencies if len(codes) == 1 for code in codes}
    return [codes for codes in currencies if len(codes) == 1 or not codes & clear]


def _foreign(currencies: list[frozenset[str]], accepted: set[str]) -> set[str]:
    """
    The currencies named that cannot be an accepted one. A header that names
    an accepted one as well, such as ``(KRW, USD)``, still names a foreign one:
    which the numbers are in is for a person to say.
    """
    if not accepted:
        return set()
    other = [codes for codes in _meant(currencies) if not codes & accepted]
    return _settle(other) if other else set()


def header_rules_out(
    parser: FloatParser, raw_table: RawTable, column: str, codes: T.Iterable[str]
) -> bool:
    """
    Whether the header itself says that the amounts are in a currency that
    fits and that is none of these: "Tax ($)" beside EUR, but not beside CAD,
    which has dollars too. "USD/EUR" says nothing for sure.
    """
    header = raw_table.renamed_columns.get(column, column)
    currencies = _find_stated(parser, header).currencies
    accepted = _accepted_currencies(parser)
    codes = set(codes)
    return bool(currencies) and all(
        found & accepted and not found & codes for found in currencies
    )


def _plain_numbers(parser: FloatParser | IntParser, values: list[T.Any]) -> list[float]:
    """The numbers among the values that name no unit themselves."""
    if isinstance(parser, FloatParser):
        parser = parser.model_copy(
            update={"units": {}, "allow_percent": False, "default_unit": None}
        )
    results = [parser.parse(raw) for raw in dict.fromkeys(values)]
    return [r.value for r in results if r.ok and not r.is_null]


def spec_for_text(spec: FieldSpec, raw_table: RawTable, column: str) -> FieldSpec:
    """
    The field's declaration for reading the column as text, as it is read when
    its values come back in a text cell: what a header says still holds, but
    a typed value of Parquet, JSON or a DataFrame, or a number cell of Excel,
    is no longer typed.
    """
    as_text = raw_table.model_copy(
        update={
            "number_columns": [],
            "date_columns": [],
            "number_cell_columns": [],
            "number_cells_among_text": {},
        }
    )
    return spec_for_column(spec, as_text, column)


def written_for_field(
    spec: FieldSpec,
    raw_table: RawTable,
    column: str,
    values: T.Iterable[str],
    *,
    cells: bool = False,
    declared_comma: bool = False,
) -> dict[str, str]:
    """
    How values of the column are to be written in a text cell so that the
    field reads them as it read them, also in a file of these rows alone:
    a typed 1.234 with a decimal comma for a field that reads one, a typed date
    in the field's own format for a field that does not read 2026-10-05, and a
    number under a % in the header with its % sign, which no other value of
    the file has to explain. Only values written in another way are given.

    Where a decimal comma is in question, in the field's reading or in its
    declaration, a number with three digits behind its only mark is written
    so that the other reading cannot read it: 1.234 as 1.2340, a thousand
    without its mark. Loaded with the other reading, it fails to be read
    rather than be read as another number.

    :param cells: the values are number cells of Excel, as they would go to a
        CSV file, which has none.
    :param declared_comma: the field is declared with a decimal comma, which
        a person's reading may have changed.
    """
    typed = spec_for_column(spec, raw_table, column).parser
    text = spec_for_text(spec, raw_table, column).parser
    typed_number = cells or (
        raw_table.file_format != "excel" and column in raw_table.number_columns
    )
    typed_date = column in raw_table.date_columns
    percent = False
    if isinstance(text, FloatParser):
        header = raw_table.renamed_columns.get(column, column)
        # A number cell under % shows a percentage: 0.125 shows 12.5%.
        percent = text.default_unit == PERCENT or (
            cells and text.allow_percent and _find_stated(text, header).percent
        )
    comma = isinstance(text, FloatParser) and (text.decimal_comma or declared_comma)
    written = {}
    for value in dict.fromkeys(values):
        meant = typed.parse(value)
        if not meant.ok or meant.is_null:
            continue
        other = None
        if isinstance(text, FloatParser):
            other = value.strip()
            if percent and not other.endswith(PERCENT):
                # The value read, as a percentage: 0.125 as 12.5%, also for
                # text that was read as it stands.
                share = decimal.Decimal(repr(meant.value))
                other = f"{(share * 100).normalize():f}{PERCENT}"
                if text.decimal_comma:
                    other = other.replace(".", ",")
            elif typed_number and text.decimal_comma:
                other = other.replace(".", ",")
        elif isinstance(text, (DateParser, DatetimeParser)) and typed_date:
            again = text.parse(value)
            if not (again.ok and _same(again.value, meant.value)) and text.formats:
                other = meant.value.strftime(text.formats[0])
        if other is None:
            continue
        tries = [other]
        if comma:
            tries = [*_one_reading(other), other]
        for each in tries:
            again = text.parse(each)
            if again.ok and _same(again.value, meant.value):
                if each != value:
                    written[value] = each
                break
    return written


#: A number with three digits behind its only mark, as in 1.234 or 1,234.
_THREE_BEHIND = re.compile(r"(\d+)([.,])(\d{3})")


def _one_reading(text: str) -> list[str]:
    """
    A number of the text that the two decimal marks read in two ways, written
    so that only one reads it: 1.234 as 1.2340 for a fraction, or as 1234 for
    a thousand. Empty when there is no such number, or more than one number.
    """
    # A number begins with a digit: the point of kr.1,234 is the symbol's.
    numbers = list(re.finditer(r"\d[\d.,]*", text))
    if len(numbers) != 1:
        return []
    match = _THREE_BEHIND.fullmatch(numbers[0][0])
    if match is None:
        return []
    whole, _, behind = match.groups()
    before, after = text[: numbers[0].start()], text[numbers[0].end() :]
    return [
        f"{before}{whole}{match[2]}{behind}0{after}",
        f"{before}{whole}{behind}{after}",
    ]


def _same(one: T.Any, other: T.Any) -> bool:
    """Equal values; for moments with a zone, the same instant, which an hour that comes twice may not be."""
    if isinstance(one, datetime.datetime) and isinstance(other, datetime.datetime):
        if one.tzinfo is not None and other.tzinfo is not None:
            utc = datetime.UTC
            return one.astimezone(utc) == other.astimezone(utc)
    return one == other


def spec_for_column(spec: FieldSpec, raw_table: RawTable, column: str) -> FieldSpec:
    """
    The field's declaration for reading one column: where the header names one
    unit that the parser declares, numbers without a unit are in that unit. A
    column of typed dates is read as the dates it holds, 2026-10-05, whatever
    the field's formats.
    """
    parser = spec.parser
    if isinstance(parser, (DateParser, DatetimeParser)) and (
        column in raw_table.date_columns
    ):
        whole = "%Y-%m-%d" if isinstance(parser, DateParser) else "%Y-%m-%d %H:%M:%S"
        parser = parser.model_copy(update={"formats": (whole,), "excel_serial": None})
        return spec.model_copy(update={"parser": parser})
    if not isinstance(parser, FloatParser):
        return spec
    if parser.decimal_comma and column in raw_table.number_columns:
        # A number cell of Excel, or a typed number, has a decimal point,
        # whatever a person chose.
        parser = parser.model_copy(update={"decimal_comma": False})
        spec = spec.model_copy(update={"parser": parser})
    if not (parser.units or parser.allow_percent):
        return spec
    stated = _find_stated(parser, raw_table.renamed_columns.get(column, column))
    unit = None
    if len({parser.units[unit] for unit in stated.units}) == 1:
        unit = stated.units[0]
    elif (
        stated.percent
        and parser.allow_percent
        and not stated.units
        and not _percent_cell(raw_table, column)
    ):
        # 12.5 under "Discount (%)" is 12.5%. With nothing above 1 the numbers
        # may be shares already: header_conflict reports that.
        plain = _plain_numbers(parser, raw_table.df[column].to_list())
        unit = PERCENT if any(abs(number) > 1 for number in plain) else None
    if unit is None:
        return spec  # none, or several: header_conflict reports those
    parser = parser.model_copy(update={"default_unit": unit})
    return spec.model_copy(update={"parser": parser})


def _percent_cell(raw_table: RawTable, column: str) -> bool:
    """
    Whether the column holds number cells that may show percentages, which
    hold shares already: a cell of 12.5% holds 0.125. Also among text.
    """
    return raw_table.percent_cells and column in raw_table.number_cell_columns


def header_conflict(spec: FieldSpec, raw_table: RawTable, column: str) -> str | None:
    """
    What the header says about the numbers below it that does not fit the field
    and that code cannot apply, such as ``in EUR``; None when there is nothing.
    """
    parser = spec.parser
    if not isinstance(parser, (FloatParser, IntParser)):
        return None
    stated = _find_stated(parser, raw_table.renamed_columns.get(column, column))
    conflict = None
    if isinstance(parser, FloatParser):
        accepted = _accepted_currencies(parser)
        foreign = _foreign(stated.currencies, accepted)
        if foreign:
            # "in KRW or USD" when the header names one that fits as well
            own = {c for codes in _meant(stated.currencies) for c in codes & accepted}
            conflict = f"in {' or '.join(sorted(foreign | own))}"
            if stated.foreign:  # "($, 만원)": the scale is unclear too
                conflict += f", and in {stated.foreign[0]!r}"
            return conflict
        if len({parser.units[unit] for unit in stated.units}) > 1:
            conflict = f"in {' or '.join(stated.units)}"
    if conflict is None and stated.foreign:
        conflict = f"in {stated.foreign[0]!r}"
    plain: list[float] = []
    percent = isinstance(parser, FloatParser) and parser.allow_percent
    percent = percent and stated.percent
    cells = _percent_cell(raw_table, column)
    if conflict is not None or percent:
        # As the column is read: number cells and typed numbers with a point.
        read = spec_for_column(spec, raw_table, column).parser
        plain = _plain_numbers(read, raw_table.df[column].to_list())
    if conflict is None and percent and cells:
        # A number cell of Excel may show 19% and hold 0.19, or hold 19.
        if column not in raw_table.number_columns:
            conflict = PERCENT_AMONG_TEXT  # cells and text, read alike
        elif any(abs(number) > 1 for number in plain):
            conflict = PERCENT_CELLS
        else:
            return None  # shares, shown as percentages
    if conflict is None and any(plain) and max(map(abs, plain)) <= 1:
        conflict = SHARES
    return conflict if plain else None  # else every value says its own unit


#: The conflict of numbers that may be shares or percentages: 0.5 under "(%)".
SHARES = "in '%'"
#: Number cells of Excel under "(%)" with one above 1: 19 may be 19% or 1900%.
PERCENT_CELLS = "in '%' (cells of Excel, some above 1)"
#: Number cells of Excel and text under "(%)": the cells may hold shares.
PERCENT_AMONG_TEXT = "in '%' (cells of Excel and text)"


class ForeignCurrency(T.NamedTuple):
    """A column that names currencies, some of which do not fit the amounts."""

    column: str
    currencies: tuple[str, ...]
    n_rows: int


#: Share of the values that must be currencies in a column of currencies.
MIN_CURRENCY_RATE = 0.8
#: Longer cells are no names of currencies.
MAX_CURRENCY_CHARS = 30


def find_foreign_currency(
    parser: FloatParser,
    raw_table: RawTable,
    columns: T.Iterable[str],
    rows: set[int] | None = None,
) -> list[ForeignCurrency]:
    """
    Those of the columns that hold currencies, with the ones that the parser
    does not accept.

    :param rows: the positions of the rows that have an amount: only there
        does another currency matter. All rows when None.
    """
    accepted = _accepted_currencies(parser)
    found = []
    for column in columns if accepted else ():
        cells = raw_table.df[column].to_list()
        values = [raw for raw in cells if raw]
        empty = {raw for raw in set(values) if parser.parse(raw).is_null}
        values = [raw for raw in values if raw not in empty]
        meant = {raw: _currency_of(raw) for raw in dict.fromkeys(values)}
        known = [codes for raw in values if (codes := meant[raw])]
        if not known or len(known) < MIN_CURRENCY_RATE * len(values):
            continue
        if not any(codes & set(_HEADER_CODES) for codes in known):
            continue  # codes that nothing but short words have in common
        foreign = [
            codes
            for index, raw in enumerate(cells)
            if raw
            and (rows is None or index in rows)
            and (codes := meant.get(raw))
            and not codes & accepted
        ]
        if foreign:
            names = {code for codes in set(foreign) for code in _settle([codes])}
            found.append(ForeignCurrency(column, tuple(sorted(names)), len(foreign)))
    return found


def _currency_of(value: str) -> frozenset[str] | None:
    """The currency that a cell names and nothing else."""
    if len(value) > MAX_CURRENCY_CHARS:
        return None
    code = value.strip().upper()
    if code in _OTHER_CODES:
        return frozenset([code])
    return _CURRENCIES.get(_words_of(value))


#: Share of the telling values that may speak for the other reading: typos.
MAX_CONTRARY_RATE = 0.05
_NUMBER = re.compile(r"\d[\d.,]*")
#: Reads as a number with three decimals, or as a whole one in thousands.
_THREE_DIGITS = re.compile(r"[1-9]\d{0,2}[.,]\d{3}")


class Reading(T.NamedTuple):
    """How the values of one column can be read: the way they are, and the other."""

    n_for: int  # values that make sense only as they are read
    against: list[str]  # values that make sense only the other way
    either: tuple[str, str, str] | None  # one that does both ways, and both results
    other: str | None = None  # the other way, as a person writes it: DD/MM/YYYY
    way: str | None = None  # the way it is read now, as a person writes it
    order: T.Any = None  # which way: "day" or "month" first, or the decimal mark
    sure: str | None = None  # a value that makes sense only as it is read
    #: One whose only mark separates thousands with three digits behind, as in
    #: 1,234: read in thousands, unless the file has decimal commas.
    thousands: tuple[str, str, str] | None = None


class SecondReading(T.NamedTuple):
    """A column that could as well be read another way."""

    column: str
    raw: str
    read_as: str
    could_be: str
    against: str | None  # a value that speaks for the other reading, if any
    other: str | None = None  # the other reading, as a person writes it
    way: str | None = None  # the reading now, as a person writes it


def _swap_day_and_month(fmt: str) -> str | None:
    """
    The format with day and month the other way round; None when their order is
    clear: a month in letters, or a year in front.
    """
    if fmt.startswith(("%Y", "%y")) or not ("%d" in fmt and "%m" in fmt):
        return None
    return fmt.replace("%d", "%_").replace("%m", "%d").replace("%_", "%m")


def _first_part(fmt: str) -> str:
    return "day" if fmt.index("%d") < fmt.index("%m") else "month"


def _strptime(text: str, formats: T.Iterable[str]) -> tuple[str, T.Any] | None:
    for fmt in formats:
        try:
            return fmt, datetime.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _read_dates(parser: DateParser | DatetimeParser, values: list[str]) -> Reading:
    n_for, against, either, other_way, way, sure = 0, [], None, None, None, None
    swapped = {fmt: _swap_day_and_month(fmt) for fmt in parser.formats}
    others = [fmt for fmt in swapped.values() if fmt is not None]
    preferred = _preferred_order(parser)
    for text in values:
        match = _strptime(text, parser.formats)
        if match is None:
            if _strptime(text, others) is not None:
                against.append(text)
            continue
        fmt, value = match
        if swapped[fmt] is None:
            continue
        other = _strptime(text, [swapped[fmt]])
        if other is None:
            if _first_part(fmt) == preferred:
                n_for += 1
                sure = sure or text
            else:
                against.append(text)
        elif other[1] != value and either is None:
            either = (text, f"{value:%Y-%m-%d}", f"{other[1]:%Y-%m-%d}")
            other_way = format_as_reading(swapped[fmt])
            way = format_as_reading(fmt)
    if either is None and against:
        # Only the other way makes sense of these: say how it is written.
        for text in against:
            match = _strptime(text, others)
            if match is not None:
                other_way = format_as_reading(match[0])
                break
    return Reading(n_for, against, either, other_way, way, preferred, sure)


def _preferred_order(parser: DateParser | DatetimeParser) -> str:
    """
    Which of day and month comes first in the first format where that matters:
    a date that fits both ways is read like this.
    """
    for fmt in parser.formats:
        if _swap_day_and_month(fmt) is not None:
            return _first_part(fmt)
    return "month"


def _read_numbers(parser: FloatParser | IntParser, values: list[str]) -> Reading:
    n_for, against, either, sure, thousands = 0, [], None, None, None
    whole = isinstance(parser, IntParser)
    point, comma = (",", ".") if not whole and parser.decimal_comma else (".", ",")
    for text in values:
        match = _NUMBER.search(text)
        number = match[0].rstrip(".,") if match is not None else ""
        marks = [mark for mark in number if mark in ".,"]
        if not marks:
            continue
        if not parser.parse(text).ok:
            # 1.234.567 and 1.234,56 are numbers all the same, read the other way.
            if marks[0] == point and (marks[-1] == comma or len(marks) > 1):
                against.append(text)
        elif whole or len(marks) > 1:
            n_for += 1
            sure = sure or text
        elif marks[0] == comma:
            # 1,234: the usual way to write thousands. Only a file with values
            # that make sense with the other decimal mark says otherwise.
            if thousands is None and _THREE_DIGITS.fullmatch(number):
                other = parser.model_copy(update={"decimal_comma": point == "."})
                if other.parse(text).ok:
                    read_as = text.replace(number, number.replace(comma, ""))
                    could_be = text.replace(number, number.replace(comma, "."))
                    thousands = (text, read_as, could_be)
        elif not _THREE_DIGITS.fullmatch(number):
            n_for += 1
            sure = sure or text
        elif either is None:
            # As the file writes it, with its unit or sign: the other way round,
            # the point separates thousands.
            digits = number.replace(point, "")
            if parser.parse(text.replace(number, digits)).ok:
                read_as = text.replace(number, number.replace(point, "."))
                either = (text, read_as, text.replace(number, digits))
    other_way, way = (
        ("1,234.56", "1.234,56") if point == "," else ("1.234,56", "1,234.56")
    )
    if whole:
        return Reading(n_for, against, either, None, None, point, sure)
    return Reading(n_for, against, either, other_way, way, point, sure, thousands)


#: Share of its values that a column must hold in the notation in question to
#: say anything about it.
MIN_TELLING_RATE = 0.8


def _read_column(spec: FieldSpec, raw_table: RawTable, column: str) -> Reading:
    parser = spec_for_column(spec, raw_table, column).parser
    cells = dict.fromkeys(raw_table.df[column].to_list())
    values = [raw.strip() for raw in cells if not parser.parse(raw).is_null]
    if isinstance(parser, (FloatParser, IntParser)):
        return _read_numbers(parser, values)
    return _read_dates(parser, values)


def _is_telling(spec: FieldSpec, raw_table: RawTable, column: str) -> bool:
    """Whether a column that feeds no field holds dates or numbers all the same."""
    parser = spec_for_column(spec, raw_table, column).parser
    cells = dict.fromkeys(raw_table.df[column].to_list())
    ok, failed, left = 0, 0, len(cells)
    for raw in cells:
        result = parser.parse(raw)
        left -= 1
        if result.is_null:
            continue
        ok, failed = ok + result.ok, failed + (not result.ok)
        # Stop once the cells left cannot change the answer either way.
        if ok + left < MIN_TELLING_RATE * (ok + left + failed):
            return False
        if ok and ok >= MIN_TELLING_RATE * (ok + failed + left):
            return True
    return bool(ok + failed) and ok >= MIN_TELLING_RATE * (ok + failed)


def _other_order(spec: FieldSpec) -> FieldSpec | None:
    """The field read with day and month the other way round; None for numbers."""
    parser = spec.parser
    if not isinstance(parser, (DateParser, DatetimeParser)):
        return None
    formats = [_swap_day_and_month(fmt) or fmt for fmt in parser.formats]
    if formats == list(parser.formats):
        return None
    parser = parser.model_copy(update={"formats": tuple(formats)})
    return spec.model_copy(update={"parser": parser})


def ways_of(spec: FieldSpec) -> tuple[str, str] | None:
    """
    How a field reads day and month, or which mark is the decimal one, and
    the other way, as a person writes them; None when there is no other way.
    """
    parser = spec.parser
    if isinstance(parser, FloatParser):
        ways = ("1.234,56", "1,234.56")
        return ways if parser.decimal_comma else (ways[1], ways[0])
    if isinstance(parser, (DateParser, DatetimeParser)):
        for fmt in parser.formats:
            other = _swap_day_and_month(fmt)
            if other is not None:
                return format_as_reading(fmt), format_as_reading(other)
    return None


def _other_mark(spec: FieldSpec) -> FieldSpec | None:
    """The field read with the other decimal mark; None for whole numbers and dates."""
    parser = spec.parser
    if not isinstance(parser, FloatParser):
        return None
    parser = parser.model_copy(update={"decimal_comma": not parser.decimal_comma})
    return spec.model_copy(update={"parser": parser})


def _weigh(reading: Reading, evidence: T.Iterable[Reading]) -> tuple[int, list[str]]:
    """
    How many values of the file make sense only as the column is read, and
    which make sense only the other way: those of columns read the same way
    count for it, and what makes sense only another way counts against it.
    """
    n_for, against = 0, []
    for other in evidence:
        if other.order == reading.order:
            n_for += other.n_for
            against += other.against
        else:
            against += [other.sure] * other.n_for if other.sure else []
    return n_for, against


def _typed(spec: FieldSpec, raw_table: RawTable, column: str) -> bool:
    """
    Whether the column holds what the field reads as typed values, which have
    one reading only: numbers for a number field, dates for a date field.
    """
    if isinstance(spec.parser, (FloatParser, IntParser)):
        return column in raw_table.number_columns
    return column in raw_table.date_columns


def find_second_readings(
    columns: T.Iterable[tuple[str, FieldSpec]],
    raw_table: RawTable,
    unused: T.Iterable[str] = (),
) -> list[SecondReading]:
    """
    Those of the mapped columns that hold values which could be read in two
    ways, while nothing in the file says which one is right. A file is written
    in one way, so a clear value in any of its columns, such as ``10/25/2026``
    or ``12.50``, settles it for all that have no contrary values of their own.
    ``1,234`` is the usual way to write thousands: it is in question only when
    the file has values that make sense only with a decimal comma, such as
    ``12,50``. Number cells of an Excel file, and typed numbers, have no second
    reading, and say nothing about numbers written as text; neither have typed
    dates.

    :param columns: date columns only, or number columns only, with their fields.
    :param unused: columns that feed no field; they are evidence all the same,
        with day and month either way round, and numbers with a currency, a
        percent sign or a unit that no field takes, such as ``12,50 €``, or
        with thousands set apart, as in ``1 234,56``.
    """
    unused = list(unused)
    specs = {
        column: spec for column, spec in columns if not _typed(spec, raw_table, column)
    }
    readings = {
        column: _read_column(spec, raw_table, column) for column, spec in specs.items()
    }
    if all(r.either is None and r.thousands is None for r in readings.values()):
        return []
    # An unused column may make sense only with day and month the other way.
    swapped = [s for spec in specs.values() if (s := _other_order(spec)) is not None]

    @functools.cache
    def evidence() -> list[Reading]:
        # Read only when the answer needs them: unused columns can be long.
        specs_and_swapped = [*specs.values(), *swapped]
        unused_read = _read_unused_columns(raw_table, unused, specs_and_swapped)
        return [*readings.values(), *unused_read.values()]

    found, other_way = [], None
    for column, reading in readings.items():
        if reading.either is not None:
            either = reading.either
            if reading.n_for or reading.against:
                n_for, against = reading.n_for, list(reading.against)
            else:
                # What makes sense only one way in another column speaks for
                # that way: for this column if it is read so, against it if not.
                n_for, against = _weigh(reading, evidence())
        elif reading.thousands is not None:
            # 1,234 as thousands, unless values make sense only with a decimal
            # comma: its own values decide when some make sense only as they
            # are read, such as 1,250.5; else the whole file, its own values
            # too, so that one typo such as 2,5 does not outweigh many 12.50.
            either = reading.thousands
            if other_way is None:
                other_way = _read_with_other_mark(specs, raw_table, unused)
            own = other_way[column]
            if reading.n_for:
                n_for, against = _weigh(reading, [reading._replace(against=[]), own])
            else:
                # What a column read the usual way finds against it, such as
                # 1.234,56, its reading with the other mark finds as well. The
                # usual way is weighed only when something speaks against it:
                # values with the other mark, or a field that reads them so.
                usual = []
                if _weigh(reading, other_way.values())[1] or any(
                    each.order != reading.order for each in readings.values()
                ):
                    usual = [each._replace(against=[]) for each in evidence()]
                n_for, against = _weigh(reading, [*usual, *other_way.values()])
            if not against:
                continue  # nothing speaks for a decimal comma
        else:
            continue
        if n_for and len(against) <= MAX_CONTRARY_RATE * n_for:
            continue
        contrary = against[0] if against else None
        found.append(
            SecondReading(column, *either, contrary, reading.other, reading.way)
        )
    return found


def _read_with_other_mark(
    specs: dict[str, FieldSpec], raw_table: RawTable, unused: list[str]
) -> dict[str, Reading]:
    """
    The number columns read with the other decimal mark, unused ones too where
    they hold numbers so read: what makes sense only so, such as 12,50 or
    1.234,56 where the fields read 1,234.56, speaks for the other mark.
    """
    others = {name: s for name, spec in specs.items() if (s := _other_mark(spec))}
    read = {name: _read_column(spec, raw_table, name) for name, spec in others.items()}
    return read | _read_unused_columns(raw_table, unused, list(others.values()))


def _read_unused_columns(
    raw_table: RawTable, unused: T.Iterable[str], specs: list[FieldSpec]
) -> dict[str, Reading]:
    """The unused columns that hold values for one of the fields, read so."""
    read = {}
    for name in unused:
        if name in (*raw_table.number_columns, *raw_table.date_columns):
            continue
        reading = _read_unused(raw_table, name, specs)
        if reading is not None:
            read[name] = reading
    return read


def _read_unused(
    raw_table: RawTable, column: str, specs: list[FieldSpec]
) -> Reading | None:
    """
    A column that feeds no field, read with the first of the fields that it
    holds values for; None when it holds none. Numbers count also with a
    currency, a percent sign or a unit that no field takes, as in ``12,50 €``
    or ``2,5%``, and with thousands set apart, as in ``1 234,56 €``: they are
    written with a decimal mark all the same.
    """
    for spec in specs:
        if _is_telling(spec, raw_table, column):
            return _read_column(spec, raw_table, column)
    for spec in specs:
        if isinstance(spec.parser, FloatParser):
            reading = _read_bare_numbers(spec.parser, raw_table, column)
            if reading is not None:
                return reading
    return None


#: Marks between groups of three digits: a space, also a no-break or a narrow
#: no-break one as French Excel writes them, or an apostrophe as in Switzerland.
_GROUP_MARKS = " \u00a0\u202f\u2009'\u2019"
#: A number with a currency in front, or a currency, percent sign or unit behind;
#: its thousands may be set apart as in 1 234,56 or 1'234.56.
_DRESSED_NUMBER = re.compile(
    rf"([^\d+-]*?)\s*([+-]?(?:\d{{1,3}}(?:[{_GROUP_MARKS}]\d{{3}})+(?:[.,]\d+)?"
    rf"|\d[\d.,]*))\s*(\D*)"
)
#: Units of time that a clock time may stand before: 8.30 h is half past eight.
_CLOCK_UNITS = {("time", "s"), ("time", "min"), ("time", "h"), ("time", "std")}
#: A clock time written with a point, as German writes it: 8.30, 14.45.
_CLOCK_TIME = re.compile(r"\d{1,2}\.[0-5]\d")


def _bare_number(text: str) -> str | None:
    """
    The number in a cell such as ``12,50 €``, ``EUR 12,50``, ``2,5%`` or
    ``2,5 cm``, without marks between groups of three digits: ``1234,56``
    for ``1 234,56 €``. None when other text stands around it, as in
    ``Str. 12,5``.
    """
    match = _DRESSED_NUMBER.fullmatch(text.strip())
    if match is None:
        return None
    before, number, after = match[1].strip(), match[2], match[3].strip()
    if _dresses(before, behind=False) and _dresses(after, behind=True):
        return re.sub(f"[{_GROUP_MARKS}]", "", number)
    return None


def _is_clock_time(text: str) -> bool:
    """
    Whether the cell may be a clock time before hours, minutes or seconds, as
    in ``8.30 h``: the point parts the hours from the minutes. German writes
    no clock time with a comma, so ``2,5 h`` is none, nor is ``1.5 h``.
    """
    match = _DRESSED_NUMBER.fullmatch(text.strip())
    return (
        match is not None
        and not match[1].strip()
        and _CLOCK_TIME.fullmatch(match[2]) is not None
        and bool(_CLOCK_UNITS.intersection(_SPELLINGS.get(_words_of(match[3]), [])))
    )


def _clock_times(texts: list[str]) -> set[str]:
    """
    The cells that may be clock times: ``8.30 h``, and in a column that holds
    such a one, also those written without a unit, as ``14.45``.
    """
    dressed = {raw for raw in texts if _CLOCK_TIME.match(raw) and _is_clock_time(raw)}
    if not dressed:
        return dressed
    return dressed | {raw for raw in texts if _CLOCK_TIME.fullmatch(raw)}


@functools.lru_cache(maxsize=1024)
def _dresses(text: str, behind: bool) -> bool:
    """Whether the text may stand in front of a number, or behind it."""
    if not text or _currency_of(text) is not None:
        return True
    return behind and (text == PERCENT or _words_of(text) in _SPELLINGS)


def _read_bare_numbers(
    parser: FloatParser, raw_table: RawTable, column: str
) -> Reading | None:
    """
    An unused column read as plain numbers with the parser's decimal mark, after
    what stands around them is taken off; None unless it holds such numbers.
    """
    plain = FloatParser(
        decimal_comma=parser.decimal_comma, null_tokens=parser.null_tokens
    )
    # The empty ones, as the parser finds them, without reading every cell.
    nulls = {token.strip().lower() for token in plain.null_tokens} | {""}
    cells = dict.fromkeys(raw_table.df[column].to_list())
    texts = [raw.strip() for raw in cells if raw and raw.strip().lower() not in nulls]
    # A clock time, such as 8.30 h, speaks for neither mark.
    clocks = _clock_times(texts)
    written, misses, n_texts = {}, 0, len(texts) - len(clocks)
    for raw in texts:
        if raw in clocks:
            continue
        number = _bare_number(raw)
        if number is not None:
            written.setdefault(number, raw)
        if number is None or not plain.parse(number).ok:
            misses += 1
            if n_texts - misses < MIN_TELLING_RATE * n_texts:
                return None  # too many that are no such numbers
    if not n_texts:
        return None
    reading = _read_numbers(plain, list(written))
    # Quote the values as the file writes them.
    return reading._replace(
        against=[written[number] for number in reading.against],
        sure=written.get(reading.sure, reading.sure),
    )
