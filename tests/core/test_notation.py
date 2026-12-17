import pytest

from onboarding_arbiter.core.candidates import (
    RankingConfig,
    build_mapping_context,
    compare_columns,
    compute_evidence,
)
from onboarding_arbiter.core.confirmation import confirm, save_plan
from onboarding_arbiter.core.field_spec import FieldSpec
from onboarding_arbiter.core.notation import header_conflict, spec_for_column
from onboarding_arbiter.core.parsers import FloatParser, IntParser, StrParser
from onboarding_arbiter.core.pipeline import fixed_plan_step, onboard
from onboarding_arbiter.core.plan_validation import validate_plan
from onboarding_arbiter.core.report import render_report
from tests.fixtures import make_fields, order_id_spec, plan_of, write_file, write_table

MONEY = FloatParser(currency_symbols=("$", "USD"))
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
            (MONEY, "Total (USD/EUR)", None),
            (MONEY, "Total", None),
            (FloatParser(currency_symbols=()), "Total (EUR)", None),
            (MONEY, "TOT (USD k)", "in 'k'"),
            (MONEY, "Total in cents", "in 'cents'"),
            (MONEY, "Total ('000)", "in '000'"),
            (MONEY, "Total (000's)", "in '000s'"),
            (MONEY, "Total K", None),
            (MONEY, "Percent of total", None),
            (FloatParser(units={"k": 1000}), "Total (k)", None),
            (IntParser(), "Qty (thousands)", "in 'thousands'"),
            (IntParser(), "Qty (dozen)", "in 'dozen'"),
            (IntParser(), "Qty 2", None),
            (WEIGHT, "Weight (lbs)", "in 'lbs'"),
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
        table = table_of(tmp_path, "Weight (lbs)", "100 kg", "3 t")
        assert header_conflict(spec_of(WEIGHT), table, "Weight (lbs)") is None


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
        "rows", [("A,1,1,1,USD", "B,1,1,1,$"), ("A,1,1,1,EUR", "B,1,1,1,Berlin")]
    )
    def test_no_foreign_currency(self, tmp_path, rows):
        result, _ = run(tmp_path, "ID,Net,Tax,WT,Cur", *rows)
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
