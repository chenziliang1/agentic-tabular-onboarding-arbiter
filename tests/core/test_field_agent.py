import json
import threading

import pytest

from onboarding_arbiter.core.agent import AgentConfig, OnboardingSession
from onboarding_arbiter.core.candidates import RankingConfig, build_mapping_context
from onboarding_arbiter.core.dossier import Dossier
from onboarding_arbiter.core.field_agent import (
    LONG_SAME_ROWS,
    SAME_ROW_CHARS,
    SAME_ROWS,
    FieldAgentConfig,
    SubagentsFailedError,
    assign_fields,
    build_field_user_prompt,
    check_field_groups,
    run_field_agents,
)
from onboarding_arbiter.core.workspace import Workspace
from tests.agents import field_of, fields_of, group_report, report
from tests.fixtures import (
    make_fields,
    note_spec,
    order_date_spec,
    order_id_spec,
    ship_date_spec,
    write_table,
)
from tests.scripted_model import ScriptedModel, call

FIELDS = make_fields(
    order_id_spec(), order_date_spec(review_threshold=0.85), note_spec()
)
ANSWERS = {"order_id": "ID", "order_date": "Order Date", "note": None}


@pytest.fixture
def session(tmp_path):
    raw_table = write_table(
        tmp_path, "ID\tOrder Date\nA1\t2026-10-01\nA2\t2026-10-02\n"
    )
    with Workspace(raw_table) as workspace:
        yield OnboardingSession(FIELDS, raw_table, workspace)


@pytest.fixture
def run(session, tmp_path):
    def go(script, **kwargs):
        context = build_mapping_context(FIELDS, session.raw_table)
        dossier = Dossier.create(tmp_path / "runs", FIELDS, session.raw_table, context)
        run.dossier = dossier
        run.model = ScriptedModel(script)
        model = kwargs.pop("model", run.model)
        return run_field_agents(session, context, model, dossier, **kwargs)

    run = go
    return run


def study(turn):
    """Look, take a note, answer."""
    field = field_of(turn)
    if turn.number == 1:
        return [
            call("run_sql", query='SELECT "ID" FROM raw'),
            call("write_note", filename="findings.md", content=f"about {field}"),
        ]
    return report(ANSWERS[field])


def test_each_subagent_leaves_its_files(run):
    runs = run(study)
    assert [r.name for r in runs] == [
        "field:order_id",
        "field:order_date",
        "field:note",
    ]
    assert all(r.error is None for r in runs)
    for field, column in ANSWERS.items():
        folder = run.dossier.field_folder(field)
        assert (folder / "notes/findings.md").read_text() == f"about {field}"
        analysis = run.dossier.read_analysis(field)
        assert (analysis.status, analysis.report.recommended_column) == ("ok", column)
        calls = [
            json.loads(x)
            for x in (folder / "tool_calls.jsonl").read_text().splitlines()
        ]
        sql = next(c for c in calls if c["tool"] == "run_sql")
        assert sql["ok"] is True
        assert sql["result"]["rows"] == [["A1"], ["A2"]]


def test_subagents_run_at_the_same_time(run):
    """Each first turn waits for the other two; alone they would time out."""
    barrier = threading.Barrier(3, timeout=10)

    def script(turn):
        if turn.number == 1:
            barrier.wait()
        return study(turn)

    assert all(r.error is None for r in run(script))


def test_subagents_are_blind_to_each_other(run):
    run(
        study,
        agent_config=AgentConfig(
            cross_field_notes=["ships later"], extra_instructions=["be kind"]
        ),
    )
    for turn in run.model.turns:
        others = set(ANSWERS) - {field_of(turn)}
        everything = turn.system_prompt + json.dumps(turn.messages)
        assert not any(f"about {other}" in everything for other in others)
        assert "read_files" not in turn.tool_names
        assert "ships later" in turn.system_prompt
        assert "be kind" in turn.system_prompt
    prompts = {field_of(t): t.system_prompt for t in run.model.turns}
    assert "Below 0.85 means" in prompts["order_date"]
    assert "Below 0.7 means" in prompts["order_id"]
    assert "This field is optional" in prompts["note"]


def test_failed_attempt_is_retried_from_scratch(run):
    lock, starts = threading.Lock(), []

    def script(turn):
        field = field_of(turn)
        if field != "order_id":
            return study(turn)
        if turn.number == 1:
            with lock:
                starts.append(field)
            name = f"try{len(starts)}.md"
            return [call("write_note", filename=name, content="x")]
        if len(starts) == 1:
            return ConnectionError("network down")
        return report("ID")

    runs = run(script)
    assert runs[0].error is None
    assert runs[0].turns == 4  # both attempts are paid for
    notes = run.dossier.field_folder("order_id") / "notes"
    assert [p.name for p in notes.iterdir()] == ["try2.md"]


@pytest.mark.parametrize(
    "reply, problem",
    [
        (lambda: ConnectionError("network down"), "network down"),
        (lambda: report("Ghost"), "'Ghost' does not exist"),
    ],
)
def test_one_failure_does_not_stop_the_others(run, reply, problem):
    runs = run(lambda t: reply() if field_of(t) == "order_date" else study(t))
    assert [r.error is None for r in runs] == [True, False, True]
    analysis = run.dossier.read_analysis("order_date")
    assert analysis.status == "failed"
    assert problem in analysis.error
    # Code still measures its own shortlist for the arbiter and for people.
    evidence = run.dossier.field_folder("order_date") / "evidence.json"
    assert json.loads(evidence.read_text())["columns"][0]["column"] == "Order Date"


def test_a_failing_factory_costs_one_attempt(run):
    model, made = ScriptedModel(study), []

    def factory():
        made.append(1)
        if len(made) == 1:
            raise ConnectionError("no token yet")
        return model

    runs = run(study, model=factory, field_agent_config=FieldAgentConfig(max_workers=1))
    assert [r.error for r in runs] == [None] * 3
    assert len(made) == 4


def test_null_lists_and_texts_mean_empty(run):
    nulls = dict(assessments=None, issue_candidates=None)
    nulls |= dict(suggestion=None, message_to_arbiter=None)
    runs = run(lambda turn: report(ANSWERS[field_of(turn)], **nulls))
    assert [r.turns for r in runs] == [1, 1, 1]


def test_all_failing_is_an_error(run):
    config = FieldAgentConfig(max_attempts=1)
    with pytest.raises(SubagentsFailedError, match="not logged in"):
        run(lambda turn: RuntimeError("not logged in"), field_agent_config=config)


class TestGroups:
    """One subagent for fields that are only clear together."""

    CONFIG = FieldAgentConfig(groups={"both": ("order_date", "order_id")})

    @staticmethod
    def study(turn):
        names = fields_of(turn)
        if turn.number == 1:
            return [call("write_note", filename="n.md", content=f"about {names}")]
        answers = {name: ANSWERS[name] for name in names}
        return group_report(**answers) if len(names) > 1 else report(ANSWERS[names[0]])

    def test_one_agent_one_report_per_field(self, run):
        runs = run(self.study, field_agent_config=self.CONFIG)
        assert [r.name for r in runs] == ["group:both", "field:note"]
        for field, column in ANSWERS.items():
            analysis = run.dossier.read_analysis(field)
            assert (analysis.status, analysis.field_name) == ("ok", field)
            assert analysis.report.recommended_column == column
            assert analysis.group == (None if field == "note" else "both")
            evidence = run.dossier.field_folder(field) / "evidence.json"
            assert json.loads(evidence.read_text())["field_name"] == field
        folder = run.dossier.root / "groups/both"
        assert sorted(p.name for p in folder.iterdir()) == [
            "notes",
            "run.json",
            "tool_calls.jsonl",
        ]
        assert not (run.dossier.field_folder("order_id") / "notes").exists()

    def test_prompt(self, run):
        run(self.study, field_agent_config=self.CONFIG)
        prompts = {len(fields_of(t)): t.system_prompt for t in run.model.turns}
        group, single = prompts[2], prompts[1]
        assert "You study 2 related target fields" in group
        assert "below 0.7 for `order_id`, 0.85 for `order_date`." in group
        assert "Never recommend one column for two" in group
        others = group.split("## The other target fields")[1].split("## What")[0]
        assert "`note`" in others
        assert "`order_id`" not in others
        assert "GroupReport" not in single
        assert "You study one target field" in single
        assert "`same_rows`" in group
        assert "`same_rows`" not in single

    def test_a_missing_report_is_asked_for_again(self, run):
        tries = []

        def script(turn):
            if len(fields_of(turn)) < 2 or turn.number == 1:
                return self.study(turn)
            tries.append(1)
            if len(tries) == 1:
                return group_report(order_id="ID")
            return self.study(turn)

        runs = run(script, field_agent_config=self.CONFIG)
        assert runs[0].error is None
        assert runs[0].turns == 4
        assert run.dossier.read_analysis("order_date").status == "ok"

    @pytest.mark.parametrize(
        "answer, problem",
        [
            (dict(order_id="ID"), "0 reports about order_date"),
            (dict(order_id="ID", order_date="Ghost"), "'Ghost' does not exist"),
        ],
    )
    def test_one_bad_report_does_not_spoil_the_other(self, run, answer, problem):
        def script(turn):
            grouped = len(fields_of(turn)) > 1
            return group_report(**answer) if grouped else self.study(turn)

        runs = run(script, field_agent_config=self.CONFIG)
        assert problem in runs[0].error
        assert run.dossier.read_analysis("order_id").status == "ok"
        failed = run.dossier.read_analysis("order_date")
        assert failed.status == "failed"
        assert problem in failed.error

    def test_two_reports_about_one_field_are_none(self, run):
        twice = group_report(order_id="ID", order_date="Order Date")
        twice[0].input["reports"].append(twice[0].input["reports"][0])

        def script(turn):
            return twice if len(fields_of(turn)) > 1 else self.study(turn)

        run(script, field_agent_config=self.CONFIG)
        assert "2 reports" in run.dossier.read_analysis("order_id").error

    def test_a_worse_retry_does_not_replace_the_better_attempt(self, run):
        """Whole attempts compete; their reports are never mixed."""
        tries = []

        def script(turn):
            if len(fields_of(turn)) < 2:
                return self.study(turn)
            if turn.number == 1:
                tries.append(1)
                name = f"try{len(tries)}.md"
                return [call("write_note", filename=name, content="x")]
            if len(tries) == 1:
                return group_report(order_id="ID", order_date="order date")
            return ConnectionError("rate limit")

        runs = run(script, field_agent_config=self.CONFIG)
        assert run.dossier.read_analysis("order_id").status == "ok"
        failed = run.dossier.read_analysis("order_date")
        assert "'order date' does not exist" in failed.error
        folder = run.dossier.root / "groups/both"
        assert [p.name for p in (folder / "notes").iterdir()] == ["try1.md"]
        assert "try1.md" in (folder / "tool_calls.jsonl").read_text()
        assert "does not exist" in runs[0].error
        assert "rate limit" in runs[0].error
        assert runs[0].stop_reason == "exception"  # an evaluation leaves it out

    @pytest.mark.parametrize(
        "groups, problem",
        [
            ({"Dates!": ("order_id", "note")}, "lowercase"),
            ({"../x": ("order_id", "note")}, "lowercase"),
            ({"a": ("order_id",)}, "two or more"),
            ({"a": ("order_id", "ghost")}, "ghost"),
            ({"a": ("order_id", "order_id")}, "already"),
            ({"a": ("order_id", "note"), "b": ("note", "order_date")}, "already"),
        ],
    )
    def test_bad_groups(self, groups, problem):
        with pytest.raises(ValueError, match=problem):
            check_field_groups(FIELDS, groups)


def test_a_subagent_sees_only_its_own_candidates(run):
    """Every other column is a name with a few values; a tool shows the rest."""
    run(study)
    briefs = {
        field_of(t): json.loads(t.user_text.split("```json")[1].split("```")[0])
        for t in run.model.turns
    }
    dates = briefs["order_date"]
    assert [f["field_name"] for f in dates["fields"]] == ["order_date"]
    assert [c["column"] for c in dates["columns"]] == ["Order Date"]
    assert dates["other_columns"] == [{"column": "ID", "samples": ["A1", "A2"]}]


def test_all_answering_badly_is_for_a_person(run):
    """The model works, so the run goes on, as in single mode."""
    runs = run(lambda turn: "I would rather not")
    assert all(r.error for r in runs)
    assert run.dossier.read_analysis("order_id").status == "failed"


def test_templates_may_use_the_names_for_one_field(run, tmp_path):
    system, user = tmp_path / "system.jinja", tmp_path / "user.jinja"
    system.write_text(
        "one target field of a fixed schema: `{{ spec.field_name }}`. {{ review_threshold }}"
    )
    user.write_text("Study {{ field_name }}")
    config = FieldAgentConfig(
        system_prompt_template=system, user_prompt_template=user, max_workers=1
    )
    run(lambda turn: report(ANSWERS[field_of(turn)]), field_agent_config=config)
    first, second, _ = run.model.turns
    assert "Study order_id" in first.user_text
    assert "0.85" in second.system_prompt


class TestSameRows:
    """A group sees a few rows of the file across all of its candidates."""

    FIELDS = make_fields(order_date_spec(), ship_date_spec(), note_spec())

    @staticmethod
    def table(tmp_path, n_rows=40):
        lines = ["Ref\tPlaced\tShipped\tRemark"]
        for i in range(1, n_rows + 1):
            # Every third row has no dates; the remark is long.
            dates = ("", "") if i % 3 == 0 else (f"2026-01-{i % 28 + 1:02}",) * 2
            lines.append(f"R{i}\t{dates[0]}\t{dates[1]}\t" + "word " * 30)
        return write_table(tmp_path, "\n".join(lines) + "\n")

    def briefs(self, raw_table, group=("order_date", "ship_date"), **ranking):
        agents = FieldAgentConfig(groups={"steps": group})
        config = RankingConfig(sample_size=5, **ranking)
        context = build_mapping_context(self.FIELDS, raw_table, ranking_config=config)
        texts = {
            a.run_name: build_field_user_prompt(
                a, context, agents, raw_table=raw_table, ranking_config=config
            )
            for a in assign_fields(self.FIELDS, agents.groups)
        }
        return {
            name: json.loads(text.split("```json")[1].split("```")[0])
            for name, text in texts.items()
        }

    def test_values_of_one_row_stand_together(self, tmp_path):
        raw_table = self.table(tmp_path)
        brief = self.briefs(raw_table)["group:steps"]
        rows = brief["same_rows"]
        assert len(rows) == SAME_ROWS
        assert [r["row_no"] for r in rows] == sorted(r["row_no"] for r in rows)
        listed = [c["column"] for c in brief["columns"]]
        assert {"Placed", "Shipped"} <= set(listed)
        cells = raw_table.df.to_dicts()
        for row in rows:
            assert list(row["values"]) == listed
            cell = cells[row["row_no"] - 1]
            assert row["values"]["Placed"] == cell["Placed"]
            assert row["values"]["Placed"]  # rows without dates are skipped
            assert row["values"]["Shipped"] == cell["Shipped"]

    def test_the_same_seed_draws_the_same_rows(self, tmp_path):
        raw_table = self.table(tmp_path)

        def drawn(**ranking):
            rows = self.briefs(raw_table, **ranking)["group:steps"]["same_rows"]
            return [r["row_no"] for r in rows]

        assert drawn() == drawn()
        assert drawn() != drawn(random_seed=7)

    def test_long_values_are_cut(self, tmp_path):
        briefs = self.briefs(self.table(tmp_path), group=("order_date", "note"))
        rows = briefs["group:steps"]["same_rows"]
        remark = rows[0]["values"]["Remark"]
        assert remark.startswith("word word")
        assert remark.endswith("[150 characters in all]")
        assert len(remark) < SAME_ROW_CHARS + 30

    def test_none_when_every_row_is_shown(self, tmp_path):
        brief = self.briefs(self.table(tmp_path, n_rows=5))["group:steps"]
        assert brief["same_rows"] == []

    def test_a_field_on_its_own_has_none(self, tmp_path):
        briefs = self.briefs(self.table(tmp_path))
        assert "same_rows" not in briefs["field:note"]


class TestSameRowsOfLongText:
    """
    A group with a long text field sees its long text columns further, on fewer
    rows; other groups see what they always saw.
    """

    FIELDS = make_fields(
        order_date_spec(),
        ship_date_spec(),
        note_spec(is_long_text=True),
        note_spec(field_name="reply", display_name="Reply", is_long_text=True),
        note_spec(field_name="memo", display_name="Memo"),
    )

    @staticmethod
    def table(tmp_path, n_rows=40, words=60):
        lines = ["Ref\tPlaced\tShipped\tRemark\tCalled\tAnswer"]
        for i in range(1, n_rows + 1):
            date = f"2026-01-{i % 28 + 1:02}"
            call_text = f"Call {i}: " + "the drill would not start " * (words // 5)
            answer = f"Answer {i}: " + "we sent a new battery pack " * (words // 6)
            # The remark is longer than a code but no long text.
            remark = "word " * 30
            lines.append(f"R{i}\t{date}\t{date}\t{remark}\t{call_text}\t{answer}")
        return write_table(tmp_path, "\n".join(lines) + "\n")

    def briefs(self, raw_table, **ranking):
        agents = FieldAgentConfig(
            groups={"steps": ("order_date", "memo"), "texts": ("note", "reply")}
        )
        config = RankingConfig(sample_size=5, **ranking)
        context = build_mapping_context(self.FIELDS, raw_table, ranking_config=config)
        texts = {
            a.run_name: build_field_user_prompt(
                a, context, agents, raw_table=raw_table, ranking_config=config
            )
            for a in assign_fields(self.FIELDS, agents.groups)
        }
        return {
            name: json.loads(text.split("```json")[1].split("```")[0])
            for name, text in texts.items()
        }

    def test_long_texts_of_one_row_are_shown_whole(self, tmp_path):
        raw_table = self.table(tmp_path)
        rows = self.briefs(raw_table)["group:texts"]["same_rows"]
        assert len(rows) == LONG_SAME_ROWS < SAME_ROWS
        cells = raw_table.df.to_dicts()
        for row in rows:
            cell = cells[row["row_no"] - 1]
            assert len(cell["Called"]) > SAME_ROW_CHARS
            assert row["values"]["Called"] == cell["Called"]
            assert row["values"]["Answer"] == cell["Answer"]
            # A column that is not long is cut as before.
            assert row["values"]["Remark"].endswith("[150 characters in all]")

    def test_long_texts_are_cut_where_their_profiles_are(self, tmp_path):
        raw_table = self.table(tmp_path)
        rows = self.briefs(raw_table, long_sample_chars=250)["group:texts"]["same_rows"]
        called = rows[0]["values"]["Called"]
        full = raw_table.df.to_dicts()[rows[0]["row_no"] - 1]["Called"]
        assert called == f"{full[:250]}… [{len(full)} characters in all]"

    def test_long_texts_are_never_cut_shorter_than_other_columns(self, tmp_path):
        raw_table = self.table(tmp_path)
        rows = self.briefs(raw_table, long_sample_chars=30)["group:texts"]["same_rows"]
        called = rows[0]["values"]["Called"]
        full = raw_table.df.to_dicts()[rows[0]["row_no"] - 1]["Called"]
        assert called == f"{full[:SAME_ROW_CHARS]}… [{len(full)} characters in all]"

    def test_the_draw_is_seeded(self, tmp_path):
        raw_table = self.table(tmp_path)

        def drawn(**ranking):
            rows = self.briefs(raw_table, **ranking)["group:texts"]["same_rows"]
            return [r["row_no"] for r in rows]

        assert drawn() == drawn()
        assert drawn() == sorted(drawn())
        assert drawn() != drawn(random_seed=7)

    def test_a_group_without_long_text_is_unchanged(self, tmp_path):
        # Its short text field lists the long columns too; they stay cut short.
        raw_table = self.table(tmp_path)
        rows = self.briefs(raw_table)["group:steps"]["same_rows"]
        assert len(rows) == SAME_ROWS
        for row in rows:
            assert len(row["values"]["Called"]) < SAME_ROW_CHARS + 30
            assert row["values"]["Called"].endswith("characters in all]")

    def test_no_long_column_keeps_the_usual_rows(self, tmp_path):
        # The texts are too short to count as long text.
        raw_table = self.table(tmp_path, words=10)
        rows = self.briefs(raw_table)["group:texts"]["same_rows"]
        assert len(rows) == SAME_ROWS


def test_a_report_without_a_reason_is_asked_for_again(run):
    def script(turn):
        if turn.number == 1:
            return report(ANSWERS[field_of(turn)], summary=" ")
        return report(ANSWERS[field_of(turn)])

    runs = run(script)
    assert [(r.error, r.turns) for r in runs] == [(None, 2)] * 3
    analysis = run.dossier.read_analysis("order_id")
    assert analysis.report.summary == "s"
