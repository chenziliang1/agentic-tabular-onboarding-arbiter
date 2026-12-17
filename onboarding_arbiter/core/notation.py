"""
Notation: what a file says about its numbers outside the cells that hold them.
A header such as ``Weight (lb)`` or ``Total (USD k)``, or a column that names
the currency, changes what a plain number means.

A unit that the field's parser declares is applied. Everything else that does
not fit the field, such as another currency, is a conflict: code has no rate to
convert with, so a person decides.

Entry point: :func:`spec_for_column`, which everything that reads a column with
a field's parser goes through, and :func:`header_conflict` and
:func:`find_foreign_currency` for plan validation.
"""

from __future__ import annotations

import re
import typing as T

from .field_spec import FieldSpec, tokenize_name
from .parsers import FloatParser, IntParser
from .read_table import RawTable

_BRACKETS = re.compile(r"[(\[{]([^)\]}]*)[)\]}]")
_WORDS = re.compile(r"'?0{3}(?:'?s)?|[^\W\d_]+")
#: A dollar sign with the letters that say whose, or another currency sign.
_CURRENCY_SIGN = re.compile(r"[A-Za-z]{0,2}\$|[€£¥₹₩]")

#: Currency codes and signs, in lower case, to the code they stand for.
_CURRENCIES: dict[str, str] = {
    code.lower(): code
    for code in (
        "USD EUR GBP JPY CNY CHF CAD AUD NZD HKD SGD SEK NOK DKK INR KRW BRL "
        "MXN ZAR PLN CZK HUF TWD THB AED SAR ILS IDR MYR PHP VND RUB TRY"
    ).split()
} | {
    "$": "USD",
    "us$": "USD",
    "c$": "CAD",
    "ca$": "CAD",
    "a$": "AUD",
    "au$": "AUD",
    "nz$": "NZD",
    "hk$": "HKD",
    "s$": "SGD",
    "r$": "BRL",
    "€": "EUR",
    "£": "GBP",
    "¥": "JPY",
    "₹": "INR",
    "rs": "INR",
    "₩": "KRW",
    "rmb": "CNY",
}
#: Their names, which only a header uses.
_CURRENCY_NAMES = {
    "dollar": "USD",
    "dollars": "USD",
    "euro": "EUR",
    "euros": "EUR",
    "pound": "GBP",
    "pounds": "GBP",
    "sterling": "GBP",
    "yen": "JPY",
    "yuan": "CNY",
}
#: Words that say the numbers are not single ones.
_SCALES = frozenset(
    "000 000s thousand thousands million millions billion billions "
    "cent cents pence dozen dozens".split()
)
#: Abbreviations of them, which mean it only inside brackets.
_SHORT_SCALES = frozenset("k m mm mn mio mil bn doz".split())
#: Units of measurement. They matter to a field that declares units of its own.
_MEASURES = frozenset(
    "mg g gr gram grams kg kgs kilo kilos kilogram kilograms t ton tons tonne tonnes "
    "lb lbs pound pounds oz ounce ounces st stone cwt "
    "mm cm m km metre metres meter meters inch inches ft foot feet yd yard yards mile miles "
    "ml cl l litre litres liter liters gal gallon gallons "
    "sec secs second seconds min mins minute minutes h hr hrs hour hours "
    "day days week weeks month months year years".split()
)


class _Header(T.NamedTuple):
    """The words of a header, in lower case, up to a "per"."""

    inside: list[str]  # in brackets, where even one letter is a unit
    outside: list[str]
    signs: list[str]


def _read_header(header: str) -> _Header:
    inside = " ".join(_BRACKETS.findall(header)).lower()
    words = [word.replace("'", "") for word in _WORDS.findall(inside)]
    outside = tokenize_name(_BRACKETS.sub(" ", header))
    signs = [sign.lower() for sign in _CURRENCY_SIGN.findall(header)]
    return _Header(_up_to_per(words), _up_to_per(outside), signs)


def _up_to_per(words: list[str]) -> list[str]:
    return words[: words.index("per")] if "per" in words else words


def _stated_units(parser: FloatParser, header: _Header) -> list[str]:
    """
    The units of the parser that a header names. A single letter counts only
    inside brackets: elsewhere it may stand for anything.
    """
    words = header.inside + [word for word in header.outside if len(word) > 1]
    return [unit for unit in parser.units if unit.strip().lower() in words]


def spec_for_column(spec: FieldSpec, raw_table: RawTable, column: str) -> FieldSpec:
    """
    The field's declaration for reading one column: where the header names one
    unit that the parser declares, numbers without a unit are in that unit.
    """
    parser = spec.parser
    if not isinstance(parser, FloatParser) or not parser.units:
        return spec
    header = _read_header(raw_table.renamed_columns.get(column, column))
    stated = _stated_units(parser, header)
    if len({parser.units[unit] for unit in stated}) != 1:
        return spec  # none, or several: header_conflict reports those
    parser = parser.model_copy(update={"default_unit": stated[0]})
    return spec.model_copy(update={"parser": parser})


def _accepted_currencies(parser: FloatParser) -> set[str]:
    symbols = [symbol.strip(" .").lower() for symbol in parser.currency_symbols]
    return {_CURRENCIES[symbol] for symbol in symbols if symbol in _CURRENCIES}


def _has_plain_numbers(parser: FloatParser | IntParser, values: list[T.Any]) -> bool:
    if isinstance(parser, FloatParser):
        parser = parser.model_copy(update={"units": {}, "default_unit": None})
    results = [parser.parse(raw) for raw in dict.fromkeys(values)]
    return any(result.ok and not result.is_null for result in results)


def header_conflict(spec: FieldSpec, raw_table: RawTable, column: str) -> str | None:
    """
    What the header says about the numbers below it that does not fit the field
    and that code cannot apply, such as ``in EUR``; None when there is nothing.
    """
    parser = spec.parser
    if not isinstance(parser, (FloatParser, IntParser)):
        return None
    header = _read_header(raw_table.renamed_columns.get(column, column))
    units: dict[str, float] = {}
    if isinstance(parser, FloatParser):
        accepted = _accepted_currencies(parser)
        names = _CURRENCIES if parser.units else _CURRENCIES | _CURRENCY_NAMES
        words = header.signs + header.inside + header.outside
        found = {names[word] for word in words if word in names}
        if accepted and found and not found & accepted:
            return f"in {' or '.join(sorted(found))}"
        units = {unit: parser.units[unit] for unit in _stated_units(parser, header)}
    if len(set(units.values())) > 1:
        conflict = f"in {' or '.join(units)}"
    elif units:
        return None
    else:
        foreign = [word for word in header.inside if word in _SCALES | _SHORT_SCALES]
        foreign += [word for word in header.outside if word in _SCALES]
        if isinstance(parser, FloatParser) and parser.units:
            last = [word for word in header.outside[1:][-1:] if len(word) > 1]
            foreign += [word for word in header.inside + last if word in _MEASURES]
        if not foreign:
            return None
        conflict = f"in {foreign[0]!r}"
    if not _has_plain_numbers(parser, raw_table.df[column].to_list()):
        return None  # every value says its own unit
    return conflict


class ForeignCurrency(T.NamedTuple):
    """A column that names currencies, some of which do not fit the amounts."""

    column: str
    currencies: tuple[str, ...]
    n_rows: int


def find_foreign_currency(
    parser: FloatParser, raw_table: RawTable, columns: T.Iterable[str]
) -> list[ForeignCurrency]:
    """
    Those of the columns that hold nothing but currencies, with the ones that
    the parser does not accept.
    """
    accepted = _accepted_currencies(parser)
    found = []
    for column in columns if accepted else ():
        values = [(raw or "").strip().lower() for raw in raw_table.df[column].to_list()]
        values = [value for value in values if value]
        if not values or not set(values) <= set(_CURRENCIES):
            continue
        foreign = [v for v in values if _CURRENCIES[v] not in accepted]
        if foreign:
            names = tuple(sorted({_CURRENCIES[value] for value in foreign}))
            found.append(ForeignCurrency(column, names, len(foreign)))
    return found
