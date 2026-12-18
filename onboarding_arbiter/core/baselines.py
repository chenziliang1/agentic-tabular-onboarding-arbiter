"""
Simpler ways to map a file, to measure what the agents add. They are for the
evaluation only; :func:`~.pipeline.onboard` does not offer them as modes.

- ``names``: column names alone, by code.
- ``values``: column names plus whether the values fit, by code. Each field is
  looked at on its own, so whatever takes several columns to decide stays open.
- ``one_shot``: the first rows of the file and the whole schema in one message
  to a model, which has no tools and must fill in the complete mapping.

The first two need no model and give the same answer every time.

Entry point: :func:`baseline_step`, which returns a Mapping Step.
"""

from __future__ import annotations

import json
import typing as T

from pydantic import BaseModel, Field, field_validator

from .agent import (
    MAX_ANSWER_ATTEMPTS,
    ModelSource,
    OnboardingSession,
    ask,
    cross_field_facts,
    new_agent,
    no_plan_returned,
    none_to_text,
)
from .candidates import Candidate, MappingContext, assess_column
from .field_spec import FieldSpec
from .mapping_plan import ColumnMapping, MappingIssue, MappingOutcome, MappingPlan
from .pipeline import MappingStep, OnboardingConfig
from .read_table import clip_value
from .templating import TEMPLATES_DIR, render_template

#: The baselines, simplest first.
Baseline = T.Literal["names", "values", "one_shot"]
#: Those made by code alone.
CODE_BASELINES: tuple[Baseline, ...] = ("names", "values")

#: System prompt template of the one-shot baseline.
ONE_SHOT_PROMPT_TEMPLATE = TEMPLATES_DIR / "one_shot_prompt.md.jinja"
#: Rows of the file the one-shot baseline shows.
ONE_SHOT_ROWS = 20
#: Characters shown of one cell.
ONE_SHOT_CELL_CHARS = 500

# Name tier of a column whose name says nothing about the field.
_NO_NAME_MATCH = 4


def _decide(
    spec: FieldSpec, candidates: list[Candidate], how: str
) -> ColumnMapping | MappingIssue:
    """
    The column with the best name, when there is exactly one.
    """
    named = [c for c in candidates if c.name_tier < _NO_NAME_MATCH]
    best: list[Candidate] = []
    if named:
        rank = min((c.name_tier, -c.name_score) for c in named)
        best = [c for c in named if (c.name_tier, -c.name_score) == rank]
    if len(best) > 1:
        return MappingIssue(
            field_name=spec.field_name,
            kind="ambiguous",
            candidates=[c.column for c in best],
            message=f"several columns match equally well by {how}",
        )
    if not best and spec.required:
        return MappingIssue(
            field_name=spec.field_name,
            kind="ambiguous" if candidates else "no_candidate",
            candidates=[c.column for c in candidates],
            message=f"no column can be singled out by {how}",
        )
    return ColumnMapping(
        field_name=spec.field_name,
        source_column=best[0].column if best else None,
        confidence=1.0,
        rationale=f"decided by {how}",
    )


def _plan(decisions: list[ColumnMapping | MappingIssue]) -> MappingPlan:
    return MappingPlan(
        mappings=[d for d in decisions if isinstance(d, ColumnMapping)],
        issues=[d for d in decisions if isinstance(d, MappingIssue)],
    )


def _assess(session: OnboardingSession, spec: FieldSpec) -> list[Candidate]:
    return [
        assess_column(spec, session.raw_table, column, session.ranking_config)
        for column in session.raw_table.columns
    ]


def names_step(session: OnboardingSession, context: MappingContext) -> MappingPlan:
    """
    A Mapping Step that goes by the column names alone.
    """
    decisions = []
    for spec in session.specs.values():
        # A column whose name says nothing is no candidate here: its values,
        # which might, are not looked at.
        named = [c for c in _assess(session, spec) if c.name_tier < _NO_NAME_MATCH]
        decisions.append(_decide(spec, named, "name"))
    return _plan(decisions)


def values_step(session: OnboardingSession, context: MappingContext) -> MappingPlan:
    """
    A Mapping Step that also asks whether the values of a column fit the field:
    they parse, are distinct when they have to be, and are long for long text.
    A required field takes the only column that fits, whatever its name.
    """
    decisions: list[ColumnMapping | MappingIssue] = []
    for spec in session.specs.values():
        fitting = []
        for candidate in _assess(session, spec):
            if candidate.compatibility != "compatible":
                continue
            if spec.is_distinct and candidate.distinct_rate != 1.0:
                continue
            long_enough = session.ranking_config.long_text_chars
            if spec.is_long_text and (candidate.median_length or 0) < long_enough:
                continue
            fitting.append(candidate)
        if spec.required and len(fitting) == 1:
            mapping = ColumnMapping(
                field_name=spec.field_name,
                source_column=fitting[0].column,
                confidence=1.0,
                rationale="the only column whose values fit",
            )
            decisions.append(mapping)
        else:
            decisions.append(_decide(spec, fitting, "name and values"))
    return _plan(decisions)


class OneShotField(BaseModel):
    """
    The one-shot answer for one target field.
    """

    # fmt: off
    field_name: str = Field(description="The target field.")
    source_column: str | None = Field(default=None, description="Exact source column name, or null when the file has none for this field.")
    reason: str = Field(default="", description="Why this column.")
    # fmt: on

    _texts = field_validator("reason", mode="before")(none_to_text)


class OneShotAnswer(BaseModel):
    """
    The complete mapping, filled in at once.
    """

    # fmt: off
    fields: list[OneShotField] = Field(description="Exactly one entry per target field.")
    # fmt: on


def one_shot_step(
    model: ModelSource, onboarding_config: OnboardingConfig | None = None
) -> MappingStep:
    """
    A Mapping Step that hands everything to a model at once. It is told the same
    facts about the fields as the agents are, but has no tools, no measurements
    of code, and no way to say that it is not sure.
    """
    config = onboarding_config or OnboardingConfig()

    def step(session: OnboardingSession, context: MappingContext) -> MappingOutcome:
        specs = session.specs
        prompt = render_template(
            ONE_SHOT_PROMPT_TEMPLATE,
            specs=list(specs.values()),
            tools=[],
            allow_column_reuse=config.validation.allow_column_reuse,
            cross_field_notes=cross_field_facts(
                specs.values(), config.agent, config.validation
            ),
            extra_instructions=config.agent.extra_instructions,
        )
        rows = session.raw_table.df.head(ONE_SHOT_ROWS).select(
            session.raw_table.columns
        )
        lines = [json.dumps(session.raw_table.columns, ensure_ascii=False)]
        for row in rows.iter_rows():
            cells = [clip_value(cell, ONE_SHOT_CELL_CHARS) for cell in row]
            lines.append(json.dumps(cells, ensure_ascii=False))
        message = (
            f"The file has {session.raw_table.n_rows} rows. The column names, then "
            f"the first {rows.height} rows:\n\n" + "\n".join(lines)
        )
        # One message is enough; the other turns are for a reply in the wrong
        # format, as many as the agents get.
        agent = new_agent(model, prompt, [])
        answer, run = ask(
            agent, message, OneShotAnswer, max_turns=1 + MAX_ANSWER_ATTEMPTS
        )
        run.name = "one_shot"
        if answer is None:
            return MappingOutcome(plan=no_plan_returned(run.error), agent_run=run)
        decisions: list[ColumnMapping | MappingIssue] = []
        for entry in answer.fields:
            spec = specs.get(entry.field_name)
            if entry.source_column is None and spec is not None and spec.required:
                issue = MappingIssue(
                    field_name=entry.field_name,
                    kind="no_candidate",
                    message=entry.reason.strip() or "the model found no column",
                )
                decisions.append(issue)
                continue
            mapping = ColumnMapping(
                field_name=entry.field_name,
                source_column=entry.source_column,
                confidence=1.0,
                rationale=entry.reason.strip() or "the model gave no reason",
            )
            decisions.append(mapping)
        return MappingOutcome(plan=_plan(decisions), agent_run=run)

    return step


def baseline_step(
    baseline: Baseline,
    model: ModelSource | None = None,
    onboarding_config: OnboardingConfig | None = None,
) -> MappingStep:
    """
    The Mapping Step of one baseline.

    :param model: needed by ``one_shot`` only.
    :raises ValueError: for an unknown baseline, or a missing model.
    """
    if baseline == "names":
        return names_step
    if baseline == "values":
        return values_step
    if baseline != "one_shot":
        raise ValueError(f"unknown baseline {baseline!r}")
    if model is None:
        raise ValueError("the one_shot baseline needs a model")
    return one_shot_step(model, onboarding_config)
