"""
Field Spec: the declaration of one target field, the only place business
knowledge lives. A business declares its Target Schema as a Field Def Enum: an
``enum.Enum`` whose members are named after the fields and whose values are
:class:`FieldSpec`.

Also holds the column-name normalization shared by the schema self-check and
candidate ranking.

Entry point: :class:`FieldSpec`, and :func:`check_field_def_enum`, which every
Field Def Enum must pass.
"""

from __future__ import annotations

import enum
import re
import typing as T

from pydantic import BaseModel, ConfigDict, Field

from .parsers import AnyParser, StrParser

_SNAKE_CASE_PATTERN = re.compile(r"^[a-z][a-z0-9]*(_[a-z0-9]+)*$")
_CHUNK_SPLIT_PATTERN = re.compile(r"[\W_]+")
_CAMEL_TOKEN_PATTERN = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")


def tokenize_name(name: str) -> list[str]:
    """
    Split a column name into lowercase tokens: camelCase is split, and every
    non-alphanumeric character is a separator. Non-ASCII chunks (such as
    Chinese) stay whole.

    >>> tokenize_name("Order-ID ")
    ['order', 'id']
    >>> tokenize_name("unitPrice2")
    ['unit', 'price', '2']
    """
    tokens: list[str] = []
    for chunk in _CHUNK_SPLIT_PATTERN.split(name):
        if not chunk:
            continue
        if chunk.isascii():
            tokens.extend(part.lower() for part in _CAMEL_TOKEN_PATTERN.findall(chunk))
        else:
            tokens.append(chunk.lower())
    return tokens


def compact_name(name: str) -> str:
    """
    The tokens of :func:`tokenize_name` joined with nothing.

    >>> compact_name("Order-ID ")
    'orderid'
    """
    return "".join(tokenize_name(name))


class Policy(str, enum.Enum):
    """
    What to do when a cell or row fails a check.
    """

    # fmt: off
    ERROR = "error"  #: Fail the whole run.
    DROP_ROW = "drop_row"  #: Move the whole row to quarantine.
    SET_NULL = "set_null"  #: Set the cell to null and keep the row. Only for nullable fields.
    KEEP_FIRST = "keep_first"  #: For duplicates only: keep the earliest row, quarantine the others.
    WARN = "warn"  #: Keep the row and only record a finding.
    # fmt: on


class FieldSpec(BaseModel):
    """
    The full declaration of one target field. Threshold attributes left as None
    use the global value of :class:`~.candidates.RankingConfig` or
    :class:`~.plan_validation.ValidationConfig`, which resolve them.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # fmt: off
    field_name: str = Field()  #: snake_case name, equal to the enum member name; the result table column.
    display_name: str = Field()  #: Human-readable name, used in reports; also a tier 1 name.
    description: str = Field()  #: Business meaning shown to the agent, including how to tell it from similar fields.
    parser: AnyParser = Field()  #: Value parser and its tolerance for dirty values; decides the type.
    required: bool = Field()  #: The source file must have a column for this field.
    is_nullable: bool = Field(default=True)  #: Once mapped, cells may be empty.
    is_distinct: bool = Field(default=False)  #: Non-null values must be unique.
    is_identifier: bool = Field(default=False)  #: The primary key; exactly one per schema.
    is_long_text: bool = Field(default=False)  #: Free text written by people, sentences rather than words. Its columns are ranked by length, because any column parses as text.
    candidate_columns: tuple[str, ...] = Field(default=())  #: Column names that match exactly after normalization (tier 1).
    keywords: tuple[str, ...] = Field(default=())  #: Words that make a column name a likely match (tier 2).
    examples: tuple[str, ...] = Field(default=())  #: Values that belong to this field, as a file may write them; for long text one or two passages. They show what a description can only describe.
    counter_examples: dict[str, str] = Field(default_factory=dict)  #: Values that look like this field but belong elsewhere, each with what it is instead.
    on_parse_error: Policy = Field(default=Policy.DROP_ROW)  #: A non-empty cell fails to parse.
    on_null: Policy = Field(default=Policy.DROP_ROW)  #: A non-nullable field has an empty cell.
    on_duplicate: Policy = Field(default=Policy.ERROR)  #: A distinct field has a repeated value.
    min_parse_rate: float | None = Field(default=None)  #: Overrides the global minimum parse rate for candidates.
    fuzzy_threshold: float | None = Field(default=None)  #: Overrides the global tier 3 similarity threshold.
    review_threshold: float | None = Field(default=None)  #: Overrides the global confidence below which a mapping needs review.
    # fmt: on

    def tier1_names(self) -> tuple[str, ...]:
        """
        Names whose normalized form counts as an exact (tier 1) match:
        the field name, the display name, and :attr:`candidate_columns`.
        """
        return (self.field_name, self.display_name, *self.candidate_columns)

    def render_for_agent(self) -> str:
        """
        A multi-line description of this field for the agent's system prompt.
        Failure policies and thresholds are left out: they change how data is
        executed, not which column the field comes from.
        """
        lines = [
            f"field_name: {self.field_name}",
            f"display_name: {self.display_name}",
            f"description: {self.description}",
            f"value: {self.parser.describe()}",
            f"required: {_yes_no(self.required)}",
            f"nullable: {_yes_no(self.is_nullable)}",
            f"distinct: {_yes_no(self.is_distinct)}",
            f"identifier: {_yes_no(self.is_identifier)}",
            f"exact column names: {', '.join(self.tier1_names())}",
        ]
        if self.is_long_text:
            lines.append(
                "long text: yes, sentences written by people; what they say tells its column, not the type"
            )
        if self.keywords:
            lines.append(f"column name keywords: {', '.join(self.keywords)}")
        if self.examples:
            lines.append("example values, made up, not from this file:")
            lines += [f"- {_one_line(value)}" for value in self.examples]
        if self.counter_examples:
            lines.append("not this field, though it may look like it:")
            lines += [
                f"- {_one_line(value)} ({_one_line(reason)})"
                for value, reason in self.counter_examples.items()
            ]
        return "\n".join(lines)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _yes_no(flag: bool) -> str:
    if flag:
        return "yes"
    return "no"


class FieldDefEnumError(ValueError):
    """
    Raised by :func:`check_field_def_enum`; the message lists every violation.
    """


def _check_one_field(name: str, spec: FieldSpec) -> list[str]:
    errors: list[str] = []
    if spec.field_name != name:
        errors.append(
            f"{name}: member name differs from field_name {spec.field_name!r}"
        )
    if _SNAKE_CASE_PATTERN.match(spec.field_name) is None:
        errors.append(f"{name}: field_name {spec.field_name!r} is not snake_case")
    if spec.is_identifier:
        if not (spec.required and not spec.is_nullable and spec.is_distinct):
            errors.append(
                f"{name}: an identifier must be required, not nullable, and distinct"
            )
    if spec.is_long_text:
        if not isinstance(spec.parser, StrParser) or spec.parser.regex is not None:
            errors.append(f"{name}: long text needs a StrParser without a regex")
        if spec.is_distinct:
            errors.append(f"{name}: long text cannot be distinct")
    for example in spec.examples:
        parsed = spec.parser.parse(example)
        if not parsed.ok or parsed.is_null:
            errors.append(
                f"{name}: example {example!r} is no value of this field: "
                f"{parsed.error or 'it reads as empty'}"
            )
    both = set(spec.examples) & set(spec.counter_examples)
    if both:
        errors.append(f"{name}: both an example and a counter example: {sorted(both)}")
    if spec.on_null in (Policy.SET_NULL, Policy.KEEP_FIRST):
        errors.append(f"{name}: on_null cannot be {spec.on_null.value}")
    if spec.on_parse_error == Policy.KEEP_FIRST:
        errors.append(f"{name}: on_parse_error cannot be keep_first")
    if spec.on_parse_error in (Policy.SET_NULL, Policy.WARN) and not spec.is_nullable:
        errors.append(
            f"{name}: on_parse_error {spec.on_parse_error.value} needs a nullable field"
        )
    if spec.on_duplicate == Policy.SET_NULL:
        errors.append(f"{name}: on_duplicate cannot be set_null")
    thresholds = {
        "min_parse_rate": spec.min_parse_rate,
        "fuzzy_threshold": spec.fuzzy_threshold,
        "review_threshold": spec.review_threshold,
    }
    for threshold_name, threshold in thresholds.items():
        if threshold is not None and not 0.0 <= threshold <= 1.0:
            errors.append(f"{name}: {threshold_name} must be between 0 and 1")
    return errors


def check_field_def_enum(field_def_enum: type[enum.Enum]) -> None:
    """
    Check that a Field Def Enum is a valid Target Schema: every value is a
    :class:`FieldSpec` named after its member, policies fit the field, there is
    exactly one identifier, and no two fields share a tier 1 name.

    :raises FieldDefEnumError: listing every violation at once.
    """
    errors: list[str] = []
    specs: list[FieldSpec] = []
    for member in field_def_enum:
        if not isinstance(member.value, FieldSpec):
            errors.append(f"{member.name}: value is not a FieldSpec")
            continue
        specs.append(member.value)
        errors.extend(_check_one_field(member.name, member.value))

    identifiers = [spec.field_name for spec in specs if spec.is_identifier]
    if len(identifiers) != 1:
        errors.append(
            f"exactly one identifier field is required, found {len(identifiers)}: {identifiers}"
        )

    owners: dict[str, str] = {}
    for spec in specs:
        for tier1_name in spec.tier1_names():
            compact = compact_name(tier1_name)
            owner = owners.setdefault(compact, spec.field_name)
            if owner != spec.field_name:
                errors.append(
                    f"tier 1 name {tier1_name!r} of {spec.field_name} collides with {owner}"
                )

    if errors:
        message = "\n".join(f"- {error}" for error in errors)
        raise FieldDefEnumError(
            f"invalid field def enum {field_def_enum.__name__}:\n{message}"
        )


def iter_field_specs(field_def_enum: type[enum.Enum]) -> T.Iterator[FieldSpec]:
    """
    The field specs of a Field Def Enum, in declaration order.
    """
    for member in field_def_enum:
        yield member.value
