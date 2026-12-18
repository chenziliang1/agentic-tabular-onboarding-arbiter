"""
Typed values as the strings of a Raw Table, for sources that keep a type with
every value: Parquet files, JSON, and DataFrames handed over in memory. Every
value is written so that the default parsers read back exactly what it was:

- a whole number as its digits: ``1200``, ``-7``;
- any other number in plain digits with a decimal point, without an
  exponent, as short as reads back the same number: ``0.1``, ``0.0000001``,
  ``10000000000000000``. A number with nothing behind the point loses it:
  ``12.0`` is ``12``, as Excel writes it. A decimal keeps its digits but not
  zeros at the end: ``1234.50`` is ``1234.5``. Only a number whose exponent
  is beyond 400, such as ``1e999999999`` in JSON, which no float holds, keeps
  one: ``1E+999999999``. Zero is ``0`` whatever its exponent;
- NaN as an empty cell, like a null; infinity as ``inf`` or ``-inf``, which no
  number field reads;
- a truth value as ``true`` or ``false``;
- a date as ``2026-10-05``, a time as ``14:30:00``, and a date with its time
  as ``2026-10-05 14:30:00``, with the fraction of a second behind it when
  there is one, in 3, 6 or 9 digits (``14:30:00.500``), and the offset when it has a time zone
  (``2026-10-05 14:30:00+02:00``);
- a null as an empty cell;
- a list or an object as compact JSON text: ``[1,2]``, ``{"a":"x"}``.

A typed number has no thousands or decimal mark that could be read two ways,
just as a number cell of Excel: :func:`frame_to_grid` and :func:`json_to_grid`
tell which columns hold nothing else, and whether there is one at all.

Entry points: :func:`frame_to_grid` and :func:`json_to_grid`, which return a
:class:`TypedGrid`.
"""

from __future__ import annotations

import datetime
import decimal
import hashlib
import json
import typing as T

import polars as pl

#: What a date with its time is written as, before the fraction of a second.
_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S%.f"


class TypedGrid(T.NamedTuple):
    """
    A typed table as strings, before its header is cleaned.
    """

    header: list[str]  #: Column names as the source has them.
    body: (
        pl.DataFrame
    )  #: One string column per source column, in order; names are positions.
    number_columns: list[
        int
    ]  #: Positions of the columns that hold numbers and nulls only, and a number at least.
    date_columns: list[
        int
    ]  #: Positions of the columns of typed dates, or dates with times.
    number_cells: bool  #: Whether a typed number is in a column that also holds text.

    def sha256(self) -> str:
        """
        What the table holds, as a digest: its header, the type of each column
        as far as it matters here, and every cell as written.
        """
        digest = hashlib.sha256()
        kinds = [self.number_columns, self.date_columns, self.header]
        digest.update(json.dumps(kinds, ensure_ascii=False).encode())
        digest.update(self.body.write_csv(include_header=False).encode())
        return digest.hexdigest()


#: How far from the decimal point a number is still written in full.
_MOST_DIGITS = 400


def plain_number(text: str | decimal.Decimal | float) -> str | None:
    """
    A number in plain digits, as the module docstring says; None for NaN.
    """
    number = decimal.Decimal(repr(text) if isinstance(text, float) else text)
    if number.is_nan():
        return None
    if number.is_infinite():
        return "-inf" if number < 0 else "inf"
    if number.is_zero():
        return "0"
    if abs(number.adjusted()) > _MOST_DIGITS:
        # Not in full: 1e999999999 would be a gigabyte of zeros. No float
        # holds it, so it is a bad value either way.
        return format(number, "E")
    written = format(number, "f")
    if "." in written:
        written = written.rstrip("0").rstrip(".")
    return "0" if written == "-0" else written


def json_text(value: T.Any) -> str:
    """
    A list or an object, and anything in it, as compact JSON text. Numbers are
    written as :func:`plain_number` writes them; NaN is null.

    :raises TypeError: for a value that has no written form, such as bytes.
    """
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (float, decimal.Decimal)):
        number = plain_number(value)
        if number is None:
            return "null"
        return {"inf": "Infinity", "-inf": "-Infinity"}.get(number, number)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, datetime.datetime):
        return json.dumps(value.isoformat(sep=" "))
    if isinstance(value, (datetime.date, datetime.time)):
        return json.dumps(value.isoformat())
    if isinstance(value, dict):
        items = (f"{json_text(str(k))}:{json_text(v)}" for k, v in value.items())
        return "{" + ",".join(items) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(map(json_text, value)) + "]"
    raise TypeError(f"{type(value).__name__} has no written form here")


def _unsupported(name: str, what: str) -> ValueError:
    return ValueError(
        f"column {name!r} holds {what}, which cannot be written as text here; "
        "leave it out, or turn it into text first"
    )


def _series_cells(series: pl.Series) -> tuple[pl.Series, bool, bool]:
    """
    One column as strings, whether it is a number column, and whether it holds
    a date column.
    """
    dtype = series.dtype
    if dtype == pl.String:
        return series, False, False
    if dtype in (pl.Categorical, pl.Null) or isinstance(dtype, pl.Enum):
        return series.cast(pl.String), False, False
    if dtype == pl.Boolean:
        return series.cast(pl.String), False, False
    if dtype.is_integer():
        return series.cast(pl.String), True, False
    if dtype.is_float() or isinstance(dtype, pl.Decimal):
        # Polars writes the shortest digits that read back the same number,
        # for Float32 as well: 0.1 and not 0.10000000149011612.
        texts = series.cast(pl.String).to_list()
        cells = [None if text is None else plain_number(text) for text in texts]
        return pl.Series(cells, dtype=pl.String), True, False
    if dtype == pl.Date:
        return series.dt.to_string("%Y-%m-%d"), False, True
    if isinstance(dtype, pl.Datetime):
        zone = "%:z" if dtype.time_zone is not None else ""
        return series.dt.to_string(_DATETIME_FORMAT + zone), False, True
    if dtype == pl.Time:
        return series.dt.to_string("%H:%M:%S%.f"), False, False
    if isinstance(dtype, (pl.List, pl.Array, pl.Struct)):
        try:
            cells = [None if v is None else json_text(v) for v in series.to_list()]
        except TypeError as e:
            raise _unsupported(series.name, f"values in which {e}") from e
        return pl.Series(cells, dtype=pl.String), False, False
    raise _unsupported(series.name, f"values of the type {dtype}")


def frame_to_grid(df: pl.DataFrame) -> TypedGrid:
    """
    A DataFrame, such as a Parquet file read, as strings.

    :raises ValueError: if a column holds values that have no written form,
        such as bytes or durations.
    """
    columns, numbers, dates = [], [], []
    for index, series in enumerate(df.get_columns()):
        cells, number, date = _series_cells(series)
        columns.append(cells.alias(str(index)))
        if number and cells.is_not_null().any():
            numbers.append(index)
        if date:
            dates.append(index)
    return TypedGrid(
        header=list(df.columns),
        body=pl.DataFrame(columns, schema=[(c.name, pl.String) for c in columns]),
        number_columns=numbers,
        date_columns=dates,
        # A column of a frame has one type: its numbers are all in number
        # columns, which are read without a decimal comma anyway.
        number_cells=False,
    )


def _cell(value: T.Any) -> tuple[str | None, bool]:
    """A value of JSON as a string, and whether it is a number."""
    if value is None:
        return None, False
    if isinstance(value, str):
        return value, False
    if isinstance(value, bool):
        return ("true" if value else "false"), False
    if isinstance(value, int):
        return str(value), True
    if isinstance(value, (float, decimal.Decimal)):
        number = plain_number(value)
        return number, number is not None
    return json_text(value), False


def json_to_grid(records: list[dict[str, T.Any]]) -> TypedGrid:
    """
    Objects of JSON as rows: every key that any of them has is a column, in the
    order they first appear; a key that an object lacks is an empty cell.
    Numbers should be read as :class:`~decimal.Decimal`, so that every digit
    is kept as written.
    """
    header = list(dict.fromkeys(key for record in records for key in record))
    cells: list[list[str | None]] = [[] for _ in header]
    seen_number = [False] * len(header)
    only_numbers = [True] * len(header)
    for record in records:
        for index, key in enumerate(header):
            text, number = _cell(record.get(key))
            cells[index].append(text)
            seen_number[index] |= number
            # An empty string is no value, as everywhere else, so a column of
            # numbers with some "" in it is still one of numbers.
            only_numbers[index] &= number or text is None or not text.strip()
    body = pl.DataFrame(
        [pl.Series(str(i), column, dtype=pl.String) for i, column in enumerate(cells)]
    )
    numbers = [i for i in range(len(header)) if seen_number[i] and only_numbers[i]]
    return TypedGrid(
        header=header,
        body=body,
        number_columns=numbers,
        date_columns=[],
        # Only numbers among text matter: a column of numbers alone is read
        # without a decimal comma anyway.
        number_cells=any(
            s and not o for s, o in zip(seen_number, only_numbers, strict=True)
        ),
    )
