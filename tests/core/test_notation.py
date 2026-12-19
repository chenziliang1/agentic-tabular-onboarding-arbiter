import typing as T

import polars as pl
import pytest

from onboarding_arbiter.core.candidates import (
    RankingConfig,
    build_mapping_context,
    compare_columns,
    compute_evidence,
)
from onboarding_arbiter.core.confirmation import confirm, save_plan
from onboarding_arbiter.core.field_spec import FieldSpec
from onboarding_arbiter.core.notation import (
    find_second_readings,
    header_conflict,
    spec_for_column,
)
from onboarding_arbiter.core.parsers import (
    DateParser,
    DatetimeParser,
    FloatParser,
    IntParser,
    StrParser,
)
from onboarding_arbiter.core.pipeline import fixed_plan_step, onboard
from onboarding_arbiter.core.plan_validation import validate_plan
from onboarding_arbiter.core.read_table import read_table
from onboarding_arbiter.core.report import render_report
from tests.fixtures import make_fields, order_id_spec, plan_of, write_file, write_table

MONEY = FloatParser(currency_symbols=("$", "USD"))
YUAN = FloatParser(currency_symbols=("¥", "元"))
THOUSANDS = FloatParser(currency_symbols=("$", "USD"), units={"K": 1000, "M": 1000000})
HOURS = FloatParser(currency_symbols=(), units={"h": 1, "min": 1 / 60})
AREA = FloatParser(currency_symbols=(), units={"sqm": 1, "sq ft": 0.0929})
WEIGHT = FloatParser(units={"kg": 1, "t": 1000, "lb": 0.45359237})


def spec_of(parser, name="amount") -> FieldSpec:
    return FieldSpec(
        field_name=name,
        display_name=name.title(),
        description="A number.",
        parser=parser,
        required=True,
    )


def table_of(tmp_path, header, *values):
    return write_table(
        tmp_path, "\n".join([f"{header}\tX", *(f"{v}\tx" for v in values)])
    )


class TestUnitOfTheHeader:
    @pytest.mark.parametrize(
        "header, unit",
        [
            ("WT (LB)", "lb"),
            ("weight_lb", "lb"),
            ("Weight [t]", "t"),
            ("Weight (kg)", "kg"),
            ("Weight in lb per machine", "lb"),
            ("weight_per_machine_lb", "lb"),
            ("Weight (per machine, lb)", "lb"),
            ("Weight (lbs)", "lb"),
            ("LBS", "lb"),
            ("Pounds", "lb"),
            ("Weight lbs net", "lb"),
            ("Weight (kgs)", "kg"),
            ("weight_kilograms", "kg"),
            ("Weight (net, t)", "t"),
            ("Weight in t", "t"),
            ("Weight（t）", "t"),
            ("Weight (吨)", "t"),
            ("重量公斤", "kg"),
            ("重量（单位：千克）", "kg"),
            ("Weight (S/M/T)", None),
            ("Weight", None),
            ("Weight t", None),  # one letter may stand for anything
            ("Weight (kg/lb)", None),
            ("Cost per lb", None),
        ],
    )
    def test_declared_units(self, tmp_path, header, unit):
        table = table_of(tmp_path, header, 100)
        spec = spec_for_column(spec_of(WEIGHT), table, header)
        assert spec.parser.default_unit == unit

    def test_a_unit_in_the_cell_wins(self, tmp_path):
        table = table_of(tmp_path, "WT (LB)", 100)
        parser = spec_for_column(spec_of(WEIGHT), table, "WT (LB)").parser
        assert parser.parse("100").value == pytest.approx(45.359237)
        assert parser.parse("100 kg").value == 100
        assert "without one it counts as lb" in parser.describe()

    def test_the_default_must_be_a_unit(self):
        with pytest.raises(ValueError, match="not one of the units"):
            FloatParser(units={"kg": 1}, default_unit="lb")

    def test_what_agents_see(self, tmp_path):
        table = write_table(tmp_path, "A (kg)\tB (lb)\n1\t2\n3\t3\n")
        spec = spec_of(WEIGHT)
        evidence = compute_evidence(spec, table, "B (lb)", 0.8)
        assert evidence.parsed_examples[0].parsed == "0.90718474"
        comparison = compare_columns(spec, table, "A (kg)", "B (lb)")
        assert comparison.counts["a_greater_than_b"] == 2


class TestConflict:
    @pytest.mark.parametrize(
        "parser, header, conflict",
        [
            (MONEY, "Total (EUR)", "in EUR"),
            (MONEY, "total_eur", "in EUR"),
            (MONEY, "Total €", "in EUR"),
            (MONEY, "Total C$", "in CAD"),
            (MONEY, "Total (pounds)", "in GBP"),
            (MONEY, "Total (USD)", None),
            (MONEY, "Total US$", None),
            (MONEY, "Total (USD/EUR)", "in EUR or USD"),  # which one is unclear
            (MONEY, "Total", None),
            (FloatParser(currency_symbols=()), "Total (EUR)", None),
            (MONEY, "TOT (USD k)", "in 'k'"),
            (MONEY, "Total in cents", "in 'cents'"),
            (MONEY, "Total ('000)", "in '000'"),
            (MONEY, "Total (000's)", "in '000'"),
            (MONEY, "Total K", None),
            (MONEY, "Percent of total", None),
            (FloatParser(units={"k": 1000}), "Total (k)", None),
            (IntParser(), "Qty (thousands)", "in 'thousands'"),
            (IntParser(), "Qty (dozen)", "in 'dozen'"),
            (IntParser(), "Qty 2", None),
            (MONEY, "Net ($CAD)", "in CAD"),
            (MONEY, "Total (CAD $)", "in CAD"),
            (MONEY, "Amount $ AUD", "in AUD"),
            (MONEY, "Total (MX$)", "in MXN"),
            (MONEY, "Total (NT$)", "in TWD"),
            (MONEY, "Total (Canadian dollars)", "in CAD"),
            (MONEY, "Total (US dollars)", None),
            (MONEY, "price_per_day_eur", "in EUR"),
            (MONEY, "Rate (per day, EUR)", "in EUR"),
            (MONEY, "Cost $K", "in 'k'"),
            (MONEY, "Cost (USDk)", "in 'k'"),
            (MONEY, "Total KUSD", "in 'k'"),
            (MONEY, "Amount in K USD", "in 'k'"),
            (MONEY, "Total USD mn", "in 'mn'"),
            (MONEY, "Amount (thsd. USD)", "in 'thsd'"),
            (MONEY, "Amount (x1000)", "in '000'"),
            (MONEY, "Amount (in 1,000)", "in '1000'"),
            (MONEY, "Revenue (M)", "in 'm'"),
            (MONEY, "金额(千元)", "in CNY, and in '千'"),
            (MONEY, "金额（千）", "in '千'"),
            (MONEY, "金额(分)", "in '分'"),
            (MONEY, "金额(欧元)", "in EUR"),
            (MONEY, "金额(万美元)", "in '万'"),
            (MONEY, "金额(美元)", None),
            (MONEY, "公元日期", None),
            (YUAN, "金额(千元)", "in '千'"),
            (YUAN, "金额万元", "in '万'"),
            (YUAN, "Total (¥)", None),
            (YUAN, "Total (CNY)", None),
            (YUAN, "Total (JPY)", "in JPY"),
            (FloatParser(currency_symbols=("CNY", "RMB")), "金额(¥)", None),
            (FloatParser(currency_symbols=("CAD",)), "Total ($)", None),
            (FloatParser(currency_symbols=("CAD", "$")), "Total (USD)", "in USD"),
            # Brackets that say something else.
            (MONEY, "Total Cost (T&M)", None),
            (MONEY, "Cost $ (M&A)", None),
            (MONEY, "Cost (GL 6000)", None),
            (MONEY, "Total (2000)", None),
            (MONEY, "Price ($/m)", None),
            (IntParser(), "Qty (Plant 1000)", None),
            (IntParser(), "Qty (S/M/L)", None),
            (FloatParser(), "Labor Hours (M-F)", None),
            (FloatParser(), "Length (mm)", None),
            (IntParser(), "Distance (m)", None),
            (FloatParser(), "Temp (K)", None),
            (FloatParser(), "Weight (pounds)", None),
            (FloatParser(), "Hours (CAD)", None),
            # Periods and units of another kind than the field's.
            (THOUSANDS, "Revenue This Year", None),
            (THOUSANDS, "Sales last month", None),
            (THOUSANDS, "Sales (Year to Date)", None),
            (THOUSANDS, "Spend last 12 months", None),
            (THOUSANDS, "Revenue $K", None),
            (THOUSANDS, "Revenue (thousands)", None),
            (THOUSANDS, "Revenue (bn)", "in 'bn'"),
            (HOURS, "Labor Hours", None),
            (HOURS, "Hours this week", None),
            (HOURS, "Duration (hrs)", None),
            (HOURS, "Min Duration", None),
            (HOURS, "duration_days", "in 'days'"),
            (HOURS, "Duration (day)", "in 'day'"),
            (AREA, "Area (sq ft)", None),
            (AREA, "area_sq_ft", None),
            (AREA, "Area (ha)", "in 'ha'"),
            (WEIGHT, "Weight (000 lb)", "in '000'"),
            (WEIGHT, "Weight (lbs)", None),
            (WEIGHT, "Weight ounces", "in 'ounces'"),
            (WEIGHT, "Weight (kg/lb)", "in kg or lb"),
            (WEIGHT, "Weight (kg)", None),
            (MONEY, "Cost per pound", None),
            (StrParser(), "Total (EUR)", None),
        ],
    )
    def test_headers(self, tmp_path, parser, header, conflict):
        table = table_of(tmp_path, header, 100, 200)
        assert header_conflict(spec_of(parser), table, header) == conflict

    def test_cells_that_say_their_unit(self, tmp_path):
        table = table_of(tmp_path, "Weight (oz)", "100 kg", "3 t")
        assert header_conflict(spec_of(WEIGHT), table, "Weight (oz)") is None

    @pytest.mark.parametrize(
        "parser, header, unit",
        [
            (THOUSANDS, "Revenue ($K)", "K"),
            (THOUSANDS, "Revenue USD mn", "M"),
            (HOURS, "Minutes", "min"),
            (AREA, "Area sq ft", "sq ft"),
            (FloatParser(units={"m": 1, "km": 1000}), "Distance (m)", "m"),
        ],
    )
    def test_applied_instead(self, tmp_path, parser, header, unit):
        table = table_of(tmp_path, header, 100)
        assert (
            spec_for_column(spec_of(parser), table, header).parser.default_unit == unit
        )


class TestPercent:
    PARSER = FloatParser(allow_percent=True)

    @pytest.mark.parametrize("header", ["Discount (%)", "Tax rate percent"])
    def test_the_header_gives_the_sign(self, tmp_path, header):
        table = table_of(tmp_path, header, "12.5", "8", "5%", "0.5")
        parser = spec_for_column(spec_of(self.PARSER), table, header).parser
        values = [parser.parse(raw).value for raw in ("12.5", "8", "5%", "0.5")]
        assert values == pytest.approx([0.125, 0.08, 0.05, 0.005])
        assert header_conflict(spec_of(self.PARSER), table, header) is None
        assert parser.in_words() == "a percentage, such as 12.5"

    def test_shares_or_percentages(self, tmp_path):
        """0.5 is half a percent here, or half of everything."""
        table = table_of(tmp_path, "Discount (%)", "0.5", "1")
        assert header_conflict(spec_of(self.PARSER), table, "Discount (%)") == "in '%'"

    def test_signs_in_the_cells(self, tmp_path):
        table = table_of(tmp_path, "Discount (%)", "12.5%", "8%")
        assert header_conflict(spec_of(self.PARSER), table, "Discount (%)") is None


FIELDS = make_fields(
    order_id_spec(),
    spec_of(MONEY, "net"),
    spec_of(MONEY, "tax"),
    spec_of(WEIGHT, "weight"),
)
PLAN = dict(order_id="ID", net="Net", tax="Tax", weight="WT")


def run(tmp_path, header, *rows, **columns):
    text = "\n".join([header, *rows]) + "\n"
    path = write_file(tmp_path, text.replace(",", "\t"), "orders.tsv")
    result = onboard(
        FIELDS, path, mapping_step=fixed_plan_step(plan_of(**PLAN | columns))
    )
    return result, save_plan(result, tmp_path / "orders.plan.json")


class TestWholeRun:
    def test_a_declared_unit_is_applied_and_reported(self, tmp_path):
        result, _ = run(
            tmp_path, "ID,Net,Tax,WT (LB)", "A,1,1,100", "B,1,1,5 kg", weight="WT (LB)"
        )
        assert result.status == "success"
        assert result.typed_df["weight"].to_list() == [pytest.approx(45.359237), 5]
        (finding,) = result.findings
        assert (finding.severity, finding.row_nos) == ("info", [1])
        assert "read in lb, as the header says" in render_report(result)

    def test_another_currency_is_asked_about(self, tmp_path):
        result, path = run(tmp_path, "ID,Net (EUR),Tax,WT", "A,1,1,1", net="Net (EUR)")
        assert [(i.field_name, i.kind) for i in result.plan.issues] == [
            ("net", "unclear_values")
        ]
        assert "The columns in question" in render_report(result)
        result = confirm(FIELDS, path, {}, ["net"])
        assert result.status == "success"
        assert [i.kind for i in result.plan.settled] == ["unclear_values"]

    def test_a_person_is_told_what_they_have_not_seen(self, tmp_path):
        """Choosing the column is no answer to a question not yet asked."""
        _, path = run(tmp_path, "ID,Net,Net (EUR),Tax,WT", "A,x,1,1,1", net="Net")
        result = confirm(FIELDS, path, {"net": "Net (EUR)"})
        assert [i.kind for i in result.plan.issues] == ["unclear_values"]

    ROWS = ("A,1,1,1,USD", "B,2,2,2,EUR", "C,2,2,2,eur")

    def test_a_currency_column(self, tmp_path):
        result, path = run(tmp_path, "ID,Net,Tax,WT,Cur", *self.ROWS)
        (issue,) = result.plan.issues
        assert (issue.field_name, issue.candidates) == (None, ["Cur", "Net", "Tax"])
        assert "says EUR in 2 of 3 rows" in issue.message
        result = confirm(FIELDS, path, {}, ["net"])
        assert result.status == "needs_review"  # what about the tax?
        path = save_plan(result, tmp_path / "2.plan.json")
        result = confirm(FIELDS, path, {}, ["tax"])
        assert result.status == "success"
        assert len(result.plan.settled) == 1

    @pytest.mark.parametrize(
        "rows",
        [
            ("A,1,1,1,USD", "B,1,1,1,$"),
            ("A,1,1,1,EUR", "B,1,1,1,Berlin"),
            ("A,1,1,1,ALL", "B,1,1,1,TOP"),
        ],
    )
    def test_no_foreign_currency(self, tmp_path, rows):
        result, _ = run(tmp_path, "ID,Net,Tax,WT,Cur", *rows)
        assert result.status == "success"

    @pytest.mark.parametrize(
        "cells", ["EUR EUR N/A", "EUR USD RON", "Euro Euro -", "EUR RSD XOF"]
    )
    def test_cells_of_a_currency_column(self, tmp_path, cells):
        rows = [f"{i},1,1,1,{cell}" for i, cell in enumerate(cells.split())]
        result, _ = run(tmp_path, "ID,Net,Tax,WT,Cur", *rows)
        assert [i.kind for i in result.plan.issues] == ["unclear_values"]

    def test_the_header_of_the_amounts_settles_it(self, tmp_path):
        """EUR is the currency of another column, which is not used."""
        result, _ = run(
            tmp_path,
            "ID,Net (USD),Tax ($),WT,Local Amount,Local Currency",
            "A,1,1,1,2,EUR",
            net="Net (USD)",
            tax="Tax ($)",
        )
        assert result.status == "success"

    def test_yuan(self, tmp_path):
        fields = make_fields(order_id_spec(), spec_of(YUAN, "net"))
        path = write_file(tmp_path, "ID\tNet\tCur\nA\t1\tCNY\n")
        plan = plan_of(order_id="ID", net="Net")
        result = onboard(fields, path, mapping_step=fixed_plan_step(plan))
        assert result.status == "success"

    def test_a_schema_that_keeps_the_currency(self, tmp_path):
        currency = FieldSpec(
            field_name="currency",
            display_name="Currency",
            description="Currency of the amounts.",
            parser=StrParser(),
            required=False,
        )
        fields = make_fields(order_id_spec(), spec_of(MONEY, "net"), currency)
        table = write_table(tmp_path, "ID\tNet\tCur\nA\t1\tEUR\n")
        context = build_mapping_context(fields, table, ranking_config=RankingConfig())
        for column, kinds in (("Cur", []), (None, ["unclear_values"])):
            plan = plan_of(order_id="ID", net="Net", currency=column)
            plan = validate_plan(fields, table, plan, context)
            assert [issue.kind for issue in plan.issues] == kinds


def date_spec(name, *formats):
    return spec_of(DateParser(formats=formats or ("%Y-%m-%d", "%m/%d/%Y")), name)


#: What a second reading says, without the way it is read now.
Found = T.NamedTuple(
    "Found",
    [
        ("column", str),
        ("raw", str),
        ("read_as", str),
        ("could_be", str),
        ("against", T.Optional[str]),
        ("other", T.Optional[str]),
    ],
)


def second_readings(tmp_path, specs, *rows):
    names = "\t".join(spec.field_name for spec in specs)
    table = write_table(tmp_path, "\n".join([names, *rows]) + "\n")
    found = find_second_readings([(s.field_name, s) for s in specs], table)
    return [Found(*reading[:6]) for reading in found]


class TestDatesWithTwoReadings:
    def test_no_day_above_12(self, tmp_path):
        (found,) = second_readings(
            tmp_path, [date_spec("sent")], "02/10/2026", "03/10/2026"
        )
        assert found == (
            "sent",
            "02/10/2026",
            "2026-02-10",
            "2026-10-02",
            None,
            "DD/MM/YYYY",
        )

    @pytest.mark.parametrize(
        "rows",
        [
            ("02/10/2026", "02/25/2026"),  # the 25th settles it
            ("2026-02-10", "2026-03-10"),
            ("02/02/2026", "03/03/2026"),  # the same date either way
        ],
    )
    def test_clear(self, tmp_path, rows):
        assert second_readings(tmp_path, [date_spec("sent")], *rows) == []

    def test_another_column_settles_it(self, tmp_path):
        specs = [date_spec("sent"), date_spec("back")]
        rows = ["02/10/2026\t02/25/2026", "02/11/2026\t03/01/2026"]
        assert second_readings(tmp_path, specs, *rows) == []

    def test_another_column_speaks_against_it(self, tmp_path):
        specs = [date_spec("sent"), date_spec("back")]
        rows = ["02/10/2026\t2026-10-03", "03/10/2026\t25/10/2026"]
        (found,) = second_readings(tmp_path, specs, *rows)
        assert (found.column, found.against) == ("sent", "25/10/2026")

    def test_both_orders_allowed(self, tmp_path):
        """The first format takes 02/10 for February, whatever the rest says."""
        spec = date_spec("sent", "%m/%d/%Y", "%d/%m/%Y")
        (found,) = second_readings(tmp_path, [spec], "02/10/2026", "25/10/2026")
        assert found.against == "25/10/2026"

    def test_a_typo_changes_nothing(self, tmp_path):
        rows = [f"01/{day}/2026" for day in range(13, 32)] + ["02/13/2026"]
        rows += ["02/10/2026", "25/10/2026"]
        assert second_readings(tmp_path, [date_spec("sent")], *rows) == []

    def test_times(self, tmp_path):
        spec = spec_of(DatetimeParser(formats=("%d.%m.%Y %H:%M",)), "sent")
        (found,) = second_readings(tmp_path, [spec], "02.10.2026 08:00")
        assert (found.read_as, found.could_be) == ("2026-10-02", "2026-02-10")


class TestNumbersWithTwoReadings:
    @pytest.mark.parametrize("parser", [MONEY, WEIGHT])
    def test_three_digits_behind_every_point(self, tmp_path, parser):
        (found,) = second_readings(tmp_path, [spec_of(parser)], "1.101", "950")
        assert found == ("amount", "1.101", "1.101", "1101", None, "1.234,56")

    def test_decimal_comma(self, tmp_path):
        parser = FloatParser(decimal_comma=True)
        (found,) = second_readings(tmp_path, [spec_of(parser)], "1,101", "2.000")
        assert (found.read_as, found.could_be) == ("1.101", "1101")

    @pytest.mark.parametrize(
        "rows",
        [
            ("1.101", "12.5"),
            ("1.101", "0.250"),
            ("1.101", "1234.567"),
            ("1.101", "1,234.567"),
            ("1,101", "2,500"),  # thousands, as usual
            ("1101", "950"),
        ],
    )
    def test_clear(self, tmp_path, rows):
        assert second_readings(tmp_path, [spec_of(MONEY)], *rows) == []

    @pytest.mark.parametrize("clear", ["$12.50", "1,200"])
    def test_another_column_settles_it(self, tmp_path, clear):
        other = spec_of(IntParser() if clear == "1,200" else MONEY, "other")
        rows = [f"1.101\t{clear}"]
        assert second_readings(tmp_path, [spec_of(MONEY), other], *rows) == []

    def test_contrary_values(self, tmp_path):
        rows = ["1.101"] * 9 + ["1.234.567", "12,50"]
        (found,) = second_readings(tmp_path, [spec_of(MONEY)], *rows)
        assert found.against == "1.234.567"

    @pytest.mark.parametrize(
        "rows",
        [
            ("12,350", "3,500", "12,5"),  # the same column
            ("12,350\t12,50", "3,500\t7,25"),  # another
            ("12,350\t1.234,56", "3,500\t99,90"),
            ("12,350\t12.50", "3,500\t12,50"),  # one each way: a person decides
        ],
    )
    def test_thousands_in_a_file_with_decimal_commas(self, tmp_path, rows):
        """1,234 is in question only when the file has decimal commas."""
        specs = [spec_of(WEIGHT), spec_of(WEIGHT, "price")][: rows[0].count("\t") + 1]
        (found, *_) = second_readings(tmp_path, specs, *rows)
        assert found[:4] == ("amount", "12,350", "12350", "12.350")
        assert found.against in ("12,5", "12,50", "1.234,56")
        assert found.other == "1.234,56"

    @pytest.mark.parametrize(
        "rows",
        [
            ("12,350", "3,500"),  # nothing speaks for a decimal comma
            ("12,350", "1,500.50"),
            ("12,350\t12.50", "3,500\t7.25"),
        ],
    )
    def test_thousands_alone(self, tmp_path, rows):
        specs = [spec_of(WEIGHT), spec_of(WEIGHT, "price")][: rows[0].count("\t") + 1]
        found = second_readings(tmp_path, specs, *rows)
        assert [f for f in found if f.column == "amount"] == []

    def test_a_typo_among_decimal_points(self, tmp_path):
        """
        One 2,5 among weights in thousands says little when the prices of the
        file have decimal points: the row is set aside, and nothing is asked.
        """
        specs = [spec_of(WEIGHT), spec_of(WEIGHT, "price")]
        rows = [f"1,{i:03d}\t{i}.50" for i in range(1, 30)] + ["2,5\t7.25"]
        assert second_readings(tmp_path, specs, *rows) == []
        # Without the prices, the typo is all there is: a person decides.
        rows = [f"1,{i:03d}\t{i}" for i in range(1, 30)] + ["2,5\t7"]
        (found,) = second_readings(tmp_path, specs, *rows)
        assert found.against == "2,5"

    def test_points_in_thousands_in_a_file_with_decimal_points(self, tmp_path):
        """The other way round: 1.250 with a decimal comma, among 12.50."""
        parser = FloatParser(decimal_comma=True)
        specs = [spec_of(parser), spec_of(parser, "price")]
        (found, *_) = second_readings(tmp_path, specs, "1.250\t12.50", "3.500\t7.25")
        assert found == ("amount", "1.250", "1250", "1.250", "12.50", "1,234.56")
        assert second_readings(tmp_path, specs, "1.250\t12,50", "3.500\t7,25") == []

    @pytest.mark.parametrize(
        "unused, n_found",
        [
            (["1'234.56", "2'500.00"], 1),  # thousands as in Switzerland
            (["1 234.56", "2 500.00"], 1),
            (["1 234,56", "2 500,00"], 0),
            (["1'234", "2'500"], 0),  # nothing either way
        ],
    )
    def test_points_among_thousands_set_apart(self, tmp_path, unused, n_found):
        """1.250 with a decimal comma, in a file that writes 1'234.56."""
        spec = spec_of(FloatParser(decimal_comma=True))
        rows = [f"{a}\t{b}" for a, b in zip(["1.250", "3.500"], unused, strict=True)]
        table = write_table(tmp_path, "\n".join(["Used\tUnused", *rows]) + "\n")
        found = find_second_readings([("Used", spec)], table, ["Unused"])
        assert len(found) == n_found
        if found:
            assert found[0][1:5] == ("1.250", "1250", "1.250", unused[0])

    def test_the_values_that_would_be_loaded(self, tmp_path):
        (found,) = second_readings(tmp_path, [spec_of(WEIGHT)], "1.101 t", "950 kg")
        assert (found.read_as, found.could_be) == ("1.101 t", "1101 t")
        parser = FloatParser(allow_parentheses=True)
        (found,) = second_readings(tmp_path, [spec_of(parser)], "(1.101)")
        assert (found.read_as, found.could_be) == ("(1.101)", "(1101)")


class TestUnusedColumnsAreEvidence:
    def find(self, tmp_path, spec, *rows):
        table = write_table(tmp_path, "\n".join(["Used\tUnused", *rows]) + "\n")
        return find_second_readings([("Used", spec)], table, ["Unused"])

    @pytest.mark.parametrize(
        "spec, used, unused, n_found",
        [
            (date_spec("sent"), "10/02/2026", "10/13/2026", 0),
            (date_spec("sent"), "10/02/2026", "13/10/2026", 1),
            (date_spec("sent"), "10/02/2026", "soon", 1),
            (spec_of(MONEY), "1.101", "18.50", 0),
            (spec_of(MONEY), "1.101", "v18.50", 1),
            (
                spec_of(MONEY),
                "1.101",
                "18.50 €",
                0,
            ),  # a currency the field does not take
            (spec_of(MONEY), "1.101", "18.5%", 0),
            (spec_of(MONEY), "1.101", "1'234.56", 0),  # thousands as in Switzerland
            (spec_of(MONEY), "1.101", "1 234.56 €", 0),
            (spec_of(MONEY), "1.101", "1 234,56 €", 1),
            # A clock time: 8.30 h is half past eight in German.
            (spec_of(MONEY), "1.101", "8.30 h", 1),
            (spec_of(MONEY), "1.101", "14.45 min", 1),
            (spec_of(MONEY), "1.101", "2.5 days", 0),
            # Hours that no clock shows: 1.5 h, 2.75 h, 1,234.5 h.
            (spec_of(MONEY), "1.101", "1.5 h", 0),
            (spec_of(MONEY), "1.101", "2.75 h", 0),
            (spec_of(MONEY), "1.101", "1,234.5 h", 0),
        ],
    )
    def test_clear_values(self, tmp_path, spec, used, unused, n_found):
        found = self.find(tmp_path, spec, f"{used}\t{unused}")
        assert len(found) == n_found

    @pytest.mark.parametrize(
        "unused, n_found",
        [
            (["12,50", "7,25", "99,90", "5,00"], 1),
            # With a currency, a percent sign or a unit that the field does not take.
            (["12,50 €", "7,25 €", "99,90 €", "5,00 €"], 1),
            (["EUR 12,50", "EUR 7,25", "EUR 99,90", "EUR 5,00"], 1),
            (["2,5%", "10,0%", "7,5%", "5%"], 1),
            (["12,5 cm", "7,25 cm", "99,9 cm", "5 cm"], 1),
            (["1.234,56 €", "7,25 €", "99,90 €", "5,00 €"], 1),
            (["12.50", "7.25", "99.90", "5.00"], 0),
            (["$12.50", "12.5%", "99.9 cm", "5 €"], 0),
            (["12 €", "7 €", "99 €", "5 €"], 0),  # nothing either way
            (["ok", "ok", "ok", "ok"], 0),
            (["Str. 12,5", "ok", "ok", "ok"], 0),  # text, not numbers
            (["4,5 stars", "3,5 stars", "4 stars", "5 stars"], 0),
            # Thousands set apart with a space, as French Excel writes them.
            (["1 234,56 €", "2 500,00 €", "12 999,90 €", "99,90 €"], 1),
            (["1 234,56", "2 500,00", "12 999,90", "3 100,00"], 1),
            (["1\u00a0234,56 €", "2\u00a0500,00 €", "12\u00a0999,90 €", "5 €"], 1),
            (
                ["1\u202f234,56\u202f€", "2\u202f500,00\u202f€", "99,90\u202f€", "5 €"],
                1,
            ),
            (["1 234 €", "2 500 €", "12 999 €", "3 100 €"], 0),  # nothing either way
            (["1'234.56", "2'500.00", "12'999.90", "99.90"], 0),
            # Hours with a decimal comma: German writes no clock time so.
            (["8,30 h", "14,45 h", "9,15 h", "7 h"], 1),
            (["2,5 h", "7,5 h", "1,25 h", "0,5 h"], 1),
            (["2,5 Std.", "7,5 Std.", "1,25 Std.", "0,5 Std."], 1),
            (["2,5 Stunden", "7,5 Stunden", "1,25 Stunden", "3 Stunden"], 1),
            (["2,5 hours", "1,5 min", "1,25 s", "3 h"], 1),
            (["8.30 h", "14.45 h", "9.15 h", "7 h"], 0),  # clock times
            (["1 23,4", "ok", "ok", "ok"], 0),  # no groups of three
        ],
    )
    def test_decimal_commas_put_thousands_in_question(self, tmp_path, unused, n_found):
        """The weights of an unused price column in decimal commas, as in 12,350 kg."""
        used = ["12,350", "3,500", "1,125", "27,800"]
        rows = [f"{a}\t{b}" for a, b in zip(used, unused, strict=True)]
        found = self.find(tmp_path, spec_of(WEIGHT), *rows)
        assert len(found) == n_found
        if found:
            # The value that speaks for a decimal comma, as the file writes it.
            assert found[0][1:5] == ("12,350", "12350", "12.350", unused[0])

    @pytest.mark.parametrize(
        "unused, n_found",
        [
            (["1.5 h", "2.25 h", "0.5 h"], 0),  # 2.25 h may be a clock time
            (["8.30 h", "14.45 h", "9.15 h"], 1),
            (["8.30 Uhr", "2.5 h", "0.5 h"], 1),  # not a unit: other text
            # Beside 8.30 h, 14.45 without a unit may be a clock time too.
            (["8.30 h", "14.45", "9.15 h"], 1),
            (["8.30 h", "14.45", "16.30"], 1),
            (["8.30 h", "14.45", "2.5"], 0),
            (["14.45", "16.30", "2.5"], 0),
        ],
    )
    def test_clock_times_speak_for_neither_mark(self, tmp_path, unused, n_found):
        """1.101 among hours, some of which may be a clock time such as 8.30 h."""
        used = ["1.101", "2.125", "3.500"]
        rows = [f"{a}\t{b}" for a, b in zip(used, unused, strict=True)]
        assert len(self.find(tmp_path, spec_of(MONEY), *rows)) == n_found

    def test_clock_times_leave_too_few_numbers(self, tmp_path):
        """Without its clock times, too many cells of the column are no numbers."""
        unused = ["abc", *(f"{hour}.30 h" for hour in range(8, 14)), "2,5", "3,5"]
        rows = [f"{i},350\t{text}" for i, text in enumerate([*unused, "4,5"], 1)]
        assert not self.find(tmp_path, spec_of(WEIGHT), *rows)
        # Without the text, the decimal commas put 1,350 in question.
        assert self.find(tmp_path, spec_of(WEIGHT), *rows[1:])

    def test_dates_that_fit_only_the_other_way(self, tmp_path):
        """Before any reading, 13/10 in an unused column speaks against 10/02."""
        rows = [f"10/0{day}/2026\t1{day}/10/2026" for day in range(3, 8)]
        (found,) = self.find(tmp_path, date_spec("sent"), *rows)
        assert found.against == "13/10/2026"


def test_number_cells_have_one_reading(tmp_path):
    rows = {"ID": ["a", "b"], "Net": [1.125, 2.375], "Text": ["1.125", "2.375"]}
    path = tmp_path / "numbers.xlsx"
    pl.DataFrame(rows).write_excel(path)
    table = read_table(path)
    assert table.number_columns == ["Net"]
    found = find_second_readings(
        [("Net", spec_of(MONEY)), ("Text", spec_of(MONEY))], table
    )
    assert [reading.column for reading in found] == ["Text"]


def test_one_question_for_all_dates(tmp_path):
    fields = make_fields(
        order_id_spec(), date_spec("sent"), date_spec("back"), spec_of(MONEY, "net")
    )
    rows = "ID\tS\tB\tN\nA\t02/10/2026\t03/10/2026\t1.50\n"
    plan = plan_of(order_id="ID", sent="S", back="B", net="N")
    path = write_file(tmp_path, rows)
    result = onboard(fields, path, mapping_step=fixed_plan_step(plan))
    (issue,) = result.plan.issues
    assert (issue.field_name, issue.kind) == (None, "unclear_values")
    assert issue.candidates == ["S", "B"]
    assert "could be 2026-10-02; nothing in the file" in issue.message
    saved = save_plan(result, tmp_path / "a.plan.json")
    result = confirm(fields, saved, {}, ["sent", "back"])
    assert result.status == "success"
    assert "can be read in two ways" in render_report(result)


class TestFoundOnASecondLook:
    """Cases of a second review, each read the wrong way at first."""

    @pytest.mark.parametrize(
        "parser, header, expected",
        [
            (WEIGHT, "Weight (MT Plant)", None),
            (WEIGHT, "Weight (Mt. Vernon)", None),
            (WEIGHT, "Weight (St Louis DC)", None),
            (WEIGHT, "Weight (Gr. 2)", None),
            (WEIGHT, "Weight (1 Ton)", None),
            (WEIGHT, "Weight (S/M/T)", None),
            (FloatParser(units={"day": 1, "week": 7}), "Days (Week 1)", None),
            (
                FloatParser(units={"h": 1, "min": 1 / 60}),
                "Duration (h/min)",
                "in h or min",
            ),
            (FloatParser(units={"h": 1, "min": 1 / 60}), "工时/天", None),
            (FloatParser(units={"l": 1, "gal": 3.785}), "Volume (m3)", "in 'm3'"),
            (
                FloatParser(units={"l": 1, "gal": 3.785}),
                "Volume (Imperial gallons)",
                "in 'imperial gallons'",
            ),
            (FloatParser(units={"sqm": 1}), "Area (sq yd)", "in 'sq yd'"),
            (MONEY, "Amount (TRY)", "in TRY"),
            (MONEY, "Amount in TRY", "in TRY"),
            (MONEY, "Try Count", None),
            (MONEY, "Amount (CDN$)", "in CAD"),
            (MONEY, "欧元金额", "in EUR"),
            (MONEY, "港币金额", "in HKD"),
        ],
    )
    def test_headers(self, tmp_path, parser, header, expected):
        table = table_of(tmp_path, header, "100", "200")
        spec = spec_of(parser)
        assert header_conflict(spec, table, table.columns[0]) == expected
        # Nothing is converted on the strength of such a header.
        unit = spec_for_column(spec, table, table.columns[0]).parser.default_unit
        assert unit is None or header.lower().startswith(unit)

    @pytest.mark.parametrize(
        "parser, header, expected, value",
        [
            (
                FloatParser(
                    currency_symbols=("$",), units={"cents": 0.01, "dollars": 1}
                ),
                "Price (USD/ct)",
                None,
                850,
            ),
            (THOUSANDS, "Rate (USD/miles)", None, 850),
            (HOURS, "Dauer (Std/Min)", "in 'std'", None),
            (
                FloatParser(units={"h": 1, "min": 1 / 60, "day": 24}),
                "Dauer (Tage/Std)",
                "in 'std'",
                None,
            ),
            (
                FloatParser(units={"Std": 1, "Min": 1 / 60}),
                "Dauer (h/min)",
                "in Std or Min",
                None,
            ),
            (
                FloatParser(units={"Min": 1, "Std": 60}),
                "Arbeitszeit (Stunden)",
                None,
                51000,
            ),
            (MONEY, "금액 (공급가 원 기준)", "in KRW", None),
            (MONEY, "정가 (원 가격)", None, 850),
        ],
    )
    def test_found_on_a_third_look(self, tmp_path, parser, header, expected, value):
        table = table_of(tmp_path, header, "850")
        spec = spec_of(parser)
        assert header_conflict(spec, table, header) == expected
        if value is not None:
            parser = spec_for_column(spec, table, header).parser
            assert parser.parse("850").value == pytest.approx(value)

    @pytest.mark.parametrize("header", ["Net ($)", "Net (USD/EUR)", "Net (Dollars)"])
    def test_a_dollar_is_not_proof_beside_another_dollar(self, tmp_path, header):
        result, _ = run(
            tmp_path,
            f"ID,{header},Tax,WT,Currency",
            "A,10.50,1,1,CAD",
            "B,20.25,1,1,EUR" if "EUR" in header else "B,20.25,1,1,CAD",
            net=header,
        )
        assert result.status == "needs_review"
        assert any("`Currency` says" in i.message for i in result.plan.issues)

    def test_each_amount_is_asked_for_in_its_own_currency(self, tmp_path):
        cad = FloatParser(currency_symbols=("C$", "CAD"))
        fields = make_fields(
            order_id_spec(), spec_of(MONEY, "net"), spec_of(cad, "fee")
        )
        path = write_file(tmp_path, "ID\tNet\tFee\tCur\nA\t1\t2\tEUR\n")
        plan = plan_of(order_id="ID", net="Net", fee="Fee")
        result = onboard(fields, path, mapping_step=fixed_plan_step(plan))
        texts = sorted(issue.sender_text for issue in result.plan.issues)
        assert len(texts) == 2
        assert "`Fee` in C$ or CAD" in texts[0] and "`Net` in $ or USD" in texts[1]

    def test_long_cells_are_no_currency(self, tmp_path):
        import time

        memo = "A customer asked us to deliver on Sunday, which we did. " * 4
        rows = "".join(f"A{i}\t{i}.50\t1\t1\t{memo}{i}\n" for i in range(3000))
        path = write_file(tmp_path, "ID\tNet\tTax\tWT\tMemo\n" + rows)
        start = time.perf_counter()
        onboard(FIELDS, path, mapping_step=fixed_plan_step(plan_of(**PLAN)))
        assert time.perf_counter() - start < 10

    @staticmethod
    def markup(tmp_path, cells, percent_format=True):
        import xlsxwriter

        path = tmp_path / "markup.xlsx"
        book = xlsxwriter.Workbook(path)
        sheet = book.add_worksheet()
        percent = book.add_format({"num_format": "0.0%"}) if percent_format else None
        sheet.write_row(0, 0, ["ID", "Markup (%)"])
        for row, cell in enumerate(cells, start=1):
            sheet.write(row, 0, f"A{row}")
            if isinstance(cell, str):
                sheet.write_string(row, 1, cell)
            else:
                sheet.write_number(row, 1, cell, percent)
        book.close()
        markup = spec_of(FloatParser(allow_percent=True), "markup")
        fields = make_fields(order_id_spec(), markup)
        plan = plan_of(order_id="ID", markup="Markup (%)")
        return onboard(fields, path, mapping_step=fixed_plan_step(plan))

    def test_percent_cells_of_excel(self, tmp_path):
        # Cells that show 12.5% hold 0.125: shares already.
        result = self.markup(tmp_path, (0.125, 0.3, 0.5))
        assert result.status == "success"
        assert result.typed_df["markup"].to_list() == [0.125, 0.3, 0.5]

    @pytest.mark.parametrize("percent_format", [True, False])
    def test_excel_cells_above_one_under_a_percent_header(
        self, tmp_path, percent_format
    ):
        """A cell may show 150% and hold 1.5, or hold 19 for 19%: code cannot see which."""
        result = self.markup(tmp_path, (0.125, 0.3, 1.5), percent_format)
        [issue] = result.plan.issues
        assert issue.kind == "unclear_values"
        assert "(cells of Excel, some above 1)" in issue.message
        assert "1900%" in issue.sender_text

    def test_excel_cells_among_text_under_a_percent_header(self, tmp_path):
        """A cell of 10% holds 0.1, the text 12.5 means 12.5%: not one reading."""
        result = self.markup(tmp_path, (0.1, 0.25, 1.5, "12.5"))
        [issue] = result.plan.issues
        assert "(cells of Excel and text)" in issue.message
        assert "same way" in issue.sender_text

    @pytest.mark.parametrize("first_row", [0, 2])
    def test_number_cells_below_blank_rows(self, tmp_path, first_row):
        import xlsxwriter

        path = tmp_path / "numbers.xlsx"
        book = xlsxwriter.Workbook(path)
        sheet = book.add_worksheet()
        sheet.write_row(first_row, 0, ["ID", "Net", "Text"])
        for row, (net, text) in enumerate([(1.125, "1.125"), (2.375, "2.375")]):
            sheet.write_row(first_row + 1 + row, 0, [f"a{row}", net, text])
        book.close()
        assert read_table(path).number_columns == ["Net"]

    def test_unused_columns_count_whatever_the_order(self, tmp_path):
        rows = "ID\tQty\tNet\tPrice\nA\t17\t314.500\t18.50\nB\t42\t1.898\t45.20\n"
        table = write_table(tmp_path, rows)
        qty = spec_of(IntParser(), "qty")
        for order in (
            [("Qty", qty), ("Net", spec_of(MONEY))],
            [("Net", spec_of(MONEY)), ("Qty", qty)],
        ):
            assert find_second_readings(order, table, ["Price"]) == []
