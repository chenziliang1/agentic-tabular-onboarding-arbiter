"""A person says how a column is written, where the schema reads it another way."""

import datetime
import subprocess
import sys

import pytest

from onboarding_arbiter.api import (
    FloatParser,
    confirm,
    fixed_plan_step,
    onboard,
    save_plan,
)
from onboarding_arbiter.core.parsers import DateParser, DatetimeParser, StrParser
from onboarding_arbiter.core.reading import (
    format_in_words,
    parse_reading,
    read_as,
    reading_in_words,
)
from onboarding_arbiter.core.report import render_report
from tests.core.test_questions_and_answers import spec
from tests.fixtures import make_fields, order_id_spec, plan_of, write_file

US_DATE = DateParser(formats=("%m/%d/%Y", "%d-%b-%Y"))
MONEY = FloatParser(currency_symbols=("$", "USD"))
FIELDS = make_fields(
    order_id_spec(),
    spec("sent", US_DATE),
    spec("back", US_DATE, required=False),
    spec("net", MONEY),
)


class TestWhatAPersonWrites:
    @pytest.mark.parametrize(
        "text, formats",
        [
            ("DD/MM/YYYY", ("%d/%m/%Y", "%d-%b-%Y")),
            ("D.M.YY", ("%d.%m.%y", "%d/%m/%Y", "%d-%b-%Y")),  # the schema's, day first
            ("%d/%m/%Y", ("%d/%m/%Y", "%d-%b-%Y")),
        ],
    )
    def test_dates(self, text, formats):
        assert parse_reading(spec("sent", US_DATE), text) == {"formats": formats}

    def test_a_timestamp_keeps_its_other_formats_in_the_same_order(self):
        stamp = spec("sent", DatetimeParser(formats=("%m/%d/%Y %H:%M", "%m/%d/%Y")))
        assert parse_reading(stamp, "DD/MM/YYYY hh:mm") == {
            "formats": ("%d/%m/%Y %H:%M", "%d/%m/%Y")
        }
        assert parse_reading(stamp, "DD/MM/YYYY") == {
            "formats": ("%d/%m/%Y", "%d/%m/%Y %H:%M")
        }

    def test_a_12_hour_clock(self):
        stamp = spec("sent", DatetimeParser(formats=("%m/%d/%Y %I:%M %p",)))
        written = format_in_words("%d/%m/%Y %I:%M %p")
        assert written == "DD/MM/YYYY hh:mm AM"
        assert parse_reading(stamp, written) == {"formats": ("%d/%m/%Y %I:%M %p",)}
        for text in ("DD/MM/YYYY hh:mm AMX", "DD/MM/YYYY %I:%M"):
            with pytest.raises(ValueError):
                parse_reading(stamp, text)

    @pytest.mark.parametrize(
        "text, fmt",
        [
            ("DD/MM/YYYY hh:mm AM/PM", "%d/%m/%Y %I:%M %p"),
            ("DD/MM/YYYY h:mm am/pm", "%d/%m/%Y %I:%M %p"),
            ("DD/MM/YYYY hh:mmAM", "%d/%m/%Y %I:%M%p"),
        ],
    )
    def test_a_12_hour_clock_written_am_pm(self, text, fmt):
        stamp = spec("sent", DatetimeParser(formats=("%m/%d/%Y %I:%M %p",)))
        assert parse_reading(stamp, text)["formats"][0] == fmt

    @pytest.mark.parametrize("text", ["MM/YYYY", "DD/MM", "soon", "DD/DD/YYYY"])
    def test_no_date(self, text):
        with pytest.raises(ValueError):
            parse_reading(spec("sent", US_DATE), text)

    @pytest.mark.parametrize(
        "text, comma",
        [
            ("1.234,56", True),
            ("1234,5", True),
            ("1,234.56", False),
            ("1.234.567,8", True),
        ],
    )
    def test_numbers(self, text, comma):
        reading = parse_reading(spec("net", MONEY), text)
        assert reading["decimal_comma"] == comma
        # With both marks, the other one separates thousands.
        assert reading.get("allow_thousands_sep") == (
            True if "." in text and "," in text else None
        )

    def test_thousands_are_read_where_the_schema_had_none(self):
        net = spec("net", FloatParser(allow_thousands_sep=False))
        read = read_as(net, parse_reading(net, "1.234,56"))
        assert read.parser.parse("1.234").value == 1234

    @pytest.mark.parametrize("text", ["1,234", "1.234", "1.234.567", "12", "1,2.3,4"])
    def test_a_number_that_does_not_say_which_mark(self, text):
        with pytest.raises(ValueError):
            parse_reading(spec("net", MONEY), text)

    def test_a_reading_keeps_the_dates_the_field_takes(self):
        early = DateParser(formats=("%m/%d/%Y",), earliest=datetime.date(2000, 1, 1))
        sent = spec("sent", early)
        parser = read_as(sent, parse_reading(sent, "DD/MM/YYYY")).parser
        assert parser.earliest == datetime.date(2000, 1, 1)
        assert parser.parse("25/10/2026").value == datetime.date(2026, 10, 25)
        assert "placeholder" in parser.parse("31/12/9999").error
        assert "placeholder" in parser.parse("31/12/1999").error

    def test_text_has_one_way(self):
        with pytest.raises(ValueError, match="only one way"):
            parse_reading(spec("note", StrParser()), "DD/MM/YYYY")

    def test_back_to_the_schema(self):
        assert parse_reading(spec("net", MONEY), " ") == {}

    def test_in_words(self):
        assert reading_in_words({"formats": ("%d/%m/%Y", "%d-%b-%Y")}) == "DD/MM/YYYY"
        assert reading_in_words({"decimal_comma": True}) == "1.234,56"


def start(tmp_path, text, **columns):
    path = write_file(tmp_path, text)
    plan = plan_of(**dict(order_id="ID", sent="Sent", back=None, net="Net") | columns)
    result = onboard(FIELDS, path, mapping_step=fixed_plan_step(plan))
    return result, save_plan(result, tmp_path / "1.plan.json")


class TestAnswers:
    DATES = "ID\tSent\tBack\tNet\nA\t02/10/2026\t03/10/2026\t1.50\n"

    def test_dates_with_the_day_first(self, tmp_path):
        result, saved = start(tmp_path, self.DATES, back="Back")
        assert (
            "--read sent=DD/MM/YYYY --read back=DD/MM/YYYY"
            in result.plan.issues[0].suggestion
        )
        readings = {"sent": "DD/MM/YYYY", "back": "DD/MM/YYYY"}
        result = confirm(FIELDS, saved, {}, readings=readings)
        assert result.status == "success"
        assert [str(v) for v in result.typed_df["sent"]] == ["2026-10-02"]
        assert [str(v) for v in result.typed_df["back"]] == ["2026-10-03"]
        assert "read as DD/MM/YYYY, as a person said" in render_report(result)

    def test_a_reading_stays_with_its_field(self, tmp_path):
        result, saved = start(tmp_path, self.DATES, back="Back")
        result = confirm(FIELDS, saved, {}, readings={"sent": "DD/MM/YYYY"})
        assert result.status == "needs_review"  # back is still open
        again = save_plan(result, tmp_path / "2.plan.json")
        result = confirm(FIELDS, again, {}, ["back"])
        assert result.status == "success"
        assert [str(v) for v in result.typed_df["sent"]] == ["2026-10-02"]
        assert [str(v) for v in result.typed_df["back"]] == ["2026-03-10"]

    def test_values_that_fit_only_the_other_way(self, tmp_path):
        text = "ID\tSent\tNet\n" + "".join(
            f"A{d}\t{d}/10/2026\t1.50\n" for d in range(13, 29)
        )
        result, saved = start(tmp_path, text)
        assert result.status != "success"
        result = confirm(FIELDS, saved, {}, readings={"sent": "DD/MM/YYYY"})
        assert result.status == "success"
        assert result.typed_df.height == 16

    def test_numbers_whose_point_separates_thousands(self, tmp_path):
        text = "ID\tSent\tNet\nA\t10/25/2026\t1.101\nB\t10/25/2026\t2.250\n"
        result, saved = start(tmp_path, text)
        assert "--read net=1.234,56" in result.plan.issues[0].suggestion
        result = confirm(FIELDS, saved, {}, readings={"net": "1.234,56"})
        assert result.status == "success"
        assert result.typed_df["net"].to_list() == [1101, 2250]

    @pytest.mark.parametrize(
        "prices",
        [
            ["12,50", "7,25"],
            ["12,50 €", "7,25 €"],
            # Thousands set apart as French Excel writes them.
            ["1\u202f234,56\u202f€", "99,90\u202f€"],
        ],
    )
    def test_numbers_whose_comma_may_be_the_decimal_mark(self, tmp_path, prices):
        """12,350 among prices such as 12,50, in a column that feeds no field."""
        text = "ID\tSent\tNet\tPreis\n" + "".join(
            f"{i}\t10/25/2026\t{net}\t{price}\n"
            for i, (net, price) in enumerate(
                zip(["12,350", "3,500"], prices, strict=True)
            )
        )
        result, saved = start(tmp_path, text)
        assert result.status == "needs_review"
        (issue,) = result.plan.issues
        assert "`12,350` is read as 12350, but it could be 12.350" in issue.message
        assert f"`{prices[0]}` makes sense only the other way" in issue.message
        assert "--read net=1.234,56" in issue.suggestion
        answered = confirm(FIELDS, saved, {}, readings={"net": "1.234,56"})
        assert answered.status == "success"
        assert answered.typed_df["net"].to_list() == [12.35, 3.5]
        accepted = confirm(FIELDS, saved, {}, ["net"])
        assert accepted.typed_df["net"].to_list() == [12350, 3500]

    def test_back_to_the_schema(self, tmp_path):
        result, saved = start(tmp_path, self.DATES)
        result = confirm(FIELDS, saved, {"back": None}, readings={"sent": "DD/MM/YYYY"})
        assert result.status == "success"
        again = save_plan(result, tmp_path / "2.plan.json")
        result = confirm(FIELDS, again, {}, readings={"sent": ""})
        assert [str(v) for v in result.typed_df["sent"]] == ["2026-02-10"]

    def test_a_placeholder_read_the_other_way_is_still_one(self, tmp_path):
        text = self.DATES + "B\t31/12/9999\t04/10/2026\t2.50\n"
        _, saved = start(tmp_path, text, back="Back")
        readings = {"sent": "DD/MM/YYYY", "back": "DD/MM/YYYY"}
        result = confirm(FIELDS, saved, {}, readings=readings)
        assert result.status == "partial"
        assert [str(v) for v in result.typed_df["sent"]] == ["2026-10-02"]
        (finding,) = [f for f in result.findings if f.kind == "parse_failure"]
        assert "'31/12/9999' is not between 1901-01-01 and 2099-12-31" in (
            finding.message
        )

    def test_a_field_without_a_column(self, tmp_path):
        _, saved = start(tmp_path, self.DATES)
        with pytest.raises(ValueError, match="no column"):
            confirm(FIELDS, saved, {}, readings={"back": "DD/MM/YYYY"})

    def test_a_field_that_does_not_exist(self, tmp_path):
        _, saved = start(tmp_path, self.DATES)
        with pytest.raises(ValueError, match="no field 'sant'; did you mean 'sent'"):
            confirm(FIELDS, saved, {}, readings={"sant": "DD/MM/YYYY"})

    def test_the_note_for_the_sender_follows_the_reading(self, tmp_path):
        from onboarding_arbiter.core.report import make_report_paths, write_report

        text = self.DATES + "".join(
            f"B{i}\t{'soon' if i == 3 else f'1{i}/10/2026'}\t04/10/2026\t1.50\n"
            for i in range(3, 10)
        )
        _, saved = start(tmp_path, text, back="Back")
        readings = {"sent": "DD/MM/YYYY", "back": "DD/MM/YYYY"}
        result = confirm(FIELDS, saved, {}, readings=readings)
        assert result.status == "partial"
        paths = make_report_paths(result.source_path, output_dir=tmp_path / "out")
        write_report(result, paths)
        assert "a date, such as 25/10/2026" in paths.sender_note.read_text()

    def test_excel_number_cells_keep_their_point(self, tmp_path):
        import xlsxwriter

        path = tmp_path / "a.xlsx"
        book = xlsxwriter.Workbook(path)
        sheet = book.add_worksheet()
        sheet.write_row(0, 0, ["ID", "Sent", "Net", "Gross"])
        sheet.write_row(1, 0, ["A", "10/25/2026", 1239.5, "1.101"])
        book.close()
        plan = plan_of(order_id="ID", sent="Sent", back=None, net="Net")
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(plan))
        saved = save_plan(result, tmp_path / "1.plan.json")
        answered = confirm(
            FIELDS, saved, {}, ["order_id", "sent"], readings={"net": "1.234,56"}
        )
        assert answered.typed_df["net"].to_list() == [1239.5]

    def test_a_decimal_comma_is_offered_for_text_beside_number_cells(self, tmp_path):
        import xlsxwriter

        path = tmp_path / "a.xlsx"
        book = xlsxwriter.Workbook(path)
        sheet = book.add_worksheet()
        sheet.write_row(0, 0, ["ID", "Sent", "Net", "Qty"])
        sheet.write_row(1, 0, ["A", "10/25/2026", "1.101", 3])
        sheet.write_row(2, 0, ["B", "10/25/2026", "2.250", 4])
        book.close()
        plan = plan_of(order_id="ID", sent="Sent", back=None, net="Net")
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(plan))
        (issue,) = [i for i in result.plan.issues if i.kind == "unclear_values"]
        assert "1.101" in issue.message
        assert "--read net=1.234,56" in issue.suggestion
        saved = save_plan(result, tmp_path / "1.plan.json")
        answered = confirm(
            FIELDS, saved, {}, ["order_id", "sent"], readings={"net": "1.234,56"}
        )
        assert answered.typed_df["net"].to_list() == [1101.0, 2250.0]

    def test_no_decimal_comma_is_offered_for_number_cells_among_text(self, tmp_path):
        import xlsxwriter

        path = tmp_path / "a.xlsx"
        book = xlsxwriter.Workbook(path)
        sheet = book.add_worksheet()
        sheet.write_row(0, 0, ["ID", "Sent", "Net"])
        sheet.write_row(1, 0, ["A", "10/25/2026", "1.101"])
        sheet.write_row(2, 0, ["B", "10/25/2026", "2.250"])
        sheet.write_row(3, 0, ["C", "10/25/2026", 4.125])
        book.close()
        plan = plan_of(order_id="ID", sent="Sent", back=None, net="Net")
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(plan))
        (issue,) = [i for i in result.plan.issues if i.kind == "unclear_values"]
        assert "1.234,56" not in issue.suggestion
        assert "If they are read right, answer --read net=1,234.56;" in issue.suggestion
        assert "number cells among text" in issue.suggestion
        saved = save_plan(result, tmp_path / "1.plan.json")
        answered = confirm(
            FIELDS, saved, {}, ["order_id", "sent"], readings={"net": "1,234.56"}
        )
        assert answered.status == "success", answered.plan.issues
        assert answered.typed_df["net"].to_list() == [1.101, 2.25, 4.125]


class TestOneWayForTheWholeFile:
    PLAN = dict(order_id="ID", sent="Sent", back="Back", net="Net")

    def start(self, tmp_path, rows):
        text = "ID,Sent,Back,Net\n" + "".join(
            f"R{i},{sent},{back},1.50\n" for i, (sent, back) in enumerate(rows)
        )
        path = write_file(tmp_path, text, "orders.csv")
        result = onboard(
            FIELDS, path, mapping_step=fixed_plan_step(plan_of(**self.PLAN))
        )
        return save_plan(result, tmp_path / "1.plan.json")

    def test_a_reading_for_one_column_does_not_settle_the_others(self, tmp_path):
        rows = [(f"0{day}/02/2026", f"2{day}/05/2026") for day in range(1, 7)]
        saved = self.start(tmp_path, rows)
        result = confirm(
            FIELDS, saved, {}, ["order_id", "net"], readings={"back": "DD/MM/YYYY"}
        )
        assert result.status == "needs_review"
        (issue,) = result.plan.issues
        assert issue.kind == "unclear_values" and issue.candidates == ["Sent"]
        assert "21/05/2026" in issue.message

    def test_a_column_read_the_other_way_is_in_the_one_way_answer(self, tmp_path):
        """Back is clear once read day first; Sent may not be accepted month first."""
        rows = [(f"0{day}/02/2026", f"2{day}/05/2026") for day in range(1, 7)]
        saved = self.start(tmp_path, rows)
        result = confirm(
            FIELDS, saved, {}, ["order_id", "net"], readings={"back": "DD/MM/YYYY"}
        )
        (issue,) = result.plan.issues
        assert "`Back` as DD/MM/YYYY" in issue.message
        assert "--accept" not in issue.suggestion
        assert (
            "--read sent=DD/MM/YYYY --read back=DD/MM/YYYY or "
            "--read sent=MM/DD/YYYY --read back=MM/DD/YYYY"
        ) in issue.suggestion

    def test_formats_of_the_same_order_are_one_way(self, tmp_path):
        """MM/DD/YYYY and MM/DD/YY put the month first both."""
        dates = DateParser(formats=("%m/%d/%Y", "%m/%d/%y"))
        fields = make_fields(
            order_id_spec(),
            spec("sent", dates),
            spec("back", dates, required=False),
            spec("net", MONEY),
        )
        text = "ID,Sent,Back,Net\n" + "".join(
            f"R{day},01/0{day}/2026,01/0{day}/26,1.50\n" for day in range(1, 7)
        )
        path = write_file(tmp_path, text, "orders.csv")
        plan = plan_of(**self.PLAN)
        result = onboard(fields, path, mapping_step=fixed_plan_step(plan))
        (issue,) = result.plan.issues
        assert "different ways" not in issue.message
        assert (
            "if they are read right, answer --read sent=MM/DD/YYYY --read back=MM/DD/YY."
        ) in issue.suggestion

    def test_columns_read_two_ways_get_one_way_for_all(self, tmp_path):
        rows = [(f"0{day}/02/2026", f"0{day}/05/2026") for day in range(1, 7)]
        saved = self.start(tmp_path, rows)
        result = confirm(
            FIELDS, saved, {}, ["order_id", "net"], readings={"sent": "DD/MM/YYYY"}
        )
        (issue,) = result.plan.issues
        assert "read in different ways" in issue.message
        assert (
            "--read sent=DD/MM/YYYY --read back=DD/MM/YYYY or "
            "--read sent=MM/DD/YYYY --read back=MM/DD/YYYY"
        ) in issue.suggestion


def test_the_command_line(tmp_path):
    from onboarding_arbiter.cli import load_use_case

    suite = load_use_case("shipment_ledger")
    (case,) = [c for c in suite.cases if c.filename.startswith("04-")]
    sources = case.sources | {
        n: cols[0] if cols else None for n, cols in case.issue_fields.items()
    }
    plan = plan_of(**sources)
    result = onboard(
        suite.schema,
        case.path,
        mapping_step=fixed_plan_step(plan),
        onboarding_config=suite.config,
    )
    saved = save_plan(result, tmp_path / "a.plan.json")
    run = [sys.executable, "-m", "onboarding_arbiter", "confirm", str(saved)]
    run += ["--use-case", "shipment_ledger"]
    names = [m.field_name for m in result.plan.mappings if m.source_column]
    dates = [n for n in names if n.endswith("_date")]
    done = subprocess.run(
        [*run, *(a for n in dates for a in ("--read", f"{n}=DD/MM/YYYY"))],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert "status:" in done.stdout, done.stderr
    wrong = subprocess.run(
        [*run, "--read", f"{dates[0]}=MM/YYYY"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert wrong.returncode != 0 and "needs a day" in wrong.stdout + wrong.stderr


class TestExcelDayNumbers:
    """Dates written as the numbers Excel keeps them as: 46300 is 2026-10-05."""

    TEXT = "ID\tSent\tNet\nA\t46300\t1.50\nB\t46301.0\t2.50\n"
    SENT = [datetime.date(2026, 10, 5), datetime.date(2026, 10, 6)]

    @pytest.mark.parametrize(
        "text, system",
        [
            ("excel-serial", "1900"),
            (" Excel-Serial ", "1900"),
            ("excel-serial-1900", "1900"),
            ("excel-serial-1904", "1904"),
        ],
    )
    def test_what_a_person_writes(self, text, system):
        assert parse_reading(spec("sent", US_DATE), text) == {"excel_serial": system}
        stamp = spec("sent", DatetimeParser(formats=("%m/%d/%Y %H:%M",)))
        assert parse_reading(stamp, text) == {"excel_serial": system}

    def test_only_for_dates(self):
        with pytest.raises(ValueError, match="excel-serial is for dates"):
            parse_reading(spec("net", MONEY), "excel-serial")
        with pytest.raises(ValueError, match="excel-serial"):
            parse_reading(spec("sent", US_DATE), "serial")

    def test_the_field_keeps_its_formats_and_range(self):
        early = DateParser(formats=("%m/%d/%Y",), earliest=datetime.date(2000, 1, 1))
        sent = spec("sent", early)
        parser = read_as(sent, parse_reading(sent, "excel-serial")).parser
        assert parser.formats == ("%m/%d/%Y",)
        assert parser.parse("46300").value == datetime.date(2026, 10, 5)
        assert parser.parse("10/05/2026").value == datetime.date(2026, 10, 5)
        assert "placeholder" in parser.parse("36000").error  # 1998

    def test_in_words(self):
        assert reading_in_words({"excel_serial": "1900"}) == "excel-serial"
        assert reading_in_words({"excel_serial": "1904"}) == "excel-serial-1904"

    def test_no_candidate_unless_the_schema_says_so(self, tmp_path):
        from onboarding_arbiter.core.candidates import RankingConfig, assess_column
        from tests.fixtures import write_table

        table = write_table(tmp_path, self.TEXT)
        by_default = spec("sent", US_DATE)
        opted_in = spec("sent", US_DATE.model_copy(update={"excel_serial": "1900"}))
        for field, fits in ((by_default, "incompatible"), (opted_in, "compatible")):
            candidate = assess_column(field, table, "Sent", RankingConfig())
            assert candidate.compatibility == fits

    def test_not_read_without_a_person(self, tmp_path):
        result, _ = start(tmp_path, self.TEXT)
        assert result.status == "needs_review"
        (issue,) = [i for i in result.plan.issues if i.field_name == "sent"]
        assert issue.kind == "bad_values"
        assert (
            "`Sent` looks like dates written as Excel day numbers: 46300 is 2026-10-05"
            in (issue.message)
        )
        assert "answer --read sent=excel-serial" in issue.suggestion
        assert "the way Excel stores them: 46300 is 2026-10-05" in issue.sender_text

    def test_a_date_with_its_time(self, tmp_path):
        stamp = DatetimeParser(formats=("%m/%d/%Y %H:%M",))
        fields = make_fields(order_id_spec(), spec("sent", stamp), spec("net", MONEY))
        path = write_file(tmp_path, "ID\tSent\tNet\nA\t46300.5\t1.50\nB\t46301\t1\n")
        plan = plan_of(order_id="ID", sent="Sent", net="Net")
        result = onboard(fields, path, mapping_step=fixed_plan_step(plan))
        (issue,) = result.plan.issues
        assert "46300.5 is 2026-10-05 12:00" in issue.message
        saved = save_plan(result, tmp_path / "1.plan.json")
        result = confirm(fields, saved, {}, readings={"sent": "excel-serial"})
        assert result.typed_df["sent"].to_list() == [
            datetime.datetime(2026, 10, 5, 12),
            datetime.datetime(2026, 10, 6),
        ]

    def test_a_person_says_so(self, tmp_path):
        _, saved = start(tmp_path, self.TEXT)
        result = confirm(FIELDS, saved, {}, readings={"sent": "excel-serial"})
        assert result.status == "success"
        assert result.typed_df["sent"].to_list() == self.SENT
        assert "read as excel-serial, as a person said" in render_report(result)

    def test_a_field_without_a_column(self, tmp_path):
        result, saved = start(tmp_path, self.TEXT, sent=None)
        missing, named = [i for i in result.plan.issues if i.field_name == "sent"]
        assert (missing.kind, named.kind) == ("no_candidate", "bad_values")
        # Said once for the field.
        assert "answer --set sent=Sent --read sent=excel-serial" in missing.suggestion
        assert "Excel" not in named.message + named.suggestion + named.sender_text
        result = confirm(
            FIELDS, saved, {"sent": "Sent"}, readings={"sent": "excel-serial"}
        )
        assert result.status == "success"
        assert result.typed_df["sent"].to_list() == self.SENT

    def test_the_schema_says_so(self, tmp_path):
        fields = make_fields(
            order_id_spec(),
            spec("sent", US_DATE.model_copy(update={"excel_serial": "1900"})),
            spec("net", MONEY),
        )
        path = write_file(tmp_path, self.TEXT)
        plan = plan_of(order_id="ID", sent="Sent", net="Net")
        result = onboard(fields, path, mapping_step=fixed_plan_step(plan))
        assert result.status == "success"
        assert result.typed_df["sent"].to_list() == self.SENT

    def test_numbers_of_another_field_are_no_dates(self, tmp_path):
        """Order quantities in the 40000s look the same; they feed their field."""
        text = "ID\tSent\tNet\nA\tsoon\t46300\nB\tlater\t46301\n"
        result, _ = start(tmp_path, text)
        assert result.plan.issues
        assert not any("Excel" in issue.message for issue in result.plan.issues)
        result, _ = start(tmp_path, "ID\tCount\tNet\nA\t46300\t1.50\n", sent=None)
        assert not any("Excel" in issue.message for issue in result.plan.issues)

    def test_excel_number_cells(self, tmp_path):
        """A number cell reads as 46300, as in a text file."""
        import xlsxwriter

        path = tmp_path / "a.xlsx"
        book = xlsxwriter.Workbook(path)
        sheet = book.add_worksheet()
        sheet.write_row(0, 0, ["ID", "Sent", "Net"])
        sheet.write_row(1, 0, ["A", 46300, 1.5])
        sheet.write_row(2, 0, ["B", 46301.0, 2.5])
        book.close()
        plan = plan_of(order_id="ID", sent="Sent", back=None, net="Net")
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(plan))
        (issue,) = [i for i in result.plan.issues if i.field_name == "sent"]
        assert "46300 is 2026-10-05" in issue.message
        saved = save_plan(result, tmp_path / "1.plan.json")
        result = confirm(FIELDS, saved, {}, readings={"sent": "excel-serial"})
        assert result.status == "success"
        assert result.typed_df["sent"].to_list() == self.SENT

    def test_day_numbers_have_no_day_and_month_to_mix_up(self, tmp_path):
        """A column of day numbers is not part of the one way for the whole file."""
        fields = make_fields(
            order_id_spec(),
            spec("sent", US_DATE),
            spec("back", DateParser(formats=("%d/%m/%Y",))),
            spec("net", MONEY),
        )
        text = "ID\tSent\tBack\tNet\nA\t46300\t02/10/2026\t1.50\n"
        path = write_file(tmp_path, text)
        plan = plan_of(order_id="ID", sent="Sent", back="Back", net="Net")
        result = onboard(fields, path, mapping_step=fixed_plan_step(plan))
        saved = save_plan(result, tmp_path / "1.plan.json")
        result = confirm(fields, saved, {}, readings={"sent": "excel-serial"})
        (issue,) = result.plan.issues
        assert issue.kind == "unclear_values" and issue.candidates == ["Back"]
        assert "different ways" not in issue.message
        assert "--read sent=" not in issue.suggestion
