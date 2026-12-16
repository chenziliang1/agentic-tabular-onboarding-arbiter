"""
The hard cases: the data really says what the golden answers claim, and the
deterministic part of the flow reaches the golden outcome with correct agents.
"""

import pytest

from onboarding_arbiter.api import (
    fixed_plan_step,
    iter_field_specs,
    onboard,
    read_table,
    score_case,
)
from onboarding_arbiter.use_cases.shipment_ledger import (
    DATA_DIR,
    GOLDEN_CASES,
    ONBOARDING_CONFIG,
    ShipmentFields,
)

SPECS = {spec.field_name: spec for spec in iter_field_specs(ShipmentFields)}


def parsed(case, field, column):
    table = read_table(case.path)
    return [SPECS[field].parser.parse(v).value for v in table.df[column].to_list()]


def test_every_file_and_field_has_an_answer():
    assert [c.filename for c in GOLDEN_CASES] == sorted(
        p.name for p in DATA_DIR.glob("*.tsv")
    )
    for case in GOLDEN_CASES:
        assert {*case.sources, *case.issue_fields} == set(SPECS)


@pytest.mark.parametrize("case", GOLDEN_CASES, ids=lambda case: case.filename)
def test_relations_hold_in_the_data(case):
    values = {f: parsed(case, f, c) for f, c in case.sources.items() if c is not None}
    for net, tax, gross in zip(
        values["net_amount"], values["tax_amount"], values["gross_amount"], strict=True
    ):
        assert net + tax == pytest.approx(gross)
    dates = [
        values[f] for f in ("order_date", "ship_date", "delivery_date") if f in values
    ]
    for row in zip(*dates, strict=True):
        assert list(row) == sorted(row)


def test_undecidable_dates_are_in_no_order():
    case = GOLDEN_CASES[3]
    a, b = (parsed(case, "order_date", c) for c in ("Date 1", "Date 2"))
    earlier = sum(x < y for x, y in zip(a, b, strict=True))
    assert earlier == len(a) / 2


@pytest.mark.parametrize("case", GOLDEN_CASES, ids=lambda case: case.filename)
def test_golden_plan_end_to_end(case):
    result = onboard(
        ShipmentFields,
        case.path,
        mapping_step=fixed_plan_step(case.plan()),
        onboarding_config=ONBOARDING_CONFIG,
    )
    assert result.status == case.expected_status
    score = score_case(ShipmentFields, case, result)
    assert score.correct_fields == score.fields
