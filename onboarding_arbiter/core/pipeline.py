"""
The entry point: onboard one file onto one Target Schema, from reading the file
to the final :class:`~.executor.OnboardingResult`.

The Mapping Step, which decides the plan, comes in three forms:

- ``mode="arbitrated"``: one subagent per target field or group of fields, then
  the arbiter reads their files and decides (:func:`arbitrated_mapping_step`);
- ``mode="single"``: one agent decides every field (:func:`single_mapping_step`);
- any function that returns a Mapping Plan, such as :func:`fixed_plan_step` with
  a golden plan in tests.

Entry point: :func:`onboard`, for a file, or for a polars DataFrame that a
caller has in memory already.
"""

from __future__ import annotations

import enum
import time
import typing as T
from pathlib import Path

import polars as pl
from pydantic import BaseModel, Field

from .agent import (
    AgentAnswer,
    AgentConfig,
    ModelSource,
    OnboardingSession,
    check_extra_tools,
    new_agent,
    run_mapping_agent,
)
from .arbiter import ArbiterConfig, run_arbiter
from .candidates import (
    MappingContext,
    RankingConfig,
    build_mapping_context,
    read_column,
)
from .dossier import (
    Dossier,
    FieldReport,
    FieldWriter,
    GroupReport,
    ReadingDesk,
    file_sha256,
    write_json,
)
from .executor import OnboardingResult, execute, needs_review_result
from .field_agent import FieldAgentConfig, check_field_groups, run_field_agents
from .field_spec import FieldSpec, check_field_def_enum, iter_field_specs
from .mapping_plan import AgentRun, MappingOutcome, MappingPlan
from .notation import spec_for_column, spec_for_text, written_for_field
from .parsers import PERCENT, FloatParser
from .plan_validation import (
    ValidationConfig,
    attach_issue_evidence,
    check_field_relations,
    validate_plan,
)
from .read_table import (
    ROW_NO_COLUMN,
    FileFormat,
    RawTable,
    detect_file_format,
    read_table,
    table_from_frame,
)
from .reading import with_readings
from .workspace import Workspace

#: Who decides the plan when a model is given.
Mode = T.Literal["arbitrated", "single"]

#: The tools every agent has.
SESSION_TOOLS = (
    OnboardingSession.run_sql,
    OnboardingSession.get_column_values,
    OnboardingSession.probe_field,
    OnboardingSession.compare_columns,
)

#: Where run folders go by default, relative to the working directory.
DEFAULT_RUNS_DIR = Path("runs")

#: The step that decides the plan: given the session and the context, return a
#: plan, or a plan with the agent run that made it.
MappingStep = T.Callable[
    [OnboardingSession, MappingContext], MappingPlan | MappingOutcome
]


class OnboardingConfig(BaseModel):
    """
    All settings of one onboarding run. A use case usually defines one and
    passes it to every :func:`onboard` call.
    """

    # fmt: off
    ranking: RankingConfig = Field(default_factory=RankingConfig)  #: Candidate ranking settings.
    validation: ValidationConfig = Field(default_factory=ValidationConfig)  #: Plan validation settings.
    agent: AgentConfig = Field(default_factory=AgentConfig)  #: Business notes for every agent's prompt, and the single agent's settings.
    field_agent: FieldAgentConfig = Field(default_factory=FieldAgentConfig)  #: Field subagent settings.
    arbiter: ArbiterConfig = Field(default_factory=ArbiterConfig)  #: Arbiter settings.
    # fmt: on


def single_mapping_step(
    model: ModelSource,
    *,
    onboarding_config: OnboardingConfig | None = None,
    extra_tools: list[T.Any] | None = None,
) -> MappingStep:
    """
    A Mapping Step where one agent decides every field.
    """
    config = onboarding_config or OnboardingConfig()
    check_extra_tools(extra_tools, [*SESSION_TOOLS, AgentAnswer])

    def step(session: OnboardingSession, context: MappingContext) -> MappingOutcome:
        return run_mapping_agent(
            session,
            context,
            model,
            agent_config=config.agent,
            validation_config=config.validation,
            extra_tools=extra_tools,
        )

    return step


def arbitrated_mapping_step(
    model: ModelSource,
    *,
    arbiter_model: ModelSource | None = None,
    runs_dir: str | Path = DEFAULT_RUNS_DIR,
    onboarding_config: OnboardingConfig | None = None,
    extra_tools: list[T.Any] | None = None,
) -> MappingStep:
    """
    A Mapping Step where one subagent per field, or per group of fields, writes
    files into a new run folder, and the arbiter reads them and decides.

    :param arbiter_model: model of the arbiter; the subagents' when None.
    """
    config = onboarding_config or OnboardingConfig()
    check_extra_tools(
        extra_tools,
        [
            *SESSION_TOOLS,
            *(FieldWriter.write_note, ReadingDesk.list_files, ReadingDesk.read_files),
            *(FieldReport, GroupReport, AgentAnswer),
        ],
    )
    last_model = model if arbiter_model is None else arbiter_model

    def step(session: OnboardingSession, context: MappingContext) -> MappingOutcome:
        started = time.perf_counter()
        # A wrong setting of the arbiter's model should fail now, not after
        # every subagent has been paid for.
        new_agent(last_model, "", [])
        dossier = Dossier.create(
            runs_dir, session.field_def_enum, session.raw_table, context
        )
        runs = run_field_agents(
            session,
            context,
            model,
            dossier,
            agent_config=config.agent,
            field_agent_config=config.field_agent,
            validation_config=config.validation,
            extra_tools=extra_tools,
        )
        outcome = run_arbiter(
            session,
            last_model,
            dossier,
            groups=config.field_agent.groups,
            agent_config=config.agent,
            arbiter_config=config.arbiter,
            validation_config=config.validation,
            extra_tools=extra_tools,
        )
        outcome.agent_run = AgentRun.combine(
            [*runs, outcome.agent_run], seconds=time.perf_counter() - started
        )
        outcome.agent_run.name = "arbitrated"
        return outcome

    return step


def fixed_plan_step(plan: MappingPlan) -> MappingStep:
    """
    A Mapping Step that always returns the given plan, without any agent: what
    a correct agent would answer, or a deliberately wrong answer to check that
    validation catches it.
    """

    def step(session: OnboardingSession, context: MappingContext) -> MappingPlan:
        return plan

    return step


def settings_of(config: OnboardingConfig) -> dict[str, T.Any]:
    """
    The settings that decide which questions validation asks, as JSON.
    """
    return config.model_dump(mode="json", include={"ranking", "validation"})


def _write_for_fields(
    raw_table: RawTable,
    plan: MappingPlan,
    result: OnboardingResult,
    declared: T.Mapping[str, FieldSpec],
) -> None:
    """
    Write the values of the rows not loaded so that the field reading their
    column reads them as it did, with the readings a person gave: they go back
    to the sender as text cells, and a corrected file, also one of these rows
    alone, must load them as they were read. Number cells of Excel stay; how
    they are written in a CSV file, which has none, is kept apart.
    """
    rows = result.quarantine_df
    if rows is None or rows.height == 0:
        return
    excel = raw_table.file_format == "excel"
    row_nos = rows[ROW_NO_COLUMN].to_list()
    for spec in result.fields:
        mapping = plan.get_mapping(spec.field_name)
        column = None if mapping is None else mapping.source_column
        if column is None or column not in rows.columns:
            continue
        own = declared.get(spec.field_name, spec).parser
        comma = bool(getattr(own, "decimal_comma", False))
        cells: set[int] = set()
        if excel and column in raw_table.number_columns:
            cells = set(row_nos)
        elif excel:
            cells = set(raw_table.number_cells_among_text.get(column, ()))
        values = rows[column].to_list()
        for in_cells in (False, True):
            chosen = [
                value
                for value, row_no in zip(values, row_nos, strict=True)
                if value is not None and (row_no in cells) == in_cells
            ]
            if not chosen:
                continue
            written = written_for_field(
                spec, raw_table, column, chosen, cells=in_cells, declared_comma=comma
            )
            if in_cells:
                if written:
                    result.text_for_cells[column] = written
                continue
            if written:
                rows = rows.with_columns(
                    pl.Series(
                        column,
                        [
                            value
                            if row_no in cells or value is None
                            else written.get(value, value)
                            for value, row_no in zip(values, row_nos, strict=True)
                        ],
                        dtype=pl.String,
                    )
                )
    result.quarantine_df = rows


def _numbers_in_words(raw_table: RawTable) -> str:
    """What holds the numbers that have a decimal point whatever they show."""
    if raw_table.file_format == "excel":
        return "its column holds number cells among text"
    return "this table has typed numbers among text, like the number cells of Excel"


def _check_no_decimal_comma(
    field_def_enum: type[enum.Enum], raw_table: RawTable
) -> None:
    """
    Excel keeps a number, not how it is written, and it is read with a decimal
    point; so are the typed numbers of Parquet and JSON. A field with decimal
    commas would take 1.234 for 1234.
    """
    names = [
        spec.field_name
        for spec in iter_field_specs(field_def_enum)
        if isinstance(spec.parser, FloatParser) and spec.parser.decimal_comma
    ]
    if names:
        raise ValueError(
            f"{', '.join(names)}: decimal_comma is for text; "
            f"{_numbers_in_words(raw_table)}, which have a decimal point. Use a schema "
            "without it for this file"
        )


def onboard(
    field_def_enum: type[enum.Enum],
    path: str | Path | pl.DataFrame,
    *,
    name: str | None = None,
    model: ModelSource | None = None,
    arbiter_model: ModelSource | None = None,
    mode: Mode = "arbitrated",
    runs_dir: str | Path = DEFAULT_RUNS_DIR,
    mapping_step: MappingStep | None = None,
    onboarding_config: OnboardingConfig | None = None,
    file_format: FileFormat | None = None,
    sheet: str | None = None,
    encoding: str | None = None,
    separator: str | None = None,
    extra_tools: list[T.Any] | None = None,
) -> OnboardingResult:
    """
    Onboard one file: check the schema, read the file, rank candidates, get a
    plan, validate it, and execute it when it has no issues. When it has
    issues, attach evidence from the data to each one instead.

    Give exactly one of ``model`` and ``mapping_step``.

    A table already in memory is onboarded as it is, without a file: pass a
    polars DataFrame as ``path``, and a ``name`` for it. Its values are written
    as strings as those of a Parquet file; see :mod:`~.typed_cells`.

    :param path: the source file, or a polars DataFrame.
    :param name: of a DataFrame, where a file would be named: in the run folder,
        the report, and the note for its sender. Only for a DataFrame.
    :param model: model of every agent; see :data:`~.agent.ModelSource`.
    :param arbiter_model: another model for the arbiter only.
    :param mode: "arbitrated" for subagents and an arbiter, "single" for one agent.
    :param runs_dir: where arbitrated runs write their files. They hold raw
        values of the source file, so treat the folder like the file itself.
    :param mapping_step: a replacement for the agents, returning a plan.
    :param file_format, sheet, encoding, separator: how to read the file when
        it does not say; see :func:`~.read_table.read_table`. Not for a
        DataFrame.
    :param extra_tools: Strands tools added to every agent's tools; they must be
        safe to call from several threads at once.
    :raises ValueError: if the arguments contradict each other, or a rule
        between fields or a group of fields in the settings does not fit the
        schema.
    :raises SubagentsFailedError: if every subagent failed and one broke off,
        which means the model cannot be used at all.
    :raises FieldDefEnumError: if the Field Def Enum is invalid.
    """
    if (model is None) == (mapping_step is None):
        raise ValueError("give exactly one of model and mapping_step")
    if mapping_step is not None and (extra_tools or arbiter_model is not None):
        raise ValueError(
            "extra_tools and arbiter_model are for agents; a mapping_step does not use them"
        )
    if mode not in T.get_args(Mode):
        raise ValueError(f"unknown mode {mode!r}; use one of {T.get_args(Mode)}")
    if mode == "single" and arbiter_model is not None:
        raise ValueError('arbiter_model needs mode="arbitrated"')
    if onboarding_config is None:
        onboarding_config = OnboardingConfig()
    if mapping_step is None:
        options: dict[str, T.Any] = dict(
            onboarding_config=onboarding_config, extra_tools=extra_tools
        )
        if mode == "single":
            mapping_step = single_mapping_step(model, **options)
        else:
            mapping_step = arbitrated_mapping_step(
                model, arbiter_model=arbiter_model, runs_dir=runs_dir, **options
            )
    ranking_config = onboarding_config.ranking
    check_field_def_enum(field_def_enum)
    check_field_relations(field_def_enum, onboarding_config.validation)
    check_field_groups(field_def_enum, onboarding_config.field_agent.groups)
    read_options: dict[str, str] = {}
    if not isinstance(path, (str, Path, pl.DataFrame)):
        raise ValueError(
            f"path must be a file or a polars DataFrame, not {type(path).__name__}; "
            "turn another table into a polars DataFrame first, such as with "
            "pl.from_pandas"
        )
    if isinstance(path, pl.DataFrame):
        if name is None:
            raise ValueError(
                "a table in memory needs a name, which stands where a file name would"
            )
        if any(
            option is not None for option in (file_format, sheet, encoding, separator)
        ):
            raise ValueError(
                "file_format, sheet, encoding and separator are for files, not a "
                "table in memory"
            )
        raw_table = table_from_frame(path, name)
        source_sha256 = raw_table.content_sha256
    else:
        if name is not None:
            raise ValueError("name is for a table in memory; a file has its own")
        given = dict(
            file_format=file_format or detect_file_format(Path(path)),
            sheet=sheet,
            encoding=encoding,
            separator=separator,
        )
        read_options = {k: value for k, value in given.items() if value is not None}
        source_sha256 = file_sha256(Path(path))
        # The format as given: read_table checks a .tsv file for CSV quotes
        # only when the format comes from the suffix.
        raw_table = read_table(path, **{**read_options, "file_format": file_format})
    # Excel says which cells are numbers: only a column of both is refused,
    # once the plan says which columns are read with a decimal comma.
    if raw_table.number_cells and raw_table.file_format != "excel":
        _check_no_decimal_comma(field_def_enum, raw_table)
    context = build_mapping_context(
        field_def_enum, raw_table, ranking_config=ranking_config
    )
    with Workspace(raw_table) as workspace:
        session = OnboardingSession(
            field_def_enum, raw_table, workspace, ranking_config=ranking_config
        )
        outcome = mapping_step(session, context)
    if isinstance(outcome, MappingPlan):
        outcome = MappingOutcome(plan=outcome)
    if raw_table.number_cells:
        declared = {
            spec.field_name
            for spec in iter_field_specs(field_def_enum)
            if isinstance(spec.parser, FloatParser) and spec.parser.decimal_comma
        }
        commas = [
            mapping.field_name
            for mapping in outcome.plan.mappings
            if (
                mapping.reading.get("decimal_comma")
                or (
                    mapping.field_name in declared
                    and mapping.reading.get("decimal_comma") is not False
                )
            )
            and (
                raw_table.file_format != "excel"
                or mapping.source_column in raw_table.number_cells_among_text
            )
        ]
        if commas:
            raise ValueError(
                f"{', '.join(commas)}: {_numbers_in_words(raw_table)}, which have a "
                "decimal point whatever they show, so they cannot be read with a "
                "decimal comma. Answer without --read for numbers, or send the column "
                "as text only"
            )
    plan = validate_plan(
        field_def_enum,
        raw_table,
        outcome.plan,
        context,
        validation_config=onboarding_config.validation,
        ranking_config=ranking_config,
    )
    if plan.is_resolved:
        result = execute(field_def_enum, raw_table, plan)
    else:
        plan = attach_issue_evidence(
            field_def_enum, raw_table, plan, ranking_config=ranking_config
        )
        result = needs_review_result(raw_table, plan)
    result.read_options = read_options
    result.fields = with_readings(iter_field_specs(field_def_enum), plan)
    result.in_memory = raw_table.in_memory
    if raw_table.percent_cells:
        # Only these go back as number cells with the rejected rows; typed
        # numbers go back as text, under which a % in the header means what
        # it meant for them.
        result.number_columns = list(raw_table.number_columns)
        result.number_cells_among_text = dict(raw_table.number_cells_among_text)
    result.original_headers = {
        **raw_table.renamed_columns,
        **dict.fromkeys(raw_table.unnamed_columns, ""),
    }
    result.columns_in_words = {
        column: raw_table.in_words(column)
        for column in raw_table.columns
        if raw_table.in_words(column) != f"`{column}`"
    }
    _write_for_fields(
        raw_table,
        plan,
        result,
        {spec.field_name: spec for spec in iter_field_specs(field_def_enum)},
    )
    # For values written in a text cell: the rows not loaded go back as text,
    # but a column of Excel number cells stays one, where 12.5 is 1250%.
    result.how_to_write = {
        spec.field_name: (
            spec_for_column
            if raw_table.file_format == "excel"
            and column in raw_table.number_cell_columns
            else spec_for_text
        )(spec, raw_table, column).parser.in_words()
        for spec in result.fields
        if (mapping := plan.get_mapping(spec.field_name)) is not None
        and (column := mapping.source_column) in raw_table.columns
    }
    # Should the rows go to a CSV file, its number cells are text there, and
    # each one under a % keeps its sign.
    for spec in result.fields:
        mapping = plan.get_mapping(spec.field_name)
        column = None if mapping is None else mapping.source_column
        if column not in result.text_for_cells:
            continue
        parser = spec_for_text(spec, raw_table, column).parser
        if getattr(parser, "default_unit", None) == PERCENT:
            parser = parser.model_copy(update={"default_unit": None})
        in_text = parser.in_words()
        if in_text != result.how_to_write.get(spec.field_name):
            result.how_to_write_in_csv[spec.field_name] = in_text
    # Only the rows loaded, when some are.
    loaded = None
    if result.typed_df is not None:
        loaded = result.typed_df[ROW_NO_COLUMN].to_list()
    result.value_readings = {
        spec.field_name: read_column(spec, raw_table, column, loaded)
        for spec in result.fields
        if (mapping := plan.get_mapping(spec.field_name)) is not None
        and (column := mapping.source_column) in raw_table.columns
    }
    result.source_sha256 = source_sha256
    result.settings = settings_of(onboarding_config)
    result.context = context
    result.proposed_plan = outcome.answered_plan or outcome.plan
    result.agent_run = outcome.agent_run
    result.rulings = outcome.rulings
    result.run_dir = outcome.run_dir
    if outcome.run_dir is not None:
        write_json(Dossier(outcome.run_dir).arbitration / "final_plan.json", plan)
    return result
