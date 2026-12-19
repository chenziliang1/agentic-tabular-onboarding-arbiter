"""
Value parsers: turn one raw string cell into a typed value, or explain why not.

Each parser is a configurable, immutable pydantic model. Its configuration holds
the business-specific tolerance for dirty values (thousands separators, currency
symbols, date formats, enum spellings), so the configuration itself is data that
can be serialized and shown to the agent.

Every parser also defines one canonical string format for its type, used by the
Normalized Table, and converts losslessly between that format and the typed value.

Entry point: :class:`BaseParser` (the shared contract: :meth:`BaseParser.parse`
never raises and returns a :class:`ParseResult`), and :data:`AnyParser`, the
union a :class:`~.field_spec.FieldSpec` holds.
"""

from __future__ import annotations

import datetime
import math
import re
import typing as T
import zoneinfo
from decimal import Decimal

import polars as pl
from pydantic import BaseModel, ConfigDict, Field, model_validator

#: Strings treated as an empty cell, compared after stripping and lowercasing.
DEFAULT_NULL_TOKENS: tuple[str, ...] = ("", "n/a", "na", "null", "none", "-")

#: The unit of a number written as a percentage.
PERCENT = "%"

#: Range of the Typed Table's integer type.
INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1
#: Longest digit string worth converting, leading zeros included.
MAX_INT_DIGITS = 100

_ASCII_TOKEN_PATTERN = re.compile(r"[a-z0-9]+")
_INT_PLAIN_PATTERN = re.compile(r"^[+-]?\d+$")
# No number in thousands begins with 0: 0,123 has a decimal comma.
_INT_THOUSANDS_PATTERN = re.compile(r"^[+-]?[1-9]\d{0,2}(,\d{3})+$")
#: A whole number with the one zero behind the point that pandas writes for
#: the numbers of a whole number column with an empty cell: 12.0, 1,200.0.
#: Two zeros or more, 25.00, is how money is written, so it is no count.
_INT_ZERO_FRACTION_PATTERN = re.compile(r"^(?P<whole>.+)\.0$")
#: Any other fraction behind a whole number, 25.00 or 12.5.
_INT_FRACTION_PATTERN = re.compile(r"^(?P<whole>[+-]?[\d,]+)\.\d+$", re.ASCII)
#: 1.000 and 12.500, which are 1000 and 12500 where the point separates
#: thousands; 1,000.000 or 1000.000 cannot be read so.
_INT_POINT_THOUSANDS_PATTERN = re.compile(r"^[+-]?[1-9]\d{0,2}(\.\d{3})+$", re.ASCII)
_FLOAT_PLAIN_PATTERN = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")
_FLOAT_THOUSANDS_PATTERN = re.compile(r"^[+-]?[1-9]\d{0,2}(,\d{3})+(\.\d+)?$")
#: Turns 1.234,56 into 1,234.56.
_SWAP_MARKS = str.maketrans(".,", ",.")

# How a parser converted a text to read it, in fixed words; a value read with
# none of them was used as written. See ParseResult.conversions.
#: Spaces or line breaks around the value.
TRIMMED = "whitespace trimmed"
#: 1,200 read as 1200.
THOUSANDS = "thousands separators removed"
#: 12.0 read as 12 by a whole number field.
ZERO_FRACTION = "trailing .0 removed"
#: A currency symbol or code: $12 or 12 USD read as 12.
CURRENCY = "currency removed"
#: 12.5% read as 0.125.
PERCENT_SIGN = "percent sign read as /100"
#: 12.5 read as 0.125 under a header that says "%".
HEADER_PERCENT = "header % read as /100"
#: 12,5 read as 12.5, after a reading such as 1.234,56.
DECIMAL_COMMA = "decimal comma read"
#: (500) read as -500.
PARENTHESES = "parentheses read as a minus"
#: 46300 read as 2026-10-05, after the reading excel-serial.
EXCEL_DAY = "Excel day number read as a date"
#: yes, Y, 1 or TRUE read as true; no, N, 0 or FALSE as false.
BOOLEAN_WORD = "word read as true or false"
#: cash read as the standard value CASH.
ENUM_CASE = "case or spacing changed"
#: credit card read as CARD, by the value map.
ENUM_SYNONYM = "synonym mapped"
#: paid by card read as CARD, by a keyword.
ENUM_KEYWORD = "keyword in a phrase mapped"
#: 14:30+02:00 read as 13:30 in a field kept in Europe/London.
TIMEZONE = "time converted to the field's time zone"

_WORDS = {
    "%Y": "YYYY",
    "%y": "YY",
    "%B": "MMMM",
    "%b": "MMM",
    "%m": "MM",
    "%d": "DD",
    "%H": "hh",
    "%I": "hh",
    "%p": "AM",
    "%M": "mm",
    "%S": "ss",
}


def format_in_words(fmt: str) -> str:
    """``%d/%m/%Y`` as people write it: ``DD/MM/YYYY``."""
    return re.sub(r"%[A-Za-z]", lambda m: _WORDS.get(m[0], m[0]), fmt).replace(
        "%%", "%"
    )


def written_as(fmt: str) -> str:
    """The conversion of a date read with a format: ``written as DD/MM/YYYY``."""
    return f"written as {format_in_words(fmt)}"


def _times(worth: float) -> str:
    return f"x{worth:.10g}"


def unit_conversion(
    units: T.Mapping[str, float], unit: str, *, from_header: bool
) -> str | None:
    """
    The conversion of a number read in one of a field's units: from the cell,
    such as ``unit lb converted to kg (x0.45359237)``, or from the header, as
    ``header unit lb converted to kg (x0.45359237)``. A unit worth 1 changes
    nothing when the header names it, and in a cell it is removed. Without
    a unit worth 1, the units are scales: ``header scale K applied (x1000)``.
    None when nothing changed.
    """
    worth = units[unit]
    where = "header " if from_header else ""
    if worth == 1:
        return None if from_header else f"unit {unit} removed"
    own = next((name for name, value in units.items() if value == 1), None)
    if own is None:
        return f"{where}scale {unit} applied ({_times(worth)})"
    return f"{where}unit {unit} converted to {own} ({_times(worth)})"


def _normalize_text(text: str) -> str:
    """
    Lowercase and collapse runs of whitespace into one space.
    """
    return " ".join(text.lower().split())


def _ascii_tokens(text: str) -> list[str]:
    """
    Split lowercased text into ASCII alphanumeric tokens.
    """
    return _ASCII_TOKEN_PATTERN.findall(text.lower())


def contains_token_run(tokens: list[str], run: list[str]) -> bool:
    """
    Whether ``run`` appears in ``tokens`` as a contiguous subsequence.
    """
    if not run:
        return False
    size = len(run)
    for start in range(len(tokens) - size + 1):
        if tokens[start : start + size] == run:
            return True
    return False


# An ISO date, with the midnight that Excel and databases put behind it.
_ISO_DATE_PATTERN = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[ T]00:00(?::00(?:\.0+)?)?)?")
# With the offset of a time zone, as a typed value of Parquet may have.
_ISO_DATETIME_PATTERN = re.compile(
    r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:[+-]\d{2}:\d{2})?"
)


#: What Excel has in a date cell without a date: day 0, also behind a mere time.
_EXCEL_DAY_ZERO = ("1899-12-30", "1899-12-31")


def _is_excel_day_zero(text: str) -> bool:
    """
    Whether a text is what :func:`~.read_table.read_table` makes of a date cell
    without a date. Always with a time, so a date written as 1899-12-31 stays one.
    """
    return text.startswith(_EXCEL_DAY_ZERO) and bool(
        _ISO_DATETIME_PATTERN.fullmatch(text)
    )


def _reads_iso(formats: tuple[str, ...]) -> bool:
    """
    Whether ISO dates may be read besides the formats: not when one of them
    writes the day where ISO has the month.
    """
    return not any(fmt.startswith("%Y-%d") for fmt in formats)


#: A date that reads the same way however day and month are ordered.
_EXAMPLE_DATE = datetime.datetime(2026, 10, 25, 14, 30)


def _example_dates(formats: tuple[str, ...]) -> str:
    examples = [_EXAMPLE_DATE.strftime(fmt) for fmt in formats]
    return " or ".join(dict.fromkeys(examples))


#: The dates a field takes unless its schema says otherwise. Outside them are
#: the placeholders of people and systems rather than business dates: Excel's
#: first day 1900-01-01 and its day zero in 1899, "no end date" 9999-12-31,
#: and a two-digit year read as four, such as 0026. Every date of a business
#: today, a contract that runs for decades included, falls within.
DEFAULT_EARLIEST_DATE = datetime.date(1901, 1, 1)
DEFAULT_LATEST_DATE = datetime.date(2099, 12, 31)

#: A date system of Excel, in which a date is a number of days: "1900" is the
#: one of nearly every workbook, "1904" that of old Mac workbooks.
ExcelDateSystem = T.Literal["1900", "1904"]
#: Day 0 of each Excel date system. The 1900 one counts a 1900-02-29 that never
#: was, as day 60, so its day 0 holds from day 61, 1900-03-01, on.
_EXCEL_DAY_ZERO_OF = {
    "1900": datetime.datetime(1899, 12, 30),
    "1904": datetime.datetime(1904, 1, 1),
}
_FIRST_TRUE_1900_DAY = 61
#: An Excel day number as a file writes it: 46300, 46300.0, or 46300.5 for noon.
_EXCEL_DAY_PATTERN = re.compile(r"\d+(?:\.\d+)?")
_MS_PER_DAY = 86_400_000


def from_excel_day(
    text: str, system: ExcelDateSystem = "1900"
) -> datetime.datetime | None:
    """
    The moment an Excel day number stands for, to the millisecond: ``46300``
    is 2026-10-05 and ``46300.5`` noon that day in the 1900 date system. None
    when the text is no such number.

    :raises ValueError: for day 0, where Excel puts a time without a date, for
        the days before 1900-03-01, which the 1900 date system counts wrong,
        and for a day past the calendar.
    """
    if _EXCEL_DAY_PATTERN.fullmatch(text) is None:
        return None
    number = Decimal(text)
    days = int(number)
    if days == 0:
        raise ValueError(f"{text!r} is day 0, which is how Excel stores no date")
    if system == "1900" and days < _FIRST_TRUE_1900_DAY:
        raise ValueError(
            f"{text!r} is an Excel day number before 1900-03-01, which Excel counts wrong"
        )
    milliseconds = round((number - days) * _MS_PER_DAY)
    try:
        return _EXCEL_DAY_ZERO_OF[system] + datetime.timedelta(
            days=days, milliseconds=milliseconds
        )
    except OverflowError:
        raise ValueError(f"{text!r} is too large to be an Excel day number") from None


class ParseResult(BaseModel):
    """
    The outcome of parsing one raw cell. Parsers never raise; they return this.
    """

    model_config = ConfigDict(frozen=True)

    # fmt: off
    ok: bool = Field()  #: True when the cell is a valid value or a recognized null.
    value: T.Any = Field(default=None)  #: The typed value; None when null or failed.
    is_null: bool = Field(default=False)  #: True when the raw cell is recognized as empty.
    error: str | None = Field(default=None)  #: Why parsing failed, for the agent and humans.
    conversions: tuple[str, ...] = Field(default=())  #: How the text had to be converted to read the value, such as THOUSANDS; empty when it was used as written: a plain number, an ISO date, true or false, a standard value exactly, text without spaces around it.
    # fmt: on

    @classmethod
    def success(cls, value: T.Any, conversions: T.Iterable[str] = ()) -> ParseResult:
        """
        A successfully parsed value, and how its text was converted.
        """
        return cls(ok=True, value=value, conversions=tuple(dict.fromkeys(conversions)))

    @classmethod
    def null(cls) -> ParseResult:
        """
        A recognized empty cell.
        """
        return cls(ok=True, is_null=True)

    @classmethod
    def failure(cls, error: str) -> ParseResult:
        """
        A cell that is not empty but cannot be parsed.
        """
        return cls(ok=False, error=error)


class BaseParser(BaseModel):
    """
    The shared contract of all value parsers.

    :meth:`parse` handles nulls the same way for every parser: ``None``, a
    whitespace-only string, or any of :attr:`null_tokens` (case-insensitive,
    after stripping) is a null. Every other value goes to the subclass.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # fmt: off
    kind: str = Field()  #: Discriminator of the parser type.
    null_tokens: tuple[str, ...] = Field(default=DEFAULT_NULL_TOKENS)  #: Raw strings treated as null.
    # fmt: on

    def parse(self, raw: str | None) -> ParseResult:
        """
        Parse one raw cell. Never raises.
        """
        if raw is None:
            return ParseResult.null()
        text = raw.strip()
        if text == "":
            return ParseResult.null()
        null_tokens = {token.strip().lower() for token in self.null_tokens}
        if text.lower() in null_tokens:
            return ParseResult.null()
        result = self._parse_text(text)
        if result.ok and text != raw:
            result = ParseResult.success(result.value, (TRIMMED, *result.conversions))
        return result

    def _parse_text(self, text: str) -> ParseResult:
        raise NotImplementedError

    def describe(self) -> str:
        """
        One line describing what this parser accepts, shown to the agent.
        """
        raise NotImplementedError

    def in_words(self) -> str:
        """
        How to write a value, for the people who fill in the file.
        """
        return self.describe()

    def dtype(self) -> pl.DataType:
        """
        The polars type of this field in the Typed Table.
        """
        raise NotImplementedError

    def to_canonical(self, value: T.Any) -> str | None:
        """
        Convert a typed value to its canonical string (Typed to Normalized Table).
        """
        if value is None:
            return None
        return self._to_canonical(value)

    def from_canonical(self, text: str | None) -> T.Any:
        """
        Convert a canonical string back to the typed value (Normalized to Typed Table).
        """
        if text is None:
            return None
        return self._from_canonical(text)

    def _to_canonical(self, value: T.Any) -> str:
        return str(value)

    def _from_canonical(self, text: str) -> T.Any:
        return text


class StrParser(BaseParser):
    """
    Free text. Strips surrounding whitespace; optionally requires a full regex match.
    """

    # fmt: off
    kind: T.Literal["str"] = Field(default="str")  #: Discriminator.
    regex: str | None = Field(default=None)  #: If set, the stripped value must fully match it.
    # fmt: on

    def _parse_text(self, text: str) -> ParseResult:
        if self.regex is not None and re.fullmatch(self.regex, text) is None:
            return ParseResult.failure(f"does not match the pattern {self.regex!r}")
        return ParseResult.success(text)

    def describe(self) -> str:
        """
        One line describing what this parser accepts.
        """
        if self.regex is None:
            return "text"
        return f"text matching the regex {self.regex!r}"

    def in_words(self) -> str:
        """
        How to write a value, for the people who fill in the file.
        """
        if self.regex is None:
            return "text"
        return f"text of the form {self.regex}"

    def dtype(self) -> pl.DataType:
        """
        Always ``pl.String``.
        """
        return pl.String()


class IntParser(BaseParser):
    """
    A whole number. One written with a single zero behind the point, such
    as ``12.0`` or ``1,200.0``, is that number, as pandas writes the numbers
    of a whole number column with an empty cell. Any other fraction is
    rejected: ``12.5`` rather than silently truncated, and ``25.00`` because
    that is how money is written, not counts. So is ``1.000``, which is a
    thousand where the point separates thousands, and ``12,0``: a whole
    number field has no decimal comma.
    """

    # fmt: off
    kind: T.Literal["int"] = Field(default="int")  #: Discriminator.
    allow_thousands_sep: bool = Field(default=True)  #: Accept ``1,200``.
    # fmt: on

    def _parse_text(self, text: str) -> ParseResult:
        digits = None
        conversions = []
        whole = text
        if _INT_POINT_THOUSANDS_PATTERN.match(text):
            return ParseResult.failure(
                f"{text!r} is not a whole number: the point may separate thousands"
            )
        zero_fraction = _INT_ZERO_FRACTION_PATTERN.match(text)
        if zero_fraction is not None:
            whole = zero_fraction["whole"]
        if _INT_PLAIN_PATTERN.match(whole):
            digits = whole
        elif self.allow_thousands_sep and _INT_THOUSANDS_PATTERN.match(whole):
            digits = whole.replace(",", "")
            conversions.append(THOUSANDS)
        if digits is None:
            fraction = _INT_FRACTION_PATTERN.match(text)
            if fraction is not None and (
                _INT_PLAIN_PATTERN.match(fraction["whole"])
                or (
                    self.allow_thousands_sep
                    and _INT_THOUSANDS_PATTERN.match(fraction["whole"])
                )
            ):
                return ParseResult.failure(
                    f"{text!r} is not a whole number: it has a fraction, as money or a measure"
                )
            return ParseResult.failure(f"{text!r} is not a whole number")
        if zero_fraction is not None:
            conversions.append(ZERO_FRACTION)
        # Compare lengths first: int() itself refuses absurdly long strings.
        if len(digits) > MAX_INT_DIGITS or not INT64_MIN <= int(digits) <= INT64_MAX:
            return ParseResult.failure(f"{text!r} is too large for a 64-bit integer")
        return ParseResult.success(int(digits), conversions)

    def describe(self) -> str:
        """
        One line describing what this parser accepts.
        """
        if self.allow_thousands_sep:
            return "whole number, thousands separators allowed (1,200)"
        return "whole number"

    def in_words(self) -> str:
        """
        How to write a value, for the people who fill in the file.
        """
        return "a whole number, such as 1200"

    def dtype(self) -> pl.DataType:
        """
        Always ``pl.Int64``.
        """
        return pl.Int64()

    def _from_canonical(self, text: str) -> int:
        return int(text)


class FloatParser(BaseParser):
    """
    A decimal number, optionally with thousands separators, a currency symbol,
    or a trailing percent sign (divided by 100).

    The rest must be declared, because the same text can mean two numbers:
    ``1.234`` is a thousand times more in a file with decimal commas.
    """

    # fmt: off
    kind: T.Literal["float"] = Field(default="float")  #: Discriminator.
    allow_thousands_sep: bool = Field(default=True)  #: Accept ``1,234.50``.
    currency_symbols: tuple[str, ...] = Field(default=("$",))  #: Stripped from either end, case-insensitive. State it for a field of money, even if it is only the default: then a column that names another currency is asked about.
    allow_percent: bool = Field(default=False)  #: Accept ``12.5%`` as 0.125.
    allow_parentheses: bool = Field(default=False)  #: Accept ``(500)`` as -500, as accountants write it.
    decimal_comma: bool = Field(default=False)  #: The comma is the decimal mark and the point separates thousands: ``1.234,56``. Not for Excel files with number cells, which have a decimal point.
    units: dict[str, float] = Field(default_factory=dict)  #: Units that may follow the number, each with its worth in the field's own unit, such as ``{"kg": 1, "g": 0.001}`` or ``{"K": 1000, "M": 1000000}``. A number without one is in the field's own unit, unless the header names another.
    default_unit: str | None = Field(default=None)  #: Which of the units a number without one is in; None means the field's own. Code sets it for a column whose header names the unit.
    # fmt: on

    @model_validator(mode="after")
    def _check_units(self) -> FloatParser:
        seen: dict[str, float] = {}
        for unit, worth in self.units.items():
            if not unit.strip() or re.search(r"[\d.,()%+-]", unit):
                raise ValueError(f"{unit!r} cannot be a unit: it reads as a number")
            if not (math.isfinite(worth) and worth > 0):
                raise ValueError(f"the worth of unit {unit!r} must be above zero")
            if seen.setdefault(unit.lower(), worth) != worth:
                raise ValueError(
                    f"unit {unit!r} has another worth in other letters; upper and "
                    "lower case are read alike"
                )
        known = [*self.units, PERCENT] if self.allow_percent else [*self.units]
        if self.default_unit is not None and self.default_unit not in known:
            raise ValueError(f"{self.default_unit!r} is not one of the units")
        return self

    def _find_unit(self, body: str) -> tuple[str, str | None]:
        """
        The number before a unit, and the unit; None without a unit.
        """
        match = re.fullmatch(r"(.*[\d.,])\s*([^\d.,\s].*)", body)
        if match is None:
            return body, None
        for unit in self.units:
            if unit.strip().lower() == match[2].lower():
                return match[1], unit
        return body, None

    def _split_unit(self, body: str) -> tuple[str, float | None]:
        """
        The number before a unit, and the unit's worth; None without a unit.
        """
        number, unit = self._find_unit(body)
        return number, None if unit is None else self.units[unit]

    def _strip_currency(self, text: str) -> tuple[str, bool]:
        """
        The text without a currency symbol, and whether it had one.
        """
        sign = ""
        if text[:1] in ("+", "-"):
            sign = text[:1]
            text = text[1:].strip()
        lower = text.lower()
        stripped = False
        for symbol in sorted(self.currency_symbols, key=len, reverse=True):
            symbol_lower = symbol.lower()
            if lower.startswith(symbol_lower):
                rest = text[len(symbol) :].strip()
                if symbol[-1:].isalpha() and rest.startswith("."):
                    break  # Rs.500 is not half a rupee: the point ends the symbol
                text, stripped = rest, True
                break
            if lower.endswith(symbol_lower):
                text, stripped = text[: len(text) - len(symbol)].strip(), True
                break
        return sign + text, stripped

    def _parse_text(self, text: str) -> ParseResult:
        body, stripped = self._strip_currency(text)
        conversions = [CURRENCY] if stripped else []
        negative = False
        if self.allow_parentheses:
            # The currency may stand on either side: $(500) and ($500).
            inside = re.fullmatch(r"\((.*)\)", body)
            if inside is not None:
                body, stripped = self._strip_currency(inside[1].strip())
                if body.startswith(("+", "-")):
                    return ParseResult.failure(f"{text!r} has two signs")
                negative = True
                conversions += [CURRENCY] * stripped + [PARENTHESES]
        worth = None
        if self.allow_percent and (
            body.endswith(PERCENT)
            or (self.default_unit == PERCENT and self._split_unit(body)[1] is None)
        ):
            conversions.append(
                PERCENT_SIGN if body.endswith(PERCENT) else HEADER_PERCENT
            )
            body = body.removesuffix(PERCENT).strip()
            worth = 0.01  # exactly, as a unit: 35% is 0.35
        elif self.units:
            body, unit = self._find_unit(body)
            from_header = unit is None and self.default_unit is not None
            if from_header:
                unit = self.default_unit
            if unit is not None:
                worth = self.units[unit]
                change = unit_conversion(self.units, unit, from_header=from_header)
                conversions += [change] if change else []
        if self.decimal_comma:
            # Only a decimal comma leaves a number that reads.
            conversions += [DECIMAL_COMMA] if "," in body else []
            body = body.translate(_SWAP_MARKS)
        if not _FLOAT_PLAIN_PATTERN.match(body):
            if not (self.allow_thousands_sep and _FLOAT_THOUSANDS_PATTERN.match(body)):
                return ParseResult.failure(f"{text!r} is not a number")
            body = body.replace(",", "")
            conversions.append(THOUSANDS)
        if worth is None:
            value = float(body)
        else:
            try:
                # Exactly, so that 1.1 K is 1100 and not 1100.0000000000002.
                value = float(Decimal(body) * Decimal(str(worth)))
            except ArithmeticError:
                return ParseResult.failure(f"{text!r} is too large")
        # Beyond what a float holds: 1e400 is no infinity, 1e-400 no zero.
        if not math.isfinite(value):
            return ParseResult.failure(f"{text!r} is too large")
        if value == 0 and Decimal(body) != 0:
            return ParseResult.failure(f"{text!r} is too small")
        return ParseResult.success(-value if negative and value else value, conversions)

    def describe(self) -> str:
        """
        One line describing what this parser accepts.
        """
        parts = ["decimal number"]
        if self.decimal_comma:
            parts.append("with a decimal comma (1.234,56)")
        if self.allow_thousands_sep:
            parts.append("thousands separators allowed")
        if self.currency_symbols:
            symbols = ", ".join(self.currency_symbols)
            parts.append(f"currency symbols allowed ({symbols})")
        if self.allow_percent:
            plain = ""
            if self.default_unit == PERCENT:
                plain = "; a number without the sign is one too"
            parts.append(f"percent allowed{plain}")
        if self.allow_parentheses:
            parts.append("(500) means -500")
        if self.units:
            units = ", ".join(
                f"{unit} = {worth:g}" for unit, worth in self.units.items()
            )
            plain = "1" if self.default_unit is None else self.default_unit
            parts.append(f"units allowed ({units}; without one it counts as {plain})")
        return ", ".join(parts)

    def in_words(self) -> str:
        """
        How to write a value, for the people who fill in the file.
        """
        example = "1234,50" if self.decimal_comma else "1234.50"
        text = f"a number, such as {example}"
        if self.currency_symbols and "currency_symbols" in self.model_fields_set:
            text += f", in {' or '.join(self.currency_symbols)}"
        if self.default_unit == PERCENT:
            return f"a percentage, such as {'12,5' if self.decimal_comma else '12.5'}"
        if self.allow_percent:
            text += f"; a percentage with its sign, such as {'12,5' if self.decimal_comma else '12.5'}%"
        own = [unit for unit, worth in self.units.items() if worth == 1]
        if self.default_unit is not None:
            own = [self.default_unit]
        others = [unit for unit in self.units if unit not in own[:1]]
        if own:
            text += f", in {own[0]}"
        if others:
            text += f"; with the unit behind it when it is in {' or '.join(others)}"
        return text

    def dtype(self) -> pl.DataType:
        """
        Always ``pl.Float64``.
        """
        return pl.Float64()

    def _to_canonical(self, value: float) -> str:
        return repr(float(value))

    def _from_canonical(self, text: str) -> float:
        return float(text)


class BoolParser(BaseParser):
    """
    A boolean, recognized by case-insensitive token lists.
    """

    # fmt: off
    kind: T.Literal["bool"] = Field(default="bool")  #: Discriminator.
    true_tokens: tuple[str, ...] = Field(default=("true", "yes", "y", "1"))  #: Spellings of True.
    false_tokens: tuple[str, ...] = Field(default=("false", "no", "n", "0"))  #: Spellings of False.
    # fmt: on

    @model_validator(mode="after")
    def _check_tokens(self) -> BoolParser:
        true_set = {token.lower() for token in self.true_tokens}
        false_set = {token.lower() for token in self.false_tokens}
        overlap = true_set & false_set
        if overlap:
            raise ValueError(f"tokens are both true and false: {sorted(overlap)}")
        return self

    def _parse_text(self, text: str) -> ParseResult:
        lower = text.lower()
        conversions = () if text in ("true", "false") else (BOOLEAN_WORD,)
        if lower in {token.lower() for token in self.true_tokens}:
            return ParseResult.success(True, conversions)
        if lower in {token.lower() for token in self.false_tokens}:
            return ParseResult.success(False, conversions)
        return ParseResult.failure(f"{text!r} is not a recognized boolean")

    def describe(self) -> str:
        """
        One line describing what this parser accepts.
        """
        true_text = ", ".join(self.true_tokens)
        false_text = ", ".join(self.false_tokens)
        return f"boolean, true: {true_text}; false: {false_text}"

    def in_words(self) -> str:
        """
        How to write a value, for the people who fill in the file.
        """
        return f"{self.true_tokens[0]} or {self.false_tokens[0]}"

    def dtype(self) -> pl.DataType:
        """
        Always ``pl.Boolean``.
        """
        return pl.Boolean()

    def _to_canonical(self, value: bool) -> str:
        if value:
            return "true"
        return "false"

    def _from_canonical(self, text: str) -> bool:
        return text == "true"


class _DatedParser(BaseParser):
    """
    What a date and a datetime share: the range of dates the field takes. A
    value outside it is not read as a date, so it is a bad value of the field.
    """

    # fmt: off
    earliest: datetime.date = Field(default=DEFAULT_EARLIEST_DATE)  #: The earliest date the field takes; an earlier one is a placeholder or a wrong year.
    latest: datetime.date = Field(default=DEFAULT_LATEST_DATE)  #: The latest date the field takes; a later one is a placeholder or a wrong year.
    excel_serial: ExcelDateSystem | None = Field(default=None)  #: Also read Excel day numbers of this date system, such as 46300 for 2026-10-05 in "1900"; off by default, because ids, amounts and counts are numbers too.
    # fmt: on

    @model_validator(mode="after")
    def _check_range(self) -> _DatedParser:
        if self.earliest > self.latest:
            raise ValueError(f"earliest {self.earliest} is after latest {self.latest}")
        return self

    def _in_range(self, text: str, day: datetime.date) -> str | None:
        """
        Why a date read from the text is no date of the field; None when it is.
        """
        if self.earliest <= day <= self.latest:
            return None
        return (
            f"{text!r} is not between {self.earliest} and {self.latest}: it looks "
            "like a placeholder or a wrong year, not a real date"
        )

    def _range_in_words(self) -> str:
        return f"from {self.earliest} to {self.latest}"

    def _excel_day(self, text: str) -> datetime.datetime | str | None:
        """
        The moment of an Excel day number, when the field reads them; why it
        is none, for a number that is not one; None for any other text.
        """
        if self.excel_serial is None:
            return None
        try:
            return from_excel_day(text, self.excel_serial)
        except ValueError as e:
            return str(e)

    def _excel_days_in_words(self, *, with_time: bool = False) -> str:
        system = self.excel_serial or "1900"
        days = (_EXAMPLE_DATE - _EXCEL_DAY_ZERO_OF[system]).days
        text = f"Excel day numbers ({system} date system), such as {days} for {_EXAMPLE_DATE:%Y-%m-%d}"
        return f"{text} and {days}.5 for noon that day" if with_time else text


class DateParser(_DatedParser):
    """
    A calendar date. Formats are tried in order and the first match wins, so the
    order is how the schema author resolves ambiguity such as ``03/04/2026``.

    An ISO date is read after them even when it is not among them, also with a
    midnight behind it: that is how a date cell of an Excel file arrives, and
    the formats cannot know where a file comes from.

    A date outside :attr:`earliest` to :attr:`latest` fails, as a placeholder.
    """

    # fmt: off
    kind: T.Literal["date"] = Field(default="date")  #: Discriminator.
    formats: tuple[str, ...] = Field(min_length=1)  #: ``strptime`` formats, tried in order.
    # fmt: on

    def _parse_text(self, text: str) -> ParseResult:
        if _is_excel_day_zero(text):
            return ParseResult.failure(f"{text!r} is how Excel stores no date")
        for fmt in self.formats:
            try:
                parsed = datetime.datetime.strptime(text, fmt)
            except ValueError:
                continue
            iso = _ISO_DATE_PATTERN.fullmatch(text)
            as_written = iso is not None and iso[1] == parsed.date().isoformat()
            return self._dated(text, parsed.date(), () if as_written else (fmt,))
        iso = _ISO_DATE_PATTERN.fullmatch(text)
        if iso is not None and _reads_iso(self.formats):
            try:
                return self._dated(text, datetime.date.fromisoformat(iso[1]))
            except ValueError:
                pass
        moment = self._excel_day(text)
        if isinstance(moment, str):
            return ParseResult.failure(moment)
        if moment is not None:
            if moment.time() != datetime.time():
                return ParseResult.failure(
                    f"{text!r} is an Excel day number with a time of day, but the field is a date"
                )
            return self._dated(text, moment.date(), excel=True)
        formats = ", ".join(self.formats)
        return ParseResult.failure(
            f"{text!r} matches none of the date formats: {formats}"
        )

    def _dated(
        self,
        text: str,
        value: datetime.date,
        formats: tuple[str, ...] = (),
        *,
        excel: bool = False,
    ) -> ParseResult:
        """
        The date, unless it is out of range. It was read with the format, if
        it was not written as an ISO date, or from an Excel day number.
        """
        error = self._in_range(text, value)
        if error is not None:
            return ParseResult.failure(error)
        conversions = [written_as(fmt) for fmt in formats]
        return ParseResult.success(value, conversions + [EXCEL_DAY] * excel)

    def describe(self) -> str:
        """
        One line describing what this parser accepts.
        """
        formats = ", ".join(self.formats)
        text = f"date {self._range_in_words()}, formats tried in order: {formats}"
        if "%Y-%m-%d" not in self.formats and _reads_iso(self.formats):
            text = f"{text}, then 2026-10-05"
        if self.excel_serial is not None:
            text = f"{text}, then {self._excel_days_in_words()}"
        return text

    def in_words(self) -> str:
        """
        How to write a value, for the people who fill in the file.
        """
        return (
            f"a date, such as {_example_dates(self.formats)}, {self._range_in_words()}"
        )

    def dtype(self) -> pl.DataType:
        """
        Always ``pl.Date``.
        """
        return pl.Date()

    def _to_canonical(self, value: datetime.date) -> str:
        return value.isoformat()

    def _from_canonical(self, text: str) -> datetime.date:
        return datetime.date.fromisoformat(text)


class DatetimeParser(_DatedParser):
    """
    A timestamp. Without :attr:`timezone`, values must be naive; with it, naive
    values are read in that timezone and aware values are converted to it. Its
    date there must lie within :attr:`earliest` to :attr:`latest`.

    ``2026-10-05 14:30:00`` is read after the formats even when it is not among
    them, as for :class:`DateParser`, also with an offset such as ``+02:00``.
    """

    # fmt: off
    kind: T.Literal["datetime"] = Field(default="datetime")  #: Discriminator.
    formats: tuple[str, ...] = Field(min_length=1)  #: ``strptime`` formats, tried in order.
    timezone: str | None = Field(default=None)  #: IANA timezone name, such as ``America/New_York``.
    # fmt: on

    @model_validator(mode="after")
    def _check_timezone(self) -> DatetimeParser:
        if self.timezone is not None:
            try:
                zoneinfo.ZoneInfo(self.timezone)
            except zoneinfo.ZoneInfoNotFoundError as e:
                raise ValueError(f"unknown timezone {self.timezone!r}") from e
        return self

    def _parse_text(self, text: str) -> ParseResult:
        if _is_excel_day_zero(text):
            return ParseResult.failure(f"{text!r} is how Excel stores no date")
        for fmt in self.formats:
            try:
                parsed = datetime.datetime.strptime(text, fmt)
            except ValueError:
                continue
            how = () if self._is_iso(text, parsed) else (written_as(fmt),)
            return self._apply_timezone(text, parsed, how)
        if _ISO_DATETIME_PATTERN.fullmatch(text) and _reads_iso(self.formats):
            try:
                parsed = datetime.datetime.fromisoformat(text)
                return self._apply_timezone(text, parsed)
            except ValueError:
                pass
        moment = self._excel_day(text)
        if isinstance(moment, str):
            return ParseResult.failure(moment)
        if moment is not None:
            return self._apply_timezone(text, moment, (EXCEL_DAY,))
        formats = ", ".join(self.formats)
        return ParseResult.failure(
            f"{text!r} matches none of the datetime formats: {formats}"
        )

    @staticmethod
    def _is_iso(text: str, parsed: datetime.datetime) -> bool:
        """Whether the text is the moment written as ISO: 2026-10-05 14:30."""
        if _ISO_DATETIME_PATTERN.fullmatch(text) is None:
            return False
        try:
            return datetime.datetime.fromisoformat(text) == parsed
        except ValueError:
            return False

    def _apply_timezone(
        self, text: str, parsed: datetime.datetime, conversions: tuple[str, ...] = ()
    ) -> ParseResult:
        result = self._in_timezone(text, parsed)
        if not result.ok:
            return result
        error = self._in_range(text, result.value.date())
        if error is not None:
            return ParseResult.failure(error)
        moved = parsed.tzinfo is not None and (
            result.value.replace(tzinfo=None) != parsed.replace(tzinfo=None)
        )
        return ParseResult.success(result.value, (*conversions, *[TIMEZONE] * moved))

    def _in_timezone(self, text: str, parsed: datetime.datetime) -> ParseResult:
        if self.timezone is None:
            if parsed.tzinfo is not None:
                return ParseResult.failure(
                    f"{text!r} has a timezone offset, but the field has no timezone"
                )
            return ParseResult.success(parsed)
        zone = zoneinfo.ZoneInfo(self.timezone)
        if parsed.tzinfo is None:
            return ParseResult.success(parsed.replace(tzinfo=zone))
        try:
            return ParseResult.success(parsed.astimezone(zone))
        except OverflowError:
            return ParseResult.failure(
                f"{text!r} is outside the calendar in the timezone {self.timezone}"
            )

    def describe(self) -> str:
        """
        One line describing what this parser accepts.
        """
        formats = ", ".join(self.formats)
        text = f"datetime {self._range_in_words()}, formats tried in order: {formats}"
        if self.excel_serial is not None:
            text = f"{text}, then {self._excel_days_in_words(with_time=True)}"
        if self.timezone is not None:
            text = f"{text}; timezone {self.timezone}"
        return text

    def in_words(self) -> str:
        """
        How to write a value, for the people who fill in the file.
        """
        text = f"a date with its time, such as {_example_dates(self.formats)}"
        if self.timezone is not None:
            text = f"{text}, in {self.timezone} time"
        return f"{text}, {self._range_in_words()}"

    def dtype(self) -> pl.DataType:
        """
        ``pl.Datetime`` in microseconds, with :attr:`timezone` if set.
        """
        return pl.Datetime("us", time_zone=self.timezone)

    def _to_canonical(self, value: datetime.datetime) -> str:
        return value.isoformat()

    def _from_canonical(self, text: str) -> datetime.datetime:
        return datetime.datetime.fromisoformat(text)


class EnumParser(BaseParser):
    """
    One of a fixed set of standard values. A raw value is resolved by the first
    rule that matches:

    1. the whole value is a key of :attr:`value_map`;
    2. the whole value is a standard value;
    3. the keywords of :attr:`keyword_map` found in the value all point to one
       standard value. Finding none, or finding keywords of different standard
       values, is a failure.

    Matching ignores case and surrounding whitespace. An ASCII keyword must
    appear as a contiguous run of tokens; any other keyword (such as Chinese)
    as a substring. Keyword matching does not understand negation, so a phrase
    like "not shipped yet" belongs in :attr:`value_map`.
    """

    # fmt: off
    kind: T.Literal["enum"] = Field(default="enum")  #: Discriminator.
    values: tuple[str, ...] = Field(min_length=1)  #: The standard values.
    value_map: dict[str, str] = Field(default_factory=dict)  #: Whole raw value to standard value.
    keyword_map: dict[str, str] = Field(default_factory=dict)  #: Keyword in a phrase to standard value.
    # fmt: on

    @model_validator(mode="after")
    def _check_targets(self) -> EnumParser:
        allowed = set(self.values)
        targets = set(self.value_map.values()) | set(self.keyword_map.values())
        unknown = targets - allowed
        if unknown:
            raise ValueError(
                f"maps to values that are not standard values: {sorted(unknown)}"
            )
        return self

    def _match_keywords(self, text: str) -> set[str]:
        normalized = _normalize_text(text)
        tokens = _ascii_tokens(normalized)
        matched: set[str] = set()
        for keyword, standard in self.keyword_map.items():
            keyword_normalized = _normalize_text(keyword)
            if keyword_normalized.isascii():
                hit = contains_token_run(tokens, _ascii_tokens(keyword_normalized))
            else:
                hit = keyword_normalized in normalized
            if hit:
                matched.add(standard)
        return matched

    def _mapped(self, text: str, standard: str, how: str) -> ParseResult:
        if standard == text:
            return ParseResult.success(standard)
        if _normalize_text(standard) == _normalize_text(text):
            return ParseResult.success(standard, (ENUM_CASE,))
        return ParseResult.success(standard, (how,))

    def _parse_text(self, text: str) -> ParseResult:
        normalized = _normalize_text(text)
        value_map = {
            _normalize_text(key): standard for key, standard in self.value_map.items()
        }
        if normalized in value_map:
            return self._mapped(text, value_map[normalized], ENUM_SYNONYM)
        for standard in self.values:
            if normalized == _normalize_text(standard):
                return self._mapped(text, standard, ENUM_CASE)
        matched = self._match_keywords(text)
        if len(matched) == 1:
            return self._mapped(text, matched.pop(), ENUM_KEYWORD)
        accepted = ", ".join(self.values)
        if not matched:
            return ParseResult.failure(
                f"{text!r} is not a recognized value; accepted: {accepted}"
            )
        conflict = ", ".join(sorted(matched))
        return ParseResult.failure(
            f"{text!r} matches more than one value ({conflict}); accepted: {accepted}"
        )

    def describe(self) -> str:
        """
        One line describing what this parser accepts.
        """
        values = ", ".join(self.values)
        return f"one of: {values}; common spellings and phrases are mapped to these"

    def in_words(self) -> str:
        """
        How to write a value, for the people who fill in the file.
        """
        return f"one of {', '.join(self.values)}"

    def dtype(self) -> pl.DataType:
        """
        ``pl.Enum`` over :attr:`values`.
        """
        return pl.Enum(list(self.values))


#: Any concrete parser, discriminated by its ``kind`` field.
AnyParser = T.Annotated[
    StrParser
    | IntParser
    | FloatParser
    | BoolParser
    | DateParser
    | DatetimeParser
    | EnumParser,
    Field(discriminator="kind"),
]
