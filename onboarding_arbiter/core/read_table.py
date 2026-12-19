"""
Read a source file into a Raw Table: every cell a string, exactly as written,
with no type inference. The first row is always the header; blank header cells
are named ``column_<position>`` and repeated names get ``__2``, ``__3``.

A date cell of an Excel file has no written form of its own. It is read as
``2026-10-05 00:00:00``, which every date field accepts. A number cell is read
with a decimal point, and a cell that shows an error, such as ``#N/A``, is empty.
An OpenDocument spreadsheet (.ods) is read like an Excel file.

Parquet files, JSON, and DataFrames handed over in memory keep a type with
every value; :mod:`.typed_cells` says how each type is written as a string.
JSON is either an array of objects (.json) or one object per line (.jsonl,
.ndjson); every key is a column, in the order the keys first appear.

What cannot be told from the file for sure, such as which of two filled sheets
is meant, is an error that names the choices, never a guess.

Entry point: :func:`read_table`, which returns a :class:`RawTable`.
"""

from __future__ import annotations

import codecs
import csv
import decimal
import io
import json
import logging
import re
import typing as T
from pathlib import Path

import fastexcel
import polars as pl
from pydantic import BaseModel, ConfigDict, Field

from .parsers import DEFAULT_NULL_TOKENS
from .typed_cells import TypedGrid, frame_to_grid, json_text, json_to_grid

#: Name of the source row number column added in front of every Raw Table.
ROW_NO_COLUMN = "_row_no"
#: The column of the rows set aside that says why; a column of the file may
#: not have its name either.
REASON_COLUMN = "_reason"
#: Most source columns; SQLite tables hold 2000 with the row number.
MAX_COLUMNS = 1999
#: Longest cell value shown to an agent, in characters.
MAX_SHOWN_CHARS = 300

#: What may separate the cells of a .csv or .txt file.
SEPARATORS = (",", ";", "\t", "|")
#: Lines read to find out which one does.
SEPARATOR_LINES = 50
#: Encodings named when a text file is not UTF-8.
LIKELY_ENCODINGS = ("gb18030", "cp1252")
_BOMS = {
    codecs.BOM_UTF8: "utf-8-sig",
    codecs.BOM_UTF16_LE: "utf-16",
    codecs.BOM_UTF16_BE: "utf-16",
    # After UTF-16, whose mark is the beginning of this one.
    codecs.BOM_UTF32_LE: "utf-32",
    codecs.BOM_UTF32_BE: "utf-32",
}

#: A supported source file format. "csv" is any text file with quotes, "excel"
#: also an OpenDocument spreadsheet, "json" an array of objects, and "jsonl" one
#: object per line.
FileFormat = T.Literal["csv", "tsv", "excel", "parquet", "json", "jsonl"]
#: What :attr:`RawTable.file_format` says of a table handed over in memory.
IN_MEMORY = "dataframe"
#: Formats whose values have types, written as :mod:`.typed_cells` says.
TYPED_FORMATS: tuple[str, ...] = ("parquet", "json", "jsonl", IN_MEMORY)

_SUFFIX_TO_FORMAT: dict[str, FileFormat] = {
    ".csv": "csv",
    ".txt": "csv",
    ".tsv": "tsv",
    ".tab": "tsv",
    ".xlsx": "excel",
    ".xlsm": "excel",
    ".xls": "excel",
    ".ods": "excel",
    ".parquet": "parquet",
    ".json": "json",
    ".jsonl": "jsonl",
    ".ndjson": "jsonl",
}


# It warns about every empty column, for which text is the right type.
logging.getLogger("fastexcel").setLevel(logging.ERROR)


class RawTable(BaseModel):
    """
    A source file read as strings. ``df`` has :data:`ROW_NO_COLUMN` (1 for the
    first data row) followed by one string column per source column. A table
    handed over in memory has a name in place of the path of its file.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    # fmt: off
    source_path: str = Field()  #: Path of the source file; for a table in memory, the name it was given.
    file_format: FileFormat | T.Literal["dataframe"] | None = Field(default=None)  #: How it was read: a file format, or "dataframe" for a table in memory.
    df: pl.DataFrame = Field()  #: The row number column plus every source column, all strings.
    columns: list[str] = Field()  #: Source column names, without the row number column.
    renamed_columns: dict[str, str] = Field(default_factory=dict)  #: New name to original name, for renamed duplicates.
    unnamed_columns: list[str] = Field(default_factory=list)  #: Columns with an empty header, which are named after their position.
    number_columns: list[str] = Field(default_factory=list)  #: Columns that hold number cells only, of an Excel file, or typed numbers, of Parquet, JSON or a DataFrame: no text, so nothing about how numbers are written.
    number_cells: bool = Field(default=False)  #: Whether the Excel sheet read holds a number cell below the header, also among text, or a column of the table a typed number among text; such a cell keeps no thousands or decimal mark. Date cells do not count.
    number_cell_columns: list[str] = Field(default_factory=list)  #: Columns of an Excel file that hold a number cell, also among text: such a cell may show a percentage of what it holds.
    number_cells_among_text: dict[str, list[int]] = Field(default_factory=dict)  #: The rows (``_row_no``) of the number cells of the Excel columns that also hold text, by column.
    date_columns: list[str] = Field(default_factory=list)  #: Columns of typed dates, or dates with times, of Parquet or a DataFrame: written as 2026-10-05, with nothing to mix up.
    content_sha256: str = Field(default="")  #: For a table in memory, a digest of what it holds; a file has the digest of its bytes instead.
    # fmt: on

    @property
    def in_memory(self) -> bool:
        """
        Whether the table was handed over in memory, not read from a file.
        """
        return self.file_format == IN_MEMORY

    @property
    def percent_cells(self) -> bool:
        """
        Whether a number cell may show a percentage of what it holds, as in
        Excel, where a cell of 12.5% holds 0.125: then a % in the header says
        nothing about it. A typed number of Parquet or JSON has no such format,
        so a % in the header means for it what it means for text.
        """
        return self.file_format == "excel"

    @property
    def n_rows(self) -> int:
        """
        Number of data rows, excluding the header.
        """
        return self.df.height

    def in_words(self, column: str) -> str:
        """
        How to point out a column to the people who made the file, who do not
        know the names given here to repeated and empty headers.
        """
        position = self.columns.index(column) + 1
        if column in self.unnamed_columns:
            return f"column {position}, which has no name"
        header = self.renamed_columns.get(column, column)
        if header in self.renamed_columns.values():
            return f"`{header}` (column {position})"  # repeated: the first one too
        return f"`{column}`"


def detect_file_format(path: Path) -> FileFormat:
    """
    Infer the file format from the suffix.

    :raises ValueError: if the suffix is not supported.
    """
    suffix = path.suffix.lower()
    if suffix not in _SUFFIX_TO_FORMAT:
        raise ValueError(
            f"cannot tell the file format of {path.name!r}; pass file_format"
        )
    return _SUFFIX_TO_FORMAT[suffix]


def _find_sheet(path: Path, sheet: str | None) -> str:
    """
    The sheet to read: the one named, else the only visible one with cells.

    :raises ValueError: if there is no such sheet, or more than one.
    """
    workbook = fastexcel.read_excel(path)
    names = workbook.sheet_names
    if sheet is not None:
        if sheet not in names:
            raise ValueError(f"{path.name!r} has no sheet {sheet!r}, only {names}")
        return sheet
    filled, hidden = [], []
    for name in names:
        loaded = workbook.load_sheet(name, header_row=None, dtypes="string")
        if loaded.total_height:
            (filled if loaded.visible == "visible" else hidden).append(name)
    if len(filled) == 1:
        return filled[0]
    if filled or hidden:
        what = (
            f"{len(filled)} sheets with data"
            if filled
            else "data only in hidden sheets"
        )
        raise ValueError(
            f"{path.name!r} has {what}: {filled or hidden}; "
            "name the one to read with sheet"
        )
    return names[0]


def _read_excel(path: Path, sheet: str | None) -> pl.DataFrame:
    grid = pl.read_excel(
        path,
        sheet_name=_find_sheet(path, sheet),
        has_header=False,
        infer_schema_length=0,
        drop_empty_rows=False,
        drop_empty_cols=False,
        raise_if_empty=False,
    )
    return grid.cast(pl.String)


def _number_cells(
    path: Path, sheet: str | None
) -> tuple[list[int], dict[int, list[int]]]:
    """
    The positions of the columns that hold number cells and nothing else but
    empty cells and placeholders such as ``-``; and the positions of all number
    cells below the header, by the position of their column, also among text.
    Excel's own reader tells: only number and truth cells can be read as truth
    values, not text or dates, and a truth cell reads as ``true`` or ``false``.
    """
    # The first row with cells is the header, as for the grid that is read.
    book = fastexcel.read_excel(path)
    name = _find_sheet(path, sheet)

    def load(dtype: T.Literal["boolean", "string"]) -> pl.DataFrame:
        return book.load_sheet(name, header_row=0, dtypes=dtype).to_polars()

    truths = load("boolean")
    if not any(truths[column].is_not_null().any() for column in truths.columns):
        return [], {}
    texts = load("string")
    only, found = [], {}
    for index, column in enumerate(truths.columns):
        text = texts[column]
        numbers = truths[column].is_not_null() & ~text.is_in(
            ["true", "false"]
        ).fill_null(False)
        if not numbers.any():
            continue
        found[index] = numbers.arg_true().to_list()
        blank = text.is_null() | text.str.strip_chars().str.to_lowercase().is_in(
            list(DEFAULT_NULL_TOKENS)
        )
        if (numbers | blank).all():
            only.append(index)
    return only, found


def _decode(path: Path, encoding: str | None) -> str:
    """
    The text of a file: in the encoding given, else the one its first bytes
    declare, else UTF-8.

    :raises ValueError: if it is none of them. Nearly any bytes can be read as
        nearly any encoding, so guessing would garble names without an error.
    """
    data = path.read_bytes()
    if encoding is None:
        encoding = "utf-8"
        for bom, name in _BOMS.items():
            if data.startswith(bom):
                encoding = name
        head = data[:64]
        if (
            encoding == "utf-8"
            and len(head) > 3
            and not (any(head[::2]) and any(head[1::2]))
        ):
            raise ValueError(
                f"{path.name!r} looks like UTF-16 that does not say so; name its "
                "encoding: utf-16-le or utf-16-be"
            )
    try:
        return data.decode(encoding)
    except LookupError as e:
        raise ValueError(f"unknown encoding {encoding!r}") from e
    except UnicodeDecodeError as e:
        first_line = data.split(b"\n", 1)[0]
        looks = "; ".join(
            f"{name} reads the header as {first_line.decode(name, 'replace').strip()!r}"
            for name in LIKELY_ENCODINGS
        )
        raise ValueError(
            f"{path.name!r} is not {encoding} text; name its encoding. {looks}"
        ) from e


def _widths(text: str, separator: str) -> list[int]:
    """Cells per line of the first lines that are not empty."""
    rows = csv.reader(io.StringIO(text, newline=""), delimiter=separator)
    widths: list[int] = []
    try:
        for row, _ in zip(rows, range(SEPARATOR_LINES), strict=False):
            if row:
                widths.append(len(row))
    except csv.Error:
        widths.append(0)  # a cell too long for this reader: not even
    return widths


def _find_separator(text: str, filename: str) -> str:
    """
    The one separator that splits the header and at least half of the first
    lines into equally many cells; the other lines may be short. A comma when
    none splits anything, as in a file of one column.

    :raises ValueError: if several do, or if one splits the lines but not the
        header, as under a title, or the header but not the lines.
    """
    fitting, doubtful = [], []
    for separator in SEPARATORS:
        header, *lines = _widths(text, separator) or [1]
        usual = max(set(lines), key=lines.count, default=header)
        if header > 1 and lines.count(header) >= len(lines) / 2:
            fitting.append(separator)
        elif header > 1 or (usual > 1 and lines.count(usual) > len(lines) / 2):
            doubtful.append(separator)
    if len(fitting) == 1:
        return fitting[0]
    if fitting or doubtful not in ([], [","]):
        found = ", ".join(map(repr, fitting or doubtful))
        why = (
            "each splits the lines evenly"
            if fitting
            else "the lines do not match the first one"
        )
        raise ValueError(
            f"cannot tell what separates the cells of {filename!r}: {found} might, "
            f"but {why}. Name the separator, and see that the first line is the header"
        )
    return ","


def _quoted_like_csv(text: str, separator: str) -> _Quoting | None:
    """
    Where a file read without quotes, as a .tsv file is, shows that it was
    written with quotes the way CSV files are, as pandas and Excel write tab
    separated files: a value in quotes that holds a line break or the
    separator, or doubled quotes inside quotes, or a header all in quotes.
    None when the file has no such thing, or reads less evenly with quotes.

    A value in quotes that holds a line break or the separator counts only
    when reading the quotes as CSV does puts fewer lines out of step with the
    header: a line break in quotes leaves a line too short when the file is
    read as it is. Stray quotes that happen to pair up, such as ditto marks in
    a column, leave every line in step either way and are kept as they are.

    Nor does a value in quotes count that begins with a line break or the
    separator, or ends with the separator: its quote is alone in its cell when
    the file is read as it is, as a ditto mark or an inch mark is, and CSV
    writes one only for a value that begins or ends so. Such a value, where
    the file shows CSV quotes otherwise, is :attr:`_Quoting.stray`: it may be
    either, so the error names both readings and the value each changes. A value
    that ends with a line break still counts, as a note does that ends with
    one: a ditto mark at the start of a line would close it only after a
    value that opens with a quote and never closes it.

    A line break in quotes is not seen when each part has as many cells as the
    header, as when the value goes on after its line break with a tab: such a
    value and an open quote that an inch mark closes read alike.

    A cell that is only wrapped in quotes, such as ``"fragile"``, says nothing
    either way: tab separated files of other tools hold quotes as they are.

    Each reading is counted line by line, without keeping the rows.
    """
    if '"' not in text:
        return None
    quoted = _shape(text, separator, strict=True)
    as_is = _shape(text, separator, quoting=csv.QUOTE_NONE)
    if quoted is None or as_is is None or quoted.out_of_step > as_is.out_of_step:
        return None  # a quote that CSV would not write: the quotes are values
    if quoted.out_of_step < as_is.out_of_step and quoted.holding:
        return _Quoting(quoted.holding, quoted.stray)
    found = as_is.header_quoted or as_is.doubled
    return _Quoting(found, quoted.stray) if found else None


class _Quoting(T.NamedTuple):
    """
    What shows that a file was written with quotes as CSV files are, and
    where, and the first value that reading the quotes as CSV would make of a
    quote alone in its cell, such as a ditto mark, if any.
    """

    found: str
    stray: str | None


class _Shape(T.NamedTuple):
    """
    How a text file reads one way, counted row by row: how many rows have
    another number of cells than the first, empty lines skipped, and the first
    of each of these, and where. ``holding`` is a value that holds a line break
    or the separator but neither begins with one nor ends with the separator,
    and ``stray`` one that does; only a reading with quotes has them.
    ``header_quoted`` is a header with every name in quotes, and ``doubled`` a
    cell in quotes with doubled quotes inside, as the reading as it is shows
    them.
    """

    out_of_step: int
    holding: str | None
    stray: str | None
    header_quoted: str | None
    doubled: str | None


def _shape(text: str, separator: str, **options: T.Any) -> _Shape | None:
    """How the text reads with these options of the CSV reader; None if it fails."""
    out_of_step = 0
    number = -1
    width = 0
    holding = stray = header_quoted = doubled = None
    edges = (separator, "\n", "\r")
    reader = csv.reader(_lines(text), delimiter=separator, **options)
    lines = 0
    try:
        for row in reader:
            spans, lines = reader.line_num - lines, reader.line_num
            if not row:
                continue
            number += 1
            where = f"row {number}" if number else "the header"
            if not number:
                width = len(row)
                if all(len(cell) > 1 and cell[0] == cell[-1] == '"' for cell in row):
                    header_quoted = (
                        f"every name of the header is in quotes, such as {row[0]}"
                    )
            out_of_step += len(row) != width
            joined = separator.join(row)
            # Only a value with a line break or the separator in it spans more
            # than one line or adds a separator: no other row is looked into.
            if (holding is None or stray is None) and (
                spans > 1 or joined.count(separator) >= len(row)
            ):
                for cell in row:
                    if any(edge in cell for edge in edges):
                        what = "the separator" if separator in cell else "a line break"
                        shown = f"{where} has a value in quotes that holds {what}: "
                        shown += repr(clip_value(cell, 60))
                        if cell.startswith(edges) or cell.endswith(separator):
                            stray = stray or shown
                        else:
                            holding = holding or shown
            if doubled is None and '""' in joined:
                for cell in row:
                    if (
                        len(cell) > 3
                        and cell[0] == cell[-1] == '"'
                        and '""' in cell[1:-1]
                    ):
                        shown = clip_value(cell, 60)
                        doubled = f"{where} has doubled quotes inside quotes: {shown}"
                        break
    except csv.Error:
        return None
    return _Shape(out_of_step, holding, stray, header_quoted, doubled)


# The end of a line, as a file opened with newline="" ends one.
_LINE_END = re.compile(r"\r\n?|\n")


def _lines(text: str) -> T.Iterator[str]:
    """The lines of the text with their ends, one at a time."""
    start = 0
    for end in _LINE_END.finditer(text):
        yield text[start : end.end()]
        start = end.end()
    if start < len(text):
        yield text[start:]


def _read_text(
    path: Path,
    file_format: FileFormat,
    encoding: str | None,
    separator: str | None,
    check_quotes: bool,
) -> pl.DataFrame:
    text = _decode(path, encoding)
    if separator is None:
        separator = "\t" if file_format == "tsv" else _find_separator(text, path.name)
    quote_char = None if file_format == "tsv" else '"'
    quoting = quote_char is None and check_quotes and _quoted_like_csv(text, separator)
    if quoting:
        given = "tab" if separator == "\t" else separator
        as_csv, as_is = (
            f"--format {name} --separator {given} on the command line, or "
            f"file_format={name!r}, separator={separator!r}"
            for name in ("csv", "tsv")
        )
        message = (
            f"{path.name!r} looks written with quotes as a CSV file is: "
            f"{quoting.found}. A tab separated file is read with its quotes as they "
            "are, and a line break starts a new row even inside quotes. "
        )
        if quoting.stray:
            # Either reading may be wrong: each is named with the value it changes.
            raise ValueError(
                message + "But reading it as CSV may take a quote alone in its "
                "cell, such as a ditto mark, for one around a value, joining cells "
                f"or lines: {quoting.stray}. Look at both values in the file. If "
                "each is one value in quotes, read it as CSV with this separator: "
                f"{as_csv}. If the quotes are part of the values, as a ditto mark "
                f"is, read them as they are with {as_is}. Or correct the file"
            )
        raise ValueError(
            message + "To read the quotes the way CSV does, read it as CSV with "
            f"this separator: {as_csv}. If the quotes are part of the values, read "
            f"them as they are with {as_is}"
        )
    try:
        return pl.read_csv(
            io.BytesIO(text.encode()),
            has_header=False,
            separator=separator,
            quote_char=quote_char,
            infer_schema=False,
            empty_string_is_null=False,
            raise_if_empty=False,
        )
    except pl.exceptions.ComputeError as e:
        raise ValueError(
            f"{path.name!r} cannot be read with the separator {separator!r}: a line "
            "has more cells than the first one, or a quote is never closed. Name the "
            "separator if it is another one, and see that the first line is the header"
        ) from e


# The end of a value that clip_value has cut.
_CLIPPED = re.compile(r"… \[(\d+) characters in all\]\Z")


def clip_value(text: T.Any, limit: int = MAX_SHOWN_CHARS) -> T.Any:
    """
    A cell value short enough to show to an agent. Text past the limit is cut
    and its full length stated; anything else is returned as it is. Only for
    showing: parsing and counting always use the whole value.

    A value clipped before may be clipped further; it keeps its full length.
    """
    if isinstance(text, str) and len(text) > limit:
        length = str(len(text))
        before = _CLIPPED.search(text)
        if before is not None:
            if before.start() <= limit:
                return text
            length = before[1]
        return f"{text[:limit]}… [{length} characters in all]"
    return text


def _clean_header(
    raw_names: list[str | None],
) -> tuple[list[str], dict[str, str], list[str]]:
    """
    Strip each header name, name blank headers by position, and suffix repeated
    names with ``__2``, ``__3``. The names of the row number and reason
    columns count as taken.

    Names that differ only in letter case count as repeated, because the SQL
    workspace cannot hold both.

    :returns: the names, the original of each renamed one, and those of blank headers.
    """
    names: list[str] = []
    unnamed: list[str] = []
    renamed: dict[str, str] = {}
    taken = {ROW_NO_COLUMN.lower(), REASON_COLUMN.lower()}
    for index, raw_name in enumerate(raw_names, start=1):
        header = (raw_name or "").replace("\x00", "").strip()
        base = header or f"column_{index}"
        name = base
        counter = 1
        while name.lower() in taken:
            counter += 1
            name = f"{base}__{counter}"
        if name != base:
            renamed[name] = base
        taken.add(name.lower())
        names.append(name)
        if not header:
            unnamed.append(name)
    return names, renamed, unnamed


def _read_parquet(path: Path) -> TypedGrid:
    try:
        df = pl.read_parquet(path)
    except (pl.exceptions.PolarsError, OSError) as e:
        raise ValueError(f"{path.name!r} cannot be read as a Parquet file: {e}") from e
    return frame_to_grid(df)


def _no_constant(name: str) -> T.NoReturn:
    raise ValueError(f"{name} is not a value of JSON")


def _reads_as_json(text: str, options: dict[str, T.Any]) -> bool:
    try:
        json.loads(text, **options)
    except ValueError:
        return False
    return True


def _one_value_per_key(pairs: list[tuple[str, T.Any]]) -> dict[str, T.Any]:
    record: dict[str, T.Any] = {}
    for key, value in pairs:
        if key in record:
            raise ValueError(f"the key {key!r} is in one object twice")
        record[key] = value
    return record


def _check_object(value: T.Any, where: str) -> dict[str, T.Any]:
    if not isinstance(value, dict):
        raise ValueError(
            f"{where} is {json_text(value)[:40]}, not an object; every row must be "
            "an object of column names and values"
        )
    return value


def _json_objects(
    text: str, file_format: FileFormat, filename: str
) -> list[dict[str, T.Any]]:
    """
    The rows of a JSON file: the objects of its array, or one per line; blank
    lines are left out. Numbers are read as decimals, so that every digit stays
    as written; NaN and Infinity, which JSON does not have, are refused, and so
    is a key that one object has twice, since only one of its values could be
    kept.

    :raises ValueError: if the text is not JSON, not an array, or a row is not
        an object.
    """
    options: dict[str, T.Any] = dict(
        parse_float=decimal.Decimal,
        parse_constant=_no_constant,
        object_pairs_hook=_one_value_per_key,
    )
    if file_format == "jsonl":
        values = []
        number = 0
        # Lines end at \n or \r\n; splitlines() would also break at U+2028 and
        # the like, which JSON allows inside a string. A lone \r ends a line
        # too, as on an old Mac, unless the line reads with it: JSON allows it
        # between values.
        for piece in text.replace("\r\n", "\n").split("\n"):
            lines = [piece]
            if "\r" in piece and not _reads_as_json(piece, options):
                lines = piece.split("\r")
            for line in lines:
                number += 1
                if not line.strip():
                    continue
                where = f"line {number} of {filename!r}"
                try:
                    value = json.loads(line, **options)
                except ValueError as e:
                    raise ValueError(f"{where} is not JSON: {e}") from e
                values.append(_check_object(value, where))
        return values
    try:
        values = json.loads(text, **options)
    except ValueError as e:
        raise ValueError(f"{filename!r} is not JSON: {e}") from e
    if not isinstance(values, list):
        what = "an object" if isinstance(values, dict) else type(values).__name__
        raise ValueError(
            f"{filename!r} holds {what}; it must hold an array of objects, one per "
            'row, such as [{"ID": "A1", "Qty": 2}]'
        )
    return [
        _check_object(value, f"element {index} of {filename!r}")
        for index, value in enumerate(values, start=1)
    ]


def _read_json(path: Path, file_format: FileFormat, encoding: str | None) -> TypedGrid:
    return json_to_grid(_json_objects(_decode(path, encoding), file_format, path.name))


def _from_grid(typed: TypedGrid, **fields: T.Any) -> RawTable:
    """A Raw Table of a typed table, which has its header apart from the rows."""
    name = fields["source_path"]
    if not typed.header:
        raise ValueError(f"{Path(name).name!r} has no columns: nothing to read")
    if len(typed.header) > MAX_COLUMNS:
        raise ValueError(
            f"{Path(name).name!r} has {len(typed.header)} columns; at most "
            f"{MAX_COLUMNS} are supported"
        )
    columns, renamed, unnamed = _clean_header(list(typed.header))
    body = typed.body
    body.columns = columns
    df = body.with_row_index(ROW_NO_COLUMN, offset=1).with_columns(
        pl.col(ROW_NO_COLUMN).cast(pl.Int64)
    )
    return RawTable(
        df=df,
        columns=columns,
        renamed_columns=renamed,
        unnamed_columns=unnamed,
        number_columns=[columns[index] for index in typed.number_columns],
        number_cells=typed.number_cells,
        date_columns=[columns[index] for index in typed.date_columns],
        **fields,
    )


def table_from_frame(df: pl.DataFrame, name: str) -> RawTable:
    """
    A table already in memory as a :class:`RawTable`, without writing a file.
    Its values are written as strings as those of a Parquet file are; see
    :mod:`.typed_cells`.

    :param name: what to call the table where a file would be named: in the
        run folder, the report, and the note for its sender, such as
        "orders-week-42".
    :raises ValueError: if the name is empty, the frame has no columns, or a
        column holds values that have no written form, such as bytes.
    """
    if not isinstance(df, pl.DataFrame):
        raise ValueError(
            f"a table in memory must be a polars DataFrame, not {type(df).__name__}"
        )
    if not name.strip() or Path(name).name != name:
        raise ValueError(
            f"a table in memory needs a name without folders, such as 'orders', not {name!r}"
        )
    typed = frame_to_grid(df)
    return _from_grid(
        typed,
        source_path=name,
        file_format=IN_MEMORY,
        content_sha256=typed.sha256(),
    )


def read_table(
    path: str | Path,
    file_format: FileFormat | None = None,
    *,
    sheet: str | None = None,
    encoding: str | None = None,
    separator: str | None = None,
) -> RawTable:
    """
    Read a CSV, TSV, Excel, OpenDocument, Parquet, or JSON file into a
    :class:`RawTable`.

    :param file_format: inferred from the suffix when None.
    :param sheet: the Excel sheet; needed only when several have data.
    :param encoding: of a text or JSON file, such as "gb18030"; needed only
        when it is neither UTF-8 nor says so in its first bytes.
    :param separator: between the cells of a text file. When None it is a tab
        in a .tsv or .tab file, and found from the first lines in any other.
        A .tsv or .tab file is read without quotes: a cell keeps them as they
        are. One that shows it was written with quotes as CSV files are, such
        as by pandas, is an error that says to read it as "csv" with a tab,
        unless file_format is given as "tsv": then the quotes are kept as they
        are without a check.
    :raises ValueError: if the format is unknown, the file has no header row,
        or one of the choices above is needed or does not fit the file.
    """
    path = Path(path)
    detected = file_format is None
    if file_format is None:
        file_format = detect_file_format(path)
    if file_format not in T.get_args(FileFormat):
        known = ", ".join(T.get_args(FileFormat))
        raise ValueError(f"unknown file format {file_format!r}; use one of {known}")
    if file_format != "excel" and sheet is not None:
        raise ValueError(f"{path.name!r} is not an Excel file and has no sheets")
    if file_format in ("excel", "parquet") and encoding is not None:
        raise ValueError(f"encoding is for text files, not {file_format.title()}")
    if file_format not in ("csv", "tsv") and separator is not None:
        raise ValueError(f"separator is for text files, not {file_format.upper()}")
    if file_format in TYPED_FORMATS:
        if file_format == "parquet":
            typed = _read_parquet(path)
        else:
            typed = _read_json(path, file_format, encoding)
        return _from_grid(typed, source_path=str(path), file_format=file_format)
    if file_format == "excel":
        grid = _read_excel(path, sheet)
    else:
        if separator is not None and len(separator.encode()) != 1:
            raise ValueError(f"separator must be one character, not {separator!r}")
        # A format given is followed as it is: a .tsv file read without quotes
        # is checked only when its format comes from its suffix.
        grid = _read_text(path, file_format, encoding, separator, check_quotes=detected)
    if grid.height == 0:
        raise ValueError(f"{path.name!r} is empty; the first row must be the header")
    if grid.width > MAX_COLUMNS:
        raise ValueError(
            f"{path.name!r} has {grid.width} columns; at most {MAX_COLUMNS} are supported"
        )
    header = grid.row(0)
    columns, renamed, unnamed = _clean_header(list(header))
    body = grid.slice(1)
    body.columns = columns
    numbers: list[str] = []
    with_numbers: list[str] = []
    among_text: dict[str, list[int]] = {}
    cells: dict[int, list[int]] = {}
    if file_format == "excel" and body.height:
        found, cells = _number_cells(path, sheet)
        if max(found, default=-1) < len(columns):
            numbers = [columns[index] for index in found]
        if max(cells, default=-1) < len(columns):
            with_numbers = [columns[index] for index in cells]
            # Rows count from 1, as _row_no does, when Excel's reader sees
            # the same rows as the grid; else no cell is known.
            among_text = {
                columns[index]: [position + 1 for position in positions]
                for index, positions in cells.items()
                if columns[index] not in numbers and max(positions) < body.height
            }
    df = body.with_row_index(ROW_NO_COLUMN, offset=1).with_columns(
        pl.col(ROW_NO_COLUMN).cast(pl.Int64)
    )
    return RawTable(
        source_path=str(path),
        file_format=file_format,
        df=df,
        columns=columns,
        renamed_columns=renamed,
        unnamed_columns=unnamed,
        number_columns=numbers,
        number_cell_columns=with_numbers,
        number_cells_among_text=among_text,
        number_cells=file_format == "excel" and body.height > 0 and bool(cells),
    )
