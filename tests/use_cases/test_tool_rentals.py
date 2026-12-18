"""
The tool rentals: the golden answers are true of the data, for small files made
here. The files of full size are made on demand.
"""

import csv
import statistics

import pytest

from onboarding_arbiter.api import (
    ColumnMapping,
    build_mapping_context,
    confirm,
    fixed_plan_step,
    get_golden_case,
    iter_field_specs,
    onboard,
    read_table,
    save_plan,
    score_case,
)
from onboarding_arbiter.use_cases.tool_rentals import (
    GOLDEN_CASES,
    ONBOARDING_CONFIG,
    RentalFields,
    golden_cases,
    make_data,
)

N_ROWS = 200
SPECS = {spec.field_name: spec for spec in iter_field_specs(RentalFields)}
NAMES = [case.filename for case in GOLDEN_CASES]
each_file = pytest.mark.parametrize("name", NAMES)

#: Field to what the generator knows about each rental.
TRUTH = {
    "rental_id": "id",
    "customer_code": "customer",
    "store": "store",
    "category": "category",
    "serial_no": "serial",
    "booking_date": "booked",
    "pickup_date": "pickup",
    "due_date": "due",
    "return_date": "back",
    "invoice_date": "invoiced",
    "days_rented": "days",
    "days_late": "late",
    "weight": "weight",
    "daily_rate": "rate",
    "deposit": "deposit",
    "damage_fee": "damage",
    "tax_amount": "tax",
    "total_charge": "total",
    "payment_method": "payment",
    "insured": "insured",
    "condition_notes": "condition",
    "customer_statement": "statement",
}


@pytest.fixture(scope="module")
def folder(tmp_path_factory):
    folder = tmp_path_factory.mktemp("rentals")
    make_data.make_files(folder, n_rows=N_ROWS)
    return folder


@pytest.fixture
def case(folder, name):
    return get_golden_case(golden_cases(folder), name)


def run(case, plan=None):
    return onboard(
        RentalFields,
        case.path,
        mapping_step=fixed_plan_step(plan or case.plan()),
        onboarding_config=ONBOARDING_CONFIG,
    )


def test_the_size_of_a_real_job():
    assert len(SPECS) == len(TRUTH) == 22
    required = [spec for spec in SPECS.values() if spec.required]
    assert len(required) == 8
    assert sum(spec.is_long_text for spec in required) == 2
    assert make_data.N_ROWS == 6000
    widths = [len(sample.columns()) for sample in make_data.FILES.values()]
    assert min(widths) == 30
    assert max(widths) == 80


def test_every_file_and_field_has_an_answer():
    assert NAMES == list(make_data.FILES)
    for case in GOLDEN_CASES:
        assert {*case.sources, *case.issue_fields} == set(SPECS)


@each_file
def test_the_golden_columns_are_the_only_true_ones(case):
    """Every column is compared with the rentals the file was made from."""
    rows = make_data.FILES[case.filename].rows(N_ROWS)
    table = read_table(case.path)
    assert table.n_rows == N_ROWS
    for field, key in TRUTH.items():
        parse = SPECS[field].parser.parse
        truth = [row[key] for row in rows]
        if field == "damage_fee":
            truth = [value or None for value in truth]
        right = []
        for name in table.columns:
            values = [parse(raw).value for raw in table.df[name].to_list()]
            if field == "rental_id":
                # Every file has its own letters in front of the number.
                values = [
                    int("0" + "".join(filter(str.isdigit, v or ""))) for v in values
                ]
            if field == "damage_fee":
                values = [value or None for value in values]
            if field == "customer_statement":
                values = [value or "" for value in values]
            # Some files have a word where a date or an amount should be.
            known = [
                (v, t) for v, t in zip(values, truth, strict=True) if v is not None
            ]
            if len(known) > N_ROWS / 10 and all(v == t for v, t in known):
                right.append(name)
        source = case.sources.get(field)
        expected = [source] if source else []
        if field in case.issue_fields and field != "due_date":
            expected = case.issue_fields[field]
        if case.filename == "06-undecidable-dates.tsv":
            expected = {"due_date": ["Back 1"], "return_date": ["Back 2"]}.get(
                field, expected
            )
        assert right == expected, field


@each_file
def test_the_golden_plan_gives_the_expected_result(case):
    result = run(case)
    assert result.status == case.expected_status
    kinds = sorted(issue.kind for issue in result.plan.issues)
    assert kinds == case.expected_issue_kinds
    on_top = {
        issue.field_name: issue.kind
        for issue in result.plan.issues
        if issue.field_name in case.sources
    }
    assert on_top.items() <= case.issue_kinds.items()
    score = score_case(RentalFields, case, result)
    assert score.correct_fields == 22
    assert score.silent_errors == []


@each_file
def test_the_right_column_is_a_candidate(case):
    context = build_mapping_context(RentalFields, read_table(case.path))
    for field in context.fields:
        listed = {candidate.column for candidate in field.candidates}
        right = {case.sources.get(field.field_name)} - {None}
        right |= set(case.issue_fields.get(field.field_name, []))
        assert right <= listed | set(field.further)
        assert right <= listed


def test_rows_without_a_pickup_date_are_set_aside(folder):
    case = get_golden_case(golden_cases(folder), "02-abbreviations.tsv")
    result = run(case)
    assert result.quarantine_df.height == 1
    assert (
        sum(i % 500 == 7 for i in range(make_data.N_ROWS)) == case.expected_quarantine
    )


def test_names_that_lie_break_a_rule(folder):
    """Who goes by the names alone is stopped."""
    case = get_golden_case(golden_cases(folder), "04-misleading-names.tsv")
    by_name = dict(booking_date="Booking Date", return_date="Return Date")
    for field, column in by_name.items():
        plan = case.plan()
        others = [m for m in plan.mappings if m.source_column != column]
        plan = plan.model_copy(update={"mappings": others})
        for mapping in plan.mappings:
            if mapping.field_name == field:
                mapping.source_column = column
        kinds = {issue.kind for issue in run(case, plan).plan.issues}
        assert "order_conflict" in kinds, field


def test_either_day_back_fits_every_rule(folder):
    """So only a person can decide, and then the file is loaded."""
    case = get_golden_case(golden_cases(folder), "06-undecidable-dates.tsv")
    path = save_plan(run(case), folder / "06.plan.json")
    for due, back in (("Back 1", "Back 2"), ("Back 2", "Back 1")):
        result = confirm(
            RentalFields,
            path,
            {"due_date": due, "return_date": back},
            onboarding_config=ONBOARDING_CONFIG,
        )
        assert result.status == "success"
        assert {issue.kind for issue in result.plan.settled} == {"ambiguous"}


@pytest.mark.parametrize("name", list(make_data.FILES))
def test_the_counts_of_days_follow_their_rules(name):
    """As the descriptions say, and as validation checks: also in the dirty files."""
    rules = ONBOARDING_CONFIG.validation.field_days
    assert [rule.days for rule in rules] == ["days_rented", "days_late"]
    for row in make_data.FILES[name].rows(N_ROWS):
        for rule in rules:
            count = rule.count(row[TRUTH[rule.start]], row[TRUTH[rule.end]])
            assert row[TRUTH[rule.days]] == count


def test_a_due_date_that_is_not_one_breaks_the_count(folder):
    """Due Date of this file is when the bill is to be paid: it keeps every order."""
    case = get_golden_case(golden_cases(folder), "04-misleading-names.tsv")
    plan = case.plan()
    plan.get_mapping("due_date").source_column = "Due Date"
    conflicts = [i for i in run(case, plan).plan.issues if i.kind == "sum_conflict"]
    [conflict] = conflicts
    assert conflict.message.startswith(
        "In correct data, days_late is the number of days from due_date to "
        "return_date (0 when that is below 0) in every row."
    )
    assert conflict.candidates == ["Due Date", "Checked In", "Days Late"]


@pytest.mark.parametrize("due, back", [("Back 1", "Back 2"), ("Back 2", "Back 1")])
def test_a_guess_between_the_two_days_back_is_asked(folder, due, back):
    """However sure the agent is: then a person's answer loads the file."""
    case = get_golden_case(golden_cases(folder), "06-undecidable-dates.tsv")
    plan = case.plan()
    plan.issues = []
    for field, column in (("due_date", due), ("return_date", back)):
        plan.mappings.append(
            ColumnMapping(
                field_name=field, source_column=column, confidence=0.9, rationale="?"
            )
        )
    result = run(case, plan)
    assert result.status == "needs_review"
    asked = [(i.field_name, i.kind) for i in result.plan.issues]
    assert asked == [("due_date", "ambiguous"), ("return_date", "ambiguous")]
    path = save_plan(result, folder / f"06-{due}.plan.json")
    result = confirm(
        RentalFields,
        path,
        {"due_date": "Back 1", "return_date": "Back 2"},
        onboarding_config=ONBOARDING_CONFIG,
    )
    assert result.status == "success"
    assert {issue.kind for issue in result.plan.settled} == {"ambiguous"}


def test_nothing_tells_the_two_days_back_apart():
    """Neither the rent nor how long after the pickup they are."""
    rows = make_data.FILES["06-undecidable-dates.tsv"].rows(3000)
    due = [(row["due"] - row["pickup"]).days for row in rows]
    back = [(row["back"] - row["pickup"]).days for row in rows]
    assert (min(due), max(due)) == (min(back), max(back)) == (0, 20)
    assert statistics.mean(due) == pytest.approx(statistics.mean(back), abs=0.5)
    rent = [row["total"] - row["tax"] - row["damage"] for row in rows]
    for days in (due, back):
        assert abs(statistics.correlation(days, rent)) < 0.06
    # In the other files the rent does tell.
    rows = make_data.FILES["01-clear-names.xlsx"].rows(3000)
    back = [(row["back"] - row["pickup"]).days for row in rows]
    assert statistics.correlation(back, [row["rent"] for row in rows]) > 0.5


def test_weights_are_those_of_the_machines():
    for row in make_data.FILES["03-vague-names.csv"].rows(N_ROWS):
        usual = make_data.MACHINES[row["category"]][0][row["machine"]]
        assert row["weight"] == pytest.approx(usual, rel=0.16)


@each_file
def test_texts_have_the_length_people_write(case):
    table = read_table(case.path)
    for field in ("condition_notes", "customer_statement"):
        source = case.sources.get(field)
        if source:
            words = [len(text.split()) for text in table.df[source].to_list() if text]
            assert min(words) >= 15
            assert 50 <= statistics.median(words) <= 150
            assert max(words) <= 250


@pytest.mark.parametrize("name", ["03-vague-names.csv", "04-misleading-names.tsv"])
def test_length_does_not_give_the_texts_away(case):
    table = read_table(case.path)
    lengths = {
        name: statistics.median(map(len, table.df[name].to_list()))
        for name in table.columns
        if name != "Terms"
    }
    longest = max(lengths, key=lengths.get)
    assert longest not in case.sources.values()


def test_the_csv_is_separated_by_semicolons(folder):
    with (folder / "03-vague-names.csv").open(newline="", encoding="utf-8") as file:
        assert len(next(csv.reader(file, delimiter=";"))) == 41


def test_the_same_code_gives_the_same_files(folder, tmp_path):
    name = "03-vague-names.csv"
    (path,) = make_data.make_files(tmp_path, N_ROWS, [name])
    assert path.read_bytes() == (folder / name).read_bytes()
    assert [p.name for p in tmp_path.iterdir()] == [name]


def test_examples_are_not_from_the_files():
    """Or the agents would be shown part of the answers."""
    made = str(make_data.MACHINES) + str(
        make_data.CUSTOMER_LINES + make_data.YARD_LINES
    )
    made += str(make_data.WORKSHOP_LINES + make_data.REVIEW_LINES)
    for field in ("condition_notes", "customer_statement"):
        spec = SPECS[field]
        for text in (*spec.examples, *spec.counter_examples):
            for sentence in text.split(". "):
                assert sentence.strip(" .") not in made
