"""
What holds for the golden answers of every use case.
"""

import datetime
import re

import pytest
import xlsxwriter

from onboarding_arbiter.api import (
    build_mapping_context,
    fixed_plan_step,
    onboard,
    read_table,
)
from onboarding_arbiter.cli import LARGE_USE_CASES, USE_CASES, load_use_case
from onboarding_arbiter.core.field_spec import iter_field_specs
from onboarding_arbiter.core.notation import spec_for_column

CASES = [
    (suite, case)
    for suite in (
        load_use_case(name) for name in USE_CASES if name not in LARGE_USE_CASES
    )
    for case in suite.cases
]


@pytest.mark.parametrize("suite, case", CASES, ids=[case.filename for _, case in CASES])
def test_issue_kinds_name_every_issue_of_a_right_column(suite, case):
    """Scoring accepts such an issue as the right answer, and no other."""
    result = onboard(
        suite.schema,
        case.path,
        mapping_step=fixed_plan_step(case.plan()),
        onboarding_config=suite.config,
    )
    found = {i.field_name: i.kind for i in result.plan.issues if i.field_name}
    on_top = {name: kind for name, kind in found.items() if name in case.sources}
    named = {n: kind for n, kind in case.issue_kinds.items() if n in case.sources}
    assert on_top == named


@pytest.mark.parametrize("suite, case", CASES, ids=[case.filename for _, case in CASES])
def test_the_right_column_is_on_the_shortlist(suite, case):
    context = build_mapping_context(
        suite.schema, read_table(case.path), ranking_config=suite.config.ranking
    )
    for field in context.fields:
        listed = {candidate.column for candidate in field.candidates}
        right = {case.sources.get(field.field_name)} - {None}
        assert right | set(case.issue_fields.get(field.field_name, [])) <= listed


@pytest.mark.parametrize("suite, case", CASES, ids=[case.filename for _, case in CASES])
def test_the_same_data_from_excel(suite, case, tmp_path):
    """With true date cells, as a person who types dates into Excel gets them."""
    table = read_table(case.path)
    path = tmp_path / "same.xlsx"
    with xlsxwriter.Workbook(path) as workbook:
        sheet = workbook.add_worksheet()
        date_format = workbook.add_format({"num_format": "yyyy-mm-dd"})
        sheet.write_row(0, 0, table.columns)
        for c, name in enumerate(table.columns):
            for r, text in enumerate(table.df[name].to_list(), start=1):
                if re.fullmatch(r"\d{4}-\d\d-\d\d", text):
                    date = datetime.date.fromisoformat(text)
                    sheet.write_datetime(r, c, date, date_format)
                else:
                    sheet.write_string(r, c, text)
    results = [
        onboard(
            suite.schema,
            source,
            mapping_step=fixed_plan_step(case.plan()),
            onboarding_config=suite.config,
        )
        for source in (case.path, path)
    ]
    assert results[1].status == results[0].status == case.expected_status
    if results[0].typed_df is not None:
        assert results[1].typed_df.equals(results[0].typed_df)
    # A date cell is an ISO date with Excel's midnight: as written, as in the file.
    assert results[1].value_readings == results[0].value_readings


def _plainly(kind: str, text: str):
    """A text read the plainest way of its type, as written."""
    if kind == "int":
        return int(text)
    if kind == "float":
        return float(text)
    if kind == "bool":
        return {"true": True, "false": False}[text]
    if kind == "date":
        return datetime.date.fromisoformat(text[:10])
    if kind == "datetime":
        return datetime.datetime.fromisoformat(text)
    return text


@pytest.mark.parametrize("suite, case", CASES, ids=[case.filename for _, case in CASES])
def test_values_used_as_written_read_plainly(suite, case):
    """
    A value without conversions reads the plainest way of its type, and one
    with conversions is not written as the Normalized Table writes it.
    """
    table = read_table(case.path)
    for spec in iter_field_specs(suite.schema):
        for column in table.columns:
            parser = spec_for_column(spec, table, column).parser
            for raw in set(table.df[column].to_list()):
                result = parser.parse(raw)
                if not result.ok or result.is_null:
                    continue
                if result.conversions:
                    assert parser.to_canonical(result.value) != raw
                    continue
                plain = _plainly(parser.kind, raw)
                if isinstance(plain, datetime.datetime) and plain.tzinfo is None:
                    plain = plain.replace(tzinfo=result.value.tzinfo)
                assert plain == result.value, (spec.field_name, column, raw)
