"""
Executor: turn a Raw Table and a resolved Mapping Plan into the three result
tables (Mapped, Normalized, Typed), a quarantine table, and findings. No LLM is
involved; the same inputs always give the same outputs.

Entry point: :func:`execute`, which returns an :class:`OnboardingResult`.
"""

from __future__ import annotations

import enum
import typing as T
from pathlib import Path

import polars as pl
from pydantic import BaseModel, ConfigDict, Field

from .candidates import ColumnReading, MappingContext
from .field_spec import FieldSpec, Policy, iter_field_specs
from .mapping_plan import AgentRun, FieldRuling, MappingPlan
from .notation import spec_for_column
from .parsers import BaseParser, ParseResult
from .read_table import REASON_COLUMN, ROW_NO_COLUMN, RawTable
from .reading import reading_in_words, with_readings

#: Row numbers kept in one finding.
MAX_FINDING_ROW_NOS = 20
#: Raw value examples kept in one finding.
MAX_FINDING_EXAMPLES = 5
#: Severity of a finding.
Severity = T.Literal["error", "warning", "info"]
#: Category of a finding.
FindingKind = T.Literal[
    "parse_failure", "null_value", "duplicate_value", "duplicate_column_name", "other"
]
#: Final status of an onboarding run.
#: rejected: a person confirmed that a required field is missing.
Status = T.Literal["success", "partial", "needs_review", "rejected", "failed"]

_SEVERITY: dict[Policy, Severity] = {
    Policy.ERROR: "error",
    Policy.DROP_ROW: "warning",
    Policy.KEEP_FIRST: "warning",
    Policy.WARN: "warning",
    Policy.SET_NULL: "info",
}


class Finding(BaseModel):
    """
    One problem found in the data, aggregated by field and kind.
    """

    # fmt: off
    severity: Severity = Field()  #: error fails the run; warning makes it partial; info is only reported.
    kind: FindingKind = Field()  #: Category of the problem.
    field_name: str | None = Field(default=None)  #: The target field, if any.
    source_column: str | None = Field(default=None)  #: The source column, if any.
    row_nos: list[int] = Field(default_factory=list)  #: Affected source row numbers, at most twenty.
    affected_count: int = Field(default=0)  #: Number of affected rows, or cells.
    examples: list[str] = Field(default_factory=list)  #: Up to five distinct raw values.
    action_taken: str = Field(default="")  #: What was done, such as "rows quarantined".
    rows_quarantined: bool = Field(default=False)  #: True when the affected rows were moved to quarantine.
    message: str = Field(default="")  #: Human-readable explanation.
    # fmt: on


class OnboardingResult(BaseModel):
    """
    The final output of one onboarding run. The three result tables exist only
    when the status is success or partial, the quarantine table also when it is
    failed because no row was left. Reports call quarantined rows "set aside".
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # fmt: off
    status: Status = Field()  #: See the output contract.
    source_path: str = Field()  #: Path of the source file; for a table in memory, its name.
    in_memory: bool = Field(default=False)  #: Whether the table was handed over in memory, not read from a file; set by onboard.
    read_options: dict[str, str] = Field(default_factory=dict)  #: How it was read: file_format, and sheet, encoding, and separator as far as given to onboard.
    source_sha256: str = Field(default="")  #: What the source file held when it was read, or the table in memory; set by onboard.
    settings: dict[str, T.Any] = Field(default_factory=dict)  #: The ranking and validation settings as JSON, set by onboard.
    fields: list[FieldSpec] = Field(default_factory=list)  #: The fields of the target schema, set by onboard.
    columns_in_words: dict[str, str] = Field(default_factory=dict)  #: How to point out a column to the people who made the file, for each one with a repeated or empty header; set by onboard.
    original_headers: dict[str, str] = Field(default_factory=dict)  #: The header in the file of each column that was given another name, set by onboard.
    number_columns: list[str] = Field(default_factory=list)  #: Columns of an Excel file with number cells only, set by onboard; empty for other formats, whose typed numbers go back to the sender as text.
    text_for_cells: dict[str, dict[str, str]] = Field(default_factory=dict)  #: By column of an Excel file, number cells of the rows not loaded as they are written in a CSV file, which has none: 12.5% for 0.125 under a % read by a field, 1,2340 for 1.234 read with a decimal comma. Set by onboard.
    number_cells_among_text: dict[str, list[int]] = Field(default_factory=dict)  #: The rows (``_row_no``) of the number cells of Excel columns that also hold text, set by onboard: they go back as number cells too.
    how_to_write_in_csv: dict[str, str] = Field(default_factory=dict)  #: By field, how to write its values where they differ when the rows not loaded go to a CSV file, which has no number cells; set by onboard.
    how_to_write: dict[str, str] = Field(default_factory=dict)  #: By field, how to write its values in the column it comes from, which may name a unit in its header; set by onboard.
    value_readings: dict[str, ColumnReading] = Field(default_factory=dict)  #: By field with a column, how the values of the column were read: as written, or converted and how; set by onboard.
    plan: MappingPlan = Field()  #: The validated plan, with evidence on its issues.
    proposed_plan: MappingPlan | None = Field(default=None)  #: The plan as the last agent answered it, before the gate and plan validation; set by onboard.
    mapped_df: pl.DataFrame | None = Field(default=None)  #: Accepted rows, target fields, raw strings.
    normalized_df: pl.DataFrame | None = Field(default=None)  #: Accepted rows, target fields, canonical strings.
    typed_df: pl.DataFrame | None = Field(default=None)  #: Accepted rows, target fields, typed values.
    quarantine_df: pl.DataFrame | None = Field(default=None)  #: Rejected rows: the row number, all raw source columns, and the reason in REASON_COLUMN.
    findings: list[Finding] = Field(default_factory=list)  #: Problems found while executing.
    context: MappingContext | None = Field(default=None)  #: The Mapping Context the agent saw, set by onboard.
    agent_run: AgentRun | None = Field(default=None)  #: Tokens, turns, and tool use of the agents, set by onboard.
    rulings: list[FieldRuling] = Field(default_factory=list)  #: The gate's ruling per field, set by onboard after an arbiter decided.
    run_dir: Path | None = Field(default=None)  #: Folder with every agent's files, set by onboard after an arbiter decided.
    # fmt: on


def renamed_column_findings(raw_table: RawTable) -> list[Finding]:
    """
    One info finding per source column renamed because its header repeated.
    """
    findings = []
    for new_name, original in raw_table.renamed_columns.items():
        findings.append(
            Finding(
                severity="info",
                kind="duplicate_column_name",
                source_column=new_name,
                action_taken=f"renamed to {new_name!r}",
                message=f"header {original!r} appears more than once",
            )
        )
    return findings


class _Run:
    """
    The mutable state of one execution.
    """

    def __init__(
        self, field_def_enum: type[enum.Enum], raw_table: RawTable, plan: MappingPlan
    ):
        self.raw_table = raw_table
        self.plan = plan
        self.specs = with_readings(iter_field_specs(field_def_enum), plan)
        self.row_nos: list[int] = raw_table.df[ROW_NO_COLUMN].to_list()
        self.quarantine: dict[int, list[str]] = {}  # row index -> reasons
        self.header_units: list[
            tuple[FieldSpec, str, FieldSpec, list[int], list[str | None]]
        ] = []
        self.findings: list[Finding] = renamed_column_findings(raw_table)
        self.failed = False
        self.raw: dict[str, list[str | None]] = {}
        self.results: dict[str, list[ParseResult]] = {}
        self.typed: dict[str, list[T.Any]] = {}
        #: By field, the parser its column was read with.
        self.read_with: dict[str, BaseParser] = {}
        for spec in self.specs:
            mapping = plan.get_mapping(spec.field_name)
            if mapping is None or mapping.source_column is None:
                continue
            raw_values = raw_table.df[mapping.source_column].to_list()
            own = spec_for_column(spec, raw_table, mapping.source_column)
            self.read_with[spec.field_name] = own.parser
            results = [own.parser.parse(raw) for raw in raw_values]
            self.note_header_unit(spec, own, mapping.source_column, raw_values)
            if mapping.reading:
                self.findings.append(
                    Finding(
                        severity="info",
                        kind="other",
                        field_name=spec.field_name,
                        source_column=mapping.source_column,
                        action_taken=f"read as {reading_in_words(mapping.reading)}, as a person said",
                        message="a person chose how the column is written",
                    )
                )
            self.raw[spec.field_name] = raw_values
            self.results[spec.field_name] = results
            self.typed[spec.field_name] = [result.value for result in results]

    def note_header_unit(
        self,
        spec: FieldSpec,
        own: FieldSpec,
        column: str,
        raw_values: list[str | None],
    ) -> None:
        """
        Say so when the header's unit changes what the numbers below it mean.
        """
        unit = getattr(own.parser, "default_unit", None)
        if own is spec or unit == getattr(spec.parser, "default_unit", None):
            return  # not the unit: Excel's number cells, read with their point
        before = own.parser.model_copy(
            update={"default_unit": spec.parser.default_unit}
        )
        indexes = [
            index
            for index, raw in enumerate(raw_values)
            if own.parser.parse(raw).value != before.parse(raw).value
        ]
        if indexes:
            # Said once the rows set aside are known: only loaded rows count.
            self.header_units.append((spec, column, own, indexes, raw_values))

    def say_header_units(self) -> None:
        for spec, column, own, all_indexes, raw_values in self.header_units:
            indexes = [index for index in all_indexes if self.live(index)]
            if not indexes:
                continue
            unit = own.parser.default_unit
            self.findings.append(
                Finding(
                    severity="info",
                    kind="other",
                    field_name=spec.field_name,
                    source_column=column,
                    row_nos=[self.row_nos[i] for i in indexes[:MAX_FINDING_ROW_NOS]],
                    affected_count=len(indexes),
                    examples=[raw_values[indexes[0]]],
                    action_taken=f"numbers without a unit read in {unit}, as the header says",
                    message=f"the header names the unit {unit}",
                )
            )

    def live(self, index: int) -> bool:
        return index not in self.quarantine

    def apply(
        self,
        spec: FieldSpec,
        kind: FindingKind,
        policy: Policy,
        indexes: list[int],
        message: str,
    ) -> None:
        """
        Apply a policy to the given rows of one field and record one finding.
        """
        if not indexes:
            return
        raw_values = self.raw[spec.field_name]
        if policy == Policy.ERROR:
            self.failed = True
            action = "run failed"
        elif policy == Policy.DROP_ROW or policy == Policy.KEEP_FIRST:
            for index in indexes:
                self.quarantine.setdefault(index, []).append(
                    f"{spec.field_name}: {kind}"
                )
            action = "rows quarantined"
        elif policy == Policy.SET_NULL:
            for index in indexes:
                self.typed[spec.field_name][index] = None
            action = "cells set to null"
        else:  # WARN
            if kind == "parse_failure":
                for index in indexes:
                    self.typed[spec.field_name][index] = None
                action = "kept; unparsed cells are null in typed values"
            else:
                action = "kept"
        examples: list[str] = []
        for index in indexes:
            raw = raw_values[index]
            if (
                raw is not None
                and raw not in examples
                and len(examples) < MAX_FINDING_EXAMPLES
            ):
                examples.append(raw)
        mapping = self.plan.get_mapping(spec.field_name)
        self.findings.append(
            Finding(
                severity=_SEVERITY[policy],
                kind=kind,
                field_name=spec.field_name,
                source_column=mapping.source_column,
                row_nos=[
                    self.row_nos[index] for index in indexes[:MAX_FINDING_ROW_NOS]
                ],
                affected_count=len(indexes),
                examples=examples,
                action_taken=action,
                rows_quarantined=policy in (Policy.DROP_ROW, Policy.KEEP_FIRST),
                message=message,
            )
        )

    def check_parse_errors(self) -> None:
        for spec in self.specs:
            if spec.field_name not in self.results:
                continue
            indexes = [
                i
                for i, r in enumerate(self.results[spec.field_name])
                if not r.ok and self.live(i)
            ]
            errors = [self.results[spec.field_name][i].error for i in indexes[:1]]
            read_with = self.read_with.get(spec.field_name, spec.parser)
            message = f"values do not parse as {read_with.describe()}"
            if errors:
                message = f"{message}; e.g. {errors[0]}"
            self.apply(spec, "parse_failure", spec.on_parse_error, indexes, message)

    def check_nulls(self) -> None:
        for spec in self.specs:
            if spec.is_nullable or spec.field_name not in self.results:
                continue
            indexes = [
                i
                for i, r in enumerate(self.results[spec.field_name])
                if r.is_null and self.live(i)
            ]
            self.apply(
                spec,
                "null_value",
                spec.on_null,
                indexes,
                f"{spec.field_name} must not be empty",
            )

    def check_duplicates(self, until: str | None = None) -> None:
        """:param until: stop before this field's check."""
        for spec in self.specs:
            if spec.field_name == until:
                return
            if not spec.is_distinct or spec.field_name not in self.typed:
                continue
            seen: dict[T.Any, list[int]] = {}
            for index, value in enumerate(self.typed[spec.field_name]):
                if value is None or not self.live(index):
                    continue
                seen.setdefault(value, []).append(index)
            groups = [indexes for indexes in seen.values() if len(indexes) > 1]
            if spec.on_duplicate == Policy.KEEP_FIRST:
                indexes = sorted(index for group in groups for index in group[1:])
            else:
                indexes = sorted(index for group in groups for index in group)
            message = f"{len(groups)} {spec.field_name} values appear more than once"
            self.apply(spec, "duplicate_value", spec.on_duplicate, indexes, message)

    def column_values(
        self, spec: FieldSpec, kept: list[int]
    ) -> tuple[list[T.Any], list[str | None], list[T.Any]]:
        """
        Mapped, normalized, and typed values of one field on the kept rows.
        """
        if spec.field_name not in self.typed:
            nulls = [None] * len(kept)
            return nulls, nulls, nulls
        raw = [self.raw[spec.field_name][i] for i in kept]
        typed = [self.typed[spec.field_name][i] for i in kept]
        normalized = [spec.parser.to_canonical(value) for value in typed]
        return raw, normalized, typed

    def build(self) -> OnboardingResult:
        self.say_header_units()
        if self.failed:
            return OnboardingResult(
                status="failed",
                source_path=self.raw_table.source_path,
                plan=self.plan,
                findings=self.findings,
            )
        kept = [i for i in range(len(self.row_nos)) if self.live(i)]
        if not kept:
            self.findings.append(
                Finding(
                    severity="error",
                    kind="other",
                    affected_count=len(self.row_nos),
                    action_taken="run failed",
                    message="not one row could be loaded"
                    if self.row_nos
                    else "the file has no rows below its header",
                )
            )
        kept_row_nos = [self.row_nos[i] for i in kept]
        mapped = {ROW_NO_COLUMN: pl.Series(ROW_NO_COLUMN, kept_row_nos, dtype=pl.Int64)}
        normalized = dict(mapped)
        typed = dict(mapped)
        for spec in self.specs:
            raw_values, normalized_values, typed_values = self.column_values(spec, kept)
            mapped[spec.field_name] = pl.Series(
                spec.field_name, raw_values, dtype=pl.String
            )
            normalized[spec.field_name] = pl.Series(
                spec.field_name, normalized_values, dtype=pl.String
            )
            typed[spec.field_name] = pl.Series(
                spec.field_name, typed_values, dtype=spec.parser.dtype()
            )
        quarantined = sorted(self.quarantine)
        quarantined_row_nos = [self.row_nos[i] for i in quarantined]
        reasons = ["; ".join(self.quarantine[i]) for i in quarantined]
        # Row numbers are unique and ascending, so the filter keeps the order of ``reasons``.
        quarantine_df = self.raw_table.df.filter(
            pl.col(ROW_NO_COLUMN).is_in(quarantined_row_nos)
        ).with_columns(pl.Series(REASON_COLUMN, reasons, dtype=pl.String))
        if not kept:
            return OnboardingResult(
                status="failed",
                source_path=self.raw_table.source_path,
                plan=self.plan,
                quarantine_df=quarantine_df,
                findings=self.findings,
            )
        has_warning = any(finding.severity == "warning" for finding in self.findings)
        status: Status = "success"
        if quarantined or has_warning:
            status = "partial"
        return OnboardingResult(
            status=status,
            source_path=self.raw_table.source_path,
            plan=self.plan,
            mapped_df=pl.DataFrame(mapped),
            normalized_df=pl.DataFrame(normalized),
            typed_df=pl.DataFrame(typed),
            quarantine_df=quarantine_df,
            findings=self.findings,
        )


def rows_left_for_duplicates(
    field_def_enum: type[enum.Enum],
    raw_table: RawTable,
    plan: MappingPlan,
    field_name: str,
) -> set[int] | None:
    """
    The positions of the rows that :func:`execute` would still compare for
    duplicates of the field: those that no earlier check set aside, for bad
    or empty values, or as repeats of a field checked before it. None when
    the plan names a column the table does not have.
    """
    mapped = [m.source_column for m in plan.mappings if m.source_column is not None]
    if any(column not in raw_table.columns for column in mapped):
        return None
    run = _Run(field_def_enum, raw_table, plan)
    run.check_parse_errors()
    run.check_nulls()
    run.check_duplicates(until=field_name)
    return {index for index in range(raw_table.n_rows) if run.live(index)}


def execute(
    field_def_enum: type[enum.Enum],
    raw_table: RawTable,
    plan: MappingPlan,
) -> OnboardingResult:
    """
    Execute a resolved plan. Checks run in order (parse failures, empty
    non-nullable cells, duplicates), and a row quarantined by an earlier check
    is ignored by later ones.

    :raises ValueError: if the plan still has issues.
    """
    if not plan.is_resolved:
        raise ValueError("only a plan without issues can be executed")
    run = _Run(field_def_enum, raw_table, plan)
    run.check_parse_errors()
    run.check_nulls()
    run.check_duplicates()
    return run.build()


def needs_review_result(raw_table: RawTable, plan: MappingPlan) -> OnboardingResult:
    """
    The result for a plan that still has issues: nothing is executed. When one
    of them is a required field that a person confirmed to be missing, there is
    nothing left to decide, and the file is rejected.
    """
    return OnboardingResult(
        status="rejected" if plan.missing_for_good else "needs_review",
        source_path=raw_table.source_path,
        plan=plan,
        findings=renamed_column_findings(raw_table),
    )
