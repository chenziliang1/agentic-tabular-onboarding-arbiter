"""
Command line::

    python -m onboarding_arbiter onboard sales.tsv
    python -m onboarding_arbiter evaluate --mode single --mode arbitrated

Both use the distributor sales schema unless ``--schema`` and ``--config`` name
another one as ``package.module:NAME``.
"""

from __future__ import annotations

import argparse
import importlib
import sys
import typing as T
from pathlib import Path

from .core.agent import ModelSource
from .core.dossier import write_json
from .core.evaluation import CaseScore, GoldenCase, score_case, summarize_scores
from .core.pipeline import DEFAULT_RUNS_DIR, Mode, onboard
from .core.report import make_report_paths, write_report
from .models.claude_cli import ClaudeCliModel

_USE_CASE = "onboarding_arbiter.use_cases.distributor_sales"
DEFAULT_SCHEMA = f"{_USE_CASE}:OrderFields"
DEFAULT_CONFIG = f"{_USE_CASE}:ONBOARDING_CONFIG"
DEFAULT_CASES = f"{_USE_CASE}:GOLDEN_CASES"
#: Model used when none is given: the local Claude Code login, no API key.
DEFAULT_MODEL = "claude-cli:haiku"

#: Exit code per final status; argparse itself uses 2.
EXIT_CODES = {"success": 0, "partial": 0, "failed": 1, "needs_review": 3}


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


def parse_model(text: str) -> ModelSource:
    """
    A model from the command line: ``claude-cli:<model>`` runs on the local
    Claude Code login, ``bedrock:<model ID>`` on Amazon Bedrock.
    """
    provider, _, name = text.partition(":")
    if not name:
        raise argparse.ArgumentTypeError(f"{text!r} is not provider:model")
    if provider == "claude-cli":
        return lambda: ClaudeCliModel(name)
    if provider == "bedrock":
        return name
    raise argparse.ArgumentTypeError(
        f"unknown provider {provider!r}; use claude-cli or bedrock"
    )


def build_parser() -> argparse.ArgumentParser:
    """
    The command line parser.
    """
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--model",
        type=parse_model,
        default=DEFAULT_MODEL,
        help=f"claude-cli:<model> or bedrock:<model ID>; default {DEFAULT_MODEL}",
    )
    common.add_argument(
        "--arbiter-model", type=parse_model, help="another model for the arbiter"
    )
    common.add_argument("--schema", type=load_object, default=DEFAULT_SCHEMA)
    common.add_argument("--config", type=load_object, default=DEFAULT_CONFIG)
    common.add_argument(
        "--runs-dir",
        type=Path,
        default=DEFAULT_RUNS_DIR,
        help="where run folders go; they hold raw values of the source file",
    )
    parser = argparse.ArgumentParser(prog="python -m onboarding_arbiter")
    commands = parser.add_subparsers(dest="command", required=True)

    one = commands.add_parser("onboard", parents=[common], help="onboard one file")
    one.add_argument("path", type=Path)
    one.add_argument("--mode", choices=T.get_args(Mode), default="arbitrated")
    one.add_argument(
        "--output-dir", type=Path, help="for the report; default: the run folder"
    )

    many = commands.add_parser(
        "evaluate", parents=[common], help="score the golden files with a real model"
    )
    many.add_argument(
        "--mode", choices=T.get_args(Mode), action="append", help="may be repeated"
    )
    many.add_argument("--cases", type=load_object, default=DEFAULT_CASES)
    many.add_argument("--only", action="append", help="file name; may be repeated")
    many.add_argument("--repeat", type=int, default=1, help="runs per file")
    many.add_argument("--output", type=Path, help="write all scores as JSON")
    return parser


def run_onboard(arguments: argparse.Namespace) -> int:
    """
    The ``onboard`` command.
    """
    single = arguments.mode == "single"
    result = onboard(
        arguments.schema,
        arguments.path,
        model=arguments.model,
        arbiter_model=None if single else arguments.arbiter_model,
        mode=arguments.mode,
        runs_dir=arguments.runs_dir,
        onboarding_config=arguments.config,
    )
    output_dir = arguments.output_dir or result.run_dir or arguments.runs_dir
    written = write_report(
        result, make_report_paths(arguments.path, output_dir=output_dir)
    )
    print(f"status: {result.status}")
    for mapping in result.plan.mappings:
        print(f"  {mapping.field_name} <- {mapping.source_column or '(none)'}")
    for issue in result.plan.issues:
        print(f"  ? {issue.field_name or 'plan'}: {issue.kind}: {issue.message}")
    if result.run_dir is not None:
        print(f"agent files: {result.run_dir}")
    for path in written:
        print(f"wrote: {path}")
    return EXIT_CODES[result.status]


def _score_line(mode: str, score: CaseScore) -> str:
    silent = ", ".join(score.silent_errors) or "-"
    asked = ", ".join(score.issue_fields) or "-"
    flag = "ok" if score.status_ok else f"expected {score.expected_status}"
    return (
        f"{mode:<11} {score.filename:<30} "
        f"{score.correct_fields}/{score.fields} correct, silent errors: {silent}, "
        f"asked: {asked}, {score.status} ({flag}), "
        f"{score.total_tokens} tokens, {score.seconds:.0f} s"
    )


def run_evaluate(arguments: argparse.Namespace) -> int:
    """
    The ``evaluate`` command.
    """
    cases: list[GoldenCase] = arguments.cases
    if arguments.only:
        cases = [case for case in cases if case.filename in arguments.only]
    if not cases:
        print("no golden case has that file name", file=sys.stderr)
        return 1
    output: dict[str, T.Any] = {}
    n_errors = 0
    for mode in dict.fromkeys(arguments.mode or T.get_args(Mode)):
        scores, errors = [], []
        for _ in range(arguments.repeat):
            for case in cases:
                try:
                    result = onboard(
                        arguments.schema,
                        case.path,
                        model=arguments.model,
                        arbiter_model=None
                        if mode == "single"
                        else arguments.arbiter_model,
                        mode=mode,
                        runs_dir=arguments.runs_dir,
                        onboarding_config=arguments.config,
                    )
                except Exception as e:
                    errors.append({"filename": case.filename, "error": str(e)})
                    print(f"{mode:<11} {case.filename:<30} error: {e}", flush=True)
                    continue
                score = score_case(arguments.schema, case, result)
                scores.append(score)
                print(_score_line(mode, score), flush=True)
        n_errors += len(errors)
        output[mode] = {
            "scores": [score.model_dump(mode="json") for score in scores],
            "errors": errors,
        }
        if scores:
            summary = summarize_scores(scores)
            output[mode]["summary"] = summary.model_dump(mode="json")
            print(f"{mode}: {summary.model_dump_json()}\n", flush=True)
    if arguments.output is not None:
        write_json(arguments.output, output)
    return 1 if n_errors else 0


def main(argv: list[str] | None = None) -> int:
    """
    Run one command and return its exit code.
    """
    arguments = build_parser().parse_args(argv)
    if arguments.command == "onboard":
        return run_onboard(arguments)
    return run_evaluate(arguments)
