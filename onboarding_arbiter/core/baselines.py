"""
Simpler ways to map a file, to measure what the agents add. They are for the
evaluation only; :func:`~.pipeline.onboard` does not offer them as modes.

- ``names``: column names alone, by code.
- ``values``: column names plus whether the values fit, by code. Each field is
  looked at on its own, so whatever takes several columns to decide stays open.
- ``one_shot``: the first rows of the file and the whole schema in one message
  to a model, which has no tools and must fill in the complete mapping.
- ``per_field``: one message to a model per target field, with code's shortlist
  for that field alone. It has no tools and sees neither the other fields nor
  what was decided for them, so nothing is weighed across fields; it may say
  that it is not sure.

The first two need no model and give the same answer every time.

Entry point: :func:`baseline_step`, which returns a Mapping Step.
"""

from __future__ import annotations

import json
import time
import typing as T
from concurrent.futures import ThreadPoolExecutor

from pydantic import BaseModel, Field, field_validator, model_validator

from .agent import (
    MAX_ANSWER_ATTEMPTS,
    ModelSource,
    OnboardingSession,
    ask,
    cross_field_facts,
    new_agent,
    no_plan_returned,
    none_to_text,
    start,
)
from .candidates import (
    Candidate,
    ColumnProfile,
    FieldContext,
    MappingContext,
    assess_column,
)
from .field_agent import SubagentsFailedError
from .field_spec import FieldSpec
from .mapping_plan import (
    AgentRun,
    ColumnMapping,
    MappingIssue,
    MappingOutcome,
    MappingPlan,
)
from .pipeline import MappingStep, OnboardingConfig
from .read_table import clip_value
from .templating import TEMPLATES_DIR, describe_model, render_template

#: The baselines, simplest first.
Baseline = T.Literal["names", "values", "one_shot", "per_field"]
#: Those that need a model.
MODEL_BASELINES: tuple[Baseline, ...] = ("one_shot", "per_field")
#: Those made by code alone.
CODE_BASELINES: tuple[Baseline, ...] = ("names", "values")

#: System prompt template of the one-shot baseline.
ONE_SHOT_PROMPT_TEMPLATE = TEMPLATES_DIR / "one_shot_prompt.md.jinja"
#: Rows of the file the one-shot baseline shows.
ONE_SHOT_ROWS = 20
#: Characters shown of one cell.
ONE_SHOT_CELL_CHARS = 500
#: System prompt template of the per-field baseline.
PER_FIELD_PROMPT_TEMPLATE = TEMPLATES_DIR / "per_field_prompt.md.jinja"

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


class PerFieldContext(FieldContext):
    """
    The shortlist of the field as the per-field call is shown it: the same
    data, described for a call that has no tools and only one target field.
    """

    # fmt: off
    field_name: str = Field(description="The target field, described under Target field in the system prompt.")
    further: list[str] = Field(default_factory=list, description="Columns that could hold the field as well but did not fit on the shortlist, best first; of the last ones only a part of the values may parse. You are shown only their names, so you cannot check their values; keep that in mind before you conclude that the file has no column for the field.")
    # fmt: on


class PerFieldBrief(BaseModel):
    """
    What the per-field baseline is shown for its one target field: the part of
    the Mapping Context about it, as a field subagent starts from, but with only
    the names of the columns off its shortlist.
    """

    # fmt: off
    n_rows: int = Field(description="Number of data rows in the file, header excluded.")
    field: PerFieldContext = Field(description="The shortlist of the field.")
    columns: list[ColumnProfile] = Field(description="A profile of every column on the shortlist, in file order.")
    other_columns: list[str] = Field(description="The names of the other source columns, in file order, without their values. One that is named under further could still be the right one; the values of the others do not fit.")
    # fmt: on


class PerFieldAnswer(BaseModel):
    """
    The per-field answer for its one target field.
    """

    # fmt: off
    answer: T.Literal["column", "none", "unsure"] = Field(description="column: one source column holds the field; none: the file has no column for it; unsure: you cannot tell which column holds it, or whether one does.")
    source_column: str | None = Field(default=None, description="For column: its exact name. For unsure: the column you lean towards, or null. For none: null.")
    confidence: float = Field(ge=0.0, le=1.0, description="How sure you are, 0 to 1.")
    reason: str = Field(default="", description="Why, citing names and values; for unsure, which columns you hesitate between.")
    # fmt: on

    _texts = field_validator("reason", mode="before")(none_to_text)

    @model_validator(mode="after")
    def _column_is_named(self) -> PerFieldAnswer:
        # A failed validation is sent back to the model, which can mend it.
        if self.answer == "column" and not self.source_column:
            raise ValueError('the answer "column" needs its name in source_column')
        if self.answer == "none":
            self.source_column = None
        return self


def per_field_brief(spec: FieldSpec, context: MappingContext) -> PerFieldBrief:
    """
    The brief of one field: its shortlist, the profiles of the columns on it,
    and the names of all the others.
    """
    (field,) = [f for f in context.fields if f.field_name == spec.field_name]
    listed = {c.column for c in field.candidates}
    return PerFieldBrief(
        n_rows=context.n_rows,
        field=PerFieldContext(**dict(field)),
        columns=[p for p in context.columns if p.column in listed],
        other_columns=[p.column for p in context.columns if p.column not in listed],
    )


def build_per_field_prompts(
    spec: FieldSpec, context: MappingContext, config: OnboardingConfig
) -> tuple[str, str]:
    """
    The system prompt and the message of the per-field call about one field.
    """
    system_prompt = render_template(
        PER_FIELD_PROMPT_TEMPLATE,
        spec=spec,
        tools=[],
        context_fields=describe_model(PerFieldBrief),
        review_threshold=config.validation.review_threshold_for(spec),
        extra_instructions=config.agent.extra_instructions,
    )
    brief = per_field_brief(spec, context).model_dump_json(indent=2)
    message = (
        "What code worked out about the uploaded file:\n\n"
        f"```json\n{brief}\n```\n\nDecide `{spec.field_name}`."
    )
    return system_prompt, message


def _per_field_decision(
    spec: FieldSpec, answer: PerFieldAnswer | None, run: AgentRun
) -> ColumnMapping | MappingIssue:
    """
    A mapping or an issue from one per-field answer.
    """
    name = spec.field_name
    if answer is None:
        return MappingIssue(
            field_name=name,
            kind="other",
            message=f"the model gave no answer for this field: {run.error}",
            suggestion="retry the upload; if it keeps failing, report it to the platform team",
        )
    reason = answer.reason.strip()
    if answer.answer == "unsure":
        return MappingIssue(
            field_name=name,
            kind="ambiguous",
            candidates=[answer.source_column] if answer.source_column else [],
            message=reason or "the model was not sure and gave no reason",
            confidence=answer.confidence,
        )
    if answer.answer == "none" and spec.required:
        return MappingIssue(
            field_name=name,
            kind="no_candidate",
            message=reason or "the model found no column",
            confidence=answer.confidence,
        )
    # Plan validation asks about a column, or an optional field left out, of
    # low confidence.
    return ColumnMapping(
        field_name=name,
        source_column=answer.source_column,
        confidence=answer.confidence,
        rationale=reason or "the model gave no reason",
    )


def per_field_step(
    model: ModelSource, onboarding_config: OnboardingConfig | None = None
) -> MappingStep:
    """
    A Mapping Step that asks a model about each target field on its own, in
    parallel, as many at a time as there are field subagents. Each call sees
    that field and code's shortlist for it, has no tools, and knows nothing of
    the other calls, so a column can end up in two fields; plan validation
    catches that.

    :raises SubagentsFailedError: when every call broke off, such as by a
        network error.
    """
    config = onboarding_config or OnboardingConfig()

    def step(session: OnboardingSession, context: MappingContext) -> MappingOutcome:
        started = time.perf_counter()
        specs = list(session.specs.values())

        def decide(spec: FieldSpec) -> tuple[PerFieldAnswer | None, AgentRun]:
            system_prompt, message = build_per_field_prompts(spec, context, config)
            # As for one_shot, the turns after the first are for a reply in the
            # wrong format.
            _, answer, run = start(
                lambda: new_agent(model, system_prompt, []),
                message,
                PerFieldAnswer,
                max_turns=1 + MAX_ANSWER_ATTEMPTS,
            )
            run.name = f"field:{spec.field_name}"
            return answer, run

        with ThreadPoolExecutor(max_workers=config.field_agent.max_workers) as pool:
            results = list(pool.map(decide, specs))
        runs = [run for _, run in results]
        if all(run.stop_reason == "exception" for run in runs):
            raise SubagentsFailedError(
                f"all {len(runs)} calls failed; the first one with: {runs[0].error}"
            )
        decisions = [
            _per_field_decision(spec, answer, run)
            for spec, (answer, run) in zip(specs, results, strict=True)
        ]
        agent_run = AgentRun.combine(runs, seconds=time.perf_counter() - started)
        agent_run.name = "per_field"
        return MappingOutcome(plan=_plan(decisions), agent_run=agent_run)

    return step


def baseline_step(
    baseline: Baseline,
    model: ModelSource | None = None,
    onboarding_config: OnboardingConfig | None = None,
) -> MappingStep:
    """
    The Mapping Step of one baseline.

    :param model: needed by ``one_shot`` and ``per_field`` only.
    :raises ValueError: for an unknown baseline, or a missing model.
    """
    if baseline == "names":
        return names_step
    if baseline == "values":
        return values_step
    if baseline not in MODEL_BASELINES:
        raise ValueError(f"unknown baseline {baseline!r}")
    if model is None:
        raise ValueError(f"the {baseline} baseline needs a model")
    if baseline == "per_field":
        return per_field_step(model, onboarding_config)
    return one_shot_step(model, onboarding_config)
