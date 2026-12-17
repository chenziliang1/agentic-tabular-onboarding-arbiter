"""
Read a source file into a Raw Table: every cell a string, exactly as written,
with no type inference. The first row is always the header; blank header cells
are named ``column_<position>`` and repeated names get ``__2``, ``__3``.

Entry point: :func:`read_table`, which returns a :class:`RawTable`.
"""

from __future__ import annotations

import re
import typing as T
from pathlib import Path

import polars as pl
from pydantic import BaseModel, ConfigDict, Field

#: Name of the source row number column added in front of every Raw Table.
ROW_NO_COLUMN = "_row_no"
#: Most source columns; SQLite tables hold 2000 with the row number.
MAX_COLUMNS = 1999
#: Longest cell value shown to an agent, in characters.
MAX_SHOWN_CHARS = 300

#: A supported source file format.
FileFormat = T.Literal["csv", "tsv", "excel"]

_SUFFIX_TO_FORMAT: dict[str, FileFormat] = {
    ".csv": "csv",
    ".tsv": "tsv",
    ".tab": "tsv",
    ".xlsx": "excel",
    ".xlsm": "excel",
    ".xls": "excel",
}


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
    # fmt: on

    @property
    def n_rows(self) -> int:
        """
        Number of data rows, excluding the header.
        """
        return self.df.height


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


def _read_grid(path: Path, file_format: FileFormat) -> pl.DataFrame:
    """
    Read every row, header included, as strings with positional column names.
    """
    if file_format == "excel":
        grid = pl.read_excel(
            path,
            has_header=False,
            infer_schema_length=0,
            drop_empty_rows=False,
            drop_empty_cols=False,
        )
        return grid.cast(pl.String)
    if file_format == "tsv":
        separator = "\t"
        quote_char = None
    else:
        separator = ","
        quote_char = '"'
    return pl.read_csv(
        path,
        has_header=False,
        separator=separator,
        quote_char=quote_char,
        infer_schema=False,
        empty_string_is_null=False,
        raise_if_empty=False,
    )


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


def _clean_header(raw_names: list[str | None]) -> tuple[list[str], dict[str, str]]:
    """
    Strip each header name, name blank headers by position, and suffix repeated
    names with ``__2``, ``__3``. The row number column name counts as taken.

    Names that differ only in letter case count as repeated, because the SQL
    workspace cannot hold both.
    """
    names: list[str] = []
    renamed: dict[str, str] = {}
    taken = {ROW_NO_COLUMN.lower()}
    for index, raw_name in enumerate(raw_names, start=1):
        base = (raw_name or "").replace("\x00", "").strip()
        if base == "":
            base = f"column_{index}"
        name = base
        counter = 1
        while name.lower() in taken:
            counter += 1
            name = f"{base}__{counter}"
        if name != base:
            renamed[name] = base
        taken.add(name.lower())
        names.append(name)
    return names, renamed


def read_table(
    path: str | Path,
    file_format: FileFormat | None = None,
) -> RawTable:
    """
    Read a CSV, TSV, or Excel file (first sheet) into a :class:`RawTable`.

    :param file_format: inferred from the suffix when None.
    :raises ValueError: if the format is unknown or the file has no header row.
    """
    path = Path(path)
    if file_format is None:
        file_format = detect_file_format(path)
    grid = _read_grid(path, file_format)
    if grid.height == 0:
        raise ValueError(f"{path.name!r} is empty; the first row must be the header")
    if grid.width > MAX_COLUMNS:
        raise ValueError(
            f"{path.name!r} has {grid.width} columns; at most {MAX_COLUMNS} are supported"
        )
    header = grid.row(0)
    columns, renamed = _clean_header(list(header))
    body = grid.slice(1)
    body.columns = columns
    df = body.with_row_index(ROW_NO_COLUMN, offset=1).with_columns(
        pl.col(ROW_NO_COLUMN).cast(pl.Int64)
    )
    return RawTable(
        source_path=str(path),
        df=df,
        columns=columns,
        renamed_columns=renamed,
    )
