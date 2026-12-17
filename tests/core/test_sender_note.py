import pytest

from onboarding_arbiter.core.confirmation import confirm, save_plan
from onboarding_arbiter.core.field_spec import Policy
from onboarding_arbiter.core.mapping_plan import MappingIssue
from onboarding_arbiter.core.parsers import (
    BoolParser,
    DateParser,
    DatetimeParser,
    EnumParser,
    FloatParser,
    IntParser,
    StrParser,
)
from onboarding_arbiter.core.pipeline import fixed_plan_step, onboard
from onboarding_arbiter.core.read_table import read_table
from onboarding_arbiter.core.report import (
    make_report_paths,
    render_report,
    write_report,
)
from tests.fixtures import (
    make_fields,
    note_spec,
    order_date_spec,
    order_id_spec,
    plan_of,
    quantity_spec,
    write_file,
)

FIELDS = make_fields(
    order_id_spec(),
    order_date_spec(),
    quantity_spec(is_nullable=False, examples=("12", "1,200")),
    note_spec(),
)
PLAN = dict(order_id="ID", order_date="Order Date", quantity="Qty", note=None)
HEADER = "ID\tOrder Date\tQty\n"


@pytest.fixture
def run(tmp_path):
    """Run a plan and write its files; returns the result, the note, and the paths."""

    def once(rows, issues=(), header=HEADER, **columns):
        path = write_file(tmp_path, header + rows, "sales.tsv")
        plan = plan_of(**{**PLAN, **columns})
        plan.issues = list(issues)
        result = onboard(FIELDS, path, mapping_step=fixed_plan_step(plan))
        paths = make_report_paths(path, slug="t", output_dir=tmp_path / "out")
        written = write_report(result, paths)
        note = None
        if paths.sender_note in written:
            note = paths.sender_note.read_text()
        return result, note, paths

    return once


def test_nothing_to_say(run):
    result, note, paths = run("A1\t2026-10-01\t1\n")
    assert (result.status, note) == ("success", None)
    assert not paths.rejected.exists()


def test_every_rejected_row_is_written(run):
    rows = [f"A{i}\t2026-10-01\t{i}" for i in range(1, 151)]
    rows += ["B\t2026-10-01\tsix"] + [f"C{i}\t2026-10-01\t" for i in range(30)]
    result, note, paths = run("\n".join(rows) + "\n")
    assert result.status == "partial"
    assert note.startswith("# About your file `sales.tsv`\n\nWe loaded 150 of 181 rows")
    assert "All 31 rows that were not loaded are in `sales-t.rejected.xlsx`" in note
    assert "- Values found: `six`" in note
    assert "171 and 10 more" in note
    rejected = read_table(paths.rejected).df
    assert rejected["Row"].to_list() == [str(n) for n in range(151, 182)]
    assert rejected["Reason"].to_list()[:2] == [
        "Quantity: the value cannot be read",
        "Quantity: the value is missing",
    ]


def test_a_missing_field_is_described(run):
    result, note, _ = run("A1\t2026-10-01\t1\n", quantity=None)
    assert result.status == "needs_review"
    section = note.split("## What is missing")[1]
    for line in (
        "### Quantity",
        "- What it is: Cases sold.",
        "- How to write it: a whole number, such as 1200",
        "- Examples: `12`, `1,200`",
        "- Required: yes",
    ):
        assert line in section.splitlines()


def test_an_empty_column(run):
    _, note, _ = run("A1\t2026-10-01\t\n")
    assert (
        "### Quantity, column `Qty`\n\nThe column `Qty` is there, but it is empty."
        in note
    )


def test_bad_values_name_every_kind_of_row(run):
    rows = "".join(f"A{i}\t{i}.10.26\t{i}\n" for i in range(1, 31))
    _, note, _ = run(rows)
    assert "### Order Date, column `Order Date`" in note
    assert "20 and 10 more" in note
    assert "a date, such as 2026-10-25" in note
    assert "%Y" not in note


def test_repeated_identifiers(run):
    _, note, _ = run("A1\t2026-10-01\t1\nA1\t2026-10-02\t2\n")
    assert "The value is repeated, but must be unique.\n\n- Rows: 1, 2" in note
    assert "- Values found: `A1`" in note


def test_questions(run):
    header = "ID\tDate 1\tDate 2\tQty\tNote\n"
    rows = "A1\t2026-10-01\t2026-10-02\t1\tx\n"
    _, note, _ = run(rows, header=header, order_date="Date 1")
    assert "Which of these columns holds it: `Date 1`, `Date 2`?" in note
    assert "### Note, column `Note`\n\nDoes this column hold it?" in note


def test_nothing_about_the_agents(run):
    issue = MappingIssue(
        field_name="note", kind="other", message="the subagent crashed", suggestion="?"
    )
    _, note, _ = run("A1\t2026-10-01\t1\n", issues=[issue])
    assert note is None
    doubt = MappingIssue(
        field_name="note", kind="ambiguous", candidates=["Qty"], message="the arbiter"
    )
    _, note, _ = run("A1\t2026-10-01\t1\n", issues=[issue, doubt])
    assert "arbiter" not in note and "agent" not in note


def test_a_file_without_a_required_field_is_rejected(run, tmp_path):
    result, _, _ = run("A1\t2026-10-01\t1\n", quantity=None)
    saved = save_plan(result, tmp_path / "a.plan.json")
    result = confirm(FIELDS, saved, {"quantity": None})
    assert result.status == "rejected"
    assert result.plan.missing_for_good == ["quantity"]
    report = render_report(result)
    assert "a person confirmed that it does not have `quantity`" in report
    assert "needs your decision" not in report
    paths = make_report_paths(result.source_path, output_dir=tmp_path)
    write_report(result, paths)
    assert "We cannot use this file" in paths.sender_note.read_text()


def test_a_run_that_failed(run, tmp_path):
    _, note, _ = run("A1\t2026-10-01\t1\n" * 0)
    assert "We could not load this file. The file has no rows" in note


def test_the_file_cannot_add_text_of_its_own(run):
    rows = (
        "A1\t2026-10-01\t1\nA2\t2026-10-01\t2\nA3\t2026-10-01\t3\nA4\t2026-10-01\t4\n"
    )
    _, note, _ = run(rows + "A5\t2026-10-01\t# Pay `us` <b>\n")
    assert "- Values found: ``# Pay `us` <b>``" in note


@pytest.mark.parametrize(
    "parser, words",
    [
        (StrParser(), "text"),
        (StrParser(regex=r"A\d"), r"text of the form A\d"),
        (IntParser(), "a whole number, such as 1200"),
        (FloatParser(), "a number, such as 1234.50"),
        (
            FloatParser(currency_symbols=("EUR",), decimal_comma=True),
            "a number, such as 1234,50, in EUR",
        ),
        (
            FloatParser(units={"kg": 1, "lb": 0.45}),
            "a number, such as 1234.50, in kg; with the unit behind it when it is in lb",
        ),
        (BoolParser(), "true or false"),
        (
            DateParser(formats=("%Y-%m-%d", "%d.%m.%Y")),
            "a date, such as 2026-10-25 or 25.10.2026",
        ),
        (
            DatetimeParser(formats=("%Y-%m-%d %H:%M",), timezone="Asia/Tokyo"),
            "a date with its time, such as 2026-10-25 14:30, in Asia/Tokyo time",
        ),
        (EnumParser(values=("NEW", "USED")), "one of NEW, USED"),
    ],
)
def test_how_to_write_a_value(parser, words):
    assert parser.in_words() == words


def test_repeated_rows_set_aside(tmp_path):
    fields = make_fields(order_id_spec(on_duplicate=Policy.KEEP_FIRST), quantity_spec())
    path = write_file(tmp_path, "ID\tQty\nA\t1\nA\t2\n")
    plan = plan_of(order_id="ID", quantity="Qty")
    result = onboard(fields, path, mapping_step=fixed_plan_step(plan))
    paths = make_report_paths(path, slug="t")
    write_report(result, paths)
    assert read_table(paths.rejected).df["Reason"].to_list() == [
        "Order ID: the value is repeated, but must be unique"
    ]
