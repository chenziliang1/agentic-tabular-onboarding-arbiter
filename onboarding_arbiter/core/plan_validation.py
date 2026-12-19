"""
Plan validation: check a Mapping Plan deterministically and add an issue for
every problem, because the mapping step's output is never trusted as is. Then,
for a plan that still has issues, attach evidence computed from the data to
each issue, so a person can decide without opening the file.

Entry point: :func:`validate_plan`, then :func:`attach_issue_evidence` for a
plan that is not resolved.
"""

from __future__ import annotations

import datetime
import enum
import itertools
import math
import shlex
import typing as T
from collections import Counter
from fractions import Fraction

from pydantic import BaseModel, ConfigDict, Field

from .candidates import (
    ORDERED_KINDS,
    MappingContext,
    RankingConfig,
    assess_column,
    comparable,
    compare_columns,
    compute_evidence,
    match_name,
)
from .executor import rows_left_for_duplicates
from .field_spec import FieldSpec, Policy, iter_field_specs
from .mapping_plan import (
    ColumnMapping,
    IssueEvidence,
    IssueKind,
    MappingIssue,
    MappingPlan,
)
from .notation import (
    PERCENT_AMONG_TEXT,
    PERCENT_CELLS,
    SHARES,
    ForeignCurrency,
    SecondReading,
    find_foreign_currency,
    find_second_readings,
    header_conflict,
    header_names_own_currency,
    header_rules_out,
    spec_for_column,
    ways_of,
)
from .parsers import (
    DateParser,
    DatetimeParser,
    EnumParser,
    FloatParser,
    IntParser,
    StrParser,
)
from .read_table import ROW_NO_COLUMN, RawTable
from .reading import EXCEL_SERIAL, with_readings

#: Duplicate identifier values named in the message of an issue.
MAX_DUPLICATE_EXAMPLES = 5
#: Rows shown side by side in the evidence of an issue between columns.
MAX_EVIDENCE_ROWS = 8
#: Rows shown in the evidence of a repeated identifier.
MAX_DUPLICATE_ROWS = 16
#: Row numbers named in the message of an issue about rows that break a rule.
MAX_NAMED_ROWS = 20
#: Difference that rules about amounts allow by default: amounts rounded one by one.
DEFAULT_TOLERANCE = 0.01
#: Most columns compared pairwise in the evidence of an issue.
MAX_COMPARED_COLUMNS = 4
#: Share of the filled values of a column that must read as Excel day numbers
#: for a question about a date field to say that it may hold them.
EXCEL_DAYS_RATE = 0.9


class FieldSum(BaseModel):
    """
    Fields that add up to another field in every row, such as
    ``FieldSum(parts=("net_amount", "tax_amount"), total="gross_amount")``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # fmt: off
    parts: tuple[str, ...] = Field(min_length=2)  #: The fields that are added.
    total: str = Field()  #: The field that holds their sum.
    tolerance: float = Field(default=DEFAULT_TOLERANCE, ge=0.0, allow_inf_nan=False)  #: Largest difference that still counts as equal, for amounts rounded one by one. Agents are told it when it is above the default.
    # fmt: on


class FieldSizes(BaseModel):
    """
    Number fields whose sizes, ignoring the sign, never decrease along a row,
    such as ``FieldSizes(smallest_first=("tax_amount", "net_amount", "gross_amount"))``.
    It tells apart what a :class:`FieldSum` cannot: its parts from each other,
    and a part from the total when another part has no column. Refunds, where
    every amount is negative, fit the rule; a tax that lowers the total does not.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # fmt: off
    smallest_first: tuple[str, ...] = Field(min_length=2)  #: The fields, from the smallest to the largest.
    tolerance: float = Field(default=DEFAULT_TOLERANCE, ge=0.0, allow_inf_nan=False)  #: How much larger a value may be than that of any later field. Agents are told it when it is above the default.
    # fmt: on


class FieldDays(BaseModel):
    """
    A whole number field that counts the days between two date fields in every
    row: the days from ``start`` to ``end``, plus ``offset``, and 0 instead of
    a number below 0 when ``at_least_zero``. Such as
    ``FieldDays(days="days_rented", start="pickup_date", end="return_date", offset=1)``
    when both days count, or
    ``FieldDays(days="days_late", start="due_date", end="return_date", at_least_zero=True)``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # fmt: off
    days: str = Field()  #: The field that holds the count, an int field.
    start: str = Field()  #: The date field counted from.
    end: str = Field()  #: The date field counted to.
    offset: int = Field(default=0)  #: Added to the days between the two dates, such as 1 when both days count.
    at_least_zero: bool = Field(default=False)  #: Whether a count below 0 is written as 0, such as days late for what came back early.
    # fmt: on

    def count(self, start: T.Any, end: T.Any) -> int:
        """The count this rule gives for two dates."""
        count = (end - start).days + self.offset
        return max(0, count) if self.at_least_zero else count


class ValidationConfig(BaseModel):
    """
    Global settings of plan validation. The agent's prompt states the same
    rules, so the agent and the validator never disagree.
    """

    # fmt: off
    review_threshold: float = Field(default=0.7, ge=0.0, le=1.0)  #: A mapping below this confidence needs review; FieldSpec.review_threshold overrides it.
    allow_column_reuse: bool = Field(default=False)  #: Whether one source column may feed several fields.
    review_ties: bool = Field(default=True)  #: Turn a mapping into an issue when another column has the same name tier (1 to 3) and parse rate, or when an optional field has no column although an unused one has its exact name or values that fit it (see _check_left_out).
    field_orders: list[tuple[str, ...]] = Field(default_factory=list)  #: Groups of fields whose values never decrease along a row, such as ("order_date", "ship_date", "delivery_date"). One row that breaks the order needs review.
    field_sums: list[FieldSum] = Field(default_factory=list)  #: Fields that add up to another field. One row that does not add up needs review.
    field_sizes: list[FieldSizes] = Field(default_factory=list)  #: Number fields whose sizes never decrease along a row, ignoring the sign. One row that breaks this needs review.
    field_days: list[FieldDays] = Field(default_factory=list)  #: Whole number fields that count the days between two date fields. One row that does not count right needs review.
    review_swaps: bool = Field(default=True)  #: Turn two mapped fields of the same kind (dates, or numbers) into issues when their columns could be the other way round and nothing in the file says which is right: no rule between fields, no name, and no value. Only for fields that the rules between fields treat differently.
    min_filled_rate: float = Field(default=0.5, ge=0.0, le=1.0)  #: A required field whose column has a value in a smaller share of the rows needs review. A column without any value is none at all, whatever this says.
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


def _describe_steps(names: tuple[str, ...], more: str) -> str:
    steps = zip(names, names[1:], strict=False)
    return ", and ".join(f"{a} is never {more} than {b}" for a, b in steps)


def _describe_tolerance(tolerance: float) -> str:
    return f", give or take {tolerance:g}" if tolerance > DEFAULT_TOLERANCE else ""


def describe_field_order(order: tuple[str, ...], specs: dict[str, FieldSpec]) -> str:
    """
    One of ``field_orders`` as a sentence for agents and people, such as
    "order_date is never later than ship_date."
    """
    more = "later" if _is_time(specs[order[0]]) else "larger"
    return _describe_steps(order, more) + "."


def describe_field_sum(field_sum: FieldSum) -> str:
    """
    One of ``field_sums`` as a sentence for agents and people, such as
    "net_amount plus tax_amount equals gross_amount in every row."
    """
    text = f"{' plus '.join(field_sum.parts)} equals {field_sum.total} in every row"
    return f"{text}{_describe_tolerance(field_sum.tolerance)}."


def describe_field_sizes(sizes: FieldSizes) -> str:
    """
    One of ``field_sizes`` as a sentence for agents and people, such as
    "tax_amount is never larger than net_amount, ignoring the sign."
    """
    text = f"{_describe_steps(sizes.smallest_first, 'larger')}, ignoring the sign"
    return f"{text}{_describe_tolerance(sizes.tolerance)}."


def _count_in_words(rule: FieldDays, start: str, end: str) -> str:
    text = f"the number of days from {start} to {end}"
    if rule.offset:
        text += f" {'plus' if rule.offset > 0 else 'minus'} {abs(rule.offset)}"
    if rule.at_least_zero:
        text += " (0 when that is below 0)"
    return text


def describe_field_days(rule: FieldDays) -> str:
    """
    One of ``field_days`` as a sentence for agents and people, such as
    "days_rented is the number of days from pickup_date to return_date plus 1
    in every row."
    """
    return f"{rule.days} is {_count_in_words(rule, rule.start, rule.end)} in every row."


def _check_relation_fields(
    what: str,
    names: tuple[str, ...],
    specs: dict[str, FieldSpec],
    *,
    numbers: bool = False,
) -> None:
    if len(names) < 2 or len(set(names)) < len(names):
        raise ValueError(f"{what} needs two or more different fields")
    unknown = [name for name in names if name not in specs]
    if unknown:
        raise ValueError(f"{what} names unknown fields: {unknown}")
    if numbers and any(specs[n].parser.kind not in ("int", "float") for n in names):
        raise ValueError(f"{what} needs int or float fields")


def check_field_relations(
    field_def_enum: type[enum.Enum], validation_config: ValidationConfig
) -> None:
    """
    Check that every rule between fields (``field_orders``, ``field_sums``,
    ``field_sizes``, and ``field_days``) can be checked with this schema.

    :raises ValueError: if one names too few fields, a field twice, an unknown
        field, or fields whose values cannot be compared, added, or counted.
    """
    specs = {spec.field_name: spec for spec in iter_field_specs(field_def_enum)}
    for order in validation_config.field_orders:
        what = f"field order {order}"
        _check_relation_fields(what, order, specs)
        parsers = [specs[name].parser for name in order]
        # A datetime with a timezone cannot be compared with one without.
        types = {(p.kind, getattr(p, "timezone", None) is None) for p in parsers}
        if len(types) > 1 or parsers[0].kind not in ORDERED_KINDS:
            raise ValueError(
                f"{what} needs fields of one type that has an order "
                f"({', '.join(ORDERED_KINDS)}), all with a timezone or all without"
            )
    for field_sum in validation_config.field_sums:
        names = (*field_sum.parts, field_sum.total)
        what = f"field sum {' + '.join(field_sum.parts)} = {field_sum.total}"
        _check_relation_fields(what, names, specs, numbers=True)
    for sizes in validation_config.field_sizes:
        what = f"field sizes {sizes.smallest_first}"
        _check_relation_fields(what, sizes.smallest_first, specs, numbers=True)
    for rule in validation_config.field_days:
        what = f"field days {rule.days} = {rule.end} - {rule.start}"
        _check_relation_fields(what, (rule.start, rule.end, rule.days), specs)
        dates = [specs[rule.start].parser.kind, specs[rule.end].parser.kind]
        if dates != ["date", "date"] or specs[rule.days].parser.kind != "int":
            raise ValueError(f"{what} needs two date fields and an int field")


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


def _labels(names: T.Iterable[str], specs: dict[str, FieldSpec]) -> str:
    return " and ".join(
        specs[name].display_name if name in specs else name for name in names
    )


def _check_reused_columns(
    plan: MappingPlan, specs: dict[str, FieldSpec], raw_table: RawTable
) -> list[MappingIssue]:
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
                    sender_text=(
                        f"We took this column for both {_labels(field_names, specs)}, but it can hold only one. "
                        "Which of them does it hold, and which column holds the other?"
                        if len(field_names) == 2
                        else f"We took this column for {_labels(field_names, specs)}, but it can hold only one. "
                        "Which of them does it hold, and which columns hold the others?"
                    ),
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
    for spec in with_readings(iter_field_specs(field_def_enum), plan):
        if not spec.is_identifier or spec.on_duplicate != Policy.ERROR:
            continue
        mapping = plan.get_mapping(spec.field_name)
        if mapping is None or mapping.source_column not in raw_table.columns:
            return []
        groups = _repeated_values(spec, raw_table, mapping.source_column)
        if groups:
            # Only rows the executor still compares: not those set aside.
            live = rows_left_for_duplicates(
                field_def_enum, raw_table, plan, spec.field_name
            )
            groups = _repeated_values(spec, raw_table, mapping.source_column, live)
        duplicates = list(groups)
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


#: Issues about rows that break a rule between fields.
CONFLICT_KINDS: tuple[IssueKind, ...] = ("order_conflict", "sum_conflict")


class _MappedField(T.NamedTuple):
    """A mapped field, with the typed values of its column, None for a cell without one."""

    name: str
    column: str
    in_words: str  # the column, for the sender of the file
    values: list[T.Any]

    def __str__(self) -> str:
        return f"{self.name} (`{self.column}`)"


def _mapped_fields(
    plan: MappingPlan,
    names: T.Iterable[str],
    specs: dict[str, FieldSpec],
    raw_table: RawTable,
) -> list[_MappedField]:
    """
    Those of the named fields that have an existing column, in the given order.
    """
    fields = []
    for name in names:
        mapping = plan.get_mapping(name)
        if mapping is not None and mapping.source_column in raw_table.columns:
            column = mapping.source_column
            parse = spec_for_column(specs[name], raw_table, column).parser.parse
            values = [parse(raw).value for raw in raw_table.df[column].to_list()]
            label = specs[name].display_name
            in_words = f"{label} ({raw_table.in_words(column)})"
            fields.append(_MappedField(name, column, in_words, values))
    return fields


class _Conflict(T.NamedTuple):
    """Rows whose values break a rule, and what is wrong with them."""

    text: str
    sender_text: str
    row_nos: list[int]


def _find_conflict(
    raw_table: RawTable,
    fields: list[_MappedField],
    is_broken: T.Callable[..., bool],
    what: T.Callable[[T.Callable[[_MappedField], str]], str],
) -> _Conflict | None:
    """
    The rows whose values break a rule, or None. Only rows where every field
    has a value are checked.

    :param what: how the fields relate in those rows, such as "a is later than b",
        given how to name a field.
    """
    broken = []
    checked = 0
    row_nos = raw_table.df[ROW_NO_COLUMN].to_list()
    columns = [field.values for field in fields]
    for row_no, *values in zip(row_nos, *columns, strict=True):
        if any(value is None for value in values):
            continue
        checked += 1
        if is_broken(*values):
            broken.append(row_no)
    if not broken:
        return None
    named = ", ".join(str(row_no) for row_no in broken[:MAX_NAMED_ROWS])
    if len(broken) > MAX_NAMED_ROWS:
        named += f", and {len(broken) - MAX_NAMED_ROWS} more"
    word = "row" if len(broken) == 1 else "rows"
    text = (
        f"{what(str)} in {len(broken)} of the {checked} rows "
        f"where all of them have a value ({word} {named})"
    )
    sender_text = f"{what(lambda field: field.in_words)} in {word} {named}"
    return _Conflict(text, sender_text, broken)


def _conflict_issue(
    kind: IssueKind,
    rule: str,
    conflicts: list[_Conflict],
    fields: list[_MappedField],
    raw_table: RawTable,
) -> MappingIssue:
    """
    An issue about rows that break a rule between fields, with some rows of
    every conflict as evidence. Which field has the wrong column cannot be
    known, so the issue names no field.
    """
    # The first row of every conflict, then the second of every one, and so on.
    in_turn = itertools.zip_longest(*(conflict.row_nos for conflict in conflicts))
    row_nos = dict.fromkeys(
        row_no for turn in in_turn for row_no in turn if row_no is not None
    )
    candidates = list(dict.fromkeys(field.column for field in fields))
    header, rows = _sample_rows(
        raw_table, candidates, list(row_nos)[:MAX_EVIDENCE_ROWS]
    )
    found = "; ".join(conflict.text for conflict in conflicts)
    return MappingIssue(
        field_name=None,
        kind=kind,
        candidates=candidates,
        message=f"In correct data, {rule} With the chosen columns, {found}.",
        suggestion=(
            "Check which column holds which field, and name the columns after what they mean. "
            "If the columns are right, correct the rows that break the rule."
        ),
        evidence=IssueEvidence(sample_columns=header, sample_rows=rows),
        sender_text=(
            f"{'; '.join(conflict.sender_text for conflict in conflicts)}. That should not happen. Please correct "
            "what is wrong in these rows, or tell us if we have misunderstood what the columns hold."
        ),
    )


def _is_greater(a: T.Any, b: T.Any) -> bool:
    """
    Whether one typed value is later or larger than another of the same type.
    Numbers that differ only by float rounding, such as 35% and 0.35, are equal.
    """
    a, b = comparable(a), comparable(b)
    if isinstance(a, float) and math.isclose(a, b, rel_tol=1e-15):
        return False
    return a > b


def _exceeds(
    difference: T.Callable[..., Fraction], values: T.Sequence[float], tolerance: float
) -> bool:
    """
    Whether a difference computed from numbers is above the tolerance. The
    difference is computed exactly, from the values as fractions.
    """
    if not all(math.isfinite(value) for value in values):
        return True  # such as 1e999, which can confirm no rule
    # What reading the numbers as floats can add: 119.01 is not exactly 119.01,
    # so it is a little more than 0.01 away from 100 + 19.
    ulps = [math.ulp(value) for value in values if isinstance(value, float)]
    rounding = len(values) * max(ulps, default=0.0)
    return difference(*map(Fraction, values)) > tolerance + rounding


def _find_pair_conflicts(
    raw_table: RawTable,
    fields: list[_MappedField],
    is_broken: T.Callable[[T.Any, T.Any], bool],
    more: str,
) -> tuple[list[_Conflict], list[_MappedField]]:
    """
    The conflicts between any two fields that should be in ascending order,
    and the fields involved. Every pair is compared, so an unmapped field or an
    empty value in the middle hides nothing.
    """
    conflicts = []
    involved: set[str] = set()
    for a, b in itertools.combinations(fields, 2):

        def what(
            name: T.Callable[[_MappedField], str],
            a: _MappedField = a,
            b: _MappedField = b,
        ) -> str:
            return f"{name(a)} is {more} {name(b)}"

        conflict = _find_conflict(raw_table, [a, b], is_broken, what)
        if conflict is not None:
            conflicts.append(conflict)
            involved |= {a.name, b.name}
    return conflicts, [field for field in fields if field.name in involved]


def _check_field_order(
    plan: MappingPlan,
    order: tuple[str, ...],
    specs: dict[str, FieldSpec],
    raw_table: RawTable,
) -> MappingIssue | None:
    """
    An order_conflict issue when the mapped columns break one of
    ``field_orders`` in any row. Empty values and values that fail to parse are
    left to the executor.
    """
    fields = _mapped_fields(plan, order, specs, raw_table)
    more = "later" if _is_time(specs[order[0]]) else "larger"
    conflicts, involved = _find_pair_conflicts(
        raw_table, fields, _is_greater, f"{more} than"
    )
    if not conflicts:
        return None
    rule = describe_field_order(order, specs)
    return _conflict_issue("order_conflict", rule, conflicts, involved, raw_table)


def _size_is_broken(sizes: FieldSizes) -> T.Callable[[float, float], bool]:
    """When two values break one of ``field_sizes``: the first is the larger."""

    def is_broken(a: float, b: float) -> bool:
        if math.isinf(a) or math.isinf(b):  # such as 1e999
            return abs(a) > abs(b)
        return _exceeds(lambda a, b: abs(a) - abs(b), (a, b), sizes.tolerance)

    return is_broken


def _sum_is_broken(field_sum: FieldSum) -> T.Callable[..., bool]:
    """When values break one of ``field_sums``: the parts, then the total."""

    def is_broken(*values: float) -> bool:
        return _exceeds(
            lambda *numbers: abs(sum(numbers[:-1]) - numbers[-1]),
            values,
            field_sum.tolerance,
        )

    return is_broken


def _days_are_broken(rule: FieldDays) -> T.Callable[[T.Any, T.Any, int], bool]:
    """When values break one of ``field_days``: start, end, then the count."""
    return lambda start, end, days: days != rule.count(start, end)


def _check_field_sizes(
    plan: MappingPlan,
    sizes: FieldSizes,
    specs: dict[str, FieldSpec],
    raw_table: RawTable,
) -> MappingIssue | None:
    """
    An order_conflict issue when the mapped columns break one of
    ``field_sizes`` in any row.
    """

    fields = _mapped_fields(plan, sizes.smallest_first, specs, raw_table)
    more = f"more than {sizes.tolerance:g} larger than"
    is_broken = _size_is_broken(sizes)
    conflicts, involved = _find_pair_conflicts(raw_table, fields, is_broken, more)
    if not conflicts:
        return None
    rule = describe_field_sizes(sizes)
    return _conflict_issue("order_conflict", rule, conflicts, involved, raw_table)


def _check_field_sum(
    plan: MappingPlan,
    field_sum: FieldSum,
    specs: dict[str, FieldSpec],
    raw_table: RawTable,
) -> MappingIssue | None:
    """
    A sum_conflict issue when the mapped columns break one of ``field_sums`` in
    any row. Nothing is checked unless every field of the sum has a column, and
    a row only when every one has a value: what is missing need not be zero.
    """
    names = (*field_sum.parts, field_sum.total)
    fields = _mapped_fields(plan, names, specs, raw_table)
    if len(fields) < len(names):
        return None

    is_broken = _sum_is_broken(field_sum)
    *parts, total = fields

    def what(name: T.Callable[[_MappedField], str]) -> str:
        return (
            f"{' plus '.join(map(name, parts))} differs from {name(total)} "
            f"by more than {field_sum.tolerance:g}"
        )

    conflict = _find_conflict(raw_table, fields, is_broken, what)
    if conflict is None:
        return None
    return _conflict_issue(
        "sum_conflict", describe_field_sum(field_sum), [conflict], fields, raw_table
    )


def _check_field_days(
    plan: MappingPlan,
    rule: FieldDays,
    specs: dict[str, FieldSpec],
    raw_table: RawTable,
) -> MappingIssue | None:
    """
    A sum_conflict issue when the mapped columns break one of ``field_days`` in
    any row: a count is a sum too. Like a sum, nothing is checked unless all
    three fields have a column, and a row only when all three have a value.
    """
    names = (rule.start, rule.end, rule.days)
    fields = _mapped_fields(plan, names, specs, raw_table)
    if len(fields) < len(names):
        return None
    start, end, days = fields

    def what(name: T.Callable[[_MappedField], str]) -> str:
        return f"{name(days)} is not {_count_in_words(rule, name(start), name(end))}"

    conflict = _find_conflict(raw_table, fields, _days_are_broken(rule), what)
    if conflict is None:
        return None
    return _conflict_issue(
        "sum_conflict", describe_field_days(rule), [conflict], fields, raw_table
    )


def _check_tie(
    mapping: ColumnMapping,
    spec: FieldSpec,
    raw_table: RawTable,
    context: MappingContext,
    used_columns: set[str],
    ranking_config: RankingConfig,
) -> MappingIssue | None:
    """
    An ambiguous issue when the chosen column cannot be told apart from another
    column: same name tier (1 to 3, so the names carry meaning) and same parse
    rate. Columns already used by other fields do not count. A column that did
    not fit on a full shortlist counts like any other.

    For long text only two exact names tie: every column parses, and it is what
    the texts say that tells the others apart.
    """
    field_context = None
    for candidate_field in context.fields:
        if candidate_field.field_name == mapping.field_name:
            field_context = candidate_field
    if field_context is None or mapping.source_column is None:
        return None
    candidates = list(field_context.candidates)
    if mapping.reading:
        # The context was measured before a person said how to read the
        # field, which may have left out the chosen column as unreadable:
        # measure the columns again as they are read now.
        candidates = [
            assess_column(spec, raw_table, mapping.source_column, ranking_config)
        ]
    if field_context.further or mapping.reading:
        listed = {candidate.column for candidate in candidates}
        fuzzy_threshold = ranking_config.fuzzy_threshold_for(spec)
        for column in raw_table.columns:
            header = raw_table.renamed_columns.get(column, column)
            # A column whose name says nothing ties with none: skip its values.
            if (
                column not in listed
                and match_name(spec, header, fuzzy_threshold)[0] <= 3
            ):
                candidate = assess_column(spec, raw_table, column, ranking_config)
                if candidate.compatibility != "incompatible":
                    candidates.append(candidate)
    chosen = None
    for candidate in candidates:
        if candidate.column == mapping.source_column:
            chosen = candidate
    if chosen is None or chosen.name_tier > (1 if spec.is_long_text else 3):
        return None
    tied = []
    for candidate in candidates:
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
            f"({chosen.parse_rate:.2f}). The data alone cannot tell which one it is."
            + (
                ""
                if mapping.confirmed
                else f" The agent leaned towards `{chosen.column}`: {mapping.rationale}"
            )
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
    if not raw_table.n_rows:
        return None  # no values, so no bad ones; the run fails for that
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
            suggestion=f"Write every {spec.display_name} value as {_how_to_write(spec, raw_table, source)}.",
            # Measured again each time, as the column is read then: after a
            # person said how its values are written, they may all read.
            topic=f"values: {mapping.source_column}",
        )
    for column in raw_table.columns:
        header = raw_table.renamed_columns.get(column, column)
        if column == source or match_name(spec, header, fuzzy_threshold)[0] != 1:
            continue
        evidence = compute_evidence(spec, raw_table, column, fuzzy_threshold)
        if evidence.null_rate < 1.0 and evidence.parse_rate < min_parse_rate:
            examples = ", ".join(evidence.failed_examples)
            used = "no column" if source is None else f"`{source}`"
            who = ""
            if not mapping.confirmed:
                who = f"The agent used {used} instead: {mapping.rationale} "
            return MappingIssue(
                field_name=spec.field_name,
                kind="bad_values",
                candidates=[c for c in (column, source) if c is not None],
                message=(
                    f"`{column}` has the exact name of {spec.field_name}, but only {evidence.parse_rate:.0%} of its "
                    f"values parse, below the {min_parse_rate:.0%} this field requires. "
                    f"{who}Values that fail: {examples}."
                ),
                suggestion=_suggest_for_exact_name(
                    spec, column, source, _how_to_write(spec, raw_table, column)
                ),
                topic=f"values: {column}",
            )
    return None


def _how_to_write(spec: FieldSpec, raw_table: RawTable, column: str) -> str:
    """In a column whose header names a unit, plain numbers are in that unit."""
    return spec_for_column(spec, raw_table, column).parser.in_words()


def _suggest_for_exact_name(
    spec: FieldSpec, column: str, source: str | None, how: str
) -> str:
    """
    What to do about a column that has a field's exact name but not its values.
    With another column in its place, it is more likely misnamed than broken.
    """
    name = spec.display_name
    values = f"write every value in it as {how}"
    if source is not None:
        return (
            f"If `{source}` holds {name}, confirm it, and from now on name it {name!r} and `{column}` "
            f"after what it holds. Only if `{column}` is the right one, {values}."
        )
    if spec.required:
        return f"If `{column}` holds {name}, {values}. Otherwise give it another name, and add a column for {name}."
    return f"If `{column}` holds {name}, {values}. Otherwise give it another name; {name} is optional."


def _left_out_by_name(
    mapping: ColumnMapping,
    spec: FieldSpec,
    raw_table: RawTable,
    used_columns: set[str],
    threshold: float,
    ranking_config: RankingConfig,
) -> tuple[list[str], set[str]]:
    """
    The unused columns that fit an optional field left without a column by
    their name and values: one with its exact name, or, when the agent was not
    sure, one with a similar name. Also returns every unused column whose name
    is that close, fitting or not, since those are judged by their name only.
    """
    if mapping.source_column is not None or spec.required:
        return [], set()
    sure = mapping.confidence >= threshold
    fuzzy_threshold = ranking_config.fuzzy_threshold_for(spec)
    named: list[str] = []
    close: set[str] = set()
    for column in raw_table.columns:
        if column in used_columns:
            continue
        header = raw_table.renamed_columns.get(column, column)
        tier = match_name(spec, header, fuzzy_threshold)[0]
        if tier <= (1 if sure else 3):
            close.add(column)
            candidate = assess_column(spec, raw_table, column, ranking_config)
            if candidate.compatibility == "compatible":
                named.append(column)
    return named, close


def _check_left_out(
    mapping: ColumnMapping,
    spec: FieldSpec,
    raw_table: RawTable,
    used_columns: set[str],
    threshold: float,
    ranking_config: RankingConfig,
    by_name: tuple[list[str], set[str]],
    asked_columns: set[str],
) -> MappingIssue | None:
    """
    An ambiguous issue when an optional field is left without a column although
    an unused one fits by its name and values (``by_name``, from
    :func:`_left_out_by_name`). Nobody would notice the missing values.

    A column may also fit by its values alone, whatever its name: when the
    agent was not sure, any column whose values fit (see
    :func:`_fits_by_values`); when it was, only one whose values could hardly
    be anything else. A column that another question already asks about, or
    that fits another left-out field by its name, is left to that question, as
    far as its values go.
    """
    named, close = by_name
    if mapping.source_column is not None or spec.required:
        return None
    sure = mapping.confidence >= threshold
    by_values = [
        column
        for column in raw_table.columns
        if column not in used_columns
        and column not in close
        and column not in asked_columns
        and _fits_by_values(spec, raw_table, column, ranking_config, sure)
    ]
    fitting = named + by_values
    if not fitting:
        return None
    reasons = []
    if named:
        reasons.append(f"{_listed(named)} {_has(named)} a name and values that fit it")
    if by_values:
        reasons.append(f"{_listed(by_values)} {_has(by_values)} values that fit it")
    unused = f"{'are' if len(fitting) > 1 else 'is'} not used"
    if len(reasons) > 1:
        unused = "none of them is used"
    names = _listed(fitting)
    plural = len(fitting) > 1
    who = ""
    if not mapping.confirmed:
        reason = mapping.rationale.strip() or "no reason given"
        who = f" The agent found no column for it ({mapping.confidence:.2f}): {reason}"
    return MappingIssue(
        field_name=spec.field_name,
        kind="ambiguous",
        candidates=fitting,
        message=(
            f"{spec.field_name} would stay empty, although {' and '.join(reasons)}"
            f"{',' if len(reasons) > 1 else ''} and {unused}.{who}"
        ),
        suggestion=(
            f"Say whether {names} {'hold' if plural else 'holds'} {spec.display_name}. If not, the file can stay "
            "as it is: the field is optional."
        ),
    )


def _listed(columns: list[str]) -> str:
    return " and ".join(f"`{column}`" for column in columns)


def _has(columns: list[str]) -> str:
    return "have" if len(columns) > 1 else "has"


def _fits_by_values(
    spec: FieldSpec,
    raw_table: RawTable,
    column: str,
    ranking_config: RankingConfig,
    sure: bool,
) -> bool:
    """
    Whether the values of a column say that it may hold a field, whatever its
    name. Never for free text: every column parses as text.

    When the agent was not sure, values that fit are enough. When it was, a
    question has to be worth it: only a field that takes few values or values
    of one pattern (choices, or text matching a regex) counts, and only a column
    whose values all parse and are not all the same. Plain numbers and dates
    fit far too many columns that hold something else.
    """
    parser = spec.parser
    if isinstance(parser, StrParser) and parser.regex is None:
        return False
    if not sure:
        candidate = assess_column(spec, raw_table, column, ranking_config)
        return candidate.compatibility == "compatible"
    if not isinstance(parser, (EnumParser, StrParser)):
        return False
    parser = spec_for_column(spec, raw_table, column).parser
    values = set()
    for raw in raw_table.df[column].to_list():
        result = parser.parse(raw)
        if result.is_null:
            continue
        if not result.ok:
            return False
        values.add(result.value)
    return len(values) >= 2


def _check_empty_column(
    mapping: ColumnMapping,
    spec: FieldSpec,
    raw_table: RawTable,
    validation_config: ValidationConfig,
) -> MappingIssue | None:
    """
    An issue when the column of a required field holds nothing (no_candidate)
    or hardly anything (bad_values): the information is missing all the same.
    """
    column = mapping.source_column
    if not spec.required or column not in raw_table.columns or not raw_table.n_rows:
        return None
    values = raw_table.df[column].to_list()
    parser = spec_for_column(spec, raw_table, column).parser
    results = [parser.parse(raw) for raw in values]
    filled = sum(not result.is_null for result in results)
    # A value that cannot be read is loaded as empty under these policies.
    unread = 0
    if spec.on_parse_error in (Policy.SET_NULL, Policy.WARN):
        unread = sum(not result.ok and not result.is_null for result in results)
    if filled == 0:
        return MappingIssue(
            field_name=spec.field_name,
            kind="no_candidate",
            candidates=[column],
            message=f"required field {spec.field_name} has no values: `{column}` is empty in every row",
            suggestion=f"fill in {column!r}, or add the column that holds {spec.display_name}",
            sender_text=f"The column {raw_table.in_words(column)} is there, but it is empty.",
        )
    rate = validation_config.min_filled_rate
    blank = len(values) - filled
    if (filled - unread) / len(values) < rate and unread > blank:
        # Written, but in a way the field cannot read: that is what to fix.
        how = _how_to_write(spec, raw_table, column)
        return MappingIssue(
            field_name=spec.field_name,
            kind="bad_values",
            candidates=[column],
            message=(
                f"required field {spec.field_name} would be mostly empty: `{column}` has a value in "
                f"{filled} of {len(values)} rows, but {unread} of them cannot be read and would be "
                "loaded empty"
            ),
            suggestion=(
                f"Write every {spec.display_name} value as {how}"
                f"{f', and fill in the {blank} empty rows' if blank else ''}."
            ),
            topic=f"filled: {column}",
            sender_text=(
                f"Too few of its values can be read: {unread} of the {filled} written cannot be"
                f"{f', and {blank} rows are empty' if blank else ''}. Please write every value "
                f"as {how}{' and fill in the empty ones' if blank else ''}."
            ),
        )
    if (filled - unread) / len(values) < rate:
        kept, unreadable = filled - unread, ""
        if unread:
            unreadable = f"; {unread} more cannot be read and would be loaded empty"
        return MappingIssue(
            field_name=spec.field_name,
            kind="bad_values",
            candidates=[column],
            message=(
                f"required field {spec.field_name} is mostly missing: `{column}` has a value "
                f"in only {kept} of {len(values)} rows{unreadable}"
            ),
            suggestion=f"fill in {column!r} where {spec.display_name} is known, or say which column holds it",
            topic=f"filled: {column}",
            sender_text=(
                f"Most of it is missing: only {kept} of {len(values)} rows have a value"
                f"{' that we can read' if unread else ''}. Please fill in "
                "the others, or tell us which column holds it."
            ),
        )
    return None


def _check_header(
    mapping: ColumnMapping, spec: FieldSpec, raw_table: RawTable
) -> MappingIssue | None:
    """
    An unclear_values issue when the header gives the numbers another unit,
    size, or currency than the field has, and code cannot convert them.
    """
    column = mapping.source_column
    if column not in raw_table.columns:
        return None
    conflict = header_conflict(spec, raw_table, column)
    if conflict is None:
        return None
    read = spec_for_column(spec, raw_table, column).parser.in_words()
    named = _two_currencies(conflict, spec, raw_table, column)
    if named:
        also = conflict.partition(", and ")[2].removeprefix("in ")
        message = (
            f"the header `{column}` names more than one currency ({', '.join(named)}), and "
            f"{spec.field_name} is read {read}; which one its numbers are in is "
            f"unclear{f' (it also names {also})' if also else ''}; they would be loaded as they stand"
        )
    else:
        message = (
            f"the header `{column}` says its numbers are {conflict}, which is not how {spec.field_name} "
            f"is read ({read}); they would be loaded as they stand"
        )
    return MappingIssue(
        field_name=spec.field_name,
        kind="unclear_values",
        candidates=[column],
        message=message,
        suggestion=f"Convert the values of {column!r} to what {spec.display_name} is kept in, and name the column accordingly.",
        sender_text=_header_words(conflict, spec, raw_table, column),
    )


def _two_currencies(
    conflict: str, spec: FieldSpec, raw_table: RawTable, column: str
) -> list[str]:
    """
    The currencies of a conflict such as "in KRW or USD" when the header names
    the field's own as well as another; not for one sign such as ¥ (CNY or JPY).
    """
    codes = conflict.partition(", and ")[0]
    named = codes[3:].split(" or ") if codes.startswith("in ") else []
    header = raw_table.renamed_columns.get(column, column)
    if (
        len(named) > 1
        and all(len(c) == 3 and c.isupper() for c in named)
        and isinstance(spec.parser, FloatParser)
        and header_names_own_currency(spec.parser, header)
    ):
        return named
    return []


def _header_words(
    conflict: str, spec: FieldSpec, raw_table: RawTable, column: str
) -> str:
    """What the header of a column leaves unclear, for the sender of the file."""
    if conflict == SHARES:
        return (
            "The header says '%', but no value is above 1. Please tell us whether 0.5 means 0.5% or 50%, "
            "or write the percentages with their sign, such as 12.5%."
        )
    if conflict == PERCENT_CELLS:
        return (
            "The header says '%', and the numbers are number cells, some above 1. A cell that shows 19% "
            "holds 0.19, so we cannot tell whether 19 means 19% or 1900%. Please tell us, or write the "
            "percentages as text with their sign, such as 19%."
        )
    if conflict == PERCENT_AMONG_TEXT:
        return (
            "The header says '%', and the column mixes number cells and text. A cell that shows 12.5% "
            "holds 0.125, while the text 12.5 means 12.5%, so the two cannot be read alike. Please write "
            "all of them the same way, best as text with their sign, such as 12.5%."
        )
    parser = spec.parser
    if (
        isinstance(parser, FloatParser)
        and conflict.count(" or ")
        and all(unit in parser.units for unit in conflict[3:].split(" or "))
    ):
        return f"The header names more than one unit ({conflict[3:]}). Please tell us which one the numbers are in."
    named = _two_currencies(conflict, spec, raw_table, column)
    if named:
        also = conflict.partition(", and ")[2].removeprefix("in ")
        more = f" It also names {also}: please tell us what that means." if also else ""
        return f"The header names more than one currency ({', '.join(named)}). Please tell us which one the numbers are in.{more}"
    how = spec_for_column(spec, raw_table, column).parser.in_words()
    return (
        f"The header says that the numbers are {conflict}, but we need {how}. "
        "Please convert them and change the header, or tell us if the header is wrong."
    )


def _check_currency_columns(
    plan: MappingPlan, specs: dict[str, FieldSpec], raw_table: RawTable
) -> list[MappingIssue]:
    """
    An unclear_values issue for every column that names another currency than
    the mapped amounts are kept in. Not for one that feeds a field: such a
    schema keeps the currency. Only fields that state their currency count, and
    only columns whose header does not already say that it is the right one.
    """
    mapped = {m.source_column: m.field_name for m in plan.mappings}
    free = [column for column in raw_table.columns if column not in mapped]
    # Amounts kept in the same currencies are one question for each column of codes.
    amounts: dict[tuple[str, tuple[str, ...]], list[str]] = {}
    seen: dict[tuple[str, tuple[str, ...]], ForeignCurrency] = {}
    # The amount columns by the currencies they are kept in, with the rows
    # where each has an amount: an empty one is loaded in no currency.
    groups: dict[tuple[str, ...], list[tuple[str, FloatParser, set[int]]]] = {}
    for column, name in mapped.items():
        parser = specs[name].parser if name in specs else None
        if column not in raw_table.columns or not isinstance(parser, FloatParser):
            continue
        read = spec_for_column(specs[name], raw_table, column).parser
        cells = raw_table.df[column].to_list()
        empty = {raw for raw in set(cells) if read.parse(raw).is_null}
        rows = {index for index, raw in enumerate(cells) if raw not in empty}
        groups.setdefault(tuple(parser.currency_symbols), []).append(
            (column, parser, rows)
        )
    for symbols, group in groups.items():
        parser = group[0][1]
        every = set().union(*(rows for _, _, rows in group))
        for foreign in find_foreign_currency(parser, raw_table, free, every):
            columns = [
                (column, rows)
                for column, own, rows in group
                if not header_rules_out(own, raw_table, column, foreign.currencies)
            ]
            if len(columns) > 1:
                # Only the amounts in rows of another currency are in question.
                columns = [
                    (column, rows)
                    for column, rows in columns
                    if find_foreign_currency(parser, raw_table, [foreign.column], rows)
                ]
            if not columns:
                continue
            if len(columns) < len(group):
                # Counted again on the rows of these amounts only.
                rows = set().union(*(rows for _, rows in columns))
                found = find_foreign_currency(parser, raw_table, [foreign.column], rows)
                if not found:
                    continue
                foreign = found[0]
            key = (foreign.column, symbols)
            amounts[key] = [column for column, _ in columns]
            seen[key] = foreign
    issues = []
    for key, columns in amounts.items():
        foreign, symbols = seen[key], key[1]
        names = ", ".join(f"{mapped[column]} (`{column}`)" for column in columns)
        expected = " or ".join(symbols)
        codes = ", ".join(foreign.currencies)
        amounts_in_words = " and ".join(map(raw_table.in_words, columns))
        issues.append(
            MappingIssue(
                field_name=None,
                kind="unclear_values",
                candidates=[foreign.column, *columns],
                message=(
                    f"`{foreign.column}` says {codes} in {foreign.n_rows} of "
                    f"{raw_table.n_rows} rows, which is not the currency of {names}; the amounts "
                    "would be loaded as they stand"
                ),
                suggestion=f"Give every amount in {expected}, or send the rows in other currencies separately.",
                sender_text=(
                    f"{raw_table.in_words(foreign.column)} says {codes} in {foreign.n_rows} of {raw_table.n_rows} rows, "
                    f"but we need the amounts in {amounts_in_words} in {expected}. Please convert them, or tell us if "
                    "they are in that currency already."
                ),
                topic=f"currency: {foreign.column}: {codes}",
            )
        )
    return issues


def _check_second_readings(
    plan: MappingPlan, specs: dict[str, FieldSpec], raw_table: RawTable
) -> list[MappingIssue]:
    """
    An unclear_values issue when dates could have day and month the other way
    round, and one when points could separate thousands: one question for all
    columns concerned, because a file is written in one way.
    """
    kinds: dict[str, list[tuple[str, FieldSpec]]] = {"dates": [], "numbers": []}
    names: dict[str, str] = {}
    answered = set()  # columns with a person's reading
    for mapping in plan.mappings:
        spec, column = specs.get(mapping.field_name), mapping.source_column
        if spec is None or column not in raw_table.columns:
            continue
        names[column] = mapping.field_name
        if mapping.reading and not mapping.reading.get("excel_serial"):
            answered.add(column)  # Excel day numbers have no day or month
        if _is_time(spec):
            kinds["dates"].append((column, spec))
        elif isinstance(spec.parser, (FloatParser, IntParser)):
            kinds["numbers"].append((column, spec))
    issues = []
    unused = [column for column in raw_table.columns if column not in names]
    for kind, mapped in kinds.items():
        found = find_second_readings(mapped, raw_table, unused)
        if not found:
            continue
        first = next((reading for reading in found if reading.against), found[0])
        columns = [reading.column for reading in found]
        listed = ", ".join(f"{names[column]} (`{column}`)" for column in columns)
        if kind == "dates":
            why = "nothing in the file, such as a day above 12, says which is right"
            suggestion = "Write the dates as 2026-10-25, so that day and month cannot be mixed up."
        else:
            why = "every number like it has three digits behind its only mark"
            suggestion = "Write the numbers without a mark for thousands, and say which mark is the decimal one."
        if first.against is not None:
            why = f"`{first.against}` makes sense only the other way"

        def no_comma_at(column: str, kind: str = kind) -> bool:
            return kind == "numbers" and _no_comma(raw_table, column)

        no_comma = any(no_comma_at(r.column) for r in found)
        pointed = [r.column for r in found if no_comma_at(r.column)]
        others = [
            f"--read {names[r.column]}={r.other}"
            for r in found
            if r.other is not None and not no_comma_at(r.column)
        ]
        # Read right is said the same way, not with --accept: that would also
        # say that each column is the right one, which is another question.
        right = " ".join(
            f"--read {names[r.column]}={r.way}" for r in found if r.way is not None
        )
        if_right = f"answer {right}" if right else "--accept them"
        hint = suggestion
        ways = _ways(found, mapped, answered, raw_table)
        if len({_comes_first(way) for way, _ in ways.values()}) > 1:
            now = ", ".join(f"`{column}` as {way}" for column, (way, _) in ways.items())
            why = f"{why}; and they are now read in different ways: {now}"
            hint = f"A file is written in one way: answer {_one_way(ways, names)}. {suggestion}"
        elif others:
            hint = (
                f"If they are written the other way, answer {' '.join(others)}; if they are read "
                f"right, {if_right}."
            )
            if pointed:
                hint += (
                    f" {' and '.join(map(raw_table.in_words, pointed))} cannot be read with a "
                    "decimal comma: its number cells among text have a decimal point."
                )
            hint += f" {suggestion}"
        elif no_comma:
            hint = (
                f"If they are read right, {if_right}; if not, ask for the file again: its "
                "number cells among text have a decimal point, so the column cannot be read "
                f"with a decimal comma. {suggestion}"
            )
        in_words = " and ".join(map(raw_table.in_words, columns))
        issues.append(
            MappingIssue(
                field_name=names[columns[0]] if len(columns) == 1 else None,
                kind="unclear_values",
                candidates=columns,
                message=(
                    f"{kind} in {listed} can be read in two ways: `{first.raw}` is read as "
                    f"{first.read_as}, but it could be {first.could_be}; {why}"
                ),
                suggestion=hint,
                sender_text=(
                    f"The {kind} in {in_words} can be read in two ways: `{first.raw}` could mean "
                    f"{first.read_as} or {first.could_be}. Please tell us which is right. {suggestion}"
                ),
                topic=f"{kind}: {first.against or ''}",
            )
        )
    return issues


def _ways(
    found: list[SecondReading],
    mapped: list[tuple[str, FieldSpec]],
    answered: set[str],
    raw_table: RawTable,
) -> dict[str, tuple[str, str]]:
    """
    How each column is read now and the other way: those in question, and
    those a person gave a reading for, which may be read another way.
    """
    asked = {r.column: (r.way, r.other) for r in found if r.way and r.other}
    ways = {}
    for column, spec in mapped:
        if column in asked:
            ways[column] = asked[column]
        elif column in answered:
            both = ways_of(spec)
            number = isinstance(spec.parser, FloatParser)
            typed = column in raw_table.date_columns or (
                number and column in raw_table.number_columns
            )
            if both is not None and not typed:
                ways[column] = both
    # A column that can take no decimal comma has no other way to offer.
    return {
        column: both
        for column, both in ways.items()
        if not ("1.234,56" in both and _no_comma(raw_table, column))
    }


def _no_comma(raw_table: RawTable, column: str) -> bool:
    """
    Whether numbers of the column can only be read with a decimal point: Excel
    number cells among text, or typed numbers among text, which keep no mark.
    """
    return raw_table.number_cells and (
        raw_table.file_format != "excel" or column in raw_table.number_cells_among_text
    )


def _one_way(ways: dict[str, tuple[str, str]], names: dict[str, str]) -> str:
    """The same reading for every column, once one way round and once the other."""
    choices = []
    for first in (True, False):
        answers = []
        for column, both in ways.items():
            pick = [way for way in both if _comes_first(way) == first]
            answers.append(f"--read {names[column]}={(pick or both)[0]}")
        choices.append(" ".join(answers))
    return " or ".join(dict.fromkeys(choices))


def _comes_first(way: str) -> bool:
    """
    Whether the day comes before the month, also in a format given as it is,
    such as %d/%m/%Y %Hh%M; or whether the comma is the decimal mark.
    """
    for day, month in (("DD", "MM"), ("%d", "%m"), ("%d", "%b"), ("%d", "%B")):
        if day in way and month in way:
            return way.index(day) < way.index(month)
    return way.endswith(",56")


#: Kinds of field whose columns could be swapped without any value failing:
#: dates with dates, numbers with numbers.
SWAP_KINDS = {
    "date": "dates",
    "datetime": "dates",
    "int": "numbers",
    "float": "numbers",
}


class _RulePart(T.NamedTuple):
    """
    One check of a rule between fields: a pair of an order or of sizes, a whole
    sum, or a whole count of days.
    """

    rule: tuple[T.Any, ...]  # its kind and settings, without the fields
    names: tuple[str, ...]  # its fields, each of which needs a column
    is_broken: T.Callable[..., bool]  # given their values, in this order
    free: int = 0  # leading fields that can change places, such as the parts of a sum

    def form(self, swap: T.Mapping[str, str]) -> tuple[T.Any, ...]:
        """What the check says, with some fields put in the place of others."""
        names = [swap.get(name, name) for name in self.names]
        return self.rule, frozenset(names[: self.free]), tuple(names[self.free :])


def _rule_parts(
    validation_config: ValidationConfig, specs: dict[str, FieldSpec]
) -> list[_RulePart]:
    """Every rule between fields, as the checks that the rules make."""
    parts = []
    for order in validation_config.field_orders:
        for pair in itertools.combinations(order, 2):
            parts.append(_RulePart(("order",), pair, _is_greater))
    for sizes in validation_config.field_sizes:
        rule, is_broken = ("sizes", sizes.tolerance), _size_is_broken(sizes)
        for pair in itertools.combinations(sizes.smallest_first, 2):
            parts.append(_RulePart(rule, pair, is_broken))
    for field_sum in validation_config.field_sums:
        names = (*field_sum.parts, field_sum.total)
        rule, is_broken = ("sum", field_sum.tolerance), _sum_is_broken(field_sum)
        parts.append(_RulePart(rule, names, is_broken, len(field_sum.parts)))
    for days in validation_config.field_days:
        rule = ("days", days.offset, days.at_least_zero)
        names = (days.start, days.end, days.days)
        parts.append(_RulePart(rule, names, _days_are_broken(days)))
    return parts


class _Column(T.NamedTuple):
    """The values of a column as one field reads them, None where there is none."""

    values: list[T.Any]
    n_failed: int  # values that do not read as the field


def _breaks_more(
    part: _RulePart, chosen: list[_Column], swapped: list[_Column]
) -> bool:
    """
    Whether the swapped columns break a check in a row where the chosen ones
    keep it. Only rows where all fields have a value count, as in the checks.
    """
    rows = zip(*(c.values for c in chosen), *(c.values for c in swapped), strict=True)
    n = len(chosen)
    for row in rows:
        now, then = row[:n], row[n:]
        if any(value is None for value in then) or not part.is_broken(*then):
            continue
        if any(value is None for value in now) or not part.is_broken(*now):
            return True
    return False


def _check_swaps(
    plan: MappingPlan,
    specs: dict[str, FieldSpec],
    raw_table: RawTable,
    validation_config: ValidationConfig,
    ranking_config: RankingConfig,
    skipped: set[str],
) -> list[MappingIssue]:
    """
    An ambiguous issue on each of two mapped fields of the same kind (dates, or
    numbers) when their two columns could be the other way round, and nothing
    in the file favors the way they are: with the columns swapped,

    - no rule between fields breaks in a row where it holds now;
    - the names fit as well: the better name tier of the two pairings is not
      the chosen one's, or they are the same and so are the other tiers;
    - no more values fail to read.

    Only two fields that both take part in rules between fields, and that the
    rules treat differently, count: only for them are the rules meant to say
    which is which. Rules that say the same of both, such as two amounts that
    are never larger than the total, could never tell them apart, and a field
    without any rule is told from others by what it means, which is for the
    agents. Fields a person confirmed are left alone, but not those for which
    the person only said how the column is written: that says nothing about
    which column is which. Fields already in an issue (``skipped``) are left
    alone too. Whatever the confidence of the mapping: a guess between two
    columns is no answer.
    """
    parts = _rule_parts(validation_config, specs)
    columns = {
        m.field_name: m.source_column
        for m in plan.mappings
        if m.field_name in specs and m.source_column in raw_table.columns
    }
    open_fields = [
        m
        for m in plan.mappings
        if m.field_name in columns
        and m.field_name not in skipped
        and (not m.confirmed or m.only_read)
        and specs[m.field_name].parser.kind in SWAP_KINDS
    ]
    # Fields with the same parser, such as several dates, read a column alike.
    read: dict[tuple[str, str], _Column] = {}

    def column_of(name: str, column: str) -> _Column:
        parser = spec_for_column(specs[name], raw_table, column).parser
        key = (repr(parser), column)
        if key not in read:
            results = [parser.parse(raw) for raw in raw_table.df[column].to_list()]
            failed = sum(not r.ok and not r.is_null for r in results)
            read[key] = _Column([r.value for r in results], failed)
        return read[key]

    def tier(name: str, column: str) -> int:
        header = raw_table.renamed_columns.get(column, column)
        threshold = ranking_config.fuzzy_threshold_for(specs[name])
        return match_name(specs[name], header, threshold)[0]

    partners: dict[str, list[ColumnMapping]] = {}
    for one, other in itertools.combinations(open_fields, 2):
        a, b = one.field_name, other.field_name
        col_a, col_b = columns[a], columns[b]
        kinds = {SWAP_KINDS[specs[name].parser.kind] for name in (a, b)}
        if len(kinds) > 1 or col_a == col_b:
            continue
        swap = {a: b, b: a}
        involved = [part for part in parts if swap.keys() & {*part.names}]
        if not all(any(name in part.names for part in involved) for name in swap):
            continue  # a field without rules
        forms = Counter(part.form({}) for part in involved)
        if forms == Counter(part.form(swap) for part in involved):
            continue  # the rules say the same of both
        now = sorted([tier(a, col_a), tier(b, col_b)])
        then = sorted([tier(a, col_b), tier(b, col_a)])
        if now < then:
            continue  # the names fit better as they are
        failed_now = column_of(a, col_a).n_failed + column_of(b, col_b).n_failed
        if column_of(a, col_b).n_failed + column_of(b, col_a).n_failed > failed_now:
            continue  # the values read better as they are
        told = False
        for part in involved:
            if not set(part.names) <= columns.keys():
                continue  # a field without a column: nothing to check
            chosen = [column_of(name, columns[name]) for name in part.names]
            swapped = [
                column_of(name, columns[swap.get(name, name)]) for name in part.names
            ]
            if _breaks_more(part, chosen, swapped):
                told = True
                break
        if not told:
            partners.setdefault(a, []).append(other)
            partners.setdefault(b, []).append(one)
    # One question for each field, which names every column it could swap with.
    return [
        _swap_issue(mapping, partners[mapping.field_name], specs, raw_table)
        for mapping in open_fields
        if mapping.field_name in partners
    ]


def _swap_issue(
    mapping: ColumnMapping,
    partners: list[ColumnMapping],
    specs: dict[str, FieldSpec],
    raw_table: RawTable,
) -> MappingIssue:
    """
    An ambiguous issue on a field whose column could be swapped with that of
    each partner.
    """
    mappings = [mapping, *partners]
    columns = [str(m.source_column) for m in mappings]
    labels = [specs[m.field_name].display_name for m in mappings]

    def listed(items: T.Iterable[str]) -> str:
        *rest, last = items
        return f"{', '.join(rest)} and {last}"

    order = "either way round" if len(mappings) == 2 else "in another order"
    label = labels[0]
    return MappingIssue(
        field_name=mapping.field_name,
        kind="ambiguous",
        candidates=columns,
        message=(
            f"{listed(f'`{c}`' for c in columns)} could hold {listed(m.field_name for m in mappings)} "
            f"{order}: swapped, no rule between fields breaks in a row where it holds now, the names fit "
            "no worse, and no more values fail to read. Nothing in the file tells which is which. The "
            f"agent took `{columns[0]}` for {mapping.field_name} ({mapping.confidence:.2f}): {mapping.rationale}"
        ),
        suggestion=(
            f"Say which of {listed(f'`{c}`' for c in columns)} holds {label}, and name the columns "
            "after what they hold."
        ),
        sender_text=(
            f"{listed(map(raw_table.in_words, columns))} could hold {listed(labels)} {order}, and "
            f"nothing in the file tells which is which. Which of them holds {label}?"
        ),
    )


def _with_reasons(
    issues: list[MappingIssue], found: list[MappingIssue]
) -> list[MappingIssue]:
    """
    The issues of a plan, where an agent that gave no reason is helped out by
    what code found about the same field, or at least does not stay silent.
    The agents here must give one; a plan of another step, or one saved
    before they had to, may still lack it.
    """
    result = []
    for issue in issues:
        if not issue.message.strip():
            same = [
                other
                for other in found
                if (other.field_name, other.kind) == (issue.field_name, issue.kind)
            ]
            update = {"message": f"the agent reported {issue.kind} without a reason"}
            if same:
                candidates = list(
                    dict.fromkeys([*issue.candidates, *same[0].candidates])
                )
                update = {
                    "message": same[0].message,
                    "candidates": candidates,
                    "topic": same[0].topic,
                    "sender_text": same[0].sender_text,
                }
                if not issue.suggestion.strip():
                    update["suggestion"] = same[0].suggestion
            issue = issue.model_copy(update=update)
        result.append(issue)
    return result


def rechecked(issue: MappingIssue) -> bool:
    """
    Whether validation itself finds an issue again if it still holds: broken
    rules between fields, and what it asks about several columns at once.
    """
    return issue.kind in CONFLICT_KINDS or bool(issue.topic)


def _about_writing(issue: MappingIssue) -> bool:
    """
    Whether code asks how the values of columns are written, such as day and
    month, or their currency, and not which column holds a field.
    """
    return issue.kind == "unclear_values" and bool(issue.topic)


def _question(issue: MappingIssue) -> tuple[str, str]:
    """What makes two issues the same question to a person."""
    return issue.kind, issue.topic or issue.message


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
    - per mapping: a required field without a column, or with an empty one;
      confidence below the field's review threshold; then a rejected column (``review_rejected_columns``),
      or else a tie with another column, or an unused column that fits an
      optional field without one, by its name or by its values alone, checked
      after the other doubts (``review_ties``);
    - repeated identifier values, when the identifier's duplicate policy is ERROR;
    - a header or a column that gives amounts another unit or currency, and
      dates and numbers that could be read in two ways;
    - rows that break one of ``field_orders``, ``field_sums``, ``field_sizes``,
      or ``field_days``;
    - two dates or two numbers whose columns could be the other way round,
      with nothing in the file to say which way is right (``review_swaps``).

    What code only doubts goes to ``settled`` instead when a person confirmed
    the mapping: a column that is mostly empty, a rejected column, a tie, or an unused one. So do broken rules between fields
    and unclear values, when all fields concerned were confirmed and the person
    has seen the problem: then the plan comes with it in ``settled``. The other
    problems stay issues. A required field that a person confirmed to be missing
    is marked as final.

    :param context: the Mapping Context the plan was made from; the tie check
        reads its shortlists.
    :param ranking_config: the config that built ``context``; the rejected
        column check reads its minimum parse rates.
    :raises ValueError: if a rule between fields does not fit the schema.
    """
    if validation_config is None:
        validation_config = ValidationConfig()
    check_field_relations(field_def_enum, validation_config)
    if ranking_config is None:
        ranking_config = RankingConfig()
    specs = {
        spec.field_name: spec
        for spec in with_readings(iter_field_specs(field_def_enum), plan)
    }
    new_issues = _check_structure(plan, list(specs), raw_table.columns)
    settled: list[MappingIssue] = []
    seen = {_question(issue) for issue in plan.settled}
    asked = {issue.field_name for issue in plan.issues}
    if not validation_config.allow_column_reuse:
        new_issues.extend(_check_reused_columns(plan, specs, raw_table))
    # Optional fields without a column, checked once the other doubts are known.
    left_out: list[
        tuple[ColumnMapping, FieldSpec, set[str], float, list[MappingIssue]]
    ] = []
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
                    final=mapping.confirmed,
                )
            )
        doubts = settled if mapping.confirmed else new_issues
        empty = _check_empty_column(mapping, spec, raw_table, validation_config)
        if empty is not None and empty.kind == "no_candidate":
            # Whoever picked the column may not have known that it is empty.
            empty.final = mapping.confirmed and _question(empty) in seen
            new_issues.append(empty)
            continue
        if empty is not None:
            doubts.append(empty)
            continue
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
                    suggestion=f"Confirm that `{mapping.source_column}` holds {spec.display_name}, or say which column does, and name that column {spec.display_name!r}.",
                )
            )
            continue
        rejected = None
        if validation_config.review_rejected_columns:
            rejected = _check_rejected_columns(mapping, spec, raw_table, ranking_config)
        if rejected is not None:
            doubts.append(rejected)
        elif validation_config.review_ties:
            used = {
                m.source_column
                for m in plan.mappings
                if m.field_name != mapping.field_name and m.source_column
            }
            tie = _check_tie(mapping, spec, raw_table, context, used, ranking_config)
            if tie is not None:
                doubts.append(tie)
            elif mapping.field_name not in asked:
                left_out.append((mapping, spec, used, threshold, doubts))
    # After the other questions about columns, so that what they ask about a
    # column is not asked again for a field it might hold by its values. The
    # name fits of all left-out fields come first: each of them is asked
    # about, whichever field comes first in the plan.
    by_name = {
        mapping.field_name: _left_out_by_name(
            mapping, spec, raw_table, used, threshold, ranking_config
        )
        for mapping, spec, used, threshold, _ in left_out
    }
    # A field a person confirmed has no column asks nothing more: its name
    # fits are no one's question, and stay open to the others.
    confirmed_empty = {
        mapping.field_name for mapping, *_ in left_out if mapping.confirmed
    }
    for mapping, spec, used, threshold, doubts in left_out:
        asked_columns = {
            column
            for issue in (*plan.issues, *new_issues)
            if issue.field_name != mapping.field_name
            for column in issue.candidates
        }
        asked_columns.update(
            column
            for field_name, (named, _) in by_name.items()
            if field_name not in (mapping.field_name, *confirmed_empty)
            for column in named
        )
        issue = _check_left_out(
            mapping,
            spec,
            raw_table,
            used,
            threshold,
            ranking_config,
            by_name[mapping.field_name],
            asked_columns,
        )
        if issue is not None:
            doubts.append(issue)
    new_issues.extend(_check_identifier(plan, field_def_enum, raw_table))
    conflicts: list[MappingIssue | None] = []
    for mapping in plan.mappings:
        if mapping.field_name in specs:
            spec = specs[mapping.field_name]
            conflicts.append(_check_header(mapping, spec, raw_table))
    conflicts.extend(_check_currency_columns(plan, specs, raw_table))
    conflicts.extend(_check_second_readings(plan, specs, raw_table))
    for order in validation_config.field_orders:
        conflicts.append(_check_field_order(plan, order, specs, raw_table))
    for field_sum in validation_config.field_sums:
        conflicts.append(_check_field_sum(plan, field_sum, specs, raw_table))
    for sizes in validation_config.field_sizes:
        conflicts.append(_check_field_sizes(plan, sizes, specs, raw_table))
    for rule in validation_config.field_days:
        conflicts.append(_check_field_days(plan, rule, specs, raw_table))
    unconfirmed = {m.source_column for m in plan.mappings if not m.confirmed}
    for conflict in conflicts:
        if conflict is not None:
            # Two dates mixed up in the answers are a new question.
            decided = not unconfirmed & set(conflict.candidates)
            known = _question(conflict) in seen
            (settled if decided and known else new_issues).append(conflict)
    if validation_config.review_swaps:
        # Also the fields of the columns of a broken rule: that asks the same.
        # Not a question of how values are written, such as day and month:
        # whoever answers it has not said which column is which, so both are
        # asked at once.
        in_issues = set()
        for issue in (*plan.issues, *new_issues):
            if _about_writing(issue):
                continue
            in_issues.add(issue.field_name)
            if issue.field_name is None:
                in_issues |= {
                    m.field_name
                    for m in plan.mappings
                    if m.source_column in issue.candidates
                }
        new_issues.extend(
            _check_swaps(
                plan, specs, raw_table, validation_config, ranking_config, in_issues
            )
        )
    issues = _with_reasons(plan.issues, new_issues)
    reported = {(issue.field_name, issue.kind) for issue in plan.issues}
    worded = {_question(issue) for issue in issues}
    for issue in new_issues:
        known = (issue.field_name, issue.kind) in reported
        if issue.kind == "unclear_values":
            # An agent's doubt may be another one, and the person has to have seen both.
            known = _question(issue) in worded
            if known and issue.topic and issue.field_name is not None:
                # Asked before: worded as it stands now, such as after a reading.
                issues = [
                    issue if _question(old) == _question(issue) else old
                    for old in issues
                ]
        if issue.field_name is None and issue.topic:
            # Asked about one column before, and now about more: one question.
            issues = [
                old
                for old in issues
                if old.field_name is None or _question(old) != _question(issue)
            ]
        if issue.field_name is None or not known:
            issues.append(issue)
    # What was settled before and is not found again by code, such as a doubt of
    # an agent. A broken rule not found again is not broken any more.
    found = {(issue.field_name, issue.kind) for issue in (*settled, *issues)}
    words = {_question(issue) for issue in (*settled, *issues)}
    for issue in plan.settled:
        again = (issue.field_name, issue.kind) in found
        if issue.kind == "unclear_values":
            again = _question(issue) in words
        if not rechecked(issue) and (issue.field_name is None or not again):
            settled.append(issue)
    return MappingPlan(mappings=list(plan.mappings), issues=issues, settled=settled)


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


def _failed_rows(spec: FieldSpec, raw_table: RawTable, column: str) -> list[int]:
    # As the column is read: number cells with a decimal point, typed dates.
    parser = spec_for_column(spec, raw_table, column).parser
    row_nos = raw_table.df[ROW_NO_COLUMN].to_list()
    values = raw_table.df[column].to_list()
    return [
        row_no
        for row_no, raw in zip(row_nos, values, strict=True)
        if not parser.parse(raw).ok
    ]


def _repeated_values(
    spec: FieldSpec, raw_table: RawTable, column: str, live: set[int] | None = None
) -> dict[str, list[int]]:
    """
    The values of a column that repeat, with their rows, compared as the
    executor compares them: as read, so that 1200 and 1,200 are one value. A
    value is named as written, ``1200 / 1,200`` when it is written in several
    ways. Values that do not read are left to the executor's parse check.

    :param live: the positions of the rows to compare; all when None.
    """
    parser = spec_for_column(spec, raw_table, column).parser
    rows: dict[T.Any, list[int]] = {}
    texts: dict[T.Any, list[str]] = {}
    for index, (row_no, raw) in enumerate(
        zip(
            raw_table.df[ROW_NO_COLUMN].to_list(),
            raw_table.df[column].to_list(),
            strict=True,
        )
    ):
        if live is not None and index not in live:
            continue
        result = parser.parse(raw)
        if not result.ok or result.is_null:
            continue
        rows.setdefault(result.value, []).append(row_no)
        written = texts.setdefault(result.value, [])
        if raw.strip() not in written:
            written.append(raw.strip())
    return {
        " / ".join(texts[value]): row_nos
        for value, row_nos in rows.items()
        if len(row_nos) > 1
    }


def _evidence_for_duplicates(
    spec: FieldSpec, raw_table: RawTable, column: str, live: set[int] | None
) -> IssueEvidence:
    """
    Evidence for a repeated identifier: each repeated value with its rows, and
    those rows in full. Only the rows in ``live``, when given, count.
    """
    duplicates = _repeated_values(spec, raw_table, column, live)
    row_nos = sorted(row_no for rows in duplicates.values() for row_no in rows)
    header, rows = _sample_rows(
        raw_table, raw_table.columns, row_nos[:MAX_DUPLICATE_ROWS]
    )
    return IssueEvidence(
        duplicate_values=duplicates, sample_columns=header, sample_rows=rows
    )


def _excel_days(spec: FieldSpec, raw_table: RawTable, column: str) -> str | None:
    """
    How a column reads as Excel day numbers, such as ``46300 is 2026-10-05``,
    when nearly all its values are numbers that a date field does not read now
    but would read so; None otherwise. Only ever a hint: quantities in the
    40000s look the same, so code never reads them so of itself.
    """
    parser = spec_for_column(spec, raw_table, column).parser
    if not isinstance(parser, (DateParser, DatetimeParser)) or parser.excel_serial:
        return None
    as_days = parser.model_copy(update={"excel_serial": "1900"})
    cells = raw_table.df[column].to_list()
    filled = [raw.strip() for raw in cells if not parser.parse(raw).is_null]
    days = [
        text for text in filled if not parser.parse(text).ok and as_days.parse(text).ok
    ]
    if not days or len(days) < EXCEL_DAYS_RATE * len(filled):
        return None
    value = as_days.parse(days[0]).value
    with_time = isinstance(value, datetime.datetime) and value.time() != datetime.time()
    return (
        f"{days[0]} is {value:%Y-%m-%d %H:%M}"
        if with_time
        else f"{days[0]} is {value:%Y-%m-%d}"
    )


def _with_excel_days(
    issue: MappingIssue,
    spec: FieldSpec,
    raw_table: RawTable,
    plan: MappingPlan,
    ranking_config: RankingConfig,
) -> MappingIssue:
    """
    An issue of a date field that has no column, or whose values do not
    parse, with what to do when a column that may hold it writes its dates as
    Excel day numbers: a person can say so, and the sender can send dates.
    Only the columns of the field are looked at: those of the issue and the
    plan, then the unused ones named like it. The plan stays as it is.
    """
    if issue.final or not _is_time(spec) or EXCEL_SERIAL in issue.suggestion:
        return issue
    mapping = plan.get_mapping(spec.field_name)
    source = mapping.source_column if mapping is not None else None
    used = {m.source_column for m in plan.mappings}
    fuzzy_threshold = ranking_config.fuzzy_threshold_for(spec)
    named = [
        column
        for column in raw_table.columns
        if column not in used
        and match_name(
            spec, raw_table.renamed_columns.get(column, column), fuzzy_threshold
        )[0]
        <= 3
    ]
    for column in dict.fromkeys([*issue.candidates, source, *named]):
        if column not in raw_table.columns:
            continue
        example = _excel_days(spec, raw_table, column)
        if example is not None:
            break
    else:
        return issue
    name = spec.field_name
    answer = ["--read", f"{name}={EXCEL_SERIAL}"]
    if column != source:
        answer = ["--set", f"{name}={column}", *answer]
    looks = (
        f"`{column}` looks like dates written as Excel day numbers: {example}. Code does "
        "not read them so of itself, because other numbers, such as quantities, can look the same."
    )
    advice = f"If `{column}` holds {spec.display_name} as Excel day numbers, answer {shlex.join(answer)}."
    to_sender = (
        f"The column {raw_table.in_words(column)} seems to hold dates written as numbers, the way "
        f"Excel stores them: {example}. Please send them as dates: in Excel, format the column as a "
        "date before you save the file."
    )
    return issue.model_copy(
        update={
            "message": _and_then(issue.message, looks),
            "suggestion": _and_then(issue.suggestion, advice),
            "sender_text": _and_then(issue.sender_text, to_sender),
        }
    )


def _and_then(text: str, more: str) -> str:
    """Two texts as one, the first ending in a full stop."""
    text = text.strip()
    if text and not text.endswith((".", "?", "!")):
        text = f"{text}."
    return f"{text} {more}".lstrip()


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

    - ambiguous and unclear_values: the columns' evidence, pairwise comparisons, revealing rows;
    - no_candidate and bad_values: how every column fares for the field; for a
      date field, the first of them also says what to do when a column may
      hold its dates as Excel day numbers, in its message, its suggestion and
      its text for the sender;
    - duplicate_identifier: the repeated values and their rows.

    Issues without a known field, or of other kinds, are left as they are. So is
    the evidence of an order_conflict and a sum_conflict, which the checks
    themselves attach.
    """
    if ranking_config is None:
        ranking_config = RankingConfig()
    specs = {
        spec.field_name: spec
        for spec in with_readings(iter_field_specs(field_def_enum), plan)
    }
    issues = []
    # Excel day numbers are told once for a field, with its first issue.
    told = {
        issue.field_name for issue in plan.issues if EXCEL_SERIAL in issue.suggestion
    }
    for issue in plan.issues:
        spec = specs.get(issue.field_name or "")
        columns = [column for column in issue.candidates if column in raw_table.columns]
        evidence = issue.evidence
        if spec is not None:
            if issue.kind in ("ambiguous", "unclear_values") and columns:
                evidence = _evidence_for_columns(
                    spec, raw_table, columns, ranking_config
                )
            elif issue.kind in ("no_candidate", "bad_values"):
                evidence = _evidence_for_missing(spec, raw_table, ranking_config)
                if issue.kind == "bad_values" and columns:
                    evidence.failed_rows = _failed_rows(spec, raw_table, columns[0])
                if issue.field_name not in told:
                    issue = _with_excel_days(
                        issue, spec, raw_table, plan, ranking_config
                    )
                    if EXCEL_SERIAL in issue.suggestion:
                        told.add(issue.field_name)
            elif issue.kind == "duplicate_identifier" and columns:
                live = rows_left_for_duplicates(
                    field_def_enum, raw_table, plan, spec.field_name
                )
                evidence = _evidence_for_duplicates(spec, raw_table, columns[0], live)
        issues.append(issue.model_copy(update={"evidence": evidence}))
    return plan.model_copy(update={"issues": issues})
