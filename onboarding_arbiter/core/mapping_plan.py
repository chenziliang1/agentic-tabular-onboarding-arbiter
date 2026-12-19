"""
Mapping Plan: the only thing the mapping step produces. It records which source
column each target field comes from, plus the issues nobody could settle.

Also holds what travels with a plan: :class:`IssueEvidence`, the facts code
attaches to an issue, and :class:`AgentRun`, the cost of the agent run that
produced the plan, kept apart from the plan in a :class:`MappingOutcome`.

Entry point: :class:`MappingPlan`. Plan validation lives in
:mod:`.plan_validation`.
"""

from __future__ import annotations

import typing as T
from pathlib import Path

from pydantic import BaseModel, Field

from .candidates import CandidateEvidence, ColumnComparison

#: Why a field could not be resolved. The agent raises every kind except
#: order_conflict, sum_conflict, and invalid_plan, which only plan validation raises.
IssueKind = T.Literal[
    "no_candidate",
    "ambiguous",
    "bad_values",
    "unclear_values",
    "duplicate_identifier",
    "order_conflict",
    "sum_conflict",
    "invalid_plan",
    "other",
]


class IssueEvidence(BaseModel):
    """
    Facts computed by code from the data, attached to an issue so a person can
    decide without opening the file. Never written by the agent.
    """

    # fmt: off
    columns: list[CandidateEvidence] = Field(default_factory=list)  #: Evidence of each column involved, or of every column when none fits.
    comparisons: list[ColumnComparison] = Field(default_factory=list)  #: Row-by-row comparisons of the columns involved.
    sample_columns: list[str] = Field(default_factory=list)  #: Header of sample_rows: the row number column, then source columns.
    sample_rows: list[list[str | int | None]] = Field(default_factory=list)  #: Raw rows showing the problem.
    duplicate_values: dict[str, list[int]] = Field(default_factory=dict)  #: Repeated identifier value to its row numbers.
    failed_rows: list[int] = Field(default_factory=list)  #: Every row whose value in the column in question does not parse.
    # fmt: on


class ColumnMapping(BaseModel):
    """
    One target field and the source column it comes from.
    """

    # fmt: off
    field_name: str = Field()  #: The target field.
    source_column: str | None = Field()  #: The source column; None means an optional field has no column.
    confidence: float = Field(ge=0.0, le=1.0)  #: How sure the mapping step is; below the review threshold, validation turns it into an issue.
    rationale: str = Field()  #: The evidence behind the choice: name tier, parse rate, sample values.
    confirmed: bool = Field(default=False)  #: A person chose it, which settles doubts about it. Never set for an agent's answer.
    reading: dict[str, T.Any] = Field(default_factory=dict)  #: Parser settings that a person chose for the column, such as its date formats; see :mod:`.reading`. Empty for the schema's own reading.
    only_read: bool = Field(default=False)  #: The person only said how the column is written: that does not answer whether it and another column are the other way round.
    # fmt: on


class MappingIssue(BaseModel):
    """
    One point that needs a person: raised by the agent, or added by plan
    validation when it overrules the agent.
    """

    # fmt: off
    field_name: str | None = Field()  #: The field concerned, or None when the issue spans fields.
    kind: IssueKind = Field()  #: Category of the problem.
    candidates: list[str] = Field(default_factory=list)  #: Source columns involved.
    message: str = Field()  #: Why it could not be decided.
    suggestion: str = Field(default="")  #: What the data provider should change.
    confidence: float | None = Field(default=None)  #: How sure an agent that raised it was; None when code did.
    evidence: IssueEvidence | None = Field(default=None)  #: Facts from the data, attached by code after validation.
    sender_text: str = Field(default="")  #: The problem and what to do, for the people who sent the file: code writes it, without names from the schema.
    topic: str = Field(default="")  #: What code asks about, when the same question can come back with other columns. A person who answered it once has answered it.
    final: bool = Field(default=False)  #: A person has confirmed that the file lacks this required field, so no answer is left to give.
    # fmt: on


class MappingPlan(BaseModel):
    """
    Decided mappings plus open issues. Only a plan without issues is executed.
    A field may appear both as a mapping and in an issue; the issue wins, and
    the mapping is kept so a person can see what the agent leaned towards.
    """

    # fmt: off
    mappings: list[ColumnMapping] = Field(default_factory=list)  #: Decided mappings, kept even when there are issues.
    issues: list[MappingIssue] = Field(default_factory=list)  #: Open issues; empty means the plan can be executed.
    settled: list[MappingIssue] = Field(default_factory=list)  #: Doubts of the code or an agent that a person's decision settled; they stop nothing.
    # fmt: on

    @property
    def is_resolved(self) -> bool:
        """
        True when there are no issues.
        """
        return not self.issues

    @property
    def missing_for_good(self) -> list[str]:
        """
        Required fields that the file does not have, as a person confirmed. No
        further answer can help; the sender has to add them.
        """
        return [issue.field_name for issue in self.issues if issue.final]

    def settled_lines(self) -> list[tuple[MappingIssue, str]]:
        """
        Every settled doubt with what the person decided in the end.
        """
        lines = []
        for issue in self.settled:
            mapping = self.get_mapping(issue.field_name) if issue.field_name else None
            if mapping is None:
                decision = "accepted"
            elif mapping.source_column is None:
                decision = "no column"
            else:
                decision = f"`{mapping.source_column}`"
            lines.append((issue, decision))
        return lines

    def get_mapping(self, field_name: str) -> ColumnMapping | None:
        """
        The mapping of one field, or None.
        """
        for mapping in self.mappings:
            if mapping.field_name == field_name:
                return mapping
        return None


class ToolUsage(BaseModel):
    """
    How the agent used one tool during a run.
    """

    # fmt: off
    name: str = Field()  #: Tool name.
    calls: int = Field(default=0)  #: Times the tool was called.
    errors: int = Field(default=0)  #: Calls that failed.
    seconds: float = Field(default=0.0)  #: Total time spent in the tool.
    # fmt: on


class AgentRun(BaseModel):
    """
    The cost and course of one agent run: tokens, turns, time, and tool use.
    Kept apart from the Mapping Plan, which is about the data, not the run.
    When several agents made the plan, this is their sum and :attr:`parts`
    holds each one.
    """

    # fmt: off
    name: str = Field(default="")  #: Which agent ran, such as "field:order_id" or "arbiter".
    model_id: str | None = Field(default=None)  #: Model that ran, when known.
    stop_reason: str = Field(default="")  #: Why the agent stopped, such as end_turn or limit_turns.
    turns: int = Field(default=0)  #: Model turns (event loop cycles).
    input_tokens: int = Field(default=0)  #: Tokens sent to the model, summed over turns, cached ones included.
    cache_read_tokens: int = Field(default=0)  #: Input tokens read from the provider's cache, which cost much less; 0 when it does not say.
    output_tokens: int = Field(default=0)  #: Tokens the model generated.
    total_tokens: int = Field(default=0)  #: Input plus output tokens, cached ones included.
    seconds: float = Field(default=0.0)  #: Wall time of all turns.
    tools: list[ToolUsage] = Field(default_factory=list)  #: Use of each tool that was called.
    error: str | None = Field(default=None)  #: What went wrong, when the run ended without an answer.
    parts: list[AgentRun] = Field(default_factory=list)  #: The runs this one sums up; empty for a single agent.
    # fmt: on

    @property
    def tool_calls(self) -> int:
        """
        Tool calls across all tools.
        """
        return sum(tool.calls for tool in self.tools)

    @classmethod
    def combine(cls, parts: list[AgentRun], seconds: float) -> AgentRun:
        """
        The sum of several runs.

        :param seconds: wall time of all of them together, which is less than
            the sum of their times when they ran in parallel.
        """
        tools: dict[str, ToolUsage] = {}
        for part in parts:
            for tool in part.tools:
                total = tools.setdefault(tool.name, ToolUsage(name=tool.name))
                total.calls += tool.calls
                total.errors += tool.errors
                total.seconds += tool.seconds
        model_ids = dict.fromkeys(part.model_id for part in parts if part.model_id)
        errors = [f"{part.name}: {part.error}" for part in parts if part.error]
        return cls(
            model_id=", ".join(model_ids) or None,
            stop_reason=parts[-1].stop_reason if parts else "",
            turns=sum(part.turns for part in parts),
            input_tokens=sum(part.input_tokens for part in parts),
            cache_read_tokens=sum(part.cache_read_tokens for part in parts),
            output_tokens=sum(part.output_tokens for part in parts),
            total_tokens=sum(part.total_tokens for part in parts),
            seconds=seconds,
            tools=list(tools.values()),
            error="; ".join(errors) or None,
            parts=parts,
        )


#: How the arbiter's decision on one field stands against its subagent's
#: analysis; see docs/03-arbitration.md.
Outcome = T.Literal[
    "agreed",
    "confirmed_by_code",
    "reallocated",
    "settled_by_elimination",
    "escalated",
    "asked",
]


class FieldRuling(BaseModel):
    """
    The gate's ruling on one field: what the subagent said, what the arbiter
    decided, and why that may stand or must go to a person.
    """

    # fmt: off
    field_name: str = Field()  #: The target field.
    recommended_column: str | None = Field(default=None)  #: The subagent's column; None when it found none or failed.
    stance: str = Field()  #: The subagent's stance: sure, ambiguous, another issue kind, or missing.
    decided_column: str | None = Field(default=None)  #: The arbiter's column; None when it chose none or raised an issue.
    outcome: Outcome = Field()  #: The ruling; escalated and asked mean a person decides.
    reason: str = Field(default="")  #: Why, in one sentence.
    # fmt: on


class MappingOutcome(BaseModel):
    """
    What a Mapping Step returns: the plan, and how the agents got there when
    agents made it.
    """

    # fmt: off
    plan: MappingPlan = Field()  #: The plan, before validation.
    answered_plan: MappingPlan | None = Field(default=None)  #: What the arbiter itself answered, before the gate; None when there was no gate.
    agent_run: AgentRun | None = Field(default=None)  #: Cost and course of the agent run; None for a step without an agent.
    rulings: list[FieldRuling] = Field(default_factory=list)  #: The gate's ruling per field; empty without an arbiter.
    run_dir: Path | None = Field(default=None)  #: The run folder holding every agent's files; None without an arbiter.
    # fmt: on
