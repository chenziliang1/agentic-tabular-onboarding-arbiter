"""
Carry on after a person decided. A run leaves its plan in a file; a person
answers for the fields in question, and the run is finished from that file
without asking any agent again.

A person may overrule what code or an agent only doubts: a tie, low confidence,
a column with many bad values, rows that contradict a rule between fields.
Whatever was overruled stays in :attr:`~.mapping_plan.MappingPlan.overruled` and
in the report. What cannot be loaded stays an issue whatever anybody says: a
required field without a column, a repeated identifier.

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
from .mapping_plan import ColumnMapping, MappingPlan
from .pipeline import OnboardingConfig, fixed_plan_step, onboard


class SavedPlan(BaseModel):
    """
    The plan of one run with what is needed to carry on from it.
    """

    # fmt: off
    source_path: str = Field()  #: The source file.
    source_sha256: str = Field()  #: Its content: a plan says nothing about another file.
    read_options: dict[str, str] = Field(default_factory=dict)  #: How it was read, as given to onboard.
    field_names: list[str] = Field()  #: Fields of the target schema.
    columns: list[str] = Field()  #: Source columns, as named in the plan.
    plan: MappingPlan = Field()  #: The plan after validation, with its open issues.
    # fmt: on


def save_plan(result: OnboardingResult, path: str | Path) -> Path:
    """
    Write the plan of a run that :func:`~.pipeline.onboard` returned. The file
    holds raw values of the source file as evidence.
    """
    if result.context is None:
        raise ValueError("only the result of onboard can be saved")
    path = Path(path)
    source = Path(result.source_path).resolve()
    saved = SavedPlan(
        source_path=str(source),
        source_sha256=file_sha256(source),
        read_options=result.read_options,
        field_names=[field.field_name for field in result.context.fields],
        columns=[column.column for column in result.context.columns],
        plan=result.plan,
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
    are gone, and so are those that name no field, because validation finds
    them again when they still hold. Every other issue stays open.

    :param columns: field to its column, None for a field without one.
    :param accepted: fields whose column in the plan is right.
    :raises ValueError: if an answer names no field or column, or accepts a
        field the plan has no mapping for.
    """
    answers = dict(columns)
    for name in accepted:
        if name in answers:
            raise ValueError(f"two answers for {name}")
        mapping = saved.plan.get_mapping(name)
        if mapping is None and name in saved.field_names:
            raise ValueError(f"the plan has no column for {name}: name one")
        answers[name] = None if mapping is None else mapping.source_column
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
    return MappingPlan(
        mappings=[kept[name] for name in saved.field_names if name in kept],
        issues=[
            issue
            for issue in saved.plan.issues
            if issue.field_name is not None and issue.field_name not in answers
        ],
    )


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
    :raises ValueError: if the file or the schema is not the one the plan was
        made for, or an answer does not fit; see :func:`apply_answers`.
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
    return onboard(
        field_def_enum,
        source,
        mapping_step=fixed_plan_step(apply_answers(saved, columns, accepted)),
        onboarding_config=onboarding_config,
        **saved.read_options,
    )
