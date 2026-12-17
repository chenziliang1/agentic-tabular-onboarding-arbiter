"""
Plan validation: check a Mapping Plan deterministically and add an issue for
every problem, because the mapping step's output is never trusted as is. Then,
for a plan that still has issues, attach evidence computed from the data to
each issue, so a person can decide without opening the file.

Entry point: :func:`validate_plan`, then :func:`attach_issue_evidence` for a
plan that is not resolved.
"""

from __future__ import annotations

import enum
import itertools
import typing as T
from collections import Counter

from pydantic import BaseModel, Field

from .candidates import (
    ORDERED_KINDS,
    MappingContext,
    RankingConfig,
    compare_columns,
    compute_evidence,
    match_name,
)
from .field_spec import FieldSpec, Policy, iter_field_specs
from .mapping_plan import ColumnMapping, IssueEvidence, MappingIssue, MappingPlan
from .read_table import ROW_NO_COLUMN, RawTable

#: Duplicate identifier values named in the message of an issue.
MAX_DUPLICATE_EXAMPLES = 5
#: Rows shown side by side in the evidence of an issue between columns.
MAX_EVIDENCE_ROWS = 8
#: Rows shown in the evidence of a repeated identifier.
MAX_DUPLICATE_ROWS = 16
#: Most columns compared pairwise in the evidence of an issue.
MAX_COMPARED_COLUMNS = 4


class ValidationConfig(BaseModel):
    """
    Global settings of plan validation. The agent's prompt states the same
    rules, so the agent and the validator never disagree.
    """

    # fmt: off
    review_threshold: float = Field(default=0.7, ge=0.0, le=1.0)  #: A mapping below this confidence needs review; FieldSpec.review_threshold overrides it.
    allow_column_reuse: bool = Field(default=False)  #: Whether one source column may feed several fields.
    review_ties: bool = Field(default=True)  #: Turn a mapping into an issue when another shortlisted column has the same name tier (1 to 3) and parse rate.
    field_orders: list[tuple[str, ...]] = Field(default_factory=list)  #: Groups of fields whose values never decrease along a row, such as ("order_date", "ship_date", "delivery_date"). One row that breaks the order needs review.
    review_rejected_columns: bool = Field(default=True)  #: Turn a mapping into an issue when it uses a column below the field's minimum parse rate, or ignores such a column that has the field's exact name.
    # fmt: on

    def review_threshold_for(self, spec: FieldSpec) -> float:
        """
        The review threshold of one field: its own override, else the global one.
        """
        if spec.review_threshold is not None:
            return spec.review_threshold
        return self.review_threshold


def _is_time(spec: FieldSpec) -> bool:
    return spec.parser.kind in ("date", "datetime")


def describe_field_order(order: tuple[str, ...], specs: dict[str, FieldSpec]) -> str:
    """
    One of ``field_orders`` as a sentence for agents and people, such as
    "order_date is never later than ship_date."
    """
    more = "later" if _is_time(specs[order[0]]) else "larger"
    steps = zip(order, order[1:], strict=False)
    return ", and ".join(f"{a} is never {more} than {b}" for a, b in steps) + "."


def check_field_orders(
    field_def_enum: type[enum.Enum], validation_config: ValidationConfig
) -> None:
    """
    Check that every field order can be checked with this schema.

    :raises ValueError: if an order names fewer than two fields, a field twice,
        an unknown field, or fields whose values cannot be compared.
    """
    specs = {spec.field_name: spec for spec in iter_field_specs(field_def_enum)}
    for order in validation_config.field_orders:
        if len(order) < 2 or len(set(order)) < len(order):
            raise ValueError(f"field order {order} needs two or more different fields")
        unknown = [name for name in order if name not in specs]
        if unknown:
            raise ValueError(f"field order {order} names unknown fields: {unknown}")
        parsers = [specs[name].parser for name in order]
        # A datetime with a timezone cannot be compared with one without.
        types = {(p.kind, getattr(p, "timezone", None) is None) for p in parsers}
        if len(types) > 1 or parsers[0].kind not in ORDERED_KINDS:
            raise ValueError(
                f"field order {order} needs fields of one type that has an order "
                f"({', '.join(ORDERED_KINDS)}), all with a timezone or all without"
            )


def _check_structure(
    plan: MappingPlan,
    field_names: list[str],
    columns: list[str],
) -> list[MappingIssue]:
    """
    Unknown fields, missing columns, fields mapped twice, and fields that are
    neither mapped nor in an issue.
    """
    issues: list[MappingIssue] = []
    known = set(field_names)
    for mapping in plan.mappings:
        if mapping.field_name not in known:
            issues.append(
                MappingIssue(
                    field_name=None,
                    kind="invalid_plan",
                    message=f"mapping for unknown field {mapping.field_name!r}",
                )
            )
        if mapping.source_column is not None and mapping.source_column not in columns:
            issues.append(
                MappingIssue(
                    field_name=mapping.field_name,
                    kind="invalid_plan",
                    candidates=[mapping.source_column],
                    message=f"source column {mapping.source_column!r} does not exist",
                )
            )
    for issue in plan.issues:
        if issue.field_name is not None and issue.field_name not in known:
            issues.append(
                MappingIssue(
                    field_name=None,
                    kind="invalid_plan",
                    message=f"issue for unknown field {issue.field_name!r}",
                )
            )
    mapping_counts = Counter(mapping.field_name for mapping in plan.mappings)
    issue_fields = {issue.field_name for issue in plan.issues}
    for field_name in field_names:
        if mapping_counts[field_name] > 1:
            issues.append(
                MappingIssue(
                    field_name=field_name,
                    kind="invalid_plan",
                    message=f"{field_name} is mapped {mapping_counts[field_name]} times",
                )
            )
        if mapping_counts[field_name] == 0 and field_name not in issue_fields:
            issues.append(
                MappingIssue(
                    field_name=field_name,
                    kind="invalid_plan",
                    message=f"{field_name} is neither mapped nor reported as an issue",
                )
            )
    return issues


def _check_reused_columns(plan: MappingPlan) -> list[MappingIssue]:
    """
    One issue per source column that feeds more than one field.
    """
    issues: list[MappingIssue] = []
    users: dict[str, list[str]] = {}
    for mapping in plan.mappings:
        if mapping.source_column is not None:
            users.setdefault(mapping.source_column, []).append(mapping.field_name)
    for column, field_names in users.items():
        if len(field_names) > 1:
            issues.append(
                MappingIssue(
                    field_name=None,
                    kind="ambiguous",
                    candidates=[column],
                    message=f"source column {column!r} is used by {', '.join(field_names)}; a column can feed only one field",
                )
            )
    return issues


def _check_identifier(
    plan: MappingPlan,
    field_def_enum: type[enum.Enum],
    raw_table: RawTable,
) -> list[MappingIssue]:
    """
    A duplicate_identifier issue when the identifier's non-empty values repeat
    and its duplicate policy is ERROR. Empty values are left to the executor's
    null check. Other duplicate policies are left to the executor too.
    """
    for spec in iter_field_specs(field_def_enum):
        if not spec.is_identifier or spec.on_duplicate != Policy.ERROR:
            continue
        mapping = plan.get_mapping(spec.field_name)
        if mapping is None or mapping.source_column not in raw_table.columns:
            return []
        values = []
        for raw in raw_table.df[mapping.source_column].to_list():
            if not spec.parser.parse(raw).is_null:
                values.append(raw.strip())
        duplicates = [value for value, count in Counter(values).items() if count > 1]
        if not duplicates:
            return []
        examples = ", ".join(duplicates[:MAX_DUPLICATE_EXAMPLES])
        return [
            MappingIssue(
                field_name=spec.field_name,
                kind="duplicate_identifier",
                candidates=[mapping.source_column],
                message=f"{len(duplicates)} {spec.field_name} values appear more than once: {examples}",
                suggestion=f"make every {mapping.source_column!r} value unique, or remove duplicate rows",
            )
        ]
    return []


def _check_field_order(
    plan: MappingPlan,
    order: tuple[str, ...],
    specs: dict[str, FieldSpec],
    raw_table: RawTable,
) -> MappingIssue | None:
    """
    An order_conflict issue when the mapped columns break one of
    ``field_orders`` in any row. Every pair of mapped fields is compared, so an
    unmapped field or an empty value in the middle hides nothing. Which field
    has the wrong column cannot be known, so the issue names no field. Empty
    values and values that fail to parse are left to the executor.
    """
    row_nos = raw_table.df[ROW_NO_COLUMN].to_list()
    columns: dict[str, str] = {}
    values: dict[str, list[T.Any]] = {}
    for field_name in order:
        mapping = plan.get_mapping(field_name)
        if mapping is not None and mapping.source_column in raw_table.columns:
            parse = specs[field_name].parser.parse
            raws = raw_table.df[mapping.source_column].to_list()
            columns[field_name] = mapping.source_column
            values[field_name] = [parse(raw).value for raw in raws]
    more = "later" if _is_time(specs[order[0]]) else "larger"
    conflicts = []
    involved: set[str] = set()
    bad_row_nos: set[int] = set()
    for a, b in itertools.combinations(columns, 2):
        compared = [
            (row_no, value_a > value_b)
            for row_no, value_a, value_b in zip(
                row_nos, values[a], values[b], strict=True
            )
            if value_a is not None and value_b is not None
        ]
        broken = [row_no for row_no, is_broken in compared if is_broken]
        if broken:
            involved |= {a, b}
            bad_row_nos.update(broken)
            conflicts.append(
                f"{a} (`{columns[a]}`) is {more} than {b} (`{columns[b]}`) "
                f"in {len(broken)} of {len(compared)} rows"
            )
    if not conflicts:
        return None
    candidates = list(dict.fromkeys(columns[f] for f in order if f in involved))
    header, rows = _sample_rows(
        raw_table, candidates, sorted(bad_row_nos)[:MAX_EVIDENCE_ROWS]
    )
    return MappingIssue(
        field_name=None,
        kind="order_conflict",
        candidates=candidates,
        message=(
            f"In correct data, {describe_field_order(order, specs)} "
            f"With the chosen columns, {'; '.join(conflicts)}."
        ),
        suggestion=(
            "Check which column holds which field, and name the columns after what they mean. "
            "If the columns are right, correct the rows that break the order."
        ),
        evidence=IssueEvidence(sample_columns=header, sample_rows=rows),
    )


def _check_tie(
    mapping: ColumnMapping,
    context: MappingContext,
    used_columns: set[str],
) -> MappingIssue | None:
    """
    An ambiguous issue when the chosen column cannot be told apart from another
    shortlisted column: same name tier (1 to 3, so the names carry meaning) and
    same parse rate. Columns already used by other fields do not count.
    """
    field_context = None
    for candidate_field in context.fields:
        if candidate_field.field_name == mapping.field_name:
            field_context = candidate_field
    if field_context is None or mapping.source_column is None:
        return None
    chosen = None
    for candidate in field_context.candidates:
        if candidate.column == mapping.source_column:
            chosen = candidate
    if chosen is None or chosen.name_tier > 3:
        return None
    tied = []
    for candidate in field_context.candidates:
        same = (
            candidate.name_tier == chosen.name_tier
            and abs(candidate.parse_rate - chosen.parse_rate) < 1e-9
        )
        if (
            candidate.column != chosen.column
            and same
            and candidate.column not in used_columns
        ):
            tied.append(candidate.column)
    if not tied:
        return None
    columns = [chosen.column, *tied]
    names = ", ".join(f"`{column}`" for column in columns)
    return MappingIssue(
        field_name=mapping.field_name,
        kind="ambiguous",
        candidates=columns,
        message=(
            f"{names} match {mapping.field_name} equally well: same name tier ({chosen.name_tier}) and parse rate "
            f"({chosen.parse_rate:.2f}). The data alone cannot tell which one it is. "
            f"The agent leaned towards `{chosen.column}`: {mapping.rationale}"
        ),
        suggestion=f"Name the columns after what they mean, so the one holding {mapping.field_name} is clear.",
    )


def _check_rejected_columns(
    mapping: ColumnMapping,
    spec: FieldSpec,
    raw_table: RawTable,
    ranking_config: RankingConfig,
) -> MappingIssue | None:
    """
    A bad_values issue when the agent overrules the field's minimum parse rate:
    it maps a column below it, or picks another column, or none, while a column
    with the field's exact name sits below it. The schema author set that tolerance; a
    column failing it is a data problem for a person, not a judgment call.
    """
    source = mapping.source_column
    if source is not None and source not in raw_table.columns:
        return None  # reported as invalid_plan
    min_parse_rate = ranking_config.min_parse_rate_for(spec)
    fuzzy_threshold = ranking_config.fuzzy_threshold_for(spec)
    chosen = None
    if source is not None:
        chosen = compute_evidence(spec, raw_table, source, fuzzy_threshold)
    if (
        chosen is not None
        and chosen.null_rate < 1.0
        and chosen.parse_rate < min_parse_rate
    ):
        examples = ", ".join(chosen.failed_examples)
        return MappingIssue(
            field_name=spec.field_name,
            kind="bad_values",
            candidates=[mapping.source_column],
            message=(
                f"`{mapping.source_column}` looks like {spec.field_name}, but only {chosen.parse_rate:.0%} of its "
                f"values parse, below the {min_parse_rate:.0%} this field requires. Values that fail: {examples}."
            ),
            suggestion=f"Write every {spec.display_name} value in one accepted format: {spec.parser.describe()}.",
        )
    for column in raw_table.columns:
        header = raw_table.renamed_columns.get(column, column)
        if column == source or match_name(spec, header, fuzzy_threshold)[0] != 1:
            continue
        evidence = compute_evidence(spec, raw_table, column, fuzzy_threshold)
        if evidence.null_rate < 1.0 and evidence.parse_rate < min_parse_rate:
            examples = ", ".join(evidence.failed_examples)
            used = "no column" if source is None else f"`{source}`"
            return MappingIssue(
                field_name=spec.field_name,
                kind="bad_values",
                candidates=[c for c in (column, source) if c is not None],
                message=(
                    f"`{column}` has the exact name of {spec.field_name}, but only {evidence.parse_rate:.0%} of its "
                    f"values parse, below the {min_parse_rate:.0%} this field requires. The agent used "
                    f"{used} instead: {mapping.rationale} Values that fail: {examples}."
                ),
                suggestion=f"Write every {spec.display_name} value in one accepted format: {spec.parser.describe()}.",
            )
    return None


def validate_plan(
    field_def_enum: type[enum.Enum],
    raw_table: RawTable,
    plan: MappingPlan,
    context: MappingContext,
    *,
    validation_config: ValidationConfig | None = None,
    ranking_config: RankingConfig | None = None,
) -> MappingPlan:
    """
    Check a plan and return a copy with an issue added for every problem.
    Mappings are never changed. A problem already reported with the same field
    and kind is not reported again. The checks, in order:

    - structure: every field mapped exactly once or in an issue, every named
      column and field exists;
    - column reuse, unless ``allow_column_reuse``;
    - per mapping: a required field without a column; confidence below the
      field's review threshold; then a rejected column (``review_rejected_columns``),
      or else a tie with another shortlisted column (``review_ties``);
    - repeated identifier values, when the identifier's duplicate policy is ERROR;
    - rows that break one of ``field_orders``, which must have passed
      :func:`check_field_orders`.

    :param context: the Mapping Context the plan was made from; the tie check
        reads its shortlists.
    :param ranking_config: the config that built ``context``; the rejected
        column check reads its minimum parse rates.
    """
    if validation_config is None:
        validation_config = ValidationConfig()
    if ranking_config is None:
        ranking_config = RankingConfig()
    specs = {spec.field_name: spec for spec in iter_field_specs(field_def_enum)}
    new_issues = _check_structure(plan, list(specs), raw_table.columns)
    if not validation_config.allow_column_reuse:
        new_issues.extend(_check_reused_columns(plan))
    for mapping in plan.mappings:
        spec = specs.get(mapping.field_name)
        if spec is None:
            continue
        if spec.required and mapping.source_column is None:
            new_issues.append(
                MappingIssue(
                    field_name=spec.field_name,
                    kind="no_candidate",
                    message=f"required field {spec.field_name} has no source column",
                    suggestion=f"add a column for {spec.display_name}",
                )
            )
        threshold = validation_config.review_threshold_for(spec)
        if mapping.source_column is not None and mapping.confidence < threshold:
            new_issues.append(
                MappingIssue(
                    field_name=spec.field_name,
                    kind="ambiguous",
                    candidates=[mapping.source_column],
                    message=(
                        f"confidence {mapping.confidence:.2f} of {spec.field_name} <- {mapping.source_column!r} "
                        f"is below the review threshold {threshold:.2f}: {mapping.rationale}"
                    ),
                    suggestion=f"confirm which column holds {spec.display_name}, or rename it to {spec.display_name!r}",
                )
            )
            continue
        rejected = None
        if validation_config.review_rejected_columns:
            rejected = _check_rejected_columns(mapping, spec, raw_table, ranking_config)
        if rejected is not None:
            new_issues.append(rejected)
        elif validation_config.review_ties:
            used = {
                m.source_column
                for m in plan.mappings
                if m.field_name != mapping.field_name and m.source_column
            }
            tie = _check_tie(mapping, context, used)
            if tie is not None:
                new_issues.append(tie)
    new_issues.extend(_check_identifier(plan, field_def_enum, raw_table))
    for order in validation_config.field_orders:
        conflict = _check_field_order(plan, order, specs, raw_table)
        if conflict is not None:
            new_issues.append(conflict)
    issues = list(plan.issues)
    reported = {(issue.field_name, issue.kind) for issue in plan.issues}
    for issue in new_issues:
        if issue.field_name is not None and (issue.field_name, issue.kind) in reported:
            continue
        issues.append(issue)
    return MappingPlan(mappings=list(plan.mappings), issues=issues)


def _evenly_spaced(indexes: list[int], count: int) -> list[int]:
    if len(indexes) <= count:
        return list(indexes)
    step = len(indexes) / count
    return [indexes[int(i * step)] for i in range(count)]


def _sample_rows(
    raw_table: RawTable, columns: list[str], row_nos: list[int]
) -> tuple[list[str], list[list[T.Any]]]:
    header = [ROW_NO_COLUMN, *columns]
    wanted = set(row_nos)
    rows = []
    for row in raw_table.df.select(header).iter_rows():
        if row[0] in wanted:
            rows.append(list(row))
    return header, rows


def _evidence_for_columns(
    spec: FieldSpec,
    raw_table: RawTable,
    columns: list[str],
    ranking_config: RankingConfig,
) -> IssueEvidence:
    """
    Evidence for an issue between named columns: their evidence, pairwise
    comparisons, and rows that show how they differ.
    """
    fuzzy_threshold = ranking_config.fuzzy_threshold_for(spec)
    evidence = [
        compute_evidence(spec, raw_table, column, fuzzy_threshold) for column in columns
    ]
    compared = columns[:MAX_COMPARED_COLUMNS]
    comparisons = []
    for index, column_a in enumerate(compared):
        for column_b in compared[index + 1 :]:
            comparisons.append(compare_columns(spec, raw_table, column_a, column_b))
    # Rows from the comparison examples first (they show the disagreement),
    # then rows spread evenly over the file.
    row_nos: list[int] = []
    for comparison in comparisons:
        for examples in comparison.examples.values():
            for example in examples:
                if example.row_no not in row_nos:
                    row_nos.append(example.row_no)
    all_row_nos = raw_table.df[ROW_NO_COLUMN].to_list()
    for row_no in _evenly_spaced(all_row_nos, MAX_EVIDENCE_ROWS):
        if row_no not in row_nos:
            row_nos.append(row_no)
    header, rows = _sample_rows(raw_table, columns, row_nos[:MAX_EVIDENCE_ROWS])
    return IssueEvidence(
        columns=evidence,
        comparisons=comparisons,
        sample_columns=header,
        sample_rows=rows,
    )


def _evidence_for_missing(
    spec: FieldSpec, raw_table: RawTable, ranking_config: RankingConfig
) -> IssueEvidence:
    """
    Evidence for a field no column fits: how every column fares, best first.
    """
    fuzzy_threshold = ranking_config.fuzzy_threshold_for(spec)
    evidence = [
        compute_evidence(spec, raw_table, column, fuzzy_threshold)
        for column in raw_table.columns
    ]
    evidence.sort(key=lambda e: (e.name_tier, -e.parse_rate))
    return IssueEvidence(columns=evidence)


def _evidence_for_duplicates(
    spec: FieldSpec, raw_table: RawTable, column: str
) -> IssueEvidence:
    """
    Evidence for a repeated identifier: each repeated value with its rows, and
    those rows in full.
    """
    positions: dict[str, list[int]] = {}
    for row_no, raw in zip(
        raw_table.df[ROW_NO_COLUMN].to_list(),
        raw_table.df[column].to_list(),
        strict=True,
    ):
        if not spec.parser.parse(raw).is_null:
            positions.setdefault(raw.strip(), []).append(row_no)
    duplicates = {value: rows for value, rows in positions.items() if len(rows) > 1}
    row_nos = sorted(row_no for rows in duplicates.values() for row_no in rows)
    header, rows = _sample_rows(
        raw_table, raw_table.columns, row_nos[:MAX_DUPLICATE_ROWS]
    )
    return IssueEvidence(
        duplicate_values=duplicates, sample_columns=header, sample_rows=rows
    )


def attach_issue_evidence(
    field_def_enum: type[enum.Enum],
    raw_table: RawTable,
    plan: MappingPlan,
    *,
    ranking_config: RankingConfig | None = None,
) -> MappingPlan:
    """
    Return a copy of the plan whose issues carry :class:`~.mapping_plan.IssueEvidence`
    computed from the data, chosen by issue kind:

    - ambiguous: the columns' evidence, pairwise comparisons, revealing rows;
    - no_candidate and bad_values: how every column fares for the field;
    - duplicate_identifier: the repeated values and their rows.

    Issues without a known field, or of other kinds, are left as they are. So is
    the evidence of an order_conflict, which the check itself attaches.
    """
    if ranking_config is None:
        ranking_config = RankingConfig()
    specs = {spec.field_name: spec for spec in iter_field_specs(field_def_enum)}
    issues = []
    for issue in plan.issues:
        spec = specs.get(issue.field_name or "")
        columns = [column for column in issue.candidates if column in raw_table.columns]
        evidence = issue.evidence
        if spec is not None:
            if issue.kind == "ambiguous" and columns:
                evidence = _evidence_for_columns(
                    spec, raw_table, columns, ranking_config
                )
            elif issue.kind in ("no_candidate", "bad_values"):
                evidence = _evidence_for_missing(spec, raw_table, ranking_config)
            elif issue.kind == "duplicate_identifier" and columns:
                evidence = _evidence_for_duplicates(spec, raw_table, columns[0])
        issues.append(issue.model_copy(update={"evidence": evidence}))
    return MappingPlan(mappings=list(plan.mappings), issues=issues)
