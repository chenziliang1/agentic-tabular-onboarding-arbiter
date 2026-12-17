"""A person says how a column is written, where the schema reads it another way."""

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
from onboarding_arbiter.core.reading import parse_reading, reading_in_words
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
            ("D.M.YY", ("%d.%m.%y", "%d-%b-%Y")),
            ("%d/%m/%Y", ("%d/%m/%Y", "%d-%b-%Y")),
        ],
    )
    def test_dates(self, text, formats):
        assert parse_reading(spec("sent", US_DATE), text) == {"formats": formats}

    def test_a_timestamp_needs_its_hour(self):
        stamp = spec("sent", DatetimeParser(formats=("%m/%d/%Y %H:%M",)))
        assert (
            parse_reading(stamp, "DD/MM/YYYY hh:mm")["formats"][0] == "%d/%m/%Y %H:%M"
        )
        with pytest.raises(ValueError, match="an hour"):
            parse_reading(stamp, "DD/MM/YYYY")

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
        assert parse_reading(spec("net", MONEY), text) == {"decimal_comma": comma}

    @pytest.mark.parametrize("text", ["1,234", "1.234", "1.234.567", "12", "1,2.3,4"])
    def test_a_number_that_does_not_say_which_mark(self, text):
        with pytest.raises(ValueError):
            parse_reading(spec("net", MONEY), text)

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

    def test_back_to_the_schema(self, tmp_path):
        result, saved = start(tmp_path, self.DATES)
        result = confirm(FIELDS, saved, {"back": None}, readings={"sent": "DD/MM/YYYY"})
        assert result.status == "success"
        again = save_plan(result, tmp_path / "2.plan.json")
        result = confirm(FIELDS, again, {}, readings={"sent": ""})
        assert [str(v) for v in result.typed_df["sent"]] == ["2026-02-10"]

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
        result = confirm(
            FIELDS, saved, {}, ["order_id", "sent"], readings={"net": "1.234,56"}
        )
        assert result.typed_df["net"].to_list() == [1239.5]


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
