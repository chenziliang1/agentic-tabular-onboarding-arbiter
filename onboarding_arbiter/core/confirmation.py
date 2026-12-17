"""
Carry on after a person decided. A run leaves its plan in a file; a person
answers for the fields in question, and the run is finished from that file
without asking any agent again.

A person may settle any doubt of code or of an agent: a tie, low confidence, a
column with many bad values, rows that contradict a rule between fields. Every
doubt settled this way stays in :attr:`~.mapping_plan.MappingPlan.settled` and in
the report. A rule is settled only once the person has seen it broken: answers
that break one are a new question. What cannot be loaded stays an issue whatever
anybody says: a required field without a column, a repeated identifier, one
column for two fields.

Entry points: :func:`save_plan` after a run, then :func:`confirm`.
"""

from __future__ import annotations

import difflib
import enum
import typing as T
from pathlib import Path

from pydantic import BaseModel, Field

from .dossier import file_sha256, write_json
from .executor import OnboardingResult
from .field_spec import iter_field_specs
from .mapping_plan import ColumnMapping, MappingIssue, MappingPlan
from .pipeline import OnboardingConfig, fixed_plan_step, onboard, settings_of
from .plan_validation import rechecked


class SavedPlan(BaseModel):
    """
    The plan of one run with what is needed to carry on from it.
    """

    # fmt: off
    source_path: str = Field()  #: The source file.
    source_sha256: str = Field()  #: Its content: a plan says nothing about another file.
    read_options: dict[str, str] = Field(default_factory=dict)  #: How it was read, so that it is read the same way again.
    settings: dict[str, T.Any] = Field()  #: The ranking and validation settings: with others, an open question could vanish.
    field_names: list[str] = Field()  #: Fields of the target schema.
    columns: list[str] = Field()  #: Source columns, as named in the plan.
    plan: MappingPlan = Field()  #: The plan after validation, with its open issues.
    about_the_plan: list[MappingIssue] = Field(default_factory=list)  #: Those issues that name no field and are not from validation, which therefore would not find them again.
    # fmt: on


def save_plan(result: OnboardingResult, path: str | Path) -> Path:
    """
    Write the plan of a run that :func:`~.pipeline.onboard` returned. The file
    holds raw values of the source file as evidence.
    """
    if result.context is None or result.proposed_plan is None:
        raise ValueError("only the result of onboard can be saved")
    path = Path(path)
    proposed = result.proposed_plan.issues
    saved = SavedPlan(
        source_path=str(Path(result.source_path).resolve()),
        source_sha256=result.source_sha256,
        read_options=result.read_options,
        settings=result.settings,
        field_names=[field.field_name for field in result.context.fields],
        columns=[column.column for column in result.context.columns],
        plan=result.plan,
        about_the_plan=[issue for issue in proposed if issue.field_name is None],
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, saved)
    return path


def _did_you_mean(name: str, names: list[str]) -> str:
    close = difflib.get_close_matches(name, names, n=3)
    return f"; did you mean {' or '.join(map(repr, close))}?" if close else ""


def apply_answers(
    saved: SavedPlan,
    columns: T.Mapping[str, str | None],
    accepted: T.Iterable[str] = (),
) -> MappingPlan:
    """
    The saved plan with a person's answers in it. Issues of the answered fields
    are settled. Of those that name no field, the ones that validation finds
    again count as seen once an answer is about one of their columns; the others
    stay open until every field is answered.

    :param columns: field to its column, None for a field without one.
    :param accepted: fields whose column in the plan is right.
    :raises ValueError: if an answer names no field or column, or accepts a
        field for which the plan has no column, or several.
    """
    answers = dict(columns)
    for name in accepted:
        if name in answers:
            raise ValueError(f"two answers for {name}")
        chosen = {m.source_column for m in saved.plan.mappings if m.field_name == name}
        if len(chosen) != 1 and name in saved.field_names:
            many = "several columns" if chosen else "no column"
            raise ValueError(f"the plan has {many} for {name}: name one")
        answers[name] = chosen.pop() if chosen else None
    for name, column in answers.items():
        if name not in saved.field_names:
            hint = _did_you_mean(name, saved.field_names)
            raise ValueError(f"there is no field {name!r}{hint}")
        if column is not None and column not in saved.columns:
            hint = _did_you_mean(column, saved.columns)
            raise ValueError(f"the file has no column {column!r}{hint}")
    decided = {
        name: ColumnMapping(
            field_name=name,
            source_column=column,
            confidence=1.0,
            rationale="Decided by a person.",
            confirmed=True,
        )
        for name, column in answers.items()
    }
    kept = {m.field_name: m for m in saved.plan.mappings} | decided
    mappings = [kept[name] for name in saved.field_names if name in kept]
    before = {m.field_name: m.source_column for m in saved.plan.mappings}
    touched = {before.get(name) for name in answers} | {*answers.values()}
    issues, settled = [], []
    for issue in saved.plan.issues:
        if issue.field_name is None:
            if rechecked(issue) and touched & {*issue.candidates}:
                settled.append(issue)  # seen, which counts if it is still there
        elif issue.field_name not in answers:
            # One for a field that does not exist could never be answered.
            if issue.field_name in saved.field_names:
                issues.append(issue)
        elif issue.kind != "invalid_plan":
            settled.append(issue)
    everything = len(mappings) == len(saved.field_names) and all(
        mapping.confirmed for mapping in mappings
    )
    for issue in saved.about_the_plan:
        # A doubt about columns is seen by whoever answers about one of them.
        seen = everything or bool(touched & {*issue.candidates})
        if not issue.message.strip():
            text = f"an agent reported {issue.kind} without a reason"
            issue = issue.model_copy(update={"message": text})
        (settled if seen else issues).append(issue)
    for issue in saved.plan.settled:
        if issue not in settled:
            settled.append(issue)
    return MappingPlan(mappings=mappings, issues=issues, settled=settled)


def confirm(
    field_def_enum: type[enum.Enum],
    plan_path: str | Path,
    columns: T.Mapping[str, str | None],
    accepted: T.Iterable[str] = (),
    *,
    source_path: str | Path | None = None,
    onboarding_config: OnboardingConfig | None = None,
) -> OnboardingResult:
    """
    Finish a run with a person's answers: the plan is validated again and
    executed when nothing is left open. No agent runs. When something is left,
    save the new result and confirm again from there.

    :param plan_path: written by :func:`save_plan`.
    :param columns: field to its column, None for a field without one.
    :param accepted: fields whose column in the plan is right.
    :param source_path: where the source file is now, when it was moved.
    :param onboarding_config: the settings of the first run.
    :raises ValueError: if the file, the schema, or the settings are not those
        the plan was made with, or an answer does not fit; see
        :func:`apply_answers`.
    """
    text = Path(plan_path).read_text(encoding="utf-8")
    saved = SavedPlan.model_validate_json(text)
    source = Path(source_path or saved.source_path)
    if file_sha256(source) != saved.source_sha256:
        raise ValueError(
            f"{source.name!r} is not the file this plan was made for, or it was "
            "changed since: onboard it again"
        )
    if [s.field_name for s in iter_field_specs(field_def_enum)] != saved.field_names:
        raise ValueError(
            f"this plan was made for another schema, with the fields {saved.field_names}"
        )
    onboarding_config = onboarding_config or OnboardingConfig()
    if settings_of(onboarding_config) != saved.settings:
        raise ValueError(
            "this plan was made with other ranking or validation settings: give "
            "the configuration of the first run"
        )
    return onboard(
        field_def_enum,
        source,
        mapping_step=fixed_plan_step(apply_answers(saved, columns, accepted)),
        onboarding_config=onboarding_config,
        **saved.read_options,
    )
