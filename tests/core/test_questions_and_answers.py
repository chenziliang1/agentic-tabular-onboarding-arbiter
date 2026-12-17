"""
Which question is open after which answer, and how each reads for the people
who sent the file. Each test is one way a person could be taken to have
answered what they never saw, or be asked the same thing twice.
"""

import pytest

from onboarding_arbiter.api import (
    FieldSpec,
    FloatParser,
    MappingIssue,
    Policy,
    confirm,
    fixed_plan_step,
    onboard,
    save_plan,
)
from onboarding_arbiter.core.dossier import FieldAnalysis, FieldReport
from onboarding_arbiter.core.field_spec import iter_field_specs
from onboarding_arbiter.core.gate import apply_gate
from onboarding_arbiter.core.parsers import DateParser, IntParser
from onboarding_arbiter.core.pipeline import OnboardingConfig
from onboarding_arbiter.core.plan_validation import FieldSum, ValidationConfig
from onboarding_arbiter.core.read_table import read_table
from onboarding_arbiter.core.report import make_report_paths, write_report
from tests.fixtures import make_fields, mapping, order_id_spec, plan_of, write_file


def spec(name, parser, required=True, **options) -> FieldSpec:
    label = name.replace("_", " ").title()
    return FieldSpec(
        field_name=name,
        display_name=label,
        description=f"The {label.lower()}.",
        parser=parser,
        required=required,
        **options,
    )


MONEY = FloatParser(currency_symbols=("$", "USD"))
FIELDS = make_fields(
    order_id_spec(),
    spec("sent", DateParser(formats=("%m/%d/%Y",))),
    spec("back", DateParser(formats=("%m/%d/%Y",)), required=False),
    spec("boxes", IntParser()),
    spec("net", MONEY),
)
PLAN = dict(order_id="ID", sent="Sent", back=None, boxes="Boxes", net="Net")


class Flow:
    """One file through several rounds of answers."""

    def __init__(self, tmp_path, fields=FIELDS, config=None):
        self.dir, self.fields = tmp_path, fields
        self.config = config or OnboardingConfig()
        self.round = 0

    def start(self, text, plan, name="orders.csv"):
        path = write_file(self.dir, text, name)
        step = fixed_plan_step(plan)
        return self._keep(
            onboard(self.fields, path, mapping_step=step, onboarding_config=self.config)
        )

    def answer(self, *accepted, **columns):
        saved = self.dir / f"{self.round}.plan.json"
        config = {"onboarding_config": self.config}
        return self._keep(confirm(self.fields, saved, columns, accepted, **config))

    def _keep(self, result):
        self.round += 1
        save_plan(result, self.dir / f"{self.round}.plan.json")
        paths = make_report_paths(
            result.source_path, output_dir=self.dir / str(self.round)
        )
        written = write_report(result, paths)
        self.note = ""
        if paths.sender_note in written:
            self.note = paths.sender_note.read_text()
        self.paths = paths
        return result


@pytest.fixture
def flow(tmp_path):
    return Flow(tmp_path)


def open_kinds(result):
    return [(issue.field_name, issue.kind) for issue in result.plan.issues]


class TestWhatCountsAsAnswered:
    TEXT = "ID,Sent,Boxes,Net,Gross,Cur\nA,10/13/2026,1,1.50,2.50,EUR\n"

    def test_an_unrelated_answer_settles_nothing(self, flow):
        plan = plan_of(**PLAN)
        plan.mappings = [m for m in plan.mappings if m.field_name != "net"]
        plan.mappings[3] = mapping("boxes", "Boxes", confidence=0.6)
        plan.issues = [
            MappingIssue(
                field_name="net",
                kind="ambiguous",
                candidates=["Net", "Gross"],
                message="Net or Gross?",
            )
        ]
        result = flow.start(self.TEXT, plan)
        result = flow.answer(net="Net")  # only now is there a currency to ask about
        assert open_kinds(result) == [("boxes", "ambiguous"), (None, "unclear_values")]
        result = flow.answer("boxes")
        assert open_kinds(result) == [(None, "unclear_values")]
        result = flow.answer("net")
        assert result.status == "success"

    def test_the_currency_is_asked_about_once(self, flow):
        result = flow.start(self.TEXT, plan_of(**PLAN))
        assert open_kinds(result) == [(None, "unclear_values")]
        result = flow.answer(net="Gross")  # the same question about another column
        assert result.status == "success"
        assert len(result.plan.settled) == 1

    def test_the_way_dates_are_written_is_asked_about_once(self, flow):
        text = "ID,Date 1,Date 2,Boxes,Net\nA,10/02/2026,10/03/2026,1,1.50\n"
        plan = plan_of(**PLAN | dict(sent="Date 1", back=None))
        assert flow.start(text, plan).status == "needs_review"
        result = flow.answer("sent", back="Date 2")
        assert result.status == "success"
        (settled,) = [i for i in result.plan.settled if i.kind == "unclear_values"]
        assert "sent (`Date 1`), back (`Date 2`)" in settled.message

    def test_a_contrary_value_is_a_new_question(self, flow):
        text = "ID,Date 1,Date 2,Boxes,Net\nA,10/02/2026,25/10/2026,1,1.50\n"
        text += "".join(f"B{i},10/02/2026,10/{i}/2026,1,1.50\n" for i in range(1, 9))
        plan = plan_of(**PLAN | dict(sent="Date 1", back=None))
        result = flow.start(text, plan)
        assert "nothing in the file" not in result.plan.issues[0].message

    def test_an_empty_column_picked_by_mistake(self, flow):
        text = "ID,Sent,Qty,Cases,Net\nA,10/13/2026,1,,1.50\n"
        plan = plan_of(**PLAN | dict(boxes="Qty"))
        plan.mappings[3] = mapping("boxes", "Qty", confidence=0.6)
        flow.start(text, plan)
        result = flow.answer(boxes="Cases")
        assert result.status == "needs_review"
        assert "`Cases` is empty in every row" in result.plan.issues[0].message
        assert flow.answer("boxes").status == "rejected"

    def test_the_right_column_after_the_mistake(self, flow):
        text = "ID,Sent,Qty,Cases,Net\nA,10/13/2026,1,,1.50\n"
        plan = plan_of(**PLAN | dict(boxes="Cases"))
        flow.start(text, plan)
        assert flow.answer(boxes="Qty").status == "success"

    def test_no_words_of_an_agent_are_put_in_a_persons_mouth(self, flow):
        text = "ID,Sent,Back,Boxes,Net\nA,10/13/2026,10/14/2026,1,1.50\n"
        result = flow.start(text, plan_of(**PLAN))
        assert (
            "The agent found no column for it (0.95)" in result.plan.issues[0].message
        )
        result = flow.answer(back=None)
        assert result.status == "success"
        assert "agent" not in result.plan.settled[0].message


def gated_plan(path, kind, suggestion=""):
    """The gate's plan when the subagent of the amounts reports a doubt."""
    table = read_table(path)
    plan = plan_of(**PLAN | dict(net=table.columns[-1]))
    analyses = {}
    for field in iter_field_specs(FIELDS):
        doubt = field.field_name == "net"
        report = FieldReport(
            recommended_column=plan.get_mapping(field.field_name).source_column,
            confidence=0.9,
            summary="tier 2 with parse rate 100%, but EUR",
            issue_kind=kind if doubt else "none",
            suggestion=suggestion if doubt else "",
        )
        analyses[field.field_name] = FieldAnalysis(
            field_name=field.field_name, status="ok", report=report
        )
    return apply_gate(FIELDS, table, plan, analyses, set())[0]


class TestDoubtOfAnAgentAboutTheValues:
    TEXT = "ID,Sent,Boxes,Net (EUR)\nA,10/13/2026,1,1.50\n"

    def test_one_round_of_answers_is_enough(self, flow, tmp_path):
        plan = gated_plan(write_file(tmp_path, self.TEXT, "a.csv"), "unclear_values")
        result = flow.start(self.TEXT, plan)
        assert open_kinds(result) == [("net", "unclear_values")] * 2
        result = flow.answer("net")
        assert result.status == "success"
        assert len(result.plan.settled) == 2

    def test_no_advice_to_hide_the_currency(self, flow, tmp_path):
        plan = gated_plan(write_file(tmp_path, self.TEXT, "a.csv"), "unclear_values")
        (issue,) = plan.issues
        assert "name that column" not in issue.suggestion
        assert "in $ or USD" in issue.suggestion

    @pytest.mark.parametrize("header", ["Net (EUR)", "Amount"])
    def test_the_sender_reads_nothing_of_agents(self, flow, tmp_path, header):
        text = self.TEXT.replace("Net (EUR)", header)
        path = write_file(tmp_path, text, "a.csv")
        plan = gated_plan(path, "unclear_values", "State the currency.")
        flow.start(text, plan)
        for word in ("agent", "arbiter", "tier", "parse rate", "0.9"):
            assert word not in flow.note
        assert flow.note.count("### Net") == 1
        by_code = "says that the numbers are in EUR" in flow.note
        assert by_code != ("State the currency." in flow.note)


class TestWordsForTheSender:
    def test_a_column_an_agent_looked_at_is_not_empty(self, flow):
        plan = plan_of(**PLAN)
        plan.mappings = [m for m in plan.mappings if m.field_name != "boxes"]
        plan.issues = [
            MappingIssue(
                field_name="boxes",
                kind="no_candidate",
                candidates=["Remark"],
                message="Remark holds no number",
            )
        ]
        flow.start("ID,Sent,Remark,Net\nA,10/13/2026,x,1.50\n", plan)
        assert "### Boxes\n" in flow.note
        assert "empty" not in flow.note

    def test_a_mostly_empty_column_with_a_bad_value(self, flow):
        rows = "".join(
            f"A{i},10/13/2026,{v},1.50\n"
            for i, v in enumerate(["5", "x", "7"] + [""] * 6)
        )
        flow.start("ID,Sent,Boxes,Net\n" + rows, plan_of(**PLAN))
        assert "Most of it is missing: only 3 of 9 rows have a value" in flow.note
        assert (
            "The value cannot be read.\n\n- Rows: 2\n- Values found: `x`" in flow.note
        )

    def test_one_column_for_two_fields(self, flow):
        text = "ID,Date,Boxes,Net\nA,10/13/2026,1,1.50\n"
        flow.start(text, plan_of(**PLAN | dict(sent="Date", back="Date")))
        assert "We need both Sent and Back, but found only this column" in flow.note
        assert "Does this column hold it" not in flow.note

    def test_a_unit_in_the_header(self, tmp_path):
        weight = FloatParser(currency_symbols=(), units={"kg": 1, "lb": 0.45359237})
        flow = Flow(tmp_path, make_fields(order_id_spec(), spec("weight", weight)))
        rows = "".join(f"A{i},{100 + i}\n" for i in range(20)) + "B,about 80\n"
        result = flow.start(
            "ID,Weight (lb)\n" + rows, plan_of(order_id="ID", weight="Weight (lb)")
        )
        assert result.status == "partial"
        assert (
            "a number, such as 1234.50, in lb; with the unit behind it when it is in kg"
            in flow.note
        )

    def test_rules_dates_and_currencies(self, tmp_path):
        config = OnboardingConfig(
            validation=ValidationConfig(
                field_orders=[("sent", "back")],
                field_sums=[FieldSum(parts=("net", "tax"), total="gross")],
            )
        )
        fields = make_fields(
            order_id_spec(),
            *(spec(n, DateParser(formats=("%m/%d/%Y",))) for n in ("sent", "back")),
            *(spec(n, MONEY) for n in ("net", "tax", "gross")),
        )
        flow = Flow(tmp_path, fields, config)
        text = "ID,Out,In,N,T,G,Cur\nA,10/02/2026,10/03/2026,1.50,1,2.50,USD\n"
        text += "B,10/05/2026,10/03/2026,1.50,1,9.50,EUR\n"
        columns = dict(sent="Out", back="In", net="N", tax="T", gross="G")
        flow.start(text, plan_of(order_id="ID", **columns))
        for sentence in (
            "`Out` is later than `In` in row 2.",
            "`N` plus `T` differs from `G` by more than 0.01 in row 2.",
            "but we need the amounts in `N` and `T` and `G` in $ or USD.",
            "The dates in `Out` and `In` can be read in two ways: `10/02/2026` could mean 2026-10-02 or 2026-02-10.",
        ):
            assert sentence in flow.note
        for word in ("sent (", "gross (", "chosen columns", "loaded as they stand"):
            assert word not in flow.note

    def test_repeated_and_empty_headers(self, flow):
        text = "ID,Date,Date,,Net\n"
        text += "".join(f"A{i},x,10/{i}/2026,{i},1.50\n" for i in range(13, 30))
        text += "B,x,soon,1,1.50\nC,x,10/13/2026,many,1.50\n"
        flow.start(text, plan_of(**PLAN | dict(sent="Date__2", boxes="column_4")))
        assert "### Sent, column `Date` (column 3)" in flow.note
        assert "### Boxes, column 4, which has no name" in flow.note
        assert "Date__2" not in flow.note and "column_4" not in flow.note
        header = flow.paths.rejected.read_text(encoding="utf-8-sig").splitlines()[0]
        assert header == "Row,ID,Date,Date,,Net,Reason"

    def test_a_failed_run(self, tmp_path):
        sent = spec(
            "sent", DateParser(formats=("%m/%d/%Y",)), on_parse_error=Policy.ERROR
        )
        flow = Flow(tmp_path, make_fields(order_id_spec(), sent))
        rows = "".join(f"A{i},10/{i}/2026\n" for i in range(10, 31)) + "B,13.10.2026\n"
        result = flow.start("ID,Sent\n" + rows, plan_of(order_id="ID", sent="Sent"))
        assert result.status == "failed"
        assert "We could not load this file.\n" in flow.note
        assert "%m" not in flow.note and "`13.10.2026`" in flow.note

    def test_values_that_were_kept(self, tmp_path):
        boxes = spec("boxes", IntParser(), is_distinct=True, on_duplicate=Policy.WARN)
        fields = make_fields(order_id_spec(), boxes, spec("net", MONEY))
        flow = Flow(tmp_path, fields)
        rows = "".join(f"A{i},{i},1.50\n" for i in range(1, 30)) + "B,5,\nC,6,x\n"
        result = flow.start(
            "ID,Boxes,Net\n" + rows, plan_of(order_id="ID", boxes="Boxes", net="Net")
        )
        assert result.status == "partial"
        kept = flow.note.split("## What you may want to check")[1]
        assert "The value is repeated" in kept and "cannot be read" not in kept

    def test_rejected_rows_can_be_corrected_and_sent_back(self, flow):
        text = 'ID\tSent\tBoxes\tNet\tWork\nA\t10/13/2026\tmany\t1.50\tA 1/2" valve\n'
        text += "".join(f"B{i}\t10/13/2026\t1\t1.50\tx\n" for i in range(9))
        flow.start(text, plan_of(**PLAN), name="orders.tsv")
        table = read_table(flow.paths.rejected)
        assert table.df["Work"].to_list() == ['A 1/2" valve']
        assert table.df["Reason"].to_list() == ["Boxes: the value cannot be read"]

    def test_rejected_rows_with_line_breaks(self, flow):
        text = (
            'ID,Sent,Boxes,Net,Work\nA,10/13/2026,many,1.50,"Tap drips.\nSink, too."\n'
        )
        text += "".join(f"B{i},10/13/2026,1,1.50,x\n" for i in range(9))
        flow.start(text, plan_of(**PLAN))
        table = read_table(flow.paths.rejected)
        assert table.df["Work"].to_list() == ["Tap drips.\nSink, too."]
