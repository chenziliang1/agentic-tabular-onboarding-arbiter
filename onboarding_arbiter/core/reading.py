"""
Readings: how a person says a column is written, where the schema reads it
another way, such as dates with the day first, or numbers whose point
separates thousands. Code never picks the other reading itself: it only asks
(see :mod:`.notation`), and a person answers with a reading.

A reading is written as people write dates and numbers: ``DD/MM/YYYY``,
``YYYY-MM-DD hh:mm``, ``1.234,56`` or ``1,234.56``. It is kept with the
column's mapping in the plan, as the parser settings that it changes.

Entry points: :func:`parse_reading` for what a person wrote, and
:func:`with_readings` for the fields of a plan as they are to be read.
"""

from __future__ import annotations

import datetime
import re
import typing as T

from .field_spec import FieldSpec
from .parsers import DateParser, DatetimeParser, FloatParser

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
    "%M": "mm",
    "%S": "ss",
}
#: A date and time on which every part differs from the others.
_PROBE = datetime.datetime(2026, 10, 25, 13, 45, 30)
#: Settings that a reading may change.
READING_SETTINGS = frozenset({"formats", "decimal_comma"})


def format_in_words(fmt: str) -> str:
    """``%d/%m/%Y`` as people write it: ``DD/MM/YYYY``."""
    return re.sub(r"%[A-Za-z]", lambda m: _WORDS.get(m[0], m[0]), fmt).replace(
        "%%", "%"
    )


def _format_of(text: str) -> str:
    if "%" in text:
        return text  # already a strptime format
    return _PART_PATTERN.sub(lambda m: _PARTS[m[0]], text)


def _date_reading(parser: DateParser | DatetimeParser, text: str) -> dict[str, T.Any]:
    fmt = _format_of(text.strip())
    needed = [("%d",), ("%m", "%b", "%B"), ("%Y", "%y")]
    if isinstance(parser, DatetimeParser):
        needed.append(("%H",))
    if not all(any(part in fmt for part in parts) for parts in needed):
        what = "a day, a month, a year" + (
            " and an hour" if isinstance(parser, DatetimeParser) else ""
        )
        raise ValueError(
            f"{text!r} is no way to write a date here: it needs {what}, such as DD/MM/YYYY"
        )
    try:
        written = _PROBE.strftime(fmt)
        read = datetime.datetime.strptime(written, fmt)
    except ValueError as e:
        raise ValueError(f"{text!r} is no way to write a date: {e}") from e
    if read.date() != _PROBE.date():
        raise ValueError(
            f"{text!r} does not read {written!r} back as {_PROBE:%Y-%m-%d}"
        )
    # The schema's formats whose day and month cannot be mixed up still hold.
    kept = [
        other
        for other in parser.formats
        if other != fmt
        and (other.startswith(("%Y", "%y")) or not ("%d" in other and "%m" in other))
    ]
    return {"formats": (fmt, *kept)}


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
    return {"decimal_comma": decimal == ","}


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
    if isinstance(parser, (DateParser, DatetimeParser)):
        return _date_reading(parser, text)
    if isinstance(parser, FloatParser):
        return _number_reading(text)
    raise ValueError(
        f"{spec.field_name} is read as {parser.kind}, which has only one way to be written"
    )


def reading_in_words(reading: T.Mapping[str, T.Any]) -> str:
    """A reading as a person writes it."""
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
