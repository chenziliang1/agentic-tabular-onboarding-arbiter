import csv
import json
import runpy
import shlex
import sys
from pathlib import Path

import pytest
from strands.models.anthropic import AnthropicModel

from onboarding_arbiter import cli
from onboarding_arbiter.api import OnboardingConfig, fixed_plan_step, onboard
from onboarding_arbiter.models.claude_cli import ClaudeCliModel
from onboarding_arbiter.use_cases import shipment_ledger, tool_rentals
from onboarding_arbiter.use_cases.distributor_sales import DATA_DIR, get_golden_case
from onboarding_arbiter.use_cases.tool_rentals.make_data import make_files
from tests.agents import decide, field_of, read_all, report
from tests.fixtures import plan_of
from tests.scripted_model import ScriptedModel

CASE = get_golden_case("01-clean.tsv")


def correct(turn):
    field = field_of(turn)
    if field is not None:
        return report(CASE.sources[field])
    if "You are the arbiter" in turn.system_prompt and turn.number == 1:
        return read_all(turn)
    return decide(**CASE.sources)


@pytest.fixture
def scripted(monkeypatch):
    """Every model on the command line plays ``scripted.script``."""

    def parse(text):
        if text == "bad":
            return ScriptedModel(lambda turn: ConnectionError("down"))
        return ScriptedModel(correct, text)

    monkeypatch.setattr(cli, "parse_model", parse)


def test_models():
    assert isinstance(cli.parse_model("claude-cli:haiku")(), ClaudeCliModel)
    model = cli.parse_model("claude-api:claude-sonnet-5-5")()
    assert isinstance(model, AnthropicModel)
    assert model.get_config()["model_id"] == "claude-sonnet-5-5"
    assert cli.DEFAULT_MODEL == "claude-api:claude-sonnet-5-5"


@pytest.mark.parametrize(
    "arguments",
    [
        ["onboard", "x.tsv", "--model", "haiku"],
        ["onboard", "x.tsv", "--model", "other:x"],
        ["onboard", "x.tsv", "--schema", "no_colon"],
        ["onboard", "x.tsv", "--schema", "onboarding_arbiter.api:Nope"],
        ["onboard", "x.tsv", "--schema", "no_such_module:X"],
        [],
    ],
)
def test_bad_arguments(arguments, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(arguments)
    assert e.value.code == 2


def test_onboard(scripted, tmp_path, capsys):
    path = str(CASE.path)
    assert cli.main(["onboard", path, "--runs-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "status: success" in out
    assert "status <- (none)" in out
    run_dir = next(tmp_path.iterdir())
    assert len(list(run_dir.glob("*.report.md"))) == 1


def test_onboard_needs_review(scripted, tmp_path, capsys):
    path = str(DATA_DIR / "05-broken.tsv")  # the scripted answers do not fit it
    arguments = ["onboard", path, "--mode", "single", "--output-dir", str(tmp_path)]
    assert cli.main(arguments) == 3
    assert "? " in capsys.readouterr().out


def test_evaluate(scripted, tmp_path, capsys):
    output = tmp_path / "scores.json"
    arguments = ["evaluate", "--only", "01-clean.tsv", "--repeat", "2"]
    arguments += ["--runs-dir", str(tmp_path / "runs"), "--output", str(output)]
    assert cli.main(arguments) == 0
    scores = json.loads(output.read_text())
    assert set(scores) == {"arbitrated", "single"}
    assert scores["arbitrated"]["summary"]["mapping_accuracy"] == 1.0
    assert len(scores["single"]["scores"]) == 2
    # Each score says which run it was and where its files are.
    single, arbitrated = scores["single"]["scores"], scores["arbitrated"]["scores"]
    assert [s["repeat"] for s in single] == [1, 2]
    assert {s["mode"] for s in single} == {"single"}
    assert [s["run_dir"] for s in single] == [None, None]  # single writes none
    folders = [Path(s["run_dir"]) for s in arbitrated]
    assert len(set(folders)) == 2
    for folder in folders:
        assert folder.parent == tmp_path / "runs"
        assert (folder / "arbitration" / "final_plan.json").is_file()
    out = capsys.readouterr().out
    assert f"run folders are in {tmp_path / 'runs'}" in out
    assert f"run 2 of 2, files: {folders[1].name}" in out


def test_evaluate_keeps_the_reason_for_a_wrong_field(tmp_path, capsys):
    """Code makes a known mistake here: it trusts the name Resolution."""
    output = tmp_path / "scores.json"
    arguments = ["evaluate", "--use-case", "repair_requests", "--mode", "names"]
    arguments += ["--only", "03-misleading-names.tsv", "--output", str(output)]
    cli.main(arguments)
    (score,) = json.loads(output.read_text())["names"]["scores"]
    assert (score["mode"], score["repeat"], score["run_dir"]) == ("names", 1, None)
    (wrong,) = score["silent_error_details"]
    assert wrong["field_name"] == "work_performed"
    assert (wrong["chosen_column"], wrong["expected_columns"]) == (
        "Resolution",
        ["Remarks"],
    )
    assert wrong["expected_question"] is False
    assert wrong["confidence"] == 1.0
    assert wrong["rationale"] == "decided by name"
    assert score["proposed_silent_error_details"] == [wrong]
    asked = {item["field_name"]: item for item in score["asked_instead"]}
    assert asked["completed_date"]["expected_columns"] == ["Finished"]
    assert asked["completed_date"]["question"]
    assert "files:" not in capsys.readouterr().out


def test_errors_are_one_line(scripted, tmp_path, capsys):
    arguments = ["onboard", str(tmp_path / "nope.tsv")]
    assert cli.main(arguments) == cli.EXIT_ERROR
    assert capsys.readouterr().err.startswith("error: FileNotFoundError")
    with pytest.raises(FileNotFoundError):
        cli.main([*arguments, "--debug"])


def test_missing_credentials_say_what_to_do(monkeypatch, tmp_path, capsys):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    arguments = ["onboard", str(CASE.path), "--runs-dir", str(tmp_path)]
    for mode in ("single", "arbitrated"):
        assert cli.main([*arguments, "--mode", mode]) == cli.EXIT_ERROR
        assert "ant auth login" in capsys.readouterr().err


def test_own_schema_does_not_get_the_examples_settings(monkeypatch, capsys):
    """The example's business notes and golden files belong to its schema."""
    seen = []
    monkeypatch.setattr(cli, "run_onboard", lambda a, s: seen.append(s.config) or 0)
    own = "onboarding_arbiter.use_cases.shipment_ledger:ShipmentFields"
    cli.main(["onboard", "x.tsv"])
    cli.main(["onboard", "x.tsv", "--schema", own])
    assert seen[0].agent.cross_field_notes
    assert seen[1] == OnboardingConfig()
    with pytest.raises(SystemExit) as e:
        cli.main(["evaluate", "--schema", own])
    assert e.value.code == 2
    assert "needs --cases" in capsys.readouterr().err


@pytest.mark.parametrize(
    "arguments, problem",
    [
        (["--schema", "a.b:C", "--use-case", "shipment_ledger"], "not both"),
        (["--config", "a.b:C"], "need your own --schema"),
    ],
)
def test_contradicting_references(arguments, problem, capsys):
    with pytest.raises(SystemExit):
        cli.main(["onboard", "x.tsv", *arguments])
    assert problem in capsys.readouterr().err


def test_every_example_loads():
    for name in cli.USE_CASES:
        suite = cli.load_use_case(name)
        assert suite.cases
        assert suite.config.validation


def test_the_table_shows_runs_that_broke_off(scripted, capsys):
    arguments = ["evaluate", "--only", "01-clean.tsv", "--model", "bad"]
    arguments += ["--mode", "values", "--mode", "one_shot"]
    assert cli.main(arguments) == 1
    *_, table, note = capsys.readouterr().out.strip().split("\n\n")
    values, one_shot = table.splitlines()[-2:]
    assert values.endswith("| 1 | 0 |")
    assert "0.0%" not in one_shot
    assert one_shot.endswith("| - | 0 | 1 |")
    assert "do not compare" in note


def test_a_field_call_that_broke_off_breaks_the_run(scripted, monkeypatch, capsys):
    def parse(text):
        def script(turn):
            if field_of(turn) == "quantity":
                return ConnectionError("down")
            return "no"

        return ScriptedModel(script)

    monkeypatch.setattr(cli, "parse_model", parse)
    arguments = ["evaluate", "--only", "01-clean.tsv", "--model", "m"]
    assert cli.main([*arguments, "--mode", "per_field"]) == 1
    out = capsys.readouterr().out
    assert "error: field:quantity: ConnectionError: down" in out
    assert out.strip().splitlines()[-3].endswith("| - | 0 | 1 |")


def test_output_is_checked_before_any_run(scripted, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "run_evaluate", lambda *a: pytest.fail("ran"))
    (tmp_path / "file").write_text("x")
    for path in (tmp_path, tmp_path / "file" / "scores.json"):
        with pytest.raises(SystemExit):
            cli.main(["evaluate", "--output", str(path)])
        assert "cannot write --output" in capsys.readouterr().err


def test_code_layers_need_no_model(monkeypatch, tmp_path, capsys):
    """The first two layers over all examples, the same every time."""
    monkeypatch.setattr(cli, "parse_model", lambda text: pytest.fail)
    output = tmp_path / "scores.json"
    arguments = ["evaluate", "--mode", "names", "--mode", "values", "--repeat", "3"]
    arguments += ["--use-case", "all", "--output", str(output)]
    assert cli.main(arguments) == 0
    scores = json.loads(output.read_text())
    assert [len(scores[mode]["scores"]) for mode in ("names", "values")] == [20, 20]
    table = capsys.readouterr().out.split("\n\n")[-1].splitlines()
    assert table[0].startswith("| mode | correct before checks")
    assert [line.split(" | ")[0] for line in table[2:]] == ["| names", "| values"]


def test_a_broken_agent_is_no_score(monkeypatch, tmp_path, capsys):
    """An outage of the arbiter must not count as the mode being wrong."""

    def script(turn):
        return correct(turn) if field_of(turn) else ConnectionError("usage limit")

    monkeypatch.setattr(cli, "parse_model", lambda text: ScriptedModel(script))
    output = tmp_path / "scores.json"
    arguments = ["evaluate", "--only", "01-clean.tsv", "--runs-dir", str(tmp_path)]
    assert cli.main([*arguments, "--output", str(output)]) == 1
    scores = json.loads(output.read_text())
    for mode in ("single", "arbitrated"):
        assert scores[mode]["scores"] == []
        assert scores[mode]["summary"]["failed_runs"] == 1
        assert "usage limit" in scores[mode]["errors"][0]["error"]
        assert scores[mode]["errors"][0]["repeat"] == 1
    # The subagents' files of the broken run are kept, to read what they found.
    run_dir = Path(scores["arbitrated"]["errors"][0]["run_dir"])
    assert run_dir.parent == tmp_path
    assert (run_dir / "manifest.json").is_file()


def test_evaluate_reports_errors(scripted, tmp_path, capsys):
    arguments = ["evaluate", "--only", "01-clean.tsv", "--mode", "single"]
    assert cli.main([*arguments, "--model", "bad"]) == 1
    assert "error: down" in capsys.readouterr().out
    arguments += ["--only", "nope.tsv"]
    assert cli.main(arguments) == 1
    assert "nope.tsv" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.main(["evaluate", "--repeat", "0"])


def test_module_entry_point(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["onboarding_arbiter", "--help"])
    with pytest.raises(SystemExit) as e:
        runpy.run_module("onboarding_arbiter", run_name="__main__")
    assert e.value.code == 0


def test_how_to_read_the_file(scripted, tmp_path, capsys):
    lines = [line.split("\t") for line in CASE.path.read_text().splitlines()]
    lines = [[*line, "备注"] for line in lines]
    path = tmp_path / "a.txt"
    path.write_bytes("\n".join(map(";".join, lines)).encode("gb18030"))
    arguments = ["onboard", str(path), "--runs-dir", str(tmp_path / "runs")]
    assert cli.main(arguments) == cli.EXIT_ERROR
    assert "name its encoding" in capsys.readouterr().err
    assert cli.main([*arguments, "--encoding", "gb18030", "--separator", ";"]) == 0
    assert "status: success" in capsys.readouterr().out
    assert cli.parse_separator("tab") == cli.parse_separator("\\t") == "\t"


def test_a_tsv_written_with_csv_quotes(scripted, tmp_path, capsys):
    lines = [line.split("\t") for line in CASE.path.read_text().splitlines()]
    notes = ["备注", 'said "rush"', "line one\nline two"]
    lines = [[*line, notes[min(n, 2)]] for n, line in enumerate(lines)]
    path = tmp_path / "a.tsv"
    with path.open("w", encoding="utf-8", newline="") as file:
        csv.writer(file, delimiter="\t", lineterminator="\n").writerows(lines)
    arguments = ["onboard", str(path), "--runs-dir", str(tmp_path / "runs")]
    assert cli.main(arguments) == cli.EXIT_ERROR
    assert "looks written with quotes as a CSV file is" in capsys.readouterr().err
    assert cli.main([*arguments, "--format", "csv", "--separator", "tab"]) == 0
    assert "status: success" in capsys.readouterr().out
    (plan,) = (tmp_path / "runs").glob("*/*.plan.json")
    assert json.loads(plan.read_text())["read_options"] == {
        "file_format": "csv",
        "separator": "\t",
    }


def test_a_tsv_read_with_its_quotes_as_they_are(scripted, tmp_path, capsys):
    # Doubled quotes look written by CSV, but the person knows the quotes are
    # part of the value: --format tsv reads them as they are, then and later.
    lines = [line.split("\t") for line in CASE.path.read_text().splitlines()]
    notes = ["备注", '"said ""rush"""', "ok"]
    lines = [[*line, notes[min(n, 2)]] for n, line in enumerate(lines)]
    path = tmp_path / "a.tsv"
    path.write_text("\n".join(map("\t".join, lines)) + "\n", encoding="utf-8")
    arguments = ["onboard", str(path), "--runs-dir", str(tmp_path / "runs")]
    assert cli.main(arguments) == cli.EXIT_ERROR
    assert "--format tsv --separator tab" in capsys.readouterr().err
    assert cli.main([*arguments, "--format", "tsv"]) == 0
    assert "status: success" in capsys.readouterr().out
    (plan,) = (tmp_path / "runs").glob("*/*.plan.json")
    assert json.loads(plan.read_text())["read_options"] == {"file_format": "tsv"}
    field = next(name for name, column in CASE.sources.items() if column)
    assert cli.main(["confirm", str(plan), "--accept", field]) == 0
    assert "status: success" in capsys.readouterr().out


def test_the_format_of_a_file(scripted, tmp_path, capsys):
    header, *lines = [line.split("\t") for line in CASE.path.read_text().splitlines()]
    rows = [dict(zip(header, line, strict=True)) for line in lines]
    path = tmp_path / "a.dat"
    path.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    arguments = ["onboard", str(path), "--runs-dir", str(tmp_path / "runs")]
    assert cli.main(arguments) == cli.EXIT_ERROR
    assert "cannot tell the file format of 'a.dat'" in capsys.readouterr().err
    assert cli.main([*arguments, "--format", "jsonl"]) == 0
    assert "status: success" in capsys.readouterr().out
    (plan,) = (tmp_path / "runs").glob("*/*.plan.json")
    assert json.loads(plan.read_text())["read_options"] == {"file_format": "jsonl"}


def test_confirm(monkeypatch, tmp_path, capsys):
    """Run, read the command that is printed, fill it in, and run that."""
    path = str(DATA_DIR / "04-ambiguous.tsv")
    case = get_golden_case("04-ambiguous.tsv")

    def unsure(turn):
        issue = dict(
            source_column=None,
            issue_kind="ambiguous",
            issue_candidates=["Date 1", "Date 2"],
        )
        return decide(**case.sources, order_date=issue)

    monkeypatch.setattr(cli, "parse_model", lambda text: ScriptedModel(unsure))
    arguments = ["onboard", path, "--mode", "single", "--output-dir", str(tmp_path)]
    assert cli.main(arguments) == 3
    out = capsys.readouterr().out
    command = shlex.split(out.strip().splitlines()[-2])
    assert command[:4] == ["python", "-m", "onboarding_arbiter", "confirm"]
    assert command[-2:] == ["--set", "order_date=COLUMN"]
    assert cli.main([*command[3:-1], "order_date=COLUMN"]) == cli.EXIT_ERROR
    assert "no column 'COLUMN'" in capsys.readouterr().err
    assert cli.main([*command[3:-1], "order_date=Date 1"]) == 0
    out = capsys.readouterr().out
    assert "order_date <- Date 1" in out
    assert "To decide" not in out
    assert len(list(tmp_path.glob("*.plan.json"))) == 2
    # Without a required column there is nothing left to ask, only to send back.
    assert cli.main([*command[3:-1], "order_date="]) == 1
    out = capsys.readouterr().out
    assert "cannot be loaded without order_date" in out
    assert "for-sender.md" in out
    assert "To decide" not in out


@pytest.mark.parametrize(
    "arguments",
    [
        ["confirm", "x.json"],
        ["confirm", "x.json", "--set", "order_date"],
        ["confirm", "x.json", "--set", "a=b", "--model", "good"],
    ],
)
def test_bad_confirm_arguments(arguments):
    with pytest.raises(SystemExit) as e:
        cli.main(arguments)
    assert e.value.code == 2


def test_answers():
    assert cli.parse_answer("order_date=Date = 1") == ("order_date", "Date = 1")
    assert cli.parse_answer("order_date=") == ("order_date", None)


def test_the_command_asks_for_every_field_in_question(tmp_path, capsys):
    """Rows that break a rule name columns, not fields. Running the command as
    it is printed decides nothing."""
    case = shipment_ledger.GOLDEN_CASES[0]
    swapped = {
        **case.sources,
        "order_date": case.sources["ship_date"],
        "ship_date": case.sources["order_date"],
    }
    result = onboard(
        shipment_ledger.ShipmentFields,
        case.path,
        mapping_step=fixed_plan_step(plan_of(**swapped)),
        onboarding_config=shipment_ledger.ONBOARDING_CONFIG,
    )
    arguments = cli.build_parser().parse_args(
        ["onboard", str(case.path), "--use-case", "shipment_ledger"]
    )

    def printed():
        line = next(
            line
            for line in capsys.readouterr().out.splitlines()
            if line.startswith("  python -m")
        )
        return shlex.split(line)[3:]

    assert cli.show_result(arguments, result, tmp_path) == 3
    command = printed()
    assert {"order_date=COLUMN", "ship_date=COLUMN"} <= set(command)
    assert "--accept" not in command
    assert cli.main(command) == cli.EXIT_ERROR
    capsys.readouterr()
    # One column for two fields: asked again, with both fields to fill in.
    one = case.sources["order_date"]
    filled = [a.replace("=COLUMN", f"={one}") for a in command]
    assert cli.main(filled) == 3
    again = printed()
    assert {"order_date=COLUMN", "ship_date=COLUMN"} <= set(again)
    right = [
        a.replace("=COLUMN", f"={case.sources[a.partition('=')[0]]}")
        if a.endswith("=COLUMN")
        else a
        for a in again
    ]
    assert cli.main(right) == 0


def test_dates_written_as_excel_day_numbers(tmp_path, capsys):
    """The printed command says how to answer; --read FIELD=excel-serial does."""
    from onboarding_arbiter.api import save_plan
    from tests.core.test_reading import FIELDS

    path = tmp_path / "a.tsv"
    path.write_text("ID\tSent\tNet\nA\t46300\t1.50\n", encoding="utf-8")
    plan = plan_of(order_id="ID", sent="Sent", back=None, net="Net")
    result = onboard(FIELDS, path, mapping_step=fixed_plan_step(plan))
    saved = save_plan(result, tmp_path / "a.plan.json")
    schema = ["--schema", "tests.core.test_reading:FIELDS"]
    assert cli.main(["confirm", str(saved), *schema, "--accept", "net"]) == 3
    out = capsys.readouterr().out
    assert "46300 is 2026-10-05" in out
    assert "--read FIELD=excel-serial reads a column of Excel day numbers" in out
    plans = sorted(tmp_path.glob("*.plan.json"), key=lambda p: p.stat().st_mtime)
    command = ["confirm", str(plans[-1]), *schema, "--read", "sent=excel-serial"]
    assert cli.main(command) == 0
    out = capsys.readouterr().out
    assert "status: success" in out and "--read FIELD" not in out
    (commands,) = cli.build_parser()._subparsers._group_actions
    (read,) = [
        a for a in commands.choices["confirm"]._actions if "--read" in a.option_strings
    ]
    assert "excel-serial for dates written as Excel day numbers" in read.help


def test_large_examples_are_made_first(monkeypatch, tmp_path, capsys):
    cases = tool_rentals.golden_cases(tmp_path)
    monkeypatch.setattr(tool_rentals, "GOLDEN_CASES", cases)
    arguments = ["evaluate", "--use-case", "tool_rentals", "--mode", "values"]
    assert cli.main(arguments) == 1
    assert "use_cases.tool_rentals.make_data" in capsys.readouterr().err
    make_files(tmp_path, n_rows=30)
    assert cli.main(arguments) == 0


def test_all_leaves_out_large_examples():
    parser = cli.build_parser()
    arguments = parser.parse_args(["evaluate", "--use-case", "all"])
    assert sum(len(s.cases) for s in cli.load_suites(parser, arguments)) == 20


def test_all_keeps_a_large_example_named_with_it():
    parser = cli.build_parser()
    arguments = parser.parse_args(
        ["evaluate", "--use-case", "all", "--use-case", "tool_rentals"]
    )
    suites = cli.load_suites(parser, arguments)
    assert len(suites) == len(cli.USE_CASES)
    assert suites[-1].schema is cli.load_use_case("tool_rentals").schema
