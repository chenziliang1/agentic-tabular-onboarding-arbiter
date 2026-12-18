"""
Onboarding report: render an :class:`~.executor.OnboardingResult` as a
Markdown report from a Jinja2 template, and write it, with the Normalized Table
as a TSV file, to parameterized paths.

Nothing in the onboarding flow depends on this module; call it when a human
should read the result.

Entry point: :func:`write_report` (or :func:`render_report` for the text
only), with paths from :func:`make_report_paths`.
"""

from __future__ import annotations

import csv
import datetime
import math
import re
import typing as T
from pathlib import Path

import polars as pl
import xlsxwriter
from pydantic import BaseModel, Field

from .executor import REASON_COLUMN, OnboardingResult
from .read_table import ROW_NO_COLUMN, clip_value
from .sender_note import render_sender_note, words_for_reasons
from .templating import TEMPLATES_DIR, render_template

#: The report template shipped with the framework.
DEFAULT_TEMPLATE_PATH = TEMPLATES_DIR / "onboarding_report.md.jinja"
#: Rows shown from the start, the middle, and the end of a long table.
DEFAULT_ROWS_PER_SEGMENT = 10
#: Raw sample values shown per column profile.
DEFAULT_PROFILE_SAMPLES = 5
#: Default report file name; ``{stem}`` is the source file stem, ``{slug}`` the run slug.
DEFAULT_REPORT_NAME = "{stem}-{slug}.report.md"
#: Default Normalized Table file name, with the same placeholders.
DEFAULT_NORMALIZED_NAME = "{stem}-{slug}.tsv"
#: Default file names for the sender: the note, and the rejected rows.
DEFAULT_SENDER_NOTE_NAME = "{stem}-{slug}.for-sender.md"
DEFAULT_REJECTED_NAME = "{stem}-{slug}.rejected.xlsx"
#: Characters an Excel cell can hold, and rows below the header a sheet can.
EXCEL_MAX_CHARS = 32767
EXCEL_MAX_ROWS = 1_048_575
#: Characters an Excel file cannot keep.
_NOT_IN_EXCEL = re.compile("[\ufffe\uffff\ud800-\udfff]")
#: Prefix of :func:`default_slug`; generated files can be git-ignored by it.
SLUG_PREFIX = "onboarded"


class TableSample(BaseModel):
    """
    Rows of a result table to show in a report: the whole table when it is
    short, otherwise one segment each from the start, the middle, and the end.
    """

    # fmt: off
    header: list[str] = Field()  #: Column names.
    segments: list[list[list[T.Any]]] = Field()  #: One or three lists of rows, in table order.
    total_rows: int = Field()  #: Rows in the whole table.
    # fmt: on

    @property
    def shown_rows(self) -> int:
        """
        Rows across all segments.
        """
        return sum(len(segment) for segment in self.segments)


class ReportPaths(BaseModel):
    """
    Where a report run writes its files.
    """

    # fmt: off
    report: Path = Field()  #: The Markdown report.
    normalized: Path = Field()  #: The Normalized Table, written only for success or partial.
    sender_note: Path | None = Field(default=None)  #: What the sender has to correct, written when there is something; None for never.
    rejected: Path | None = Field(default=None)  #: Every rejected row with its reasons, written when there are any; None for never.
    # fmt: on


def sample_table(
    df: pl.DataFrame, rows_per_segment: int = DEFAULT_ROWS_PER_SEGMENT
) -> TableSample:
    """
    Sample a table for display: all rows when there are at most three segments'
    worth, otherwise the first, middle, and last ``rows_per_segment`` rows.
    """
    if df.height <= 3 * rows_per_segment:
        parts = [df]
    else:
        middle_start = (df.height - rows_per_segment) // 2
        parts = [
            df.head(rows_per_segment),
            df.slice(middle_start, rows_per_segment),
            df.tail(rows_per_segment),
        ]
    segments = [[list(row) for row in part.iter_rows()] for part in parts]
    return TableSample(header=df.columns, segments=segments, total_rows=df.height)


def default_slug(now: datetime.datetime | None = None) -> str:
    """
    ``onboarded-<UTC timestamp>``, unique per second.
    """
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    return f"{SLUG_PREFIX}-{now.strftime('%Y%m%d-%H%M%S')}"


def make_report_paths(
    source_path: str | Path | OnboardingResult,
    slug: str | None = None,
    output_dir: str | Path | None = None,
    report_name: str = DEFAULT_REPORT_NAME,
    normalized_name: str = DEFAULT_NORMALIZED_NAME,
    sender_note_name: str = DEFAULT_SENDER_NOTE_NAME,
    rejected_name: str = DEFAULT_REJECTED_NAME,
) -> ReportPaths:
    """
    Output paths for one run. Names are format strings with ``{stem}`` (the
    source file name without suffix, or the whole name of a table in memory) and
    ``{slug}``.

    :param source_path: the source file, or the result of the run.
    :param slug: defaults to :func:`default_slug`, with a number behind it when
        a run in the same second has written its report already.
    :param output_dir: defaults to the folder of the source file. Needed for
        the result of a table in memory, which has no folder.
    :raises ValueError: if a table in memory has no output_dir.
    """
    whole_name = False
    if isinstance(source_path, OnboardingResult):
        whole_name = source_path.in_memory
        if source_path.in_memory and output_dir is None:
            raise ValueError(
                f"{source_path.source_path!r} was a table in memory, which has no "
                "folder: name the output_dir"
            )
        source_path = source_path.source_path
    source_path = Path(source_path)
    if output_dir is None:
        output_dir = source_path.parent
    output_dir = Path(output_dir)
    stem = source_path.name if whole_name else source_path.stem
    values = {"stem": stem, "slug": slug or default_slug()}
    if slug is None:
        first, number = values["slug"], 1
        while (output_dir / report_name.format(**values)).exists():
            number += 1
            values["slug"] = f"{first}-{number}"
    return ReportPaths(
        report=output_dir / report_name.format(**values),
        normalized=output_dir / normalized_name.format(**values),
        sender_note=output_dir / sender_note_name.format(**values),
        rejected=output_dir / rejected_name.format(**values),
    )


def _flat(value: T.Any) -> str:
    return " ".join(str(value).split())


def _escape(text: str) -> str:
    text = re.sub(r"([\\`*\[\]~])", r"\\\1", text)

    def underscores(run: re.Match[str]) -> str:
        before, after = text[: run.start()][-1:], text[run.end() :][:1]
        # Inside a word they format nothing; leave names readable.
        return run[0] if before.isalnum() and after.isalnum() else r"\_" * len(run[0])

    text = re.sub("_+", underscores, text)
    for character, entity in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;")):
        text = text.replace(character, entity)
    return text.replace("|", "&#124;")


def markdown_plain(value: T.Any) -> str:
    """
    Text shown exactly as it is: nothing in it formats, adds a table column, or
    hides what follows. For anything that comes from the file.
    """
    return _escape(_flat("" if value is None else value))


def markdown_prose(value: T.Any) -> str:
    """
    A message or a rationale, on one line: code spans keep working, the rest is
    plain text. Agents and code both quote cell values in their messages.
    """
    text = _flat("" if value is None else value)
    parts = []
    end = 0
    for span in re.finditer(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", text):
        parts += [_escape(text[end : span.start()]), span[0]]
        end = span.end()
    text = "".join([*parts, _escape(text[end:])])
    # At the start of a line these would begin a heading, a list, or a rule.
    return re.sub(r"^(\d*)([.)#+=-])", r"\1\\\2", text)


def markdown_code(value: T.Any) -> str:
    """
    A name as a code span, with a fence longer than any backticks inside.
    """
    text = _flat(value)
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") or not text else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def markdown_cell(value: T.Any) -> str:
    """
    A data value in a table: None as *null*, an empty string as *empty*, long
    text cut.
    """
    if value is None:
        return "*null*"
    if str(value) == "":
        return "*empty*"
    return markdown_plain(clip_value(value))


def markdown_text(value: T.Any) -> str:
    """
    A table cell that already holds Markdown: None as an empty cell, pipes
    escaped, line breaks flattened.
    """
    if value is None:
        return ""
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _percent(value: float) -> str:
    return f"{value * 100:.0f}%"


def _two_decimals(value: float) -> str:
    return f"{value:.2f}"


def _capitalize_first(text: str) -> str:
    return text[:1].upper() + text[1:]


_FILTERS: dict[str, T.Callable[..., T.Any]] = {
    "cell": markdown_cell,
    "text": markdown_text,
    "plain": markdown_plain,
    "prose": markdown_prose,
    "code": markdown_code,
    "num": _two_decimals,
    "pct": _percent,
    "capitalize_first": _capitalize_first,
}


def render_report(
    result: OnboardingResult,
    *,
    template_path: str | Path | None = None,
    rows_per_segment: int = DEFAULT_ROWS_PER_SEGMENT,
    profile_samples: int = DEFAULT_PROFILE_SAMPLES,
) -> str:
    """
    Render the Markdown report of one run.

    :param template_path: a Jinja2 template; defaults to :data:`DEFAULT_TEMPLATE_PATH`.
        It receives ``source_name``, ``source_path``, ``model_id`` (None
        without an agent run), ``result``, ``context``, ``mapped``,
        ``normalized``, ``quarantine``, and ``profile_samples``, and the
        filters ``cell``, ``text``, ``plain``, ``prose``, ``code``,
        ``num``, and ``pct``.
    :param rows_per_segment: rows per segment of a sampled result table.
    :param profile_samples: raw sample values shown per source column.
    """
    if template_path is None:
        template_path = DEFAULT_TEMPLATE_PATH
    mapped = None
    if result.mapped_df is not None:
        mapped = sample_table(result.mapped_df, rows_per_segment)
    normalized = None
    if result.normalized_df is not None:
        normalized = sample_table(result.normalized_df, rows_per_segment)
    quarantine = None
    if result.quarantine_df is not None and result.quarantine_df.height:
        quarantine = sample_table(result.quarantine_df, rows_per_segment)
    source_path = Path(result.source_path)
    shown_path = f"{source_path} (in memory)" if result.in_memory else str(source_path)
    model_id = None
    if result.agent_run is not None:
        model_id = result.agent_run.model_id
    return render_template(
        template_path,
        filters=_FILTERS,
        source_name=source_path.name,
        source_path=shown_path,
        model_id=model_id,
        result=result,
        context=result.context,
        mapped=mapped,
        normalized=normalized,
        quarantine=quarantine,
        profile_samples=profile_samples,
    )


def _write_rejected(result: OnboardingResult, path: Path) -> tuple[Path, str | None]:
    """
    The rejected rows under the headers they came with, which may repeat. As an
    Excel workbook of text cells: the people who correct it are likely to open
    it in Excel, which would read 000123 in a CSV file as the number 123 and
    turn 1-2 into a date. Cells may hold quotes and line breaks, and one that
    begins with = stays text, not a formula. Columns of number cells in an
    Excel source stay number cells, not formatted as text, so that a cell of
    12.5% is not read as 0.125 percent when the file is loaded again; so do
    the number cells of a column that also holds text. Typed
    numbers of Parquet, JSON or a DataFrame are text cells, as written in the
    Raw Table: a % in the header means for them what it meant at first.

    When Excel cannot hold the rows as they are (too many, a cell too long, or
    a character it cannot keep), all of them go to a CSV file next to it
    instead, so that they stay together in one file.

    :returns: the path written, and why it is a CSV file; None for Excel.
    """
    rows = result.quarantine_df
    labels = {spec.field_name: spec.display_name for spec in result.fields}
    reason_at = rows.columns.index(REASON_COLUMN)
    headers = [result.original_headers.get(column, column) for column in rows.columns]
    taken = {
        header.lower()
        for column, header in zip(rows.columns, headers, strict=True)
        if column not in (ROW_NO_COLUMN, REASON_COLUMN)
    }
    ours = {}
    for column, name in ((ROW_NO_COLUMN, "Row"), (REASON_COLUMN, "Reason")):
        while name.lower() in taken:
            name = f"_{name}"  # a column of the file has the name already
        ours[column] = name
    header = [
        ours.get(column, title)
        for column, title in zip(rows.columns, headers, strict=True)
    ]
    cells = [
        ["" if cell is None else str(cell) for cell in row] for row in rows.iter_rows()
    ]
    for row in cells:
        row[reason_at] = words_for_reasons(row[reason_at], labels)
    numbers = {
        index
        for index, column in enumerate(rows.columns)
        if column in result.number_columns
    }
    # Number cells among text stay number cells too, one by one: under a % in
    # the header, a cell of 10% holds 0.1, and the text 0.1 means 0.1%.
    among_text = {
        index: set(result.number_cells_among_text[column])
        for index, column in enumerate(rows.columns)
        if column in result.number_cells_among_text
    }
    row_nos = rows[ROW_NO_COLUMN].to_list()

    def number_cell(index: int, row_no: int) -> bool:
        return index in numbers or row_no in among_text.get(index, ())

    why = _why_not_excel(rows.height, cells)
    if why is not None:
        path = rejected_csv_path(path)
        # A CSV file has no number cells: under a % in the header, a cell of
        # 12.5% goes as 12.5%, not as 0.125, which would read as 0.125%; read
        # with a decimal comma, 1.234 goes as 1,2340.
        texts = {
            index: result.text_for_cells[column]
            for index, column in enumerate(rows.columns)
            if column in result.text_for_cells
        }
        for row, row_no in zip(cells, row_nos, strict=True):
            for index, text in texts.items():
                if number_cell(index, row_no):
                    row[index] = text.get(row[index], row[index])
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(header)
            writer.writerows(cells)
        return path, why
    book = xlsxwriter.Workbook(str(path), {"strings_to_numbers": False})
    sheet = book.add_worksheet("Rows not loaded")
    text = book.add_format({"num_format": "@"})
    bold = book.add_format({"num_format": "@", "bold": True})
    sheet.set_column(0, len(header) - 1, 16, text)
    for index in numbers:
        # A value typed in later stays a number, such as 25% in a percent column.
        sheet.set_column(index, index, 16)
    for index, title in enumerate(header):
        sheet.write_string(0, index, title, bold)
    for row_index, (row, row_no) in enumerate(zip(cells, row_nos, strict=True), 1):
        for index, cell in enumerate(row):
            number = _number(cell) if number_cell(index, row_no) else None
            if number is not None:
                sheet.write_number(row_index, index, number)
            elif cell:
                sheet.write_string(row_index, index, cell, text)
    sheet.freeze_panes(1, 0)
    sheet.ignore_errors({"number_stored_as_text": f"A1:XFD{rows.height + 1}"})
    book.close()
    return path, None


def rejected_csv_path(path: Path) -> Path:
    """
    Where the rejected rows go when Excel cannot hold them: the name with
    ``.csv`` in place of ``.xlsx``, or behind it.
    """
    return path.with_name(path.name.removesuffix(".xlsx") + ".csv")


def _why_not_excel(n_rows: int, cells: list[list[str]]) -> str | None:
    """Why Excel cannot hold the rows, in words for the sender; None if it can."""
    if n_rows > EXCEL_MAX_ROWS:
        return f"there are more rows than the {EXCEL_MAX_ROWS:,} Excel can hold"
    for row in cells:
        for cell in row:
            if len(cell) > EXCEL_MAX_CHARS:
                return (
                    f"a cell holds more than the {EXCEL_MAX_CHARS:,} characters "
                    "an Excel cell can"
                )
            if _NOT_IN_EXCEL.search(cell):
                return "a cell holds a character that Excel cannot keep"
    return None


def _check_paths(result: OnboardingResult, paths: ReportPaths) -> None:
    """
    :raises ValueError: if a file to write is the source file or another one.
    """
    written = [paths.report, paths.normalized, paths.sender_note, paths.rejected]
    if paths.rejected is not None:
        written.append(rejected_csv_path(paths.rejected))
    seen: dict[Path, str] = {}
    if not result.in_memory:  # a name, not a file
        seen[Path(result.source_path).resolve()] = "the source file"
    for path in written:
        if path is None:
            continue
        if path.resolve() in seen:
            raise ValueError(
                f"{path.name!r} would be written over {seen[path.resolve()]}; "
                "give the files of the report other names"
            )
        seen[path.resolve()] = repr(path.name)


def _number(cell: str) -> float | None:
    try:
        number = float(cell)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def write_report(
    result: OnboardingResult,
    paths: ReportPaths,
    *,
    template_path: str | Path | None = None,
    rows_per_segment: int = DEFAULT_ROWS_PER_SEGMENT,
    profile_samples: int = DEFAULT_PROFILE_SAMPLES,
) -> list[Path]:
    """
    Write the report, and the Normalized Table as TSV when the run produced it
    (empty cells for nulls). For the sender of the file, write what has to be
    corrected, and the rejected rows in full. Parameters as in
    :func:`render_report`.

    :returns: the paths written, the report first.
    """
    report = render_report(
        result,
        template_path=template_path,
        rows_per_segment=rows_per_segment,
        profile_samples=profile_samples,
    )
    _check_paths(result, paths)
    paths.report.parent.mkdir(parents=True, exist_ok=True)
    paths.report.write_text(report, encoding="utf-8")
    written = [paths.report]
    if result.normalized_df is not None:
        result.normalized_df.write_csv(paths.normalized, separator="\t", null_value="")
        written.append(paths.normalized)
    rejected, why_csv = None, None
    if paths.rejected is not None and result.quarantine_df is not None:
        if result.quarantine_df.height:
            rejected, why_csv = _write_rejected(result, paths.rejected)
            written.append(rejected)
    if paths.sender_note is not None:
        told = result
        if why_csv is not None and result.how_to_write_in_csv:
            # The number cells are text in the CSV file.
            told = result.model_copy(
                update={
                    "how_to_write": {
                        **result.how_to_write,
                        **result.how_to_write_in_csv,
                    }
                }
            )
        note = render_sender_note(
            told,
            filters=_FILTERS,
            rejected_name=None if rejected is None else rejected.name,
            rejected_why_csv=why_csv,
        )
        if note is not None:
            paths.sender_note.write_text(note, encoding="utf-8")
            written.append(paths.sender_note)
    return written
