"""
Small synthetic Target Schemas, tables, and plans for the core unit tests, so
that core tests never depend on a use case. Every spec function takes keyword
overrides of :class:`~onboarding_arbiter.core.field_spec.FieldSpec`.
"""

from __future__ import annotations

import enum
import typing as T
from pathlib import Path

from onboarding_arbiter.core.field_spec import FieldSpec
from onboarding_arbiter.core.mapping_plan import ColumnMapping, MappingPlan
from onboarding_arbiter.core.parsers import DateParser, IntParser, StrParser
from onboarding_arbiter.core.read_table import RawTable, read_table


def _spec(defaults: dict[str, T.Any], overrides: dict[str, T.Any]) -> FieldSpec:
    return FieldSpec(**{**defaults, **overrides})


def order_id_spec(**overrides: T.Any) -> FieldSpec:
    """
    The identifier: text, required, unique.
    """
    defaults = dict(
        field_name="order_id",
        display_name="Order ID",
        description="Order number.",
        parser=StrParser(),
        required=True,
        is_nullable=False,
        is_distinct=True,
        is_identifier=True,
    )
    return _spec(defaults, overrides)


def order_date_spec(**overrides: T.Any) -> FieldSpec:
    """
    An ISO date, required; "date" in a column name is a tier 2 hint.
    """
    defaults = dict(
        field_name="order_date",
        display_name="Order Date",
        description="Date the order was placed.",
        parser=DateParser(formats=("%Y-%m-%d",)),
        required=True,
        keywords=("date",),
    )
    return _spec(defaults, overrides)


def quantity_spec(**overrides: T.Any) -> FieldSpec:
    """
    A whole number, required, nullable unless overridden; "Qty" is a tier 1 name.
    """
    defaults = dict(
        field_name="quantity",
        display_name="Quantity",
        description="Cases sold.",
        parser=IntParser(),
        required=True,
        candidate_columns=("qty",),
    )
    return _spec(defaults, overrides)


def note_spec(**overrides: T.Any) -> FieldSpec:
    """
    Optional free text.
    """
    defaults = dict(
        field_name="note",
        display_name="Note",
        description="Free text.",
        parser=StrParser(),
        required=False,
    )
    return _spec(defaults, overrides)


def make_fields(*specs: FieldSpec, name: str = "Fields") -> type[enum.Enum]:
    """
    A Field Def Enum of the given specs; by default order_id, quantity, note.
    """
    if not specs:
        specs = (order_id_spec(), quantity_spec(), note_spec())
    return enum.Enum(name, {spec.field_name: spec for spec in specs})


def write_file(tmp_path: Path, text: str, name: str = "a.tsv") -> Path:
    """
    Write a UTF-8 text file under ``tmp_path`` and return its path.
    """
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def write_table(tmp_path: Path, text: str, name: str = "a.tsv") -> RawTable:
    """
    Write a file and read it as a Raw Table.
    """
    return read_table(write_file(tmp_path, text, name))


def mapping(
    field_name: str,
    source: str | None,
    confidence: float = 0.95,
    rationale: str = "test",
) -> ColumnMapping:
    """
    One mapping with a test rationale.
    """
    return ColumnMapping(
        field_name=field_name,
        source_column=source,
        confidence=confidence,
        rationale=rationale,
    )


def plan_of(**sources: str | None) -> MappingPlan:
    """
    A plan mapping each keyword's field to its value's column.
    """
    return MappingPlan(
        mappings=[mapping(field_name, source) for field_name, source in sources.items()]
    )


def ship_date_spec() -> FieldSpec:
    return FieldSpec(
        field_name="ship_date",
        display_name="Ship Date",
        description="Date shipped.",
        parser=DateParser(formats=("%Y-%m-%d",)),
        required=False,
        keywords=("ship",),
    )
