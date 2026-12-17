"""
The use cases with groups of fields through the whole arbitrated flow, with
scripted agents: correct ones reach the golden outcome, and two fields of one
group that are swapped by everyone are caught where code can know better.
"""

import pytest

from onboarding_arbiter.api import score_case
from onboarding_arbiter.use_cases import repair_requests, shipment_ledger
from tests.use_cases.golden_agents import run_golden

REPAIRS = (repair_requests.RepairFields, repair_requests.ONBOARDING_CONFIG)
SHIPMENTS = (shipment_ledger.ShipmentFields, shipment_ledger.ONBOARDING_CONFIG)
CASES = [(*REPAIRS, case) for case in repair_requests.GOLDEN_CASES]
CASES += [(*SHIPMENTS, case) for case in shipment_ledger.GOLDEN_CASES]


@pytest.mark.parametrize(
    "fields, config, case", CASES, ids=[case.filename for *_, case in CASES]
)
def test_correct_agents_reach_the_golden_outcome(fields, config, case, tmp_path):
    result = run_golden(fields, config, case, tmp_path)
    assert result.status == case.expected_status
    score = score_case(fields, case, result)
    assert score.correct_fields == score.fields
    names = [part.name for part in result.agent_run.parts]
    assert [f"group:{name}" for name in config.field_agent.groups] == [
        name for name in names if name.startswith("group:")
    ]
    grouped = sum(len(names) for names in config.field_agent.groups.values())
    assert sum(name.startswith("field:") for name in names) == len(fields) - grouped


def swapped(case, a, b):
    """The same mistake by the subagent and by the arbiter."""
    columns = {a: case.sources[b], b: case.sources[a]}
    reports = {field: dict(column=column) for field, column in columns.items()}
    return dict(reports=reports, decisions=columns)


@pytest.mark.parametrize(
    "case", repair_requests.GOLDEN_CASES[:3], ids=lambda c: c.filename
)
def test_dates_swapped_by_everyone_are_caught(case, tmp_path):
    swap = swapped(case, "reported_date", "completed_date")
    result = run_golden(*REPAIRS, case, tmp_path, **swap)
    assert [i.kind for i in result.plan.issues] == ["order_conflict"]


@pytest.mark.parametrize("sure", [True, False])
def test_a_misleading_header_does_not_beat_a_subagent_that_read(tmp_path, sure):
    """
    The two headers are swapped. The subagent read the texts; an arbiter that
    goes by the exact names instead has proved nothing.
    """
    case = repair_requests.GOLDEN_CASES[0]
    lines = case.path.read_text().splitlines()
    names = ("Problem Description", "Work Performed")
    header = [
        {names[0]: names[1], names[1]: names[0]}.get(name, name)
        for name in lines[0].split("\t")
    ]
    path = tmp_path / "swapped.tsv"
    path.write_text("\n".join(["\t".join(header), *lines[1:]]) + "\n")
    fields = ("problem_description", "work_performed")
    right = dict(zip(fields, names[::-1], strict=True))
    case = case.model_copy(update={"path": path, "sources": {**case.sources, **right}})
    doubt = {} if sure else dict(issue_kind="ambiguous", issue_candidates=list(names))
    result = run_golden(
        *REPAIRS,
        case,
        tmp_path,
        reports={field: dict(column=right[field], **doubt) for field in fields},
        decisions=dict(zip(fields, names, strict=True)),
    )
    assert result.status == "needs_review"
    score = score_case(REPAIRS[0], case, result)
    assert score.silent_errors == []
    assert set(fields) <= set(score.issue_fields)


def test_texts_swapped_by_everyone_are_not_caught(tmp_path):
    """A limit worth knowing: no rule of code can tell what a text is about."""
    case = repair_requests.GOLDEN_CASES[1]
    swap = swapped(case, "problem_description", "work_performed")
    result = run_golden(*REPAIRS, case, tmp_path, **swap)
    score = score_case(REPAIRS[0], case, result)
    assert sorted(score.silent_errors) == ["problem_description", "work_performed"]
