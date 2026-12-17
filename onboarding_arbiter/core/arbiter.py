"""
The arbiter: one agent that reads the files of every field subagent and decides
the whole mapping.

Entry point: :func:`run_arbiter`.
"""

from __future__ import annotations

import json
import typing as T
from collections import defaultdict
from pathlib import Path

from pydantic import BaseModel, Field
from strands import Agent
from strands.hooks import AfterToolCallEvent, BeforeModelCallEvent

from .agent import (
    AgentAnswer,
    AgentConfig,
    ModelSource,
    OnboardingSession,
    ToolCallLog,
    cross_field_facts,
    new_agent,
    new_model,
    no_plan_returned,
    plan_from_answer,
    start,
    sum_attempts,
    tool_summary,
)
from .dossier import (
    Dossier,
    FieldAnalysis,
    ReadingDesk,
    named_columns,
    write_json,
    write_jsonl,
    write_text,
)
from .field_spec import FieldSpec
from .gate import apply_gate
from .mapping_plan import AgentRun, FieldRuling, MappingOutcome, MappingPlan
from .plan_validation import ValidationConfig
from .read_table import ROW_NO_COLUMN
from .templating import TEMPLATES_DIR, render_template
from .workspace import TABLE_NAME

#: Default system prompt template of the arbiter.
ARBITER_SYSTEM_PROMPT_TEMPLATE = TEMPLATES_DIR / "arbiter_system_prompt.md.jinja"
#: Default user message template of the arbiter.
ARBITER_USER_PROMPT_TEMPLATE = TEMPLATES_DIR / "arbiter_user_prompt.md.jinja"

#: Longest column name shown in the briefing.
MAX_NAME_CHARS = 80
#: Most columns listed on one line of the briefing.
MAX_LISTED_COLUMNS = 40


class ArbiterConfig(BaseModel):
    """
    Settings of the arbiter. Business notes for the prompt come from
    :class:`~.agent.AgentConfig`, shared by every agent.
    """

    # fmt: off
    max_turns: int = Field(default=30, ge=1)  #: Most model turns per question to the arbiter.
    max_attempts: int = Field(default=2, ge=1)  #: Conversations started before the run ends without a decision.
    max_reminders: int = Field(default=1, ge=0)  #: Times it is sent back to read analyses it skipped.
    system_prompt_template: Path | None = Field(default=None)  #: Replaces the default system prompt template.
    user_prompt_template: Path | None = Field(default=None)  #: Replaces the default user message template.
    # fmt: on


def quote_name(column: str) -> str:
    """
    A column name as a one-line JSON string of bounded length. Headers come
    from the uploaded file, so one must not be able to add lines of its own to
    the briefing.
    """
    if len(column) > MAX_NAME_CHARS:
        column = column[:MAX_NAME_CHARS] + "…"
    # json.dumps keeps U+2028 and the like; splitlines() would break there.
    return " ".join(json.dumps(column, ensure_ascii=False).splitlines())


def _names(columns: list[str]) -> str:
    text = ", ".join(quote_name(column) for column in columns[:MAX_LISTED_COLUMNS])
    if len(columns) > MAX_LISTED_COLUMNS:
        text += f", and {len(columns) - MAX_LISTED_COLUMNS} more"
    return text


def build_briefing(
    specs: T.Iterable[FieldSpec],
    columns: list[str],
    analyses: dict[str, FieldAnalysis],
    validation_config: ValidationConfig,
    groups: dict[str, tuple[str, ...]] | None = None,
) -> str:
    """
    ``briefing.md``: what stands out across all analyses. Written by code, from
    values code computed and fixed words only; nothing an agent wrote in free
    text gets in.
    """
    lines = [
        "# Briefing",
        "",
        "Written by code from every `analysis.json`. It points at what to look",
        "into and decides nothing.",
        "",
        "## Recommendations",
        "",
    ]
    specs = list(specs)
    thresholds = {
        spec.field_name: validation_config.review_threshold_for(spec) for spec in specs
    }
    wanted = defaultdict(list)
    mentioned: set[str] = set()
    failed, unknown, unsure = [], [], []
    for spec in specs:
        name = spec.field_name
        need = "required" if spec.required else "optional"
        report = analyses[name].report
        if report is None:
            failed.append(name)
            lines.append(f"- `{name}` ({need}): its agent failed")
            continue
        column = report.recommended_column
        said = "no column"
        if column is not None:
            said = quote_name(column)
            wanted[column].append(name)
        flag = ""
        if report.issue_kind != "none":
            flag = f", reports {report.issue_kind}"
        lines.append(
            f"- `{name}` ({need}): {said}, confidence {report.confidence:.2f}{flag}"
        )
        if report.issue_kind != "none":
            unsure.append(f"- `{name}` reports {report.issue_kind}")
        elif report.confidence < thresholds[name]:
            unsure.append(
                f"- `{name}` is below its review threshold of {thresholds[name]:.2f}"
            )
        named = named_columns(report)
        rejected = {a.column for a in report.assessments if a.fit == "rejected"}
        rejected -= set(report.issue_candidates)
        others = [
            c for c in named if c in columns and c != column and c not in rejected
        ]
        mentioned |= set(named)
        if others:
            lines.append(f"  - could also be: {_names(others)}")
        ghosts = [c for c in named if c not in columns]
        if ghosts:
            unknown.append(f"- `{name}` names columns the file lacks: {_names(ghosts)}")
    if groups:
        # Two fields of one group agreeing is one opinion, not two.
        lines += ["", "## Studied together by one agent", ""]
        lines += [
            f"- `{group}`: {', '.join(f'`{name}`' for name in names)}"
            for group, names in groups.items()
        ]
    lines += ["", "## Needs attention", ""]
    attention = [
        f"- {quote_name(column)} is wanted by {', '.join(f'`{n}`' for n in names)}"
        for column, names in wanted.items()
        if len(names) > 1
    ]
    attention += [
        f"- `{name}` has no analysis; a person will decide" for name in failed
    ]
    attention += unsure + unknown
    lines += attention or [
        "- Nothing: every agent is sure and no column is wanted twice."
    ]
    unclaimed = [c for c in columns if c not in wanted]
    unseen = [c for c in unclaimed if c not in mentioned]
    lines += ["", "## Source columns no field recommends", ""]
    lines.append(f"- {_names(unclaimed) or 'none'}")
    if unseen:
        lines.append(f"- of these, never mentioned by any agent: {_names(unseen)}")
    return "\n".join([*lines, ""])


def decision_markdown(rulings: list[FieldRuling], plan: MappingPlan) -> str:
    """
    ``decision.md``: the arbiter's decision for people.
    """
    lines = ["# Decision", ""]
    for ruling in rulings:
        column = "no column"
        if ruling.decided_column is not None:
            column = f"`{ruling.decided_column}`"
        if ruling.outcome == "asked":
            column = "undecided"
        lines += [f"## `{ruling.field_name}`: {column}", ""]
        lines += [f"**{ruling.outcome}**: {ruling.reason}", ""]
        mapping = plan.get_mapping(ruling.field_name)
        if mapping is not None:
            lines += [mapping.rationale, ""]
        for issue in plan.issues:
            if issue.field_name == ruling.field_name:
                lines += [f"Issue ({issue.kind}): {issue.message}", ""]
    return "\n".join(lines)


class _Attempt(T.NamedTuple):
    """One attempt at asking the arbiter."""

    answer: AgentAnswer | None
    run: AgentRun
    unread: list[str]
    reminders: int
    log: ToolCallLog


def _ask_arbiter(
    session: OnboardingSession,
    model: ModelSource,
    files: dict[str, str],
    required: list[str],
    briefing: str,
    groups: dict[str, tuple[str, ...]],
    *,
    agent_config: AgentConfig,
    arbiter_config: ArbiterConfig,
    validation_config: ValidationConfig,
    extra_tools: list[T.Any],
) -> _Attempt:
    """
    One conversation with the arbiter, which ends when it has answered with
    every analysis in view, or will not.
    """
    desk = ReadingDesk(files, required)
    log = ToolCallLog()
    tools = [*desk.tools(), *session.tools(), *extra_tools]

    def build() -> Agent:
        system_prompt = render_template(
            arbiter_config.system_prompt_template or ARBITER_SYSTEM_PROMPT_TEMPLATE,
            specs=list(session.specs.values()),
            tools=[tool_summary(agent_tool) for agent_tool in tools],
            table_name=TABLE_NAME,
            row_no_column=ROW_NO_COLUMN,
            review_threshold=validation_config.review_threshold,
            allow_column_reuse=validation_config.allow_column_reuse,
            groups=groups,
            cross_field_notes=cross_field_facts(
                session.specs.values(), agent_config, validation_config
            ),
            extra_instructions=agent_config.extra_instructions,
        )
        agent = new_agent(model, system_prompt, tools)
        agent.add_hook(log.record, AfterToolCallEvent)
        agent.add_hook(desk.look, BeforeModelCallEvent)
        return agent

    prompt = render_template(
        arbiter_config.user_prompt_template or ARBITER_USER_PROMPT_TEMPLATE,
        briefing=briefing,
        files=list(files),
    )
    max_turns = arbiter_config.max_turns
    agent, answer, run = start(build, prompt, AgentAnswer, max_turns=max_turns)
    unread = desk.unread()
    reminders = 0
    while answer is not None and unread and reminders < arbiter_config.max_reminders:
        reminders += 1
        listed = "\n".join(f"- {path}" for path in unread)

        def same_agent(agent: Agent = agent) -> Agent:
            if callable(model):
                agent.model = new_model(model)
            return agent

        _, again, next_run = start(
            same_agent,
            f"You answered before reading these files:\n{listed}\n\n"
            "Read them now, then answer for every target field again.",
            AgentAnswer,
            max_turns=max_turns,
        )
        if again is None:
            # Keep the first answer; the gate escalates what was unread.
            if next_run.turns:
                run = next_run
            run.error = next_run.error
            break
        # Metrics add up over a conversation, so the last run covers it all.
        answer, run, unread = again, next_run, desk.unread()
    return _Attempt(answer, run, unread, reminders, log)


def run_arbiter(
    session: OnboardingSession,
    model: ModelSource,
    dossier: Dossier,
    *,
    groups: dict[str, tuple[str, ...]] | None = None,
    agent_config: AgentConfig | None = None,
    arbiter_config: ArbiterConfig | None = None,
    validation_config: ValidationConfig | None = None,
    extra_tools: list[T.Any] | None = None,
) -> MappingOutcome:
    """
    Let the arbiter read the dossier and decide, then pass its decision through
    the gate. Everything is written to ``arbitration/``.

    A failed attempt is repeated in a new conversation over the same files.
    Never raises for a failing model: without an answer the plan holds one
    issue, so the run ends at needs_review with the subagents' work kept.

    :param groups: the groups of fields that were studied together; see
        :class:`~.field_agent.FieldAgentConfig`.
    """
    groups = groups or {}
    arbiter_config = arbiter_config or ArbiterConfig()
    validation_config = validation_config or ValidationConfig()
    specs = session.specs
    analyses = {name: dossier.read_analysis(name) for name in specs}
    files = dossier.index()
    paths = {name: f"fields/{name}/analysis.json" for name in specs}
    required = [path for path in paths.values() if path in files]
    briefing = build_briefing(
        specs.values(),
        session.raw_table.columns,
        analyses,
        validation_config,
        groups,
    )
    write_text(dossier.arbitration / "briefing.md", briefing)

    runs = []
    for _ in range(arbiter_config.max_attempts):
        attempt = _ask_arbiter(
            session,
            model,
            files,
            required,
            briefing,
            groups,
            agent_config=agent_config or AgentConfig(),
            arbiter_config=arbiter_config,
            validation_config=validation_config,
            extra_tools=list(extra_tools or []),
        )
        runs.append(attempt.run)
        if attempt.answer is not None:
            break
    answer, unread = attempt.answer, attempt.unread
    run = sum_attempts("arbiter", runs)

    unread_fields = [name for name in specs if paths[name] in unread]
    decision: dict[str, T.Any] = {
        "status": "failed" if answer is None else "ok",
        "error": run.error,
        "read": [path for path in required if path not in unread],
        "unread": unread,
        "attempts": len(runs),
        "reminders": attempt.reminders,
        "answer": None if answer is None else answer.model_dump(mode="json"),
    }
    rulings: list[FieldRuling] = []
    if answer is None:
        answered = plan = no_plan_returned(run.error or run.stop_reason)
    else:
        answered = plan_from_answer(session.field_def_enum, answer)
        plan, rulings = apply_gate(
            session.field_def_enum,
            session.raw_table,
            answered,
            analyses,
            set(unread_fields),
            validation_config=validation_config,
            ranking_config=session.ranking_config,
        )
    decision["rulings"] = [ruling.model_dump(mode="json") for ruling in rulings]
    decision["plan_after_gate"] = plan.model_dump(mode="json")
    write_json(dossier.arbitration / "decision.json", decision)
    write_text(
        dossier.arbitration / "decision.md",
        decision_markdown(rulings, plan)
        if answer is not None
        else f"# Decision\n\nThe arbiter gave no answer: {run.error}\n",
    )
    write_jsonl(dossier.arbitration / "tool_calls.jsonl", attempt.log.calls)
    write_json(dossier.arbitration / "run.json", run)
    return MappingOutcome(
        plan=plan,
        answered_plan=answered,
        agent_run=run,
        rulings=rulings,
        run_dir=dossier.root,
    )
