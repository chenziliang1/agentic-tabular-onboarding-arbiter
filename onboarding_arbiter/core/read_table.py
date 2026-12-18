"""
Read a source file into a Raw Table: every cell a string, exactly as written,
with no type inference. The first row is always the header; blank header cells
are named ``column_<position>`` and repeated names get ``__2``, ``__3``.

A date cell of an Excel file has no written form of its own. It is read as
``2026-10-05 00:00:00``, which every date field accepts. A number cell is read
with a decimal point, and a cell that shows an error, such as ``#N/A``, is empty.

What cannot be told from the file for sure, such as which of two filled sheets
is meant, is an error that names the choices, never a guess.

Entry point: :func:`read_table`, which returns a :class:`RawTable`.
"""

from __future__ import annotations

import codecs
import csv
import io
import logging
import re
import typing as T
import zipfile
from pathlib import Path

import fastexcel
import polars as pl
from pydantic import BaseModel, ConfigDict, Field

#: Name of the source row number column added in front of every Raw Table.
ROW_NO_COLUMN = "_row_no"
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

#: A supported source file format. "csv" is any text file with quotes.
FileFormat = T.Literal["csv", "tsv", "excel"]

_SUFFIX_TO_FORMAT: dict[str, FileFormat] = {
    ".csv": "csv",
    ".txt": "csv",
    ".tsv": "tsv",
    ".tab": "tsv",
    ".xlsx": "excel",
    ".xlsm": "excel",
    ".xls": "excel",
}


# It warns about every empty column, for which text is the right type.
logging.getLogger("fastexcel").setLevel(logging.ERROR)


class RawTable(BaseModel):
    """
    A source file read as strings. ``df`` has :data:`ROW_NO_COLUMN` (1 for the
    first data row) followed by one string column per source column.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    # fmt: off
    source_path: str = Field()  #: Path of the source file.
    df: pl.DataFrame = Field()  #: The row number column plus every source column, all strings.
    columns: list[str] = Field()  #: Source column names, without the row number column.
    renamed_columns: dict[str, str] = Field(default_factory=dict)  #: New name to original name, for renamed duplicates.
    unnamed_columns: list[str] = Field(default_factory=list)  #: Columns with an empty header, which are named after their position.
    number_columns: list[str] = Field(default_factory=list)  #: Columns of an Excel file that hold number cells only: no text, so nothing about how numbers are written.
    number_cells: bool = Field(default=False)  #: Whether an Excel file holds a number cell anywhere, also among text; such a cell keeps no thousands or decimal mark.
    # fmt: on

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


#: A cell of an xlsx sheet with a value that is not text, a truth value or an error.
_NUMBER_CELL = re.compile(
    r'<c\b(?![^>]*\bt="(?:s|str|inlineStr|b|e)")[^>/]*>\s*(?:<f\b[^>]*/>\s*|<f\b[^>]*>[^<]*</f>\s*)?<v>'
)


def _has_number_cells(path: Path) -> bool:
    """
    Whether any sheet of an Excel file holds a number cell; True when that
    cannot be told, as for .xls files.
    """
    try:
        with zipfile.ZipFile(path) as book:
            sheets = [
                name
                for name in book.namelist()
                if name.startswith("xl/worksheets/") and name.endswith(".xml")
            ]
            for name in sheets:
                with book.open(name) as stream:
                    tail = ""
                    while chunk := stream.read(1 << 20):
                        text = tail + chunk.decode("utf-8", "replace")
                        if _NUMBER_CELL.search(text):
                            return True
                        tail = text[-300:]
            return not sheets
    except (zipfile.BadZipFile, OSError):
        return True


def _number_columns(path: Path, sheet: str | None) -> list[int]:
    """The positions of the columns that hold nothing but number cells."""
    # The first row with cells is the header, as for the grid that is read.
    loaded = fastexcel.read_excel(path).load_sheet(
        _find_sheet(path, sheet), header_row=0, schema_sample_rows=None
    )
    columns = loaded.to_polars().schema.dtypes()
    return [index for index, dtype in enumerate(columns) if dtype.is_numeric()]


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


def _read_text(
    path: Path, file_format: FileFormat, encoding: str | None, separator: str | None
) -> pl.DataFrame:
    text = _decode(path, encoding)
    if separator is None:
        separator = "\t" if file_format == "tsv" else _find_separator(text, path.name)
    quote_char = None if file_format == "tsv" else '"'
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
    names with ``__2``, ``__3``. The row number column name counts as taken.

    Names that differ only in letter case count as repeated, because the SQL
    workspace cannot hold both.

    :returns: the names, the original of each renamed one, and those of blank headers.
    """
    names: list[str] = []
    unnamed: list[str] = []
    renamed: dict[str, str] = {}
    taken = {ROW_NO_COLUMN.lower()}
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


def read_table(
    path: str | Path,
    file_format: FileFormat | None = None,
    *,
    sheet: str | None = None,
    encoding: str | None = None,
    separator: str | None = None,
) -> RawTable:
    """
    Read a CSV, TSV, or Excel file into a :class:`RawTable`.

    :param file_format: inferred from the suffix when None.
    :param sheet: the Excel sheet; needed only when several have data.
    :param encoding: of a text file, such as "gb18030"; needed only when it is
        neither UTF-8 nor says so in its first bytes.
    :param separator: between the cells of a text file. When None it is a tab
        in a .tsv or .tab file, and found from the first lines in any other.
    :raises ValueError: if the format is unknown, the file has no header row,
        or one of the choices above is needed or does not fit the file.
    """
    path = Path(path)
    if file_format is None:
        file_format = detect_file_format(path)
    if file_format == "excel":
        if encoding is not None or separator is not None:
            raise ValueError("encoding and separator are for text files, not Excel")
        grid = _read_excel(path, sheet)
    else:
        if sheet is not None:
            raise ValueError(f"{path.name!r} is not an Excel file and has no sheets")
        if separator is not None and len(separator.encode()) != 1:
            raise ValueError(f"separator must be one character, not {separator!r}")
        grid = _read_text(path, file_format, encoding, separator)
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
    numbers = []
    if file_format == "excel" and body.height:
        found = _number_columns(path, sheet)
        if max(found, default=-1) < len(columns):
            numbers = [columns[index] for index in found]
    df = body.with_row_index(ROW_NO_COLUMN, offset=1).with_columns(
        pl.col(ROW_NO_COLUMN).cast(pl.Int64)
    )
    return RawTable(
        source_path=str(path),
        df=df,
        columns=columns,
        renamed_columns=renamed,
        unnamed_columns=unnamed,
        number_columns=numbers,
        number_cells=file_format == "excel" and _has_number_cells(path),
    )
