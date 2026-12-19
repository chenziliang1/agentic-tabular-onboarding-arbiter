"""
Command line::

    python -m onboarding_arbiter onboard sales.tsv
    python -m onboarding_arbiter confirm runs/.../sales.plan.json --set order_date="Date 1"
    python -m onboarding_arbiter evaluate --mode names --mode values --use-case all

All use the distributor sales example unless ``--use-case`` names another one
or ``--schema`` names a Field Def Enum of your own as ``package.module:NAME``.
``evaluate`` also takes the baselines of :mod:`.core.baselines` as modes.
"""

from __future__ import annotations

import argparse
import importlib
import shlex
import sys
import typing as T
from pathlib import Path

from .core.agent import ModelSource
from .core.baselines import CODE_BASELINES, Baseline, baseline_step
from .core.confirmation import confirm, save_plan
from .core.dossier import write_json
from .core.evaluation import (
    CaseScore,
    EvaluationSummary,
    GoldenCase,
    score_case,
    summarize_scores,
)
from .core.executor import OnboardingResult
from .core.pipeline import DEFAULT_RUNS_DIR, Mode, OnboardingConfig, onboard
from .core.read_table import FileFormat
from .core.reading import EXCEL_SERIAL
from .core.report import make_report_paths, write_report
from .models.claude_api import claude_api_model
from .models.claude_cli import ClaudeCliModel

#: The Field Def Enum of each example, by the name of its package.
USE_CASES = {
    "distributor_sales": "OrderFields",
    "shipment_ledger": "ShipmentFields",
    "repair_requests": "RepairFields",
    "tool_rentals": "RentalFields",
}
DEFAULT_USE_CASE = "distributor_sales"
#: Examples that "all" leaves out: their files are large and made on demand.
LARGE_USE_CASES = ("tool_rentals",)
#: What ``evaluate`` can compare, simplest first.
EVALUATION_MODES: tuple[str, ...] = (*T.get_args(Baseline), *T.get_args(Mode)[::-1])
#: Model used when none is given.
DEFAULT_MODEL = "claude-api:claude-sonnet-5-5"

#: Shown when the Claude API has no valid credentials.
CREDENTIALS_HINT = (
    "The Claude API needs credentials: sign in with `ant auth login`, "
    "or set ANTHROPIC_API_KEY."
)

#: Exit code per final status; argparse itself uses 2.
EXIT_CODES = {
    "success": 0,
    "partial": 0,
    "failed": 1,
    "rejected": 1,
    "needs_review": 3,
}
#: Exit code when the run itself broke off, so there is no result to report.
EXIT_ERROR = 4


def load_object(reference: str) -> T.Any:
    """
    The object named by ``package.module:NAME``.
    """
    module_name, _, name = reference.partition(":")
    if not name:
        raise argparse.ArgumentTypeError(f"{reference!r} is not package.module:NAME")
    try:
        return getattr(importlib.import_module(module_name), name)
    except (ImportError, AttributeError) as e:
        raise argparse.ArgumentTypeError(f"cannot load {reference!r}: {e}") from e


class Suite(T.NamedTuple):
    """
    A schema with its settings, and its golden files when they are needed.
    """

    schema: T.Any
    config: OnboardingConfig
    cases: list[GoldenCase]


def load_use_case(name: str) -> Suite:
    """
    One of the examples.
    """
    package = f"onboarding_arbiter.use_cases.{name}"
    return Suite(
        load_object(f"{package}:{USE_CASES[name]}"),
        load_object(f"{package}:ONBOARDING_CONFIG"),
        load_object(f"{package}:GOLDEN_CASES"),
    )


def parse_model(text: str) -> ModelSource:
    """
    A model from the command line: ``claude-api:<model ID>`` calls the Claude
    API, ``claude-cli:<model>`` runs on the local Claude Code login.
    """
    provider, _, name = text.partition(":")
    if not name:
        raise argparse.ArgumentTypeError(f"{text!r} is not provider:model")
    if provider == "claude-api":
        return lambda: claude_api_model(name)
    if provider == "claude-cli":
        return lambda: ClaudeCliModel(name)
    raise argparse.ArgumentTypeError(
        f"unknown provider {provider!r}; use claude-api or claude-cli"
    )


def _at_least_one(text: str) -> int:
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def parse_separator(text: str) -> str:
    """
    A separator from the command line, where a tab is hard to type.
    """
    return {"tab": "\t", "\\t": "\t"}.get(text, text)


READ_OPTIONS = ("file_format", "sheet", "encoding", "separator")


def parse_answer(text: str) -> tuple[str, str | None]:
    """
    ``FIELD=COLUMN`` from the command line; ``FIELD=`` for a field without one.
    """
    field_name, equals, column = text.partition("=")
    if not equals:
        raise argparse.ArgumentTypeError(f"{text!r} is not FIELD=COLUMN")
    return field_name.strip(), column or None


def build_parser() -> argparse.ArgumentParser:
    """
    The command line parser.
    """
    target = argparse.ArgumentParser(add_help=False)
    target.add_argument(
        "--schema",
        metavar="MODULE:NAME",
        help="your own Field Def Enum, instead of an example's",
    )
    target.add_argument(
        "--config",
        metavar="MODULE:NAME",
        help="an OnboardingConfig; the framework's defaults with your own --schema",
    )
    target.add_argument(
        "--debug", action="store_true", help="show the traceback of an error"
    )
    common = argparse.ArgumentParser(add_help=False, parents=[target])
    common.add_argument(
        "--model",
        type=parse_model,
        default=DEFAULT_MODEL,
        help=f"claude-api:<model ID> or claude-cli:<model>; default {DEFAULT_MODEL}",
    )
    common.add_argument(
        "--arbiter-model", type=parse_model, help="another model for the arbiter"
    )
    common.add_argument(
        "--runs-dir",
        type=Path,
        default=DEFAULT_RUNS_DIR,
        help="where run folders go; they hold raw values of the source file",
    )
    parser = argparse.ArgumentParser(prog="python -m onboarding_arbiter")
    commands = parser.add_subparsers(dest="command", required=True)

    one = commands.add_parser("onboard", parents=[common], help="onboard one file")
    one.add_argument(
        "path",
        type=Path,
        help="a CSV, TSV, Excel (.xlsx .xlsm .xls), OpenDocument (.ods), Parquet, "
        "or JSON file: an array of objects (.json) or one object per line (.jsonl "
        ".ndjson)",
    )
    one.add_argument(
        "--format",
        dest="file_format",
        choices=T.get_args(FileFormat),
        help="the file format, when the suffix does not tell; excel also reads "
        ".ods, csv any text file",
    )
    one.add_argument(
        "--use-case",
        choices=USE_CASES,
        help=f"the example to use; default {DEFAULT_USE_CASE}",
    )
    one.add_argument("--mode", choices=T.get_args(Mode), default="arbitrated")
    one.add_argument(
        "--output-dir", type=Path, help="for the report; default: the run folder"
    )
    one.add_argument("--sheet", help="Excel sheet, when several have data")
    one.add_argument(
        "--encoding", help="of a text or JSON file that is not UTF-8, such as gb18030"
    )
    one.add_argument(
        "--separator",
        type=parse_separator,
        help="between the cells of a text file, such as ';' or tab; by default "
        "found from the first lines, and a tab in .tsv and .tab files",
    )

    answer = commands.add_parser(
        "confirm",
        parents=[target],
        help="carry on from a finished run with a person's decisions, without a model",
    )
    answer.add_argument("plan", type=Path, help="the .plan.json file of that run")
    answer.add_argument(
        "--use-case",
        choices=USE_CASES,
        help=f"the example of that run; default {DEFAULT_USE_CASE}",
    )
    answer.add_argument(
        "--set",
        type=parse_answer,
        action="append",
        default=[],
        metavar="FIELD=COLUMN",
        help="the column that holds a field; FIELD= when there is none. May be repeated",
    )
    answer.add_argument(
        "--accept",
        action="append",
        default=[],
        metavar="FIELD",
        help="the column in the plan is right. May be repeated",
    )
    answer.add_argument(
        "--read",
        type=parse_answer,
        action="append",
        default=[],
        metavar="FIELD=HOW",
        help="how the column of a field is written where it is read another way, such as "
        "DD/MM/YYYY or 1.234,56, or excel-serial for dates written as Excel day numbers "
        "such as 46300; FIELD= for the schema's way. Accepts the column, but does not say "
        "which of two columns that could be swapped is which. May be repeated",
    )
    answer.add_argument(
        "--source", type=Path, help="where the source file is now, if it was moved"
    )

    many = commands.add_parser(
        "evaluate", parents=[common], help="score the golden files with a real model"
    )
    many.add_argument(
        "--mode",
        choices=EVALUATION_MODES,
        action="append",
        help="may be repeated; default: single and arbitrated. names and values "
        "need no model",
    )
    many.add_argument(
        "--use-case",
        choices=[*USE_CASES, "all"],
        action="append",
        help=f"may be repeated; default {DEFAULT_USE_CASE}. all leaves out "
        f"{', '.join(LARGE_USE_CASES)}",
    )
    many.add_argument(
        "--cases",
        metavar="MODULE:NAME",
        help="a list of GoldenCase; needed with your own --schema",
    )
    many.add_argument("--only", action="append", help="file name; may be repeated")
    many.add_argument("--repeat", type=_at_least_one, default=1, help="runs per file")
    many.add_argument("--output", type=Path, help="write all scores as JSON")
    return parser


def load_suites(
    parser: argparse.ArgumentParser, arguments: argparse.Namespace
) -> list[Suite]:
    """
    What ``--use-case``, or ``--schema``, ``--config`` and ``--cases`` name. The
    settings and golden files of an example go only with its own schema.
    """
    own = [arguments.schema, arguments.config, getattr(arguments, "cases", None)]
    if arguments.schema is None and any(own):
        parser.error("--config and --cases need your own --schema")
    if arguments.schema is None:
        names = arguments.use_case or DEFAULT_USE_CASE
        names = [names] if isinstance(names, str) else names
        if "all" in names:
            # A large example named as well is added, not dropped.
            names = [
                *(name for name in USE_CASES if name not in LARGE_USE_CASES),
                *(name for name in names if name != "all"),
            ]
        return [load_use_case(name) for name in dict.fromkeys(names)]
    if arguments.use_case:
        parser.error("give --use-case or your own --schema, not both")
    if arguments.command == "evaluate" and arguments.cases is None:
        parser.error("your own --schema needs --cases")
    try:
        config, cases = OnboardingConfig(), []
        if arguments.config is not None:
            config = load_object(arguments.config)
        if arguments.command == "evaluate":
            cases = load_object(arguments.cases)
        return [Suite(load_object(arguments.schema), config, cases)]
    except argparse.ArgumentTypeError as e:
        parser.error(str(e))


def broken_agents(result: OnboardingResult) -> list[str]:
    """
    Errors of agents that broke off, such as by a network error, as opposed to
    agents that gave a wrong answer or none. Single mode raises such errors;
    arbitrated mode goes on without the agent, and its score would say more
    about the network than about the mode.
    """
    parts = [] if result.agent_run is None else result.agent_run.parts
    return [f"{p.name}: {p.error}" for p in parts if p.stop_reason == "exception"]


def run_onboard(arguments: argparse.Namespace, suite: Suite) -> int:
    """
    The ``onboard`` command.
    """
    single = arguments.mode == "single"
    result = onboard(
        suite.schema,
        arguments.path,
        model=arguments.model,
        arbiter_model=None if single else arguments.arbiter_model,
        mode=arguments.mode,
        runs_dir=arguments.runs_dir,
        onboarding_config=suite.config,
        **{name: getattr(arguments, name) for name in READ_OPTIONS},
    )
    output_dir = arguments.output_dir or result.run_dir or arguments.runs_dir
    return show_result(arguments, result, output_dir)


def run_confirm(arguments: argparse.Namespace, suite: Suite) -> int:
    """
    The ``confirm`` command.
    """
    columns = dict(arguments.set)
    if len(columns) < len(arguments.set):
        raise ValueError("two answers for the same field")
    readings = {name: how or "" for name, how in arguments.read}
    if len(readings) < len(arguments.read):
        raise ValueError("two readings for the same field")
    result = confirm(
        suite.schema,
        arguments.plan,
        columns,
        arguments.accept,
        source_path=arguments.source,
        onboarding_config=suite.config,
        readings=readings,
    )
    return show_result(arguments, result, arguments.plan.parent)


def confirm_command(
    arguments: argparse.Namespace, result: OnboardingResult, plan_path: Path
) -> str:
    """
    The command that answers what is open, with COLUMN where a person fills in.
    """
    parts = ["python", "-m", "onboarding_arbiter", "confirm", str(plan_path)]
    for name in ("use_case", "schema", "config"):
        value = getattr(arguments, name)
        if value is not None:
            parts += [f"--{name.replace('_', '-')}", value]
    open_fields = {issue.field_name for issue in result.plan.issues}
    in_question = {
        column
        for issue in result.plan.issues
        if issue.field_name is None
        for column in issue.candidates
    }
    open_fields |= {
        m.field_name for m in result.plan.mappings if m.source_column in in_question
    }
    names = [field.field_name for field in result.context.fields]
    # An issue may be about the plan as a whole: then every field is open.
    for name in [name for name in names if name in open_fields] or names:
        parts += ["--set", f"{name}=COLUMN"]
    return shlex.join(parts)


def show_result(
    arguments: argparse.Namespace, result: OnboardingResult, output_dir: Path
) -> int:
    """
    Write the report and the plan, and print what came out.
    """
    paths = make_report_paths(result.source_path, output_dir=output_dir)
    written = write_report(result, paths)
    plan_path = paths.report.with_name(
        paths.report.name.removesuffix(".report.md") + ".plan.json"
    )
    written.append(save_plan(result, plan_path))
    print(f"status: {result.status}")
    if result.quarantine_df is not None and result.quarantine_df.height:
        loaded = 0 if result.typed_df is None else result.typed_df.height
        aside = result.quarantine_df.height
        print(f"rows: {loaded} loaded, {aside} set aside")
    for mapping in result.plan.mappings:
        print(f"  {mapping.field_name} <- {mapping.source_column or '(none)'}")
    for issue, decision in result.plan.settled_lines():
        name = issue.field_name or "plan"
        print(f"  ! {name}: you decided on {decision} although: {issue.message}")
    for issue in result.plan.issues:
        print(f"  ? {issue.field_name or 'plan'}: {issue.kind}: {issue.message}")
    if result.run_dir is not None:
        print(f"agent files: {result.run_dir}")
    for path in written:
        print(f"wrote: {path}")
    if result.status == "rejected":
        missing = ", ".join(result.plan.missing_for_good)
        print(f"\nThe file cannot be loaded without {missing}: ask its sender for it.")
    if result.status == "needs_review":
        print("\nTo decide, put the right name for every COLUMN and run:")
        print(f"  {confirm_command(arguments, result, plan_path)}")
        print(
            "FIELD= says there is no column, --accept FIELD that the one above is right."
        )
        if any(i.topic.startswith(("dates:", "numbers:")) for i in result.plan.issues):
            print(
                "--read FIELD=DD/MM/YYYY (or 1.234,56) says how a column is written, "
                "where it is read another way."
            )
        if any(f"={EXCEL_SERIAL}" in i.suggestion for i in result.plan.issues):
            print(
                f"--read FIELD={EXCEL_SERIAL} reads a column of Excel day numbers, such as "
                "46300 for 2026-10-05, as dates."
            )
    return EXIT_CODES[result.status]


def _short_path(path: Path, runs_dir: Path) -> Path:
    """
    A run folder relative to the runs folder, when it is in it.
    """
    try:
        return path.relative_to(runs_dir)
    except ValueError:
        return path


def _score_line(mode: str, score: CaseScore, runs_dir: Path, repeat: int = 1) -> str:
    silent = ", ".join(score.silent_errors) or "-"
    asked = ", ".join(score.issue_fields) or "-"
    flag = "ok" if score.status_ok else f"expected {score.expected_status}"
    line = (
        f"{mode:<11} {score.filename:<30} "
        f"{score.correct_fields}/{score.fields} correct, silent errors: {silent}, "
        f"asked: {asked}, {score.status} ({flag}), "
        f"{score.total_tokens} tokens, {score.seconds:.0f} s"
    )
    if repeat > 1:
        line += f", run {score.repeat} of {repeat}"
    if score.run_dir is not None:
        line += f", files: {_short_path(score.run_dir, runs_dir)}"
    return line


class BrokenRunError(RuntimeError):
    """
    A run in which an agent broke off; its run folder, if any, is kept.
    """

    def __init__(self, message: str, run_dir: Path | None) -> None:
        super().__init__(message)
        self.run_dir = run_dir


def _evaluate_one(
    arguments: argparse.Namespace,
    suite: Suite,
    case: GoldenCase,
    mode: str,
    repeat: int = 1,
) -> CaseScore:
    """
    One file in one mode, the given run of it, counted from 1.

    :raises BrokenRunError: if an agent broke off.
    :raises Exception: whatever else breaks the run off.
    """
    how: dict[str, T.Any]
    if mode in T.get_args(Baseline):
        how = {"mapping_step": baseline_step(mode, arguments.model, suite.config)}
    else:
        how = {"model": arguments.model, "mode": mode}
        if mode == "arbitrated":
            how["arbiter_model"] = arguments.arbiter_model
    result = onboard(
        suite.schema,
        case.path,
        runs_dir=arguments.runs_dir,
        onboarding_config=suite.config,
        **how,
    )
    broken = broken_agents(result)
    if broken:
        raise BrokenRunError("; ".join(broken), result.run_dir)
    score = score_case(suite.schema, case, result, suite.config.validation)
    score.mode = mode
    score.repeat = repeat
    return score


def comparison_table(summaries: dict[str, EvaluationSummary]) -> str:
    """
    The modes side by side, as a Markdown table. A wrong field is one that was
    filled in wrongly without a question. The checks are those by code: plan
    validation, which every mode goes through, and the arbiter's gate.
    """
    lines = [
        "| mode | correct before checks | wrong before checks | correct | wrong | asked "
        "| tokens per file | runs | broken off |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for mode, s in summaries.items():
        shares = (
            s.proposed_accuracy,
            s.proposed_silent_error_rate,
            s.mapping_accuracy,
            s.silent_error_rate,
            s.review_rate,
        )
        # Without a single run there is no rate, least of all 0% wrong.
        cells = [mode, *(f"{share:.1%}" if s.files else "-" for share in shares)]
        cells.append(f"{s.mean_tokens:,.0f}" if s.files else "-")
        cells += [str(s.files), str(s.failed_runs)]
        lines.append(f"| {' | '.join(cells)} |")
    if any(s.failed_runs for s in summaries.values()):
        lines += ["", "Runs that broke off are in no rate, so the rows cover different"]
        lines[-1] += " files: do not compare them before every run went through."
    return "\n".join(lines)


def check_output(parser: argparse.ArgumentParser, path: Path | None) -> None:
    """
    Refuse an output file that cannot be written before any run is paid for.
    """
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a"):
            pass
    except OSError as e:
        parser.error(f"cannot write --output {path}: {e.strerror}")


def run_evaluate(arguments: argparse.Namespace, suites: list[Suite]) -> int:
    """
    The ``evaluate`` command.
    """
    work = [(suite, case) for suite in suites for case in suite.cases]
    if arguments.only:
        unknown = set(arguments.only) - {case.filename for _, case in work}
        if unknown:
            names = ", ".join(sorted(unknown))
            print(f"no golden case has the file name {names}", file=sys.stderr)
            return 1
        work = [(s, case) for s, case in work if case.filename in arguments.only]
    missing = [case.filename for _, case in work if not case.path.exists()]
    if missing:
        print(f"there is no file {', '.join(missing)}", file=sys.stderr)
        for name in arguments.use_case or ():
            if name in LARGE_USE_CASES:
                make = f"python -m onboarding_arbiter.use_cases.{name}.make_data"
                print(f"make the files first: {make}", file=sys.stderr)
        return 1
    output: dict[str, T.Any] = {}
    summaries: dict[str, EvaluationSummary] = {}
    modes = dict.fromkeys(arguments.mode or ("single", "arbitrated"))
    if "arbitrated" in modes:
        print(f"run folders are in {arguments.runs_dir}", flush=True)
    for mode in modes:
        scores, errors = [], []
        # Code gives the same answer every time.
        repeat = 1 if mode in CODE_BASELINES else arguments.repeat
        for number in range(1, repeat + 1):
            for suite, case in work:
                try:
                    score = _evaluate_one(arguments, suite, case, mode, number)
                except Exception as e:
                    if arguments.debug:
                        raise
                    run_dir = getattr(e, "run_dir", None)
                    errors.append(
                        {
                            "filename": case.filename,
                            "repeat": number,
                            "run_dir": None if run_dir is None else str(run_dir),
                            "error": str(e),
                        }
                    )
                    print(f"{mode:<11} {case.filename:<30} error: {e}", flush=True)
                    continue
                scores.append(score)
                print(_score_line(mode, score, arguments.runs_dir, repeat), flush=True)
        summaries[mode] = summarize_scores(scores, failed_runs=len(errors))
        output[mode] = {
            "scores": [score.model_dump(mode="json") for score in scores],
            "errors": errors,
            "summary": summaries[mode].model_dump(mode="json"),
        }
        print(f"{mode}: {summaries[mode].model_dump_json()}\n", flush=True)
        if arguments.output is not None:
            # After every mode: a later one may be stopped half way.
            write_json(arguments.output, output)
    print(comparison_table(summaries))
    return 1 if any(s.failed_runs for s in summaries.values()) else 0


def main(argv: list[str] | None = None) -> int:
    """
    Run one command and return its exit code.
    """
    parser = build_parser()
    arguments = parser.parse_args(argv)
    suites = load_suites(parser, arguments)
    if arguments.command == "evaluate":
        check_output(parser, arguments.output)
        return run_evaluate(arguments, suites)
    if arguments.command == "confirm" and not (
        arguments.set or arguments.accept or arguments.read
    ):
        parser.error("confirm needs at least one --set, --accept or --read")
    run = run_confirm if arguments.command == "confirm" else run_onboard
    try:
        return run(arguments, suites[0])
    except Exception as e:
        if arguments.debug:
            raise
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        if "authentication" in str(e):
            print(CREDENTIALS_HINT, file=sys.stderr)
        return EXIT_ERROR
