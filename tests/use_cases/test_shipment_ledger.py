"""
The hard cases: the data really says what the golden answers claim, and the
deterministic part of the flow reaches the golden outcome with correct agents.
"""

import itertools

import pytest

from onboarding_arbiter.api import (
    GoldenCase,
    fixed_plan_step,
    iter_field_specs,
    onboard,
    read_table,
    render_report,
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


def test_the_decoy_is_a_payment_term():
    """30 days after the order in every row: no delivery date."""
    case = GOLDEN_CASES[4]
    assert case.sources["delivery_date"] is None
    ordered = parsed(case, "order_date", case.sources["order_date"])
    due = parsed(case, "delivery_date", "Payment Due")
    assert {(b - a).days for a, b in zip(ordered, due, strict=True)} == {30}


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


def onboard_with(case, **dates):
    """One agent that gets everything right but the given dates, or leaves out others."""
    plan = case.plan()
    sources = {m.field_name: m.source_column for m in plan.mappings} | dates
    step = fixed_plan_step(
        GoldenCase(path=case.path, sources=sources, expected_status="success").plan()
    )
    return onboard(
        ShipmentFields,
        case.path,
        mapping_step=step,
        onboarding_config=ONBOARDING_CONFIG,
    )


@pytest.mark.parametrize("case", GOLDEN_CASES[:3], ids=lambda case: case.filename)
def test_every_mix_up_of_the_dates_is_caught(case):
    """Case 3 is the file where an agent once swapped two dates and nothing noticed."""
    dates = {f: c for f, c in case.sources.items() if f.endswith("_date") and c}
    for columns in itertools.permutations(dates.values()):
        mixed = dict(zip(dates, columns, strict=True))
        result = onboard_with(case, **mixed)
        if mixed == dates:
            assert result.status == "success"
            continue
        assert [i.kind for i in result.plan.issues] == ["order_conflict"]
        assert score_case(ShipmentFields, case, result).silent_errors == []
        report = render_report(result)
        assert "rows contradict the order of its fields" in report
        assert "**Rows from the file**" in report


@pytest.mark.parametrize("case", GOLDEN_CASES, ids=lambda case: case.filename)
def test_every_mix_up_of_the_amounts_is_caught(case):
    """
    The sum notices a wrong total. Net and tax swapped still add up: only their
    sizes tell, as they do for net and gross when tax has no column.
    """
    amounts = {f: c for f, c in case.sources.items() if f.endswith("_amount")}
    net, _, gross = (amounts[f] for f in ("net_amount", "tax_amount", "gross_amount"))
    mix_ups = [
        dict(zip(amounts, columns, strict=True))
        for columns in itertools.permutations(amounts.values())
    ]
    mix_ups.append({"net_amount": gross, "tax_amount": None, "gross_amount": net})
    for mixed in mix_ups:
        result = onboard_with(case, **mixed)
        kinds = {i.kind for i in result.plan.issues if i.field_name is None}
        if mixed == amounts:
            assert kinds == set()
            continue
        wrong_sum = mixed["gross_amount"] != gross and mixed["tax_amount"] is not None
        assert kinds == {"order_conflict"} | ({"sum_conflict"} if wrong_sum else set())
        assert result.status == "needs_review"
        wrong = {f for f in amounts if mixed[f] not in (amounts[f], None)}
        assert wrong <= set(score_case(ShipmentFields, case, result).issue_fields)
        report = render_report(result)
        assert "rows contradict the order of its fields" in report
        assert ("rows contradict a sum or a count of days" in report) == wrong_sum


@pytest.mark.parametrize("dates", [("Date 1", "Date 2"), ("Date 2", "Date 1")])
def test_a_guess_about_undecidable_dates_is_caught(dates):
    case = GOLDEN_CASES[3]
    result = onboard_with(case, order_date=dates[0], ship_date=dates[1])
    score = score_case(ShipmentFields, case, result)
    assert (result.status, score.silent_errors) == ("needs_review", [])
    assert score.correct_fields == score.fields
