import json
import runpy
import sys

import pytest

from onboarding_arbiter import cli
from onboarding_arbiter.models.claude_cli import ClaudeCliModel
from onboarding_arbiter.use_cases.distributor_sales import DATA_DIR, get_golden_case
from tests.agents import decide, field_of, read_all, report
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
    assert cli.parse_model("bedrock:us.x-v1:0") == "us.x-v1:0"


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


def test_evaluate_reports_errors(scripted, tmp_path, capsys):
    arguments = ["evaluate", "--only", "01-clean.tsv", "--mode", "single"]
    assert cli.main([*arguments, "--model", "bad"]) == 1
    assert "error: down" in capsys.readouterr().out
    assert cli.main(["evaluate", "--only", "nope.tsv"]) == 1


def test_module_entry_point(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["onboarding_arbiter", "--help"])
    with pytest.raises(SystemExit) as e:
        runpy.run_module("onboarding_arbiter", run_name="__main__")
    assert e.value.code == 0
