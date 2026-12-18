"""
Field subagents, run in parallel: one agent per target field, or one for a group
of related fields that are only clear together, such as several dates. Each
studies its own fields in depth, cannot see the other agents, and leaves its
work as files in the dossier.

Entry point: :func:`run_field_agents`.
"""

from __future__ import annotations

import enum
import random
import re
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
from .candidates import ColumnProfile, FieldContext, MappingContext, RankingConfig
from .dossier import (
    Dossier,
    FieldAnalysis,
    FieldReport,
    FieldWriter,
    GroupReport,
    measure_evidence,
)
from .field_spec import FieldSpec, iter_field_specs
from .mapping_plan import AgentRun
from .parsers import DEFAULT_NULL_TOKENS
from .plan_validation import ValidationConfig
from .read_table import ROW_NO_COLUMN, RawTable, clip_value
from .templating import TEMPLATES_DIR, describe_model, render_template
from .workspace import TABLE_NAME

#: Default system prompt template of a field subagent.
FIELD_SYSTEM_PROMPT_TEMPLATE = TEMPLATES_DIR / "field_system_prompt.md.jinja"
#: Default user message template of a field subagent.
FIELD_USER_PROMPT_TEMPLATE = TEMPLATES_DIR / "field_user_prompt.md.jinja"

# A group name is also a folder name.
_GROUP_NAME = re.compile(r"[a-z][a-z0-9_]{0,59}")


class FieldAgentConfig(BaseModel):
    """
    Settings of the field subagents. Business notes for the prompts come from
    :class:`~.agent.AgentConfig`, shared by every agent.
    """

    # fmt: off
    groups: dict[str, tuple[str, ...]] = Field(default_factory=dict)  #: Related fields that one subagent studies together, by a name for the group, such as {"dates": ("order_date", "ship_date")}. Fields in no group get a subagent each.
    max_workers: int = Field(default=5, ge=1)  #: Subagents running at the same time.
    max_turns: int = Field(default=15, ge=1)  #: Most model turns of one subagent.
    max_attempts: int = Field(default=2, ge=1)  #: Times a subagent is started before its fields count as failed.
    system_prompt_template: Path | None = Field(default=None)  #: Replaces the default system prompt template.
    user_prompt_template: Path | None = Field(default=None)  #: Replaces the default user message template.
    # fmt: on


def check_field_groups(
    field_def_enum: type[enum.Enum], groups: dict[str, tuple[str, ...]]
) -> None:
    """
    Check that the groups fit the schema.

    :raises ValueError: if a group has a bad name, fewer than two fields, an
        unknown field, or a field that is listed twice or in another group too.
    """
    known = {spec.field_name for spec in iter_field_specs(field_def_enum)}
    taken: dict[str, str] = {}
    for group, names in groups.items():
        what = f"field group {group!r}"
        if _GROUP_NAME.fullmatch(group) is None:
            raise ValueError(f"{what}: use lowercase letters, digits and _ as its name")
        if len(names) < 2:
            raise ValueError(f"{what} needs two or more fields")
        unknown = [name for name in names if name not in known]
        if unknown:
            raise ValueError(f"{what} names unknown fields: {unknown}")
        for name in names:
            if name in taken:
                raise ValueError(
                    f"{what}: {name} is already in the group {taken[name]!r}"
                )
            taken[name] = group


class Assignment(T.NamedTuple):
    """
    What one subagent works on.
    """

    group: str | None  # None for a field on its own.
    specs: list[FieldSpec]

    @property
    def run_name(self) -> str:
        """The name of its :class:`~.mapping_plan.AgentRun`."""
        if self.group is None:
            return f"field:{self.specs[0].field_name}"
        return f"group:{self.group}"


def assign_fields(
    field_def_enum: type[enum.Enum], groups: dict[str, tuple[str, ...]]
) -> list[Assignment]:
    """
    One assignment per subagent, in the order of the schema's first fields.
    """
    specs = {spec.field_name: spec for spec in iter_field_specs(field_def_enum)}
    group_of = {name: group for group, names in groups.items() for name in names}
    assignments = []
    done = set()
    for name, spec in specs.items():
        group = group_of.get(name)
        if group is None:
            assignments.append(Assignment(None, [spec]))
        elif group not in done:
            done.add(group)
            members = [s for n, s in specs.items() if group_of.get(n) == group]
            assignments.append(Assignment(group, members))
    return assignments


#: Values shown of a column that is on none of a subagent's shortlists.
GLIMPSE_SAMPLES = 3
#: Characters shown of each of them.
GLIMPSE_CHARS = 60


class ColumnGlimpse(BaseModel):
    """
    What a subagent sees of a column that is on none of its shortlists.
    """

    # fmt: off
    column: str = Field(description="Exact source column name.")
    samples: list[str] = Field(description="Up to three different values, cut when long; none when the column is empty.")
    # fmt: on


def _glimpse(profile: ColumnProfile) -> ColumnGlimpse:
    values = [v for v in profile.samples if v is not None and v.strip()]
    values += [value for value, _ in profile.top_values]
    samples = list(dict.fromkeys(clip_value(v, GLIMPSE_CHARS) for v in values))
    return ColumnGlimpse(column=profile.column, samples=samples[:GLIMPSE_SAMPLES])


class FieldBrief(BaseModel):
    """
    What one subagent starts from: the part of the Mapping Context about its
    fields.
    """

    # fmt: off
    n_rows: int = Field(description="Number of data rows in the file, header excluded.")
    fields: list[FieldContext] = Field(description="The shortlist of each field you study.")
    columns: list[ColumnProfile] = Field(description="A profile of every column on these shortlists, in file order.")
    other_columns: list[ColumnGlimpse] = Field(description="The source columns on none of them, in file order, with a few values. One that is named under further could still be the right one; the values of the others do not fit. Look closer with a tool when a name or the values suggest that it matters.")
    # fmt: on


#: Rows of a group's sample of the same rows.
SAME_ROWS = 8
#: Characters shown of each of their values.
SAME_ROW_CHARS = 60
#: Rows of it instead when the group has a long text field and long text columns
#: are on its shortlists: those columns are shown as far as their profiles show
#: them (``long_sample_chars``), so that two texts of one record can be read side
#: by side, and fewer rows keep the brief from growing much. The number is
#: measured, see docs/01-architecture.md.
LONG_SAME_ROWS = 3


class SampledRow(BaseModel):
    """
    One row of the file, across a group's candidate columns.
    """

    # fmt: off
    row_no: int = Field(description="Row number in the file.")
    values: dict[str, str | None] = Field(description="Raw value of each column, cut when long. Null is a missing cell and an empty string an empty one.")
    # fmt: on


class GroupBrief(FieldBrief):
    """
    What a subagent of a group of fields starts from.
    """

    # fmt: off
    same_rows: list[SampledRow] = Field(description="A few rows drawn at random, in row order, with the value of every column on these shortlists, so that you can read the columns of one record side by side; the samples under columns come from different rows. Empty when those samples already show every row. A few rows only show what to check with a tool.")
    # fmt: on


def _same_rows(
    raw_table: RawTable,
    columns: list[str],
    group: str,
    seed: int,
    *,
    n_rows: int = SAME_ROWS,
    chars: dict[str, int] | None = None,
) -> list[SampledRow]:
    """
    ``n_rows`` rows with a value in at least one of the columns, drawn with a
    seed from ``seed`` and the group's name. Each value is cut at its column's
    entry in ``chars``, else at :data:`SAME_ROW_CHARS`.
    """
    chars = chars or {}
    df = raw_table.df.select(ROW_NO_COLUMN, *columns)
    filled = [
        row
        for row in df.iter_rows()
        if any(
            v is not None and v.strip().lower() not in DEFAULT_NULL_TOKENS
            for v in row[1:]
        )
    ]
    rng = random.Random(f"{seed}:{group}")
    chosen = sorted(rng.sample(range(len(filled)), min(n_rows, len(filled))))
    return [
        SampledRow(
            row_no=filled[i][0],
            values={
                c: clip_value(v, chars.get(c, SAME_ROW_CHARS))
                for c, v in zip(columns, filled[i][1:], strict=True)
            },
        )
        for i in chosen
    ]


def _long_text_rows(
    assignment: Assignment, columns: list[ColumnProfile], ranking_config: RankingConfig
) -> dict[str, T.Any]:
    """
    How a group with a long text field samples the same rows: its long text
    columns (as profiled, ``long_text_chars``) are shown up to
    ``long_sample_chars`` (never shorter than :data:`SAME_ROW_CHARS`), on
    :data:`LONG_SAME_ROWS` rows. Nothing changes for other groups, nor where no
    column is long.
    """
    if not any(spec.is_long_text for spec in assignment.specs):
        return {}
    long_columns = [
        p.column
        for p in columns
        if p.lengths is not None and p.lengths.median >= ranking_config.long_text_chars
    ]
    if not long_columns:
        return {}
    return {
        "n_rows": LONG_SAME_ROWS,
        "chars": dict.fromkeys(
            long_columns, max(ranking_config.long_sample_chars, SAME_ROW_CHARS)
        ),
    }


class SubagentsFailedError(RuntimeError):
    """
    No subagent got through and at least one broke off, which points at the model
    or its login, not the data.
    """


def build_field_system_prompt(
    assignment: Assignment,
    other_specs: list[FieldSpec],
    tools: list[T.Any],
    *,
    agent_config: AgentConfig,
    field_agent_config: FieldAgentConfig,
    validation_config: ValidationConfig,
) -> str:
    """
    Render the system prompt of one subagent.
    """
    specs = assignment.specs
    thresholds = {
        spec.field_name: validation_config.review_threshold_for(spec) for spec in specs
    }
    return render_template(
        field_agent_config.system_prompt_template or FIELD_SYSTEM_PROMPT_TEMPLATE,
        group=assignment.group,
        spec=specs[0],
        specs=specs,
        other_specs=other_specs,
        tools=[tool_summary(agent_tool) for agent_tool in tools],
        table_name=TABLE_NAME,
        row_no_column=ROW_NO_COLUMN,
        context_fields=describe_model(
            FieldBrief if assignment.group is None else GroupBrief
        ),
        thresholds=thresholds,
        review_threshold=thresholds[specs[0].field_name],
        allow_column_reuse=validation_config.allow_column_reuse,
        cross_field_notes=cross_field_facts(
            [*specs, *other_specs], agent_config, validation_config
        ),
        extra_instructions=agent_config.extra_instructions,
    )


def build_field_user_prompt(
    assignment: Assignment,
    context: MappingContext,
    field_agent_config: FieldAgentConfig,
    *,
    raw_table: RawTable,
    ranking_config: RankingConfig,
) -> str:
    """
    Render the user message of one subagent. It sees the candidates of its own
    fields only: every other column would be noise, times the subagents. A
    group also sees a few rows across all of its candidates.
    """
    names = [spec.field_name for spec in assignment.specs]
    fields = [f for f in context.fields if f.field_name in names]
    listed = {c.column for f in fields for c in f.candidates}
    brief = FieldBrief(
        n_rows=context.n_rows,
        fields=fields,
        columns=[p for p in context.columns if p.column in listed],
        other_columns=[_glimpse(p) for p in context.columns if p.column not in listed],
    )
    if assignment.group is not None:
        # Where every row is shown, the samples line up already.
        shown = all(len(p.samples) == context.n_rows for p in brief.columns)
        same_rows = []
        if not shown:
            columns = [p.column for p in brief.columns]
            same_rows = _same_rows(
                raw_table,
                columns,
                assignment.group,
                ranking_config.random_seed,
                **_long_text_rows(assignment, brief.columns, ranking_config),
            )
        brief = GroupBrief(**dict(brief), same_rows=same_rows)
    return render_template(
        field_agent_config.user_prompt_template or FIELD_USER_PROMPT_TEMPLATE,
        field_names=names,
        field_name=names[0],
        context_json=brief.model_dump_json(indent=2),
    )


class _Attempt(T.NamedTuple):
    """What one attempt of a subagent came to."""

    reports: dict[str, FieldReport]  # The usable ones, by field.
    problems: dict[str, str]  # What is wrong with the others.
    run: AgentRun
    notes: dict[str, str]
    tool_calls: list[dict[str, T.Any]]


def _split_answer(
    assignment: Assignment, answer: FieldReport | GroupReport | None, columns: list[str]
) -> tuple[dict[str, FieldReport], dict[str, str]]:
    """
    The usable report of each field, and what is wrong with the others'.
    """
    names = [spec.field_name for spec in assignment.specs]
    reports: dict[str, FieldReport] = {}
    problems: dict[str, str] = {}
    for name in names:
        if answer is None:
            continue
        if isinstance(answer, GroupReport):
            about = [r for r in answer.reports if r.field_name == name]
        else:
            about = [answer]
        if len(about) != 1:
            problems[name] = f"the answer has {len(about)} reports about {name}"
            continue
        column = about[0].recommended_column
        if column is not None and column not in columns:
            problems[name] = f"recommended column {column!r} does not exist"
            continue
        reports[name] = FieldReport(
            **{key: getattr(about[0], key) for key in FieldReport.model_fields}
        ).clipped()
    return reports, problems


def _run_one(
    assignment: Assignment,
    session: OnboardingSession,
    context: MappingContext,
    model: ModelSource,
    dossier: Dossier,
    *,
    agent_config: AgentConfig,
    field_agent_config: FieldAgentConfig,
    validation_config: ValidationConfig,
    extra_tools: list[T.Any],
) -> tuple[AgentRun, bool]:
    """
    Run one subagent, again if it fails, and write its files either way. When no
    attempt gave every report, the one with the most counts, the later of two
    equal ones. Reports of different attempts are never mixed, because those of
    one attempt were decided together.

    :returns: its cost, and whether any field got a usable report.
    """
    names = [spec.field_name for spec in assignment.specs]
    others = [spec for name, spec in session.specs.items() if name not in names]

    def open_writer() -> FieldWriter:
        if assignment.group is None:
            return dossier.open_field(names[0])
        return dossier.open_group(assignment.group, names)

    attempts: list[_Attempt] = []
    while True:
        writer = open_writer()
        log = ToolCallLog()
        tools = [writer.write_note, *session.tools(), *extra_tools]

        def build(log: ToolCallLog = log, tools: list[T.Any] = tools) -> Agent:
            agent = new_agent(
                model,
                build_field_system_prompt(
                    assignment,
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

        _, answer, run = start(
            build,
            build_field_user_prompt(
                assignment,
                context,
                field_agent_config,
                raw_table=session.raw_table,
                ranking_config=session.ranking_config,
            ),
            FieldReport if assignment.group is None else GroupReport,
            max_turns=field_agent_config.max_turns,
        )
        reports, problems = _split_answer(assignment, answer, session.raw_table.columns)
        if problems:
            run.error = "; ".join(problems.values())
        attempt = _Attempt(reports, problems, run, writer.read_notes(), log.calls)
        attempts.append(attempt)
        if len(reports) == len(names):
            break
        if len(attempts) == field_agent_config.max_attempts:
            break
        writer.abandon()
    run = sum_attempts(assignment.run_name, [attempt.run for attempt in attempts])
    best = max(reversed(attempts), key=lambda attempt: len(attempt.reports))
    if best is not attempts[-1]:
        writer.abandon()
        writer = open_writer()
        for filename, content in best.notes.items():
            writer.write_note(filename=filename, content=content)
        run.error = f"{best.run.error}; then, on another attempt: {run.error}"
    reports, problems = best.reports, best.problems
    findings = []
    for spec in assignment.specs:
        report = reports.get(spec.field_name)
        analysis = FieldAnalysis(
            field_name=spec.field_name,
            group=assignment.group,
            status="failed" if report is None else "ok",
            error=problems.get(spec.field_name, run.error) if report is None else None,
            report=report,
        )
        evidence = measure_evidence(
            spec, session.raw_table, context, report, session.ranking_config
        )
        findings.append((analysis, evidence))
    writer.finish(findings, best.tool_calls, run)
    return run, bool(reports)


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
    Run every subagent and wait for all of them. Their analyses are in the
    dossier; what is returned is only their cost, in schema order.

    One failed subagent does not stop the others: the folders of its fields say
    so, and the arbiter's gate sends those fields to a person.

    :raises ValueError: if a group does not fit the schema.
    :raises SubagentsFailedError: when no subagent gave a usable report and at
        least one broke off, such as by a network error.
    """
    field_agent_config = field_agent_config or FieldAgentConfig()
    check_field_groups(session.field_def_enum, field_agent_config.groups)
    assignments = assign_fields(session.field_def_enum, field_agent_config.groups)

    def run_one(assignment: Assignment) -> tuple[AgentRun, bool]:
        return _run_one(
            assignment,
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
        results = list(pool.map(run_one, assignments))
    runs = [run for run, _ in results]
    broken = [run for run in runs if run.stop_reason == "exception"]
    if broken and not any(usable for _, usable in results):
        raise SubagentsFailedError(
            f"all {len(runs)} subagents failed; the first one with: {broken[0].error}"
        )
    return runs
