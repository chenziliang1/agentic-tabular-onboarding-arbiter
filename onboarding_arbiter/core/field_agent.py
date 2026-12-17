"""
Field subagents: one agent per target field, run in parallel. Each studies its
own field in depth, cannot see the others, and leaves its work as files in the
dossier.

Entry point: :func:`run_field_agents`.
"""

from __future__ import annotations

import typing as T
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pydantic import BaseModel, Field
from strands import Agent
from strands.hooks import AfterToolCallEvent

from .agent import (
    AgentConfig,
    ModelSource,
    OnboardingSession,
    ToolCallLog,
    cross_field_facts,
    new_agent,
    start,
    sum_attempts,
    tool_summary,
)
from .candidates import Candidate, ColumnProfile, MappingContext
from .dossier import (
    Dossier,
    FieldAnalysis,
    FieldReport,
    measure_evidence,
)
from .field_spec import FieldSpec, iter_field_specs
from .mapping_plan import AgentRun
from .plan_validation import ValidationConfig
from .read_table import ROW_NO_COLUMN
from .templating import TEMPLATES_DIR, describe_model, render_template
from .workspace import TABLE_NAME

#: Default system prompt template of a field subagent.
FIELD_SYSTEM_PROMPT_TEMPLATE = TEMPLATES_DIR / "field_system_prompt.md.jinja"
#: Default user message template of a field subagent.
FIELD_USER_PROMPT_TEMPLATE = TEMPLATES_DIR / "field_user_prompt.md.jinja"


class FieldAgentConfig(BaseModel):
    """
    Settings of the field subagents. Business notes for the prompts come from
    :class:`~.agent.AgentConfig`, shared by every agent.
    """

    # fmt: off
    max_workers: int = Field(default=5, ge=1)  #: Subagents running at the same time.
    max_turns: int = Field(default=15, ge=1)  #: Most model turns of one subagent.
    max_attempts: int = Field(default=2, ge=1)  #: Times a subagent is started before its field counts as failed.
    system_prompt_template: Path | None = Field(default=None)  #: Replaces the default system prompt template.
    user_prompt_template: Path | None = Field(default=None)  #: Replaces the default user message template.
    # fmt: on


class FieldBrief(BaseModel):
    """
    What one subagent starts from: the part of the Mapping Context about its
    field, and every source column.
    """

    # fmt: off
    n_rows: int = Field(description="Number of data rows in the file, header excluded.")
    candidates: list[Candidate] = Field(description="Shortlist of source columns that could hold your field: compatible ones, best first, then partial ones. A column is left out when it is entirely empty or hardly any of its values parse as the field's type. An empty list means no column fits.")
    left_out: int = Field(description="How many more compatible columns fit as well but are not listed, because the shortlist is full. When it is not 0, look beyond the shortlist.")
    columns: list[ColumnProfile] = Field(description="A profile of every source column, in file order, whether or not it is on the shortlist.")
    # fmt: on


class SubagentsFailedError(RuntimeError):
    """
    Every subagent failed, which points at the model or its login, not the data.
    """


def build_field_system_prompt(
    spec: FieldSpec,
    other_specs: list[FieldSpec],
    tools: list[T.Any],
    *,
    agent_config: AgentConfig,
    field_agent_config: FieldAgentConfig,
    validation_config: ValidationConfig,
) -> str:
    """
    Render the system prompt of the subagent for one field.
    """
    return render_template(
        field_agent_config.system_prompt_template or FIELD_SYSTEM_PROMPT_TEMPLATE,
        spec=spec,
        other_specs=other_specs,
        tools=[tool_summary(agent_tool) for agent_tool in tools],
        table_name=TABLE_NAME,
        row_no_column=ROW_NO_COLUMN,
        context_fields=describe_model(FieldBrief),
        review_threshold=validation_config.review_threshold_for(spec),
        cross_field_notes=cross_field_facts(
            [spec, *other_specs], agent_config, validation_config
        ),
        extra_instructions=agent_config.extra_instructions,
    )


def build_field_user_prompt(
    spec: FieldSpec, context: MappingContext, field_agent_config: FieldAgentConfig
) -> str:
    """
    Render the user message of the subagent for one field.
    """
    field = next(f for f in context.fields if f.field_name == spec.field_name)
    brief = FieldBrief(
        n_rows=context.n_rows,
        candidates=field.candidates,
        left_out=field.left_out,
        columns=context.columns,
    )
    return render_template(
        field_agent_config.user_prompt_template or FIELD_USER_PROMPT_TEMPLATE,
        field_name=spec.field_name,
        context_json=brief.model_dump_json(indent=2),
    )


def _run_one_field(
    spec: FieldSpec,
    session: OnboardingSession,
    context: MappingContext,
    model: ModelSource,
    dossier: Dossier,
    *,
    agent_config: AgentConfig,
    field_agent_config: FieldAgentConfig,
    validation_config: ValidationConfig,
    extra_tools: list[T.Any],
) -> AgentRun:
    """
    Run one subagent, again if it fails, and write its folder either way.
    """
    others = [s for s in session.specs.values() if s.field_name != spec.field_name]
    runs: list[AgentRun] = []
    for attempt in range(1, field_agent_config.max_attempts + 1):
        writer = dossier.open_field(spec.field_name)
        log = ToolCallLog()
        tools = [writer.write_note, *session.tools(), *extra_tools]

        def build(log: ToolCallLog = log, tools: list[T.Any] = tools) -> Agent:
            agent = new_agent(
                model,
                build_field_system_prompt(
                    spec,
                    others,
                    tools,
                    agent_config=agent_config,
                    field_agent_config=field_agent_config,
                    validation_config=validation_config,
                ),
                tools,
            )
            agent.add_hook(log.record, AfterToolCallEvent)
            return agent

        _, report, run = start(
            build,
            build_field_user_prompt(spec, context, field_agent_config),
            FieldReport,
            max_turns=field_agent_config.max_turns,
        )
        column = None if report is None else report.recommended_column
        if column is not None and column not in session.raw_table.columns:
            run.error = f"recommended column {column!r} does not exist"
            report = None
        runs.append(run)
        if report is not None or attempt == field_agent_config.max_attempts:
            break
        writer.abandon()
    run = sum_attempts(f"field:{spec.field_name}", runs)
    if report is not None:
        report = report.clipped()
    analysis = FieldAnalysis(
        field_name=spec.field_name,
        status="failed" if report is None else "ok",
        error=run.error,
        report=report,
    )
    evidence = measure_evidence(
        spec, session.raw_table, context, report, session.ranking_config
    )
    writer.finish(analysis, evidence, log.calls, run)
    return run


def run_field_agents(
    session: OnboardingSession,
    context: MappingContext,
    model: ModelSource,
    dossier: Dossier,
    *,
    agent_config: AgentConfig | None = None,
    field_agent_config: FieldAgentConfig | None = None,
    validation_config: ValidationConfig | None = None,
    extra_tools: list[T.Any] | None = None,
) -> list[AgentRun]:
    """
    Run one subagent per target field and wait for all of them. Their analyses
    are in the dossier; what is returned is only their cost, in schema order.

    One failed subagent does not stop the others: its folder says it failed,
    and the arbiter's gate sends its field to a person.

    :raises SubagentsFailedError: when every subagent failed.
    """
    specs = list(iter_field_specs(session.field_def_enum))
    field_agent_config = field_agent_config or FieldAgentConfig()

    def run_one(spec: FieldSpec) -> AgentRun:
        return _run_one_field(
            spec,
            session,
            context,
            model,
            dossier,
            agent_config=agent_config or AgentConfig(),
            field_agent_config=field_agent_config,
            validation_config=validation_config or ValidationConfig(),
            extra_tools=list(extra_tools or []),
        )

    with ThreadPoolExecutor(max_workers=field_agent_config.max_workers) as pool:
        runs = list(pool.map(run_one, specs))
    if all(run.error for run in runs):
        raise SubagentsFailedError(
            f"all {len(runs)} subagents failed; the first one with: {runs[0].error}"
        )
    return runs
