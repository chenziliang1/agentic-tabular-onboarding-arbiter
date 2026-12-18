"""
Readings: how a person says a column is written, where the schema reads it
another way, such as dates with the day first, or numbers whose point
separates thousands. Code never picks the other reading itself: it only asks
(see :mod:`.notation`), and a person answers with a reading.

A reading is written as people write dates and numbers: ``DD/MM/YYYY``,
``YYYY-MM-DD hh:mm``, ``1.234,56`` or ``1,234.56``. Dates written as Excel day
numbers, such as ``46300`` for 2026-10-05, are read so after ``excel-serial``
(``excel-serial-1904`` for the date system of old Mac workbooks). It is kept
with the column's mapping in the plan, as the parser settings that it changes.

Entry points: :func:`parse_reading` for what a person wrote, and
:func:`with_readings` for the fields of a plan as they are to be read.
"""

from __future__ import annotations

import datetime
import re
import typing as T

from .field_spec import FieldSpec
from .parsers import DateParser, DatetimeParser, ExcelDateSystem, FloatParser

if T.TYPE_CHECKING:
    from .mapping_plan import MappingPlan

#: Parts of a date as people write them, and as ``strptime`` reads them. Upper
#: case MM is the month, lower case mm the minutes.
_PARTS = {
    "YYYY": "%Y",
    "YY": "%y",
    "MMMM": "%B",
    "MMM": "%b",
    "MM": "%m",
    "M": "%m",
    "DD": "%d",
    "D": "%d",
    "hh": "%H",
    "HH": "%H",
    "h": "%H",
    "mm": "%M",
    "ss": "%S",
}
_PART_PATTERN = re.compile("|".join(sorted(_PARTS, key=len, reverse=True)))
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
#: A date and time on which every part differs from the others.
_PROBE = datetime.datetime(2026, 10, 25, 13, 45, 30)
#: Settings that a reading may change.
READING_SETTINGS = frozenset(
    {"formats", "decimal_comma", "allow_thousands_sep", "excel_serial"}
)
#: The reading of dates written as Excel day numbers, such as 46300.
EXCEL_SERIAL = "excel-serial"
#: Readings of Excel day numbers, by the date system they are counted in.
_EXCEL_READINGS: dict[ExcelDateSystem, str] = {
    "1900": EXCEL_SERIAL,
    "1904": f"{EXCEL_SERIAL}-1904",
}
_EXCEL_SYSTEMS = {text: system for system, text in _EXCEL_READINGS.items()} | {
    f"{EXCEL_SERIAL}-1900": "1900"
}
#: Words for the half of the day, after a 12-hour clock.
_HALF_DAY = re.compile(r"(?:AM|PM|am|pm)(?:/(?:AM|PM|am|pm))?\b")


def format_in_words(fmt: str) -> str:
    """``%d/%m/%Y`` as people write it: ``DD/MM/YYYY``."""
    return re.sub(r"%[A-Za-z]", lambda m: _WORDS.get(m[0], m[0]), fmt).replace(
        "%%", "%"
    )


def _format_of(text: str) -> str:
    if "%" in text:
        return text  # already a strptime format
    twelve = _HALF_DAY.search(text) is not None
    text = _HALF_DAY.sub("\x00", text)
    fmt = _PART_PATTERN.sub(lambda m: _PARTS[m[0]], text).replace("\x00", "%p")
    return fmt.replace("%H", "%I") if twelve else fmt


def _date_reading(parser: DateParser | DatetimeParser, text: str) -> dict[str, T.Any]:
    fmt = _format_of(text.strip())
    needed = [("%d",), ("%m", "%b", "%B"), ("%Y", "%y")]
    if not all(any(part in fmt for part in parts) for parts in needed):
        raise ValueError(
            f"{text!r} is no way to write a date here: it needs a day, a month and "
            f"a year, such as DD/MM/YYYY or DD/MM/YYYY hh:mm; or it is {EXCEL_SERIAL}, "
            "for dates written as Excel day numbers such as 46300"
        )
    if ("%I" in fmt) != ("%p" in fmt):
        raise ValueError(f"{text!r}: a 12-hour clock needs AM or PM, such as hh:mm AM")
    try:
        written = _PROBE.strftime(fmt)
        read = datetime.datetime.strptime(written, fmt)
    except re.error as e:
        raise ValueError(
            f"{text!r} is no way to write a date: it has a part twice"
        ) from e
    except ValueError as e:
        raise ValueError(f"{text!r} is no way to write a date: {e}") from e
    if read.date() != _PROBE.date():
        raise ValueError(
            f"{text!r} does not read {written!r} back as {_PROBE:%Y-%m-%d}"
        )
    # The schema's other formats still hold, with day and month in the order
    # the person said: a file is written in one way.
    kept = [_in_order(other, day_first=_day_first(fmt)) for other in parser.formats]
    return {"formats": tuple(dict.fromkeys([fmt, *kept]))}


def _day_first(fmt: str) -> bool | None:
    """Whether the day comes before the month; None when they cannot be mixed up."""
    if fmt.startswith(("%Y", "%y")) or not ("%d" in fmt and "%m" in fmt):
        return None
    return fmt.index("%d") < fmt.index("%m")


def _in_order(fmt: str, *, day_first: bool | None) -> str:
    if day_first is None or _day_first(fmt) in (None, day_first):
        return fmt
    return fmt.replace("%d", "%_").replace("%m", "%d").replace("%_", "%m")


def _number_reading(text: str) -> dict[str, T.Any]:
    number = text.strip()
    marks = [mark for mark in number if mark in ".,"]
    if not re.fullmatch(r"\d[\d.,]*\d", number) or not marks:
        raise ValueError(
            f"{text!r} is no way to write a number here: write one with its marks, "
            "such as 1.234,56 or 1,234.56"
        )
    decimal = marks[-1]
    if len(set(marks)) == 1 and (len(marks) > 1 or re.search(r"[.,]\d{3}$", number)):
        raise ValueError(
            f"{text!r} does not say which mark is the decimal one: write a number "
            "with both, such as 1.234,56 or 1,234.56"
        )
    if marks.count(decimal) > 1 or marks.index(decimal) != len(marks) - 1:
        raise ValueError(f"{text!r} has more than one decimal mark")
    reading: dict[str, T.Any] = {"decimal_comma": decimal == ","}
    if len(set(marks)) > 1:
        reading["allow_thousands_sep"] = True  # 1.234,56 has a mark for thousands
    return reading


def parse_reading(spec: FieldSpec, text: str) -> dict[str, T.Any]:
    """
    The parser settings that a reading written by a person changes; empty for
    an empty text, which goes back to the schema's own reading.

    :raises ValueError: if the field has no other reading, or the text is not
        one for it.
    """
    if not text.strip():
        return {}
    parser = spec.parser
    system = _EXCEL_SYSTEMS.get(text.strip().lower())
    if system is not None:
        if not isinstance(parser, (DateParser, DatetimeParser)):
            raise ValueError(
                f"{spec.field_name} is read as {parser.kind}: {text.strip()} is for dates"
            )
        return {"excel_serial": system}
    if isinstance(parser, (DateParser, DatetimeParser)):
        return _date_reading(parser, text)
    if isinstance(parser, FloatParser):
        return _number_reading(text)
    raise ValueError(
        f"{spec.field_name} is read as {parser.kind}, which has only one way to be written"
    )


def reading_in_words(reading: T.Mapping[str, T.Any]) -> str:
    """A reading as a person writes it."""
    if reading.get("excel_serial") in _EXCEL_READINGS:
        return _EXCEL_READINGS[reading["excel_serial"]]
    if "formats" in reading:
        return format_in_words(reading["formats"][0])
    if "decimal_comma" in reading:
        return "1.234,56" if reading["decimal_comma"] else "1,234.56"
    return ""


def read_as(spec: FieldSpec, reading: T.Mapping[str, T.Any]) -> FieldSpec:
    """The field with the parser settings of a reading."""
    if not reading:
        return spec
    unknown = set(reading) - READING_SETTINGS
    if unknown:
        raise ValueError(f"a reading cannot change {sorted(unknown)}")
    update = {
        key: tuple(value) if key == "formats" else value
        for key, value in reading.items()
    }
    if not set(update) <= set(type(spec.parser).model_fields):
        raise ValueError(
            f"{spec.field_name} is read as {spec.parser.kind}, which a reading of "
            f"{reading_in_words(reading)!r} does not fit"
        )
    parser = spec.parser.model_copy(update=update)
    return spec.model_copy(update={"parser": parser})


def with_readings(specs: T.Iterable[FieldSpec], plan: MappingPlan) -> list[FieldSpec]:
    """The fields as a plan reads them: with the readings that people chose."""
    result = []
    for spec in specs:
        mapping = plan.get_mapping(spec.field_name)
        result.append(read_as(spec, mapping.reading) if mapping is not None else spec)
    return result
