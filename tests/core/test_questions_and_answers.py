"""
Which question is open after which answer, and how each reads for the people
who sent the file. Each test is one way a person could be taken to have
answered what they never saw, or be asked the same thing twice.
"""

import zipfile

import polars as pl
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
        assert (
            "We took this column for both Sent and Back, but it can hold only one"
            in flow.note
        )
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
            "Sent (`Out`) is later than Back (`In`) in row 2.",
            "Net (`N`) plus Tax (`T`) differs from Gross (`G`) by more than 0.01 in row 2.",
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
        import fastexcel

        sheet = fastexcel.read_excel(flow.paths.rejected).load_sheet(0, header_row=None)
        header = sheet.to_polars().row(0)
        assert header == ("Row", "ID", "Date", "Date", "", "Net", "Reason")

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


class TestSecondLook:
    """Cases of the recheck of these fixes."""

    def test_a_doubt_about_columns_is_settled_by_answering_one(self, flow):
        text = "ID,Sent,Boxes,Net,Gross\nA,10/13/2026,1,1.50,2.50\n"
        plan = plan_of(**PLAN)
        plan.issues = [
            MappingIssue(
                field_name=None,
                kind="unclear_values",
                candidates=["Net", "Gross"],
                message="Net and Gross may be swapped",
            )
        ]
        assert flow.start(text, plan).status == "needs_review"
        assert flow.answer("boxes").status == "needs_review"
        assert flow.answer("net").status == "success"

    def test_a_doubt_without_words_is_not_settled_without_words(self, flow):
        text = "ID,Sent,Boxes,Net,Cur\nA,10/13/2026,1,1.50,X\n"
        plan = plan_of(**PLAN)
        plan.issues = [
            MappingIssue(
                field_name=None, kind="unclear_values", candidates=["Cur"], message=""
            )
        ]
        flow.start(text, plan)
        result = flow.answer("order_id", "sent", "boxes", "net", back=None)
        assert result.status == "success"
        assert all(issue.message.strip() for issue in result.plan.settled)

    def test_one_question_about_dates_when_a_column_joins(self, flow):
        text = "ID,Date 1,Date 2,Boxes,Net\nA,10/02/2026,10/03/2026,1,1.50\n"
        plan = plan_of(**PLAN | dict(sent="Date 1", back=None))
        flow.start(text, plan)
        result = flow.answer(back="Date 2")
        assert [i.kind for i in result.plan.issues] == ["unclear_values"]
        assert flow.note.count("can be read in two ways") == 1

    def test_the_first_of_two_headers_has_a_position_too(self, flow):
        text = "ID,Date,Date,Boxes,Net\nA,10/13/2026,10/14/2026,1,1.50\n"
        plan = plan_of(**PLAN | dict(sent="Date__2"))
        plan.issues = [
            MappingIssue(
                field_name="sent",
                kind="ambiguous",
                candidates=["Date", "Date__2"],
                message="Which date?",
            )
        ]
        flow.start(text, plan)
        assert "`Date` (column 2), `Date` (column 3)" in flow.note

    def test_rejected_rows_keep_columns_named_row_and_reason(self, flow):
        text = "ID,Sent,Boxes,Net,Row,Reason\nA,10/13/2026,many,1.50,7,late\n"
        text += "".join(f"B{i},10/13/2026,1,1.50,{i},x\n" for i in range(9))
        flow.start(text, plan_of(**PLAN))
        table = read_table(flow.paths.rejected)
        assert table.columns == [
            "_Row",
            "ID",
            "Sent",
            "Boxes",
            "Net",
            "Row",
            "Reason",
            "_Reason__2",  # _reason is the name of the reason column here
        ]
        assert table.renamed_columns["_Reason__2"] == "_Reason"
        assert "The row that was not loaded is in" in flow.note

    def test_how_to_write_it_is_not_tied_to_one_of_the_columns_in_question(
        self, tmp_path
    ):
        weight = FloatParser(currency_symbols=(), units={"kg": 1, "lb": 0.45359237})
        flow = Flow(tmp_path, make_fields(order_id_spec(), spec("weight", weight)))
        plan = plan_of(order_id="ID", weight="Weight (lbs)")
        plan.issues = [
            MappingIssue(
                field_name="weight",
                kind="ambiguous",
                candidates=["Weight (lbs)", "Weight (kg)"],
                message="Which one?",
            )
        ]
        flow.start("ID,Weight (lbs),Weight (kg)\nA,10,4.5\n", plan)
        assert "in kg; with the unit behind it when it is in lb" in flow.note

    def test_a_header_that_says_percent(self, tmp_path):
        share = spec("discount", FloatParser(allow_percent=True))
        flow = Flow(tmp_path, make_fields(order_id_spec(), share))
        rows = "".join(f"A{i},0.{i}\n" for i in range(1, 9))
        flow.start(
            "ID,Discount %\n" + rows, plan_of(order_id="ID", discount="Discount %")
        )
        assert "whether 0.5 means 0.5% or 50%" in flow.note
        assert "not what we need" not in flow.note

    def test_the_gate_names_the_unit_the_column_is_read_in(self, tmp_path):
        text = "ID,Sent,Boxes,Weight (lb)\nA,10/13/2026,1,80.5\n"
        weight = FloatParser(currency_symbols=(), units={"kg": 1, "lb": 0.45359237})
        fields = make_fields(order_id_spec(), spec("weight", weight))
        table = read_table(write_file(tmp_path, text, "a.csv"))
        plan = plan_of(order_id="ID", weight="Weight (lb)")
        analyses = {
            name: FieldAnalysis(
                field_name=name,
                status="ok",
                report=FieldReport(
                    recommended_column=plan.get_mapping(name).source_column,
                    confidence=0.9,
                    summary="It is the only column of its kind.",
                    issue_kind="unclear_values" if name == "weight" else "none",
                ),
            )
            for name in ("order_id", "weight")
        }
        (issue,) = apply_gate(fields, table, plan, analyses, set())[0].issues
        assert "read as (a number, such as 1234.50, in lb;" in issue.suggestion


PERCENT_FIELDS = make_fields(
    order_id_spec(),
    spec("boxes", IntParser()),
    spec("discount", FloatParser(allow_percent=True)),
)
PERCENT_PLAN = dict(order_id="ID", boxes="Boxes", discount="Discount (%)")


def percent_workbook(path, rows):
    """Rows of ID, Boxes and a number cell of Discount (%), below nine good ones."""
    import xlsxwriter

    book = xlsxwriter.Workbook(str(path))
    sheet = book.add_worksheet()
    percent = book.add_format({"num_format": "0.0%"})
    sheet.write_row(0, 0, ["ID", "Boxes", "Discount (%)"])
    good = [(f"B{i}", "1", 0.2) for i in range(9)]
    for row, (key, boxes, discount) in enumerate([*rows, *good], start=1):
        sheet.write_row(row, 0, [key, boxes])
        sheet.write_number(row, 2, discount, percent)
    book.close()
    return path


def sheet_xml(path, rows, prefix="", quote='"'):
    """
    An xlsx file written by hand, as other programs than Excel may write it.

    :param rows: of cells, each a string for text or a float for a number.
    """
    space = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    names = f'xmlns{":" + prefix.rstrip(":") if prefix else ""}="{space}"'
    q, p = quote, prefix
    lines, strings = [], []
    for number, row in enumerate(rows, start=1):
        cells = []
        for i, cell in enumerate(row):
            text = isinstance(cell, str)
            if text:
                strings.append(cell)
            kind = f" t={q}s{q}" if text else ""
            value = len(strings) - 1 if text else cell
            cells.append(
                f"<{p}c r={q}{chr(65 + i)}{number}{q}{kind}><{p}v>{value}</{p}v></{p}c>"
            )
        lines.append(f"<{p}row r={q}{number}{q}>{''.join(cells)}</{p}row>")
    package = "http://schemas.openxmlformats.org/package/2006"
    office = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    parts = {
        "[Content_Types].xml": f'<Types xmlns="{package}/content-types">'
        '<Default Extension="rels" ContentType="application/'
        'vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/'
        'vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/'
        'vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/'
        'vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/></Types>',
        "_rels/.rels": f'<Relationships xmlns="{package}/relationships">'
        f'<Relationship Id="rId1" Type="{office}/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<{p}workbook {names} xmlns:r="{office}"><{p}sheets>'
        f'<{p}sheet name="Sheet1" sheetId="1" r:id="rId1"/></{p}sheets></{p}workbook>',
        "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{package}/relationships">'
        f'<Relationship Id="rId1" Type="{office}/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rId2" Type="{office}/sharedStrings" '
        'Target="sharedStrings.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": f"<{p}worksheet {names}><{p}sheetData>"
        f"{''.join(lines)}</{p}sheetData></{p}worksheet>",
        "xl/sharedStrings.xml": f"<{p}sst {names}>"
        + "".join(f"<{p}si><{p}t>{text}</{p}t></{p}si>" for text in strings)
        + f"</{p}sst>",
    }
    with zipfile.ZipFile(path, "w") as book:
        for name, xml in parts.items():
            book.writestr(name, '<?xml version="1.0" encoding="UTF-8"?>' + xml)
    return path


class TestRejectedRowsInExcel:
    """What Excel would change in a CSV file stays as it was."""

    def test_cells_are_text_cells(self, flow):
        import fastexcel

        text = "ID\tSent\tBoxes\tNet\tCode\tNote\n"
        text += "A\t10/13/2026\tmany\t1.50\t000123\t=1+1\n"
        text += "".join(f"B{i}\t10/13/2026\t1\t1.50\t7\tx\n" for i in range(9))
        flow.start(text, plan_of(**PLAN), name="orders.tsv")
        sheet = fastexcel.read_excel(flow.paths.rejected).load_sheet(0)
        df = sheet.to_polars()
        assert df.schema["Code"] == pl.String and df["Code"].to_list() == ["000123"]
        assert df["Note"].to_list() == ["=1+1"]
        assert read_table(flow.paths.rejected).df["Row"].to_list() == ["1"]

    BAD = "A\t10/13/2026\tmany\t1.50\t{}\n"
    GOOD = "".join(f"B{i}\t10/13/2026\t1\t1.50\tx\n" for i in range(9))

    @pytest.mark.parametrize("note", ["y" * 40_000, "a\ufffeb"])
    def test_what_excel_cannot_keep_goes_to_a_csv_file(self, flow, note):
        text = "ID\tSent\tBoxes\tNet\tNote\n" + self.BAD.format(note) + self.GOOD
        flow.start(text, plan_of(**PLAN), name="orders.tsv")
        rejected = flow.paths.rejected.with_suffix(".csv")
        assert not flow.paths.rejected.exists() and rejected.exists()
        assert read_table(rejected).df["Note"].to_list() == [note]
        assert f"`{rejected.name}`" in flow.note

    def test_more_rows_than_a_sheet_holds_go_to_a_csv_file(self, flow, monkeypatch):
        from onboarding_arbiter.core import report

        monkeypatch.setattr(report, "EXCEL_MAX_ROWS", 1)
        bad = self.BAD.format("a")
        text = "ID\tSent\tBoxes\tNet\tNote\n" + bad + bad.replace("A", "C") + self.GOOD
        flow.start(text, plan_of(**PLAN), name="orders.tsv")
        rejected = flow.paths.rejected.with_suffix(".csv")
        assert read_table(rejected).n_rows == 2

    def test_number_cells_stay_number_cells(self, flow):
        import fastexcel
        import xlsxwriter

        path = flow.dir / "orders.xlsx"
        book = xlsxwriter.Workbook(str(path))
        sheet = book.add_worksheet()
        percent = book.add_format({"num_format": "0.0%"})
        for column, title in enumerate(["ID", "Sent", "Boxes", "Net"]):
            sheet.write_string(0, column, title)
        for row in range(1, 11):
            sheet.write_string(row, 0, f"B{row}")
            sheet.write_string(row, 1, "10/13/2026")
            sheet.write_string(row, 2, "many" if row == 1 else "1")
            sheet.write_number(row, 3, 0.125, percent)
        book.close()
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(plan_of(**PLAN)))
        paths = make_report_paths(path, output_dir=flow.dir / "out")
        write_report(result, paths)
        df = fastexcel.read_excel(paths.rejected).load_sheet(0).to_polars()
        assert df["Net"].to_list() == [0.125]
        assert read_table(paths.rejected).number_columns == ["Net"]

    def test_number_columns_are_not_formatted_as_text(self, tmp_path):
        path = percent_workbook(tmp_path / "orders.xlsx", [("X1", "many", 0.75)])
        step = fixed_plan_step(plan_of(**PERCENT_PLAN))
        result = onboard(PERCENT_FIELDS, path, mapping_step=step)
        paths = make_report_paths(path, output_dir=tmp_path / "out")
        write_report(result, paths)
        with zipfile.ZipFile(paths.rejected) as book:
            xml = book.read("xl/worksheets/sheet1.xml").decode()
        # No style: General, so that 25% typed in later is a number too.
        assert '<c r="D2"><v>0.75</v>' in xml
        assert '<col min="4" max="4" width="16.7109375" customWidth="1"/>' in xml

    def test_the_csv_file_is_named_apart_from_the_source(self, flow):
        text = "ID\tSent\tBoxes\tNet\tNote\n" + self.BAD.format("y" * 40_000)
        path = write_file(flow.dir, text + self.GOOD, "orders.csv")
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(plan_of(**PLAN)))
        paths = make_report_paths(path, slug="s", rejected_name="{stem}.rejected")
        assert paths.rejected.name == "orders.rejected"
        assert flow.dir / "orders.rejected.csv" in write_report(result, paths)
        assert path.read_text() == text + self.GOOD
        paths = make_report_paths(path, slug="t", rejected_name="{stem}")
        with pytest.raises(ValueError, match="over the source file"):
            write_report(result, paths)
        assert path.read_text() == text + self.GOOD
        assert not paths.report.exists()

    def test_the_note_says_why_the_rows_are_in_a_csv_file(self, flow):
        text = "ID\tSent\tBoxes\tNet\tNote\n" + self.BAD.format("y" * 40_000)
        flow.start(text + self.GOOD, plan_of(**PLAN), name="orders.tsv")
        assert "This is a CSV file and not an Excel file, because a cell holds" in (
            flow.note
        )
        assert "do not open it in Excel with a double click" in flow.note
        assert "Data > From Text/CSV" in flow.note
        assert "% sign" not in flow.note  # a text file has no number cells

    def test_percentages_from_excel_in_a_csv_file(self, tmp_path, monkeypatch):
        from onboarding_arbiter.core import report

        monkeypatch.setattr(report, "EXCEL_MAX_ROWS", 1)
        rows = [("X1", "many", 0.125), ("X2", "lots", 0.75)]
        path = percent_workbook(tmp_path / "orders.xlsx", rows)
        step = fixed_plan_step(plan_of(**PERCENT_PLAN))
        result = onboard(PERCENT_FIELDS, path, mapping_step=step)
        paths = make_report_paths(path, output_dir=tmp_path / "out")
        write_report(result, paths)
        note = paths.sender_note.read_text()
        assert "`Discount (%)` held numbers" in note
        assert "please write every percentage with its % sign" in note
        # Done as the note says, the rows load with the values they had.
        rejected = report.rejected_csv_path(paths.rejected)
        table = read_table(rejected).df
        back = "ID,Boxes,Discount (%)\n" + "".join(
            f"{i},1,{float(d) * 100:g}%\n"
            for i, d in zip(table["ID"], table["Discount (%)"], strict=True)
        )
        again = onboard(
            PERCENT_FIELDS, write_file(tmp_path, back, "back.csv"), mapping_step=step
        )
        assert again.status == "success"
        assert again.typed_df["discount"].to_list() == [0.125, 0.75]


class TestDecimalCommasAndExcel:
    FIELDS = make_fields(order_id_spec(), spec("net", FloatParser(decimal_comma=True)))
    PLAN = dict(order_id="ID", net="Net")

    def test_the_rejected_rows_of_a_text_file_load_again(self, tmp_path):
        text = "ID;Net\nA;many\n" + "".join(f"B{i};1.234,50\n" for i in range(9))
        path = write_file(tmp_path, text, "orders.csv")
        step = fixed_plan_step(plan_of(**self.PLAN))
        result = onboard(self.FIELDS, path, mapping_step=step)
        paths = make_report_paths(path, output_dir=tmp_path / "out")
        write_report(result, paths)
        again = onboard(self.FIELDS, paths.rejected, mapping_step=step)
        assert again.source_path == str(paths.rejected)

    def test_a_column_of_number_cells_keeps_its_point(self, tmp_path):
        """A number cell has a decimal point, whatever the field writes."""
        import xlsxwriter

        path = tmp_path / "orders.xlsx"
        book = xlsxwriter.Workbook(str(path))
        sheet = book.add_worksheet()
        sheet.write_row(0, 0, ["ID", "Net"])
        sheet.write_string(1, 0, "A")
        sheet.write_number(1, 1, 1.234)
        book.close()
        step = fixed_plan_step(plan_of(**self.PLAN))
        result = onboard(self.FIELDS, path, mapping_step=step)
        assert result.typed_df["net"].to_list() == [1.234]

    def test_a_text_column_beside_number_cells(self, tmp_path):
        import xlsxwriter

        path = tmp_path / "orders.xlsx"
        book = xlsxwriter.Workbook(str(path))
        sheet = book.add_worksheet()
        sheet.write_row(0, 0, ["ID", "Net", "Boxes"])
        for row, net in enumerate(["1.234,50", "17,25"], start=1):
            sheet.write_row(row, 0, [f"A{row}", net])
            sheet.write_number(row, 2, row)
        book.close()
        step = fixed_plan_step(plan_of(**self.PLAN))
        result = onboard(self.FIELDS, path, mapping_step=step)
        assert result.typed_df["net"].to_list() == [1234.5, 17.25]

    @pytest.mark.parametrize(
        "prefix, quote", [("", '"'), ("x:", '"'), ("", "'"), ("x:", "'")]
    )
    def test_number_cells_however_the_file_writes_them(self, tmp_path, prefix, quote):
        rows = [["ID", "Net"], ["A", 1.234]]
        rows += [[f"B{i}", f"{i}.234,50"] for i in range(9)]
        path = sheet_xml(tmp_path / "orders.xlsx", rows, prefix, quote)
        assert read_table(path).number_cells
        step = fixed_plan_step(plan_of(**self.PLAN))
        with pytest.raises(ValueError, match="number cells"):
            onboard(self.FIELDS, path, mapping_step=step)
        text = [rows[0], ["A", "1.234,50"]]
        text = sheet_xml(tmp_path / "text.xlsx", text, prefix, quote)
        assert not read_table(text).number_cells

    def test_date_cells_are_not_number_cells(self, tmp_path):
        import datetime

        import xlsxwriter

        path = tmp_path / "orders.xlsx"
        book = xlsxwriter.Workbook(str(path))
        sheet = book.add_worksheet()
        day = book.add_format({"num_format": "yyyy-mm-dd"})
        sheet.write_row(0, 0, ["ID", "Sent", "Net"])
        for row in range(1, 4):
            sheet.write_string(row, 0, f"A{row}")
            sheet.write_datetime(row, 1, datetime.datetime(2026, 10, row), day)
            sheet.write_string(row, 2, f"{row}.234,50")
            sheet.write_boolean(row, 3, True)
        book.close()
        assert not read_table(path).number_cells
        result = onboard(
            self.FIELDS, path, mapping_step=fixed_plan_step(plan_of(**self.PLAN))
        )
        assert result.typed_df["net"].to_list() == [1234.5, 2234.5, 3234.5]


def test_a_reading_clears_the_bad_values_it_explains(tmp_path):
    """Once read as the person said, the values that failed load: no stale doubt."""
    amount = FieldSpec(
        field_name="amount",
        display_name="Amount",
        description="a",
        parser=FloatParser(),
        required=False,
        on_parse_error=Policy.DROP_ROW,
    )
    fields = make_fields(order_id_spec(), amount)
    rows = ["1.234,50", "2.000,00", "12,5", "bad", "3,25", "7", "1.000", "4,75"]
    text = "ID;Amount\n" + "".join(f"A{i};{v}\n" for i, v in enumerate(rows))
    path = write_file(tmp_path, text, "a.csv")
    step = fixed_plan_step(plan_of(order_id="ID", amount="Amount"))
    first = onboard(fields, path, mapping_step=step)
    assert "bad_values" in [issue.kind for issue in first.plan.issues]
    plan_path = save_plan(first, tmp_path / "a.plan.json")
    result = confirm(fields, plan_path, {}, readings={"amount": "1.234,56"})
    assert result.status == "partial"
    assert result.typed_df["amount"].to_list()[:3] == [1234.5, 2000.0, 12.5]
    assert [i.kind for i in result.plan.settled if i.kind == "bad_values"] == []
