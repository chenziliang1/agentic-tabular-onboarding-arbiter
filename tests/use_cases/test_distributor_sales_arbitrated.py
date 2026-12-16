"""
The sample files through the whole arbitrated flow, with scripted agents: when
the agents are right the gate must not get in the way, and when one of them
errs the result must be a question, never a silent wrong answer.
"""

import pytest

from onboarding_arbiter.api import GoldenCase, onboard, score_case
from onboarding_arbiter.use_cases.distributor_sales import (
    GOLDEN_CASES,
    ONBOARDING_CONFIG,
    OrderFields,
    get_golden_case,
)
from tests.agents import decide, field_of, read_all, report
from tests.scripted_model import ScriptedModel


def golden_report(case: GoldenCase, field: str) -> dict:
    """What a correct subagent says about one field."""
    if field in case.sources:
        return dict(column=case.sources[field])
    columns, kind = case.issue_fields[field], case.issue_kind(field)
    column = columns[0] if kind == "bad_values" else None
    return dict(column=column, issue_kind=kind, issue_candidates=columns)


def golden_decisions(case: GoldenCase) -> dict:
    """What a correct arbiter decides."""
    decisions = dict(case.sources)
    for field, columns in case.issue_fields.items():
        decisions[field] = dict(
            issue_kind=case.issue_kind(field), issue_candidates=columns
        )
    return decisions


def run(case, tmp_path, reports=None, decisions=None):
    def script(turn):
        field = field_of(turn)
        if field is not None:
            return report(
                **{**golden_report(case, field), **(reports or {}).get(field, {})}
            )
        if turn.number == 1:
            return read_all(turn)
        return decide(**{**golden_decisions(case), **(decisions or {})})

    return onboard(
        OrderFields,
        case.path,
        model=ScriptedModel(script),
        runs_dir=tmp_path / "runs",
        onboarding_config=ONBOARDING_CONFIG,
    )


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
