import pytest
from pydantic import ValidationError

from onboarding_arbiter.core.mapping_plan import (
    AgentRun,
    IssueEvidence,
    MappingIssue,
    MappingOutcome,
    MappingPlan,
    ToolUsage,
)
from tests.fixtures import mapping


def test_confidence_bounds():
    with pytest.raises(ValidationError):
        mapping("quantity", "Qty", confidence=1.2)


def test_plan_helpers():
    plan = MappingPlan(mappings=[mapping("quantity", "Qty")])
    assert plan.is_resolved is True
    assert plan.get_mapping("quantity").source_column == "Qty"
    assert plan.get_mapping("order_id") is None
    issue = MappingIssue(field_name="order_id", kind="ambiguous", message="?")
    assert MappingPlan(issues=[issue]).is_resolved is False
    assert issue.candidates == []
    assert issue.suggestion == ""
    assert issue.evidence is None


def test_issue_evidence_defaults():
    evidence = IssueEvidence()
    assert evidence.columns == []
    assert evidence.duplicate_values == {}


def test_agent_run_and_outcome():
    run = AgentRun(tools=[ToolUsage(name="a", calls=2), ToolUsage(name="b", calls=3)])
    assert run.tool_calls == 5
    outcome = MappingOutcome(plan=MappingPlan())
    assert outcome.agent_run is None


def test_combine_agent_runs():
    parts = [
        AgentRun(
            name="a",
            model_id="m1",
            turns=2,
            total_tokens=10,
            seconds=3.0,
            tools=[ToolUsage(name="t", calls=1)],
        ),
        AgentRun(
            name="b",
            model_id="m2",
            turns=1,
            total_tokens=5,
            seconds=4.0,
            stop_reason="end_turn",
            error="boom",
            tools=[ToolUsage(name="t", calls=2, errors=1)],
        ),
    ]
    total = AgentRun.combine(parts, seconds=4.5)
    assert (total.turns, total.total_tokens, total.seconds) == (3, 15, 4.5)
    assert total.model_id == "m1, m2"
    assert total.error == "b: boom"
    assert total.tool_calls == 3
    assert total.tools[0].errors == 1
    assert parts[0].tools[0].calls == 1  # the parts are left alone
    assert AgentRun.combine([], seconds=0.0).total_tokens == 0
