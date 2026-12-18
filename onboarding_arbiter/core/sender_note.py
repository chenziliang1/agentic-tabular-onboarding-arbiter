"""
Sender note: what the people who sent a file need to know to correct it, in
words that need no knowledge of this project. It says which fields are missing
and how they are written, which values cannot be used and in which rows, and
asks what only they can answer.

It is a draft for a person to read before it goes out. It holds values of the
file, but nothing of how the agents worked; an agent's words appear only where
it said what to do about values that mean something else.

Entry point: :func:`render_sender_note`.
"""

from __future__ import annotations

import typing as T
from pathlib import Path

from pydantic import BaseModel, Field

from .executor import Finding, OnboardingResult
from .field_spec import FieldSpec
from .mapping_plan import MappingIssue
from .templating import TEMPLATES_DIR, render_template

#: The template shipped with the framework.
SENDER_NOTE_TEMPLATE_PATH = TEMPLATES_DIR / "sender_note.md.jinja"
#: Row numbers named in the note; the rejected rows have a file of their own.
MAX_SENDER_ROW_NOS = 20
#: Examples of a field shown in the note.
MAX_SENDER_EXAMPLES = 3

#: Why a row or a value was not taken, in plain words.
REASON_WORDS = {
    "parse_failure": "the value cannot be read",
    "null_value": "the value is missing",
    "duplicate_value": "the value is repeated, but must be unique",
}
#: What is wrong with a column when only an agent said so, whose own words may
#: need knowledge of this project.
DOUBT_WORDS = {
    "bad_values": "many of its values do not seem to fit",
    "unclear_values": "its values may be in another unit or currency than we need, or mean something else",
    "duplicate_identifier": REASON_WORDS["duplicate_value"],
}


class NoteField(BaseModel):
    """
    What a sender has to know about one field.
    """

    # fmt: off
    label: str = Field()  #: Its display name.
    description: str = Field(default="")  #: What it means.
    required: bool = Field(default=True)  #: Whether a file must have it.
    how: str = Field(default="")  #: How its values are written, in plain words.
    examples: list[str] = Field(default_factory=list)  #: Values as a file may write them.
    # fmt: on


class NoteItem(BaseModel):
    """
    One point of the note.
    """

    # fmt: off
    field: NoteField | None = Field(default=None)  #: The field concerned; None when there are several.
    columns: list[str] = Field(default_factory=list)  #: Source columns concerned.
    problem: str = Field(default="")  #: What is wrong, one sentence without its full stop.
    advice: str = Field(default="")  #: What to do, when the field's own text does not say it.
    n_rows: int = Field(default=0)  #: How many rows are concerned.
    row_nos: list[int] = Field(default_factory=list)  #: The first of them.
    examples: list[str] = Field(default_factory=list)  #: Values that are wrong.
    # fmt: on


class SenderNote(BaseModel):
    """
    The points of a note, by what the sender has to do about them.
    """

    # fmt: off
    missing: list[NoteItem] = Field(default_factory=list)  #: Required fields without a column, or with an empty one.
    questions: list[NoteItem] = Field(default_factory=list)  #: Fields that more than one column could hold, and the other way round.
    values: list[NoteItem] = Field(default_factory=list)  #: Columns whose values cannot be used as they are.
    rows: list[NoteItem] = Field(default_factory=list)  #: Single rows that were not loaded, or values left out.
    kept: list[NoteItem] = Field(default_factory=list)  #: Values that were loaded although something is wrong with them.
    # fmt: on


def _field_of(
    specs: dict[str, FieldSpec], name: str | None, how_to_write: dict[str, str]
) -> NoteField | None:
    if name is None:
        return None
    if name not in specs:
        return NoteField(label=name)
    spec = specs[name]
    return NoteField(
        label=spec.display_name,
        description=spec.description,
        required=spec.required,
        how=how_to_write.get(name) or spec.parser.in_words(),
        examples=list(spec.examples[:MAX_SENDER_EXAMPLES]),
    )


def _add_issue(note: SenderNote, issue: MappingIssue, field: NoteField | None) -> None:
    problem = issue.sender_text.rstrip(".")
    item = NoteItem(field=field, columns=issue.candidates, problem=problem)
    evidence = issue.evidence
    if issue.kind == "no_candidate":
        if not problem:
            item.columns = []  # at most one that an agent looked at in vain
        note.missing.append(item)
    elif issue.kind == "ambiguous" or (
        # One column has the name and another the values.
        issue.kind == "bad_values" and len(issue.candidates) > 1
    ):
        note.questions.append(item)
    elif issue.kind == "duplicate_identifier" and evidence is not None:
        repeated = evidence.duplicate_values
        item.problem = REASON_WORDS["duplicate_value"]
        rows = sorted(row_no for rows in repeated.values() for row_no in rows)
        item.n_rows, item.row_nos = len(rows), rows[:MAX_SENDER_ROW_NOS]
        item.examples = list(repeated)[:MAX_SENDER_EXAMPLES]
        note.values.append(item)
    elif issue.kind == "bad_values" and evidence is not None and evidence.failed_rows:
        if problem:
            note.values.append(item)
            item = item.model_copy()
        item.problem = REASON_WORDS["parse_failure"]
        item.n_rows = len(evidence.failed_rows)
        item.row_nos = evidence.failed_rows[:MAX_SENDER_ROW_NOS]
        item.examples = [
            value
            for column in evidence.columns
            if column.column in issue.candidates
            for value in column.failed_examples
        ]
        note.values.append(item)
    elif problem:
        note.values.append(item)
    elif issue.kind in DOUBT_WORDS:
        item.problem = DOUBT_WORDS[issue.kind]
        item.advice = issue.suggestion
        note.values.append(item)


def _add_finding(note: SenderNote, finding: Finding, field: NoteField | None) -> None:
    if finding.kind not in REASON_WORDS or finding.field_name is None:
        return
    # Nothing is left of a value that cannot be read, even when its row was loaded.
    kept = finding.severity == "warning" and not finding.rows_quarantined
    kept = kept and finding.kind != "parse_failure"
    (note.kept if kept else note.rows).append(
        NoteItem(
            field=field,
            columns=[finding.source_column] if finding.source_column else [],
            problem=REASON_WORDS[finding.kind],
            n_rows=finding.affected_count,
            row_nos=finding.row_nos,
            examples=[value for value in finding.examples if value.strip()],
        )
    )


def make_sender_note(result: OnboardingResult) -> SenderNote:
    """
    What the sender of a file has to know, from the result of its run. Points
    that only concern the agents are left out.
    """
    specs = {spec.field_name: spec for spec in result.fields}
    note = SenderNote()
    explained = {
        (issue.field_name, issue.kind)
        for issue in result.plan.issues
        if issue.sender_text
    }
    for issue in result.plan.issues:
        # What an agent doubts and code explains is one point, not two.
        if issue.sender_text or (issue.field_name, issue.kind) not in explained:
            # Where the column is in question, so is the unit its header names.
            how = result.how_to_write if len(issue.candidates) < 2 else {}
            field = _field_of(specs, issue.field_name, how)
            _add_issue(note, issue, field)
    for finding in result.findings:
        field = _field_of(specs, finding.field_name, result.how_to_write)
        _add_finding(note, finding, field)
    if result.status == "rejected":
        # Nothing was loaded, so nothing found: what a person decided to load
        # all the same would be set aside when the file comes again.
        for issue in result.plan.settled:
            mapping = result.plan.get_mapping(issue.field_name or "")
            if (
                issue.kind in ("bad_values", "duplicate_identifier")
                and mapping is not None
                and issue.candidates == [mapping.source_column]
            ):
                _add_issue(
                    note, issue, _field_of(specs, issue.field_name, result.how_to_write)
                )
    return note


def render_sender_note(
    result: OnboardingResult,
    *,
    filters: dict[str, T.Callable[..., T.Any]],
    rejected_name: str | None = None,
    rejected_why_csv: str | None = None,
    template_path: str | Path | None = None,
) -> str | None:
    """
    The note as Markdown, or None when there is nothing for the sender to do.

    :param filters: those of the report; text from the file goes through them.
    :param rejected_name: name of the file with the rejected rows, if there is one.
    :param rejected_why_csv: why that file is a CSV file and not an Excel
        workbook, in words for the sender; None when it is a workbook.
    :param template_path: defaults to :data:`SENDER_NOTE_TEMPLATE_PATH`.
    """
    note = make_sender_note(result)
    points = [*note.missing, *note.questions, *note.values, *note.rows, *note.kept]
    if not (points or result.status == "failed"):
        return None
    loaded = 0 if result.typed_df is None else result.typed_df.height
    rejected = 0 if result.quarantine_df is None else result.quarantine_df.height
    return render_template(
        template_path or SENDER_NOTE_TEMPLATE_PATH,
        filters=filters,
        source_name=Path(result.source_path).name,
        status=result.status,
        note=note,
        columns_in_words=result.columns_in_words,
        # One about a field is a point of its own below.
        errors=[
            f.message
            for f in result.findings
            if f.severity == "error" and f.field_name is None
        ],
        n_loaded=loaded,
        n_rejected=rejected,
        rejected_name=rejected_name,
        rejected_why_csv=rejected_why_csv,
        # Those that go back as shares: under a % read by a field, as percentages.
        number_columns=[
            column
            for column in [*result.number_columns, *result.number_cells_among_text]
            if not any(
                text.endswith("%")
                for text in result.text_for_cells.get(column, {}).values()
            )
        ],
    )


def words_for_reasons(reasons: str, labels: dict[str, str]) -> str:
    """
    The reason of a rejected row for its sender: ``weight: parse_failure``
    becomes ``Weight: the value cannot be read``.

    :param labels: display name by field name.
    """
    parts = []
    for reason in reasons.split("; "):
        name, _, kind = reason.partition(": ")
        parts.append(f"{labels.get(name, name)}: {REASON_WORDS.get(kind, kind)}")
    return "; ".join(parts)
