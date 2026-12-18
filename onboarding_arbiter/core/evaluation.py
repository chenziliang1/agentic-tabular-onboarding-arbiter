"""
Evaluation: golden answers for sample files, and the metrics that compare a
real onboarding result with them. Every use case needs both to know whether a
change to a prompt, a model, or a schema made things better.

A :class:`GoldenCase` states what a correct onboarding of one file looks like.
Its :meth:`GoldenCase.plan` is the answer a correct agent gives, so unit tests
can run the whole flow without a model (with
:func:`~.pipeline.fixed_plan_step`); integration tests run the real agent
and score the result with :func:`score_case`.

Entry point: :class:`GoldenCase`, :func:`score_case` for one file, and
:func:`summarize_scores` for the metrics over all of them.
"""

from __future__ import annotations

import enum
import typing as T
from pathlib import Path

from pydantic import BaseModel, Field

from .executor import OnboardingResult, Status
from .field_spec import FieldSpec, iter_field_specs
from .mapping_plan import ColumnMapping, IssueKind, MappingIssue, MappingPlan
from .plan_validation import ValidationConfig

#: Confidence given to every mapping of a golden plan.
GOLDEN_CONFIDENCE = 0.95
#: Rationale and message of every mapping and issue of a golden plan.
GOLDEN_RATIONALE = "golden answer"


class GoldenCase(BaseModel):
    """
    The expected outcome of onboarding one sample file. Every target field is
    either in :attr:`sources` (a correct agent maps it) or in
    :attr:`issue_fields` (a correct agent, or plan validation, raises an issue).
    """

    # fmt: off
    path: Path = Field()  #: The sample file.
    sources: dict[str, str | None] = Field()  #: Field to expected source column; None means an optional field with no column.
    issue_fields: dict[str, list[str]] = Field(default_factory=dict)  #: Field that needs a person, to the columns its issue names.
    issue_kinds: dict[str, IssueKind] = Field(default_factory=dict)  #: Issue kind per issue field; default ambiguous when columns are named, else no_candidate. A field in sources is named here when plan validation reports its right column, such as for repeated identifiers.
    expected_status: Status = Field()  #: Final status of a correct run.
    expected_issue_kinds: list[IssueKind] = Field(default_factory=list)  #: Sorted issue kinds after plan validation.
    expected_quarantine: int = Field(default=0)  #: Rows set aside after execution.
    expected_warnings: int = Field(default=0)  #: Warning findings after execution.
    expected_infos: int = Field(default=0)  #: Info findings after execution.
    # fmt: on

    @property
    def filename(self) -> str:
        """
        Name of the sample file.
        """
        return self.path.name

    def issue_kind(self, field_name: str) -> IssueKind:
        """
        The issue kind expected for one issue field.
        """
        default = "ambiguous" if self.issue_fields[field_name] else "no_candidate"
        return self.issue_kinds.get(field_name, default)

    def plan(self) -> MappingPlan:
        """
        The plan a correct agent returns: every field in :attr:`sources`
        mapped, every field in :attr:`issue_fields` reported as an issue.
        """
        mappings = [
            ColumnMapping(
                field_name=field_name,
                source_column=source,
                confidence=GOLDEN_CONFIDENCE,
                rationale=GOLDEN_RATIONALE,
            )
            for field_name, source in self.sources.items()
        ]
        issues = [
            MappingIssue(
                field_name=field_name,
                kind=self.issue_kind(field_name),
                candidates=columns,
                message=GOLDEN_RATIONALE,
            )
            for field_name, columns in self.issue_fields.items()
        ]
        return MappingPlan(mappings=mappings, issues=issues)


def get_golden_case(cases: list[GoldenCase], filename: str) -> GoldenCase:
    """
    The golden case of one sample file.

    :raises KeyError: if no case has that file name.
    """
    for case in cases:
        if case.filename == filename:
            return case
    raise KeyError(filename)


class WrongField(BaseModel):
    """
    One field not decided as the golden case says: what the plan chose, what
    the golden case expects, and the reason the plan gives. The first thing to
    read when going back over a wrong answer.
    """

    # fmt: off
    field_name: str = Field()  #: The field.
    chosen_column: str | None = Field(default=None)  #: The column the plan maps it to; None for no column (then confidence is set) or no mapping.
    expected_columns: list[str] = Field(default_factory=list)  #: The golden case's column (none for an optional field without one), or the columns its question names.
    expected_question: bool = Field(default=False)  #: The golden case leaves the field to a person.
    confidence: float | None = Field(default=None)  #: Of the mapping; None without one.
    rationale: str = Field(default="")  #: The reason the plan gives for the mapping, in the agent's words or code's.
    question: str = Field(default="")  #: For a field asked about: the messages of its issues.
    # fmt: on


class CaseScore(BaseModel):
    """
    How one real onboarding result compares with its golden case, field by
    field. A field is correct when it is mapped to the expected column (an
    issue on top, such as repeated values, does not change that), or has an
    issue when the golden case leaves it to a person. A field resolved any
    other way without an issue is a silent error.

    The run folder and the details of every wrong field say where to read the
    reasons behind a wrong answer. Scores written before they existed load
    with them empty.
    """

    # fmt: off
    filename: str = Field()  #: The sample file.
    fields: int = Field()  #: Target fields.
    correct_fields: int = Field()  #: Fields decided as the golden case says.
    required_fields: int = Field()  #: Required target fields.
    correct_required_fields: int = Field()  #: Required fields decided as the golden case says.
    silent_errors: list[str] = Field(default_factory=list)  #: Fields resolved without an issue, but not as the golden case says.
    issue_fields: list[str] = Field(default_factory=list)  #: Fields with an issue in the result.
    proposed_correct_fields: int = Field(default=0)  #: Correct fields in the plan as the last agent answered it, before every check by code.
    proposed_silent_errors: list[str] = Field(default_factory=list)  #: Silent errors in that plan: those also in silent_errors got past the checks, the others were caught.
    status: Status = Field()  #: Final status of the run.
    expected_status: Status = Field()  #: Final status of a correct run.
    total_tokens: int = Field(default=0)  #: Tokens of the agent run; 0 without one.
    cache_read_tokens: int = Field(default=0)  #: Those of them read from the provider's cache, which cost much less.
    output_tokens: int = Field(default=0)  #: Those of them the model wrote, which cost more.
    seconds: float = Field(default=0.0)  #: Wall time of the agent run; 0 without one.
    mode: str | None = Field(default=None)  #: How the plan was made, such as single; set by evaluate.
    repeat: int | None = Field(default=None)  #: Which run of the file in that mode, from 1; set by evaluate.
    run_dir: Path | None = Field(default=None)  #: The run folder with the agents' files; None when the mode writes none (only arbitrated does).
    silent_error_details: list[WrongField] = Field(default_factory=list)  #: The silent errors, with column and reason.
    proposed_silent_error_details: list[WrongField] = Field(default_factory=list)  #: The proposed silent errors, with column and reason, from the plan before the checks.
    asked_instead: list[WrongField] = Field(default_factory=list)  #: Fields the golden case maps that the result asked about instead, without the right column.
    # fmt: on

    @property
    def status_ok(self) -> bool:
        """
        Whether the final status matches the golden case.
        """
        return self.status == self.expected_status


class _Comparison(T.NamedTuple):
    """One plan against its golden case: field names."""

    correct: list[str]
    silent_errors: list[str]
    issue_fields: list[str]


def _states_the_answer(
    issues: list[MappingIssue], field_name: str, case: GoldenCase
) -> bool:
    """
    Whether an issue names the right column and only adds the fact about its
    values that plan validation reports for this field too, such as repeated
    identifiers. Prompts ask for exactly that.
    """
    return any(
        issue.field_name == field_name
        and issue.kind == case.issue_kinds.get(field_name)
        and issue.candidates == [case.sources.get(field_name)]
        for issue in issues
    )


def _compare(
    specs: list[FieldSpec],
    case: GoldenCase,
    plan: MappingPlan,
    doubted: T.Callable[[FieldSpec, ColumnMapping], bool] | None = None,
) -> _Comparison:
    issue_fields = {issue.field_name for issue in plan.issues if issue.field_name}
    if doubted is not None:
        for spec in specs:
            mapping = plan.get_mapping(spec.field_name)
            if mapping is not None and doubted(spec, mapping):
                issue_fields.add(spec.field_name)
    # An issue about the plan as a whole, such as one column used twice, asks
    # about every field mapped to its columns.
    for issue in plan.issues:
        if issue.field_name is None:
            issue_fields |= {
                mapping.field_name
                for mapping in plan.mappings
                if mapping.source_column in issue.candidates
            }
    correct = []
    silent_errors = []
    for spec in specs:
        field_name = spec.field_name
        has_issue = field_name in issue_fields
        mapping = plan.get_mapping(field_name)
        if field_name in case.issue_fields:
            # Only a person can decide it: any resolution is a silent error.
            if has_issue:
                correct.append(field_name)
            elif mapping is not None:
                silent_errors.append(field_name)
        elif mapping is not None:
            # The right column counts even when validation adds an issue on
            # top, such as repeated identifier values.
            if mapping.source_column == case.sources.get(field_name):
                correct.append(field_name)
            elif not has_issue:
                silent_errors.append(field_name)
        elif _states_the_answer(plan.issues, field_name, case):
            correct.append(field_name)
    return _Comparison(correct, silent_errors, sorted(issue_fields))


def _questions(plan: MappingPlan, field_name: str) -> str:
    """
    The messages of the issues about one field, including those about the plan
    as a whole that name its column.
    """
    mapping = plan.get_mapping(field_name)
    column = None if mapping is None else mapping.source_column
    return " | ".join(
        issue.message
        for issue in plan.issues
        if issue.field_name == field_name
        or (issue.field_name is None and column in issue.candidates)
    )


def _wrong_field(
    case: GoldenCase, plan: MappingPlan, field_name: str, asked: bool = False
) -> WrongField:
    """
    One wrong field of a plan against its golden case.
    """
    mapping = plan.get_mapping(field_name)
    expected_question = field_name in case.issue_fields
    if expected_question:
        expected = case.issue_fields[field_name]
    else:
        source = case.sources.get(field_name)
        expected = [] if source is None else [source]
    return WrongField(
        field_name=field_name,
        chosen_column=None if mapping is None else mapping.source_column,
        expected_columns=expected,
        expected_question=expected_question,
        confidence=None if mapping is None else mapping.confidence,
        rationale="" if mapping is None else mapping.rationale,
        question=_questions(plan, field_name) if asked else "",
    )


def score_case(
    field_def_enum: type[enum.Enum],
    case: GoldenCase,
    result: OnboardingResult,
    validation_config: ValidationConfig | None = None,
) -> CaseScore:
    """
    Score one onboarding result against its golden case.

    :param validation_config: the settings of the run. In the plan before the
        checks, a column answered with less confidence than they ask for counts
        as a question, not as an error, and so does a required field answered
        with no column: plan validation always asks about both. An optional
        field answered with no column and that little confidence counts as a
        question only if the result asks about it: plan validation asks only
        when an unused column might hold it.

    :raises ValueError: if the case is about other fields than the schema's.
    """
    names = {spec.field_name for spec in iter_field_specs(field_def_enum)}
    if names != {*case.sources, *case.issue_fields}:
        raise ValueError(
            f"the golden case of {case.filename!r} and the schema have different fields"
        )
    specs = list(iter_field_specs(field_def_enum))
    final = _compare(specs, case, result.plan)
    thresholds = validation_config or ValidationConfig()

    final_questions = {issue.field_name for issue in result.plan.issues}

    def asked_about(spec: FieldSpec, mapping: ColumnMapping) -> bool:
        doubted = mapping.confidence < thresholds.review_threshold_for(spec)
        if mapping.source_column is None and not spec.required:
            return doubted and spec.field_name in final_questions
        if mapping.source_column is None:
            return True
        return doubted

    proposed_plan = result.proposed_plan or result.plan
    proposed = _compare(specs, case, proposed_plan, asked_about)
    required = [spec.field_name for spec in specs if spec.required]
    # Fields the golden case maps, that the result asked about instead.
    asked = [
        name
        for name in final.issue_fields
        if name not in case.issue_fields
        and name not in final.correct
        and case.sources.get(name) is not None
    ]
    run = result.agent_run
    return CaseScore(
        filename=case.filename,
        fields=len(specs),
        correct_fields=len(final.correct),
        required_fields=len(required),
        correct_required_fields=len(set(final.correct) & set(required)),
        silent_errors=final.silent_errors,
        issue_fields=final.issue_fields,
        proposed_correct_fields=len(proposed.correct),
        proposed_silent_errors=proposed.silent_errors,
        status=result.status,
        expected_status=case.expected_status,
        total_tokens=0 if run is None else run.total_tokens,
        cache_read_tokens=0 if run is None else run.cache_read_tokens,
        output_tokens=0 if run is None else run.output_tokens,
        seconds=0.0 if run is None else run.seconds,
        run_dir=result.run_dir,
        silent_error_details=[
            _wrong_field(case, result.plan, name) for name in final.silent_errors
        ],
        proposed_silent_error_details=[
            _wrong_field(case, proposed_plan, name) for name in proposed.silent_errors
        ],
        asked_instead=[
            _wrong_field(case, result.plan, name, asked=True) for name in asked
        ],
    )


def _rate(part: float, whole: int) -> float:
    if whole == 0:
        return 0.0
    return part / whole


class EvaluationSummary(BaseModel):
    """
    The evaluation metrics over a set of sample files.
    """

    # fmt: off
    files: int = Field()  #: Sample files scored.
    failed_runs: int = Field(default=0)  #: Runs that broke off, such as by a network error. They are in no other number here.
    mapping_accuracy: float = Field()  #: Share of fields decided as the golden cases say.
    required_mapping_accuracy: float = Field()  #: The same, over required fields only.
    silent_error_rate: float = Field()  #: Share of fields resolved wrongly without an issue. The most important metric.
    proposed_accuracy: float = Field()  #: Mapping accuracy of the plans before every check by code: the gate and plan validation.
    proposed_silent_error_rate: float = Field()  #: Silent error rate of the plans before those checks.
    review_rate: float = Field()  #: Share of fields with an issue; too high means the agent is too cautious.
    status_accuracy: float = Field()  #: Share of files whose final status matches.
    mean_tokens: float = Field()  #: Mean tokens per file.
    mean_seconds: float = Field()  #: Mean agent time per file.
    # fmt: on


def summarize_scores(
    scores: list[CaseScore], failed_runs: int = 0
) -> EvaluationSummary:
    """
    The evaluation metrics
    over a set of case scores.
    """
    fields = sum(score.fields for score in scores)
    required = sum(score.required_fields for score in scores)
    return EvaluationSummary(
        files=len(scores),
        failed_runs=failed_runs,
        mapping_accuracy=_rate(sum(s.correct_fields for s in scores), fields),
        required_mapping_accuracy=_rate(
            sum(s.correct_required_fields for s in scores), required
        ),
        silent_error_rate=_rate(sum(len(s.silent_errors) for s in scores), fields),
        proposed_accuracy=_rate(sum(s.proposed_correct_fields for s in scores), fields),
        proposed_silent_error_rate=_rate(
            sum(len(s.proposed_silent_errors) for s in scores), fields
        ),
        review_rate=_rate(sum(len(s.issue_fields) for s in scores), fields),
        status_accuracy=_rate(sum(s.status_ok for s in scores), len(scores)),
        mean_tokens=_rate(sum(s.total_tokens for s in scores), len(scores)),
        mean_seconds=_rate(sum(s.seconds for s in scores), len(scores)),
    )
