"""
Scripted subagents and an arbiter that know the golden answer of a file, with
single answers changed on request.
"""

from onboarding_arbiter.api import GoldenCase, OnboardingConfig, onboard
from tests.agents import decide, fields_of, group_report, read_all, report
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


def run_golden(
    field_def_enum,
    config: OnboardingConfig,
    case: GoldenCase,
    tmp_path,
    reports=None,
    decisions=None,
):
    """The whole arbitrated flow; ``reports`` and ``decisions`` change answers."""

    def script(turn):
        names = fields_of(turn)
        answers = {
            name: {**golden_report(case, name), **(reports or {}).get(name, {})}
            for name in names
        }
        if len(names) > 1:
            return group_report(**answers)
        if names:
            return report(**answers[names[0]])
        if turn.number == 1:
            return read_all(turn)
        return decide(**{**golden_decisions(case), **(decisions or {})})

    return onboard(
        field_def_enum,
        case.path,
        model=ScriptedModel(script),
        runs_dir=tmp_path / "runs",
        onboarding_config=config,
    )
