"""
The sample files through the whole arbitrated flow, with scripted agents: when
the agents are right the gate must not get in the way, and when one of them
errs the result must be a question, never a silent wrong answer.
"""

import pytest

from onboarding_arbiter.api import score_case
from onboarding_arbiter.use_cases.distributor_sales import (
    GOLDEN_CASES,
    ONBOARDING_CONFIG,
    OrderFields,
    get_golden_case,
)
from tests.use_cases.golden_agents import run_golden


def run(case, tmp_path, **changes):
    return run_golden(OrderFields, ONBOARDING_CONFIG, case, tmp_path, **changes)


@pytest.mark.parametrize("case", GOLDEN_CASES, ids=lambda case: case.filename)
def test_correct_agents_reach_the_golden_outcome(case, tmp_path):
    result = run(case, tmp_path)
    assert result.status == case.expected_status
    kinds = sorted(issue.kind for issue in result.plan.issues)
    assert kinds == case.expected_issue_kinds
    score = score_case(OrderFields, case, result)
    assert score.correct_fields == score.fields


@pytest.mark.parametrize("case", GOLDEN_CASES, ids=lambda case: case.filename)
@pytest.mark.parametrize("field", [member.name for member in OrderFields])
def test_no_single_wrong_decision_gets_through(case, field, tmp_path):
    """Whatever other column the arbiter picks for one field, someone is asked."""
    context = run(case, tmp_path).context
    for column in [*(p.column for p in context.columns), None]:
        if column == case.sources.get(field, "-"):
            continue
        result = run(case, tmp_path, decisions={field: column})
        score = score_case(OrderFields, case, result)
        assert score.silent_errors == [], (field, column)
        # Dropping an optional field that has no column anyway is no error.
        assert result.status == "needs_review", (field, column)


@pytest.mark.parametrize("name", ["02-renamed.tsv", "06-large-clean.tsv"])
def test_a_nervous_subagent_does_not_block_a_clean_file(name, tmp_path):
    case = get_golden_case(name)
    rival = {"02-renamed.tsv": "Ship Dt", "06-large-clean.tsv": "Unit Price"}[name]
    field = "order_date" if name.startswith("02") else "amount"
    doubt = dict(issue_kind="ambiguous", issue_candidates=[case.sources[field], rival])
    result = run(case, tmp_path, reports={field: doubt})
    assert result.status == "success"
    outcomes = {r.field_name: r.outcome for r in result.rulings}
    assert outcomes[field] == "confirmed_by_code"


def test_a_false_alarm_about_values_is_checked_by_code(tmp_path):
    """98% of the dates parse, whatever subagent and arbiter say."""
    case = get_golden_case("07-large-sparse-errors.tsv")
    alarm = dict(issue_kind="bad_values", issue_candidates=["Order Date"])
    result = run(
        case, tmp_path, reports={"order_date": alarm}, decisions={"order_date": alarm}
    )
    assert result.status == "partial"


def test_everyone_wrong_together_is_caught_by_validation(tmp_path):
    """In 04 both agents pick Date 1; code knows Date 2 fits equally well."""
    case = get_golden_case("04-ambiguous.tsv")
    sure = dict(column="Date 1", issue_kind="none", issue_candidates=[])
    result = run(
        case, tmp_path, reports={"order_date": sure}, decisions={"order_date": "Date 1"}
    )
    assert [i.kind for i in result.plan.issues] == ["ambiguous"]
