"""
The repair requests: the files are what the generator writes, the golden answers
are true of the data, and code hands the agents what they need to find them.
"""

import re
import statistics

import pytest

from onboarding_arbiter.api import (
    build_mapping_context,
    fixed_plan_step,
    get_golden_case,
    iter_field_specs,
    onboard,
    read_table,
    render_report,
    score_case,
)
from onboarding_arbiter.use_cases.repair_requests import (
    DATA_DIR,
    GOLDEN_CASES,
    ONBOARDING_CONFIG,
    RepairFields,
    make_data,
)

SPECS = {spec.field_name: spec for spec in iter_field_specs(RepairFields)}
each_case = pytest.mark.parametrize(
    "case", GOLDEN_CASES, ids=lambda case: case.filename
)


def column(case, name):
    return read_table(case.path).df[name].to_list()


PROBLEM = {line for trouble in make_data.TROUBLES for line in trouble[2]}
PROBLEM |= set(make_data.REPORTER_LINES)
WORK = {line for trouble in make_data.TROUBLES for line in trouble[3]}
WORK |= set(make_data.TECHNICIAN_LINES)


def is_about(text, lines):
    """Whether a text is made of nothing but these sentences."""
    for line in sorted(lines, key=len, reverse=True):
        text = text.replace(line, "")
    return text.strip() == ""


def test_the_files_are_what_the_generator_writes(tmp_path):
    for path in make_data.make_files(tmp_path):
        assert path.read_bytes() == (DATA_DIR / path.name).read_bytes(), path.name


def test_every_file_and_field_has_an_answer():
    names = [case.filename for case in GOLDEN_CASES]
    assert names == sorted(path.name for path in DATA_DIR.glob("*"))
    for case in GOLDEN_CASES:
        assert {*case.sources, *case.issue_fields} == set(SPECS)


def test_eight_required_fields_two_of_them_long_texts():
    required = [spec for spec in SPECS.values() if spec.required]
    assert len(required) == 8
    assert [s.field_name for s in required if s.is_long_text] == [
        "problem_description",
        "work_performed",
    ]


@each_case
def test_the_golden_columns_hold_the_right_texts(case):
    for field, lines in (("problem_description", PROBLEM), ("work_performed", WORK)):
        source = case.sources.get(field)
        right = {
            name
            for name in read_table(case.path).columns
            if all(is_about(text, lines) for text in column(case, name))
        }
        assert right == ({source} if source else set())


def test_mixed_up_texts_are_half_right_in_either_column():
    case = get_golden_case(GOLDEN_CASES, "04-mixed-up-texts.tsv")
    for name in ("Entry A", "Entry B"):
        texts = column(case, name)
        assert sum(is_about(text, PROBLEM) for text in texts) == len(texts) / 2
        assert sum(is_about(text, WORK) for text in texts) == len(texts) / 2


def test_texts_have_the_length_people_write():
    for name in ("Caller Statement", "Visit Report"):
        words = [len(text.split()) for text in column(GOLDEN_CASES[-1], name)]
        assert min(words) >= 30
        assert 60 <= statistics.median(words) <= 150
        assert max(words) <= 220


def test_length_does_not_give_the_texts_away():
    """Where the names do not help either, some other text is the longest."""
    for name in ("02-vague-names.tsv", "03-misleading-names.tsv", "07-wide.tsv"):
        case = get_golden_case(GOLDEN_CASES, name)
        table = read_table(case.path)
        lengths = {
            c: statistics.median(map(len, table.df[c].to_list())) for c in table.columns
        }
        longest = max(lengths, key=lengths.get)
        texts = (case.sources["problem_description"], case.sources["work_performed"])
        assert longest not in texts


#: Field to what the generator knows about each request.
TRUTH = {
    "request_id": "id",
    "building": "building",
    "reported_date": "reported",
    "due_date": "due",
    "completed_date": "completed",
    "priority": "priority",
    "cost": "cost",
    "labor_hours": "hours",
}


@each_case
def test_the_golden_columns_are_the_only_true_ones(case):
    """Every column is compared with the requests the file was made from."""
    rows = make_data.FILES[case.filename].rows()
    columns = read_table(case.path).columns
    for field, key in TRUTH.items():
        parse = SPECS[field].parser.parse
        truth = [row[key] for row in rows]
        right = []
        for name in columns:
            values = [parse(value).value for value in column(case, name)]
            if field == "request_id":
                values = [re.sub(r"\D", "", value) for value in values]
            # One file writes some of its dates as a week, which does not parse.
            known = [
                (v, t) for v, t in zip(values, truth, strict=True) if v is not None
            ]
            if len(known) > len(rows) / 2 and all(v == t for v, t in known):
                right.append(name)
        source = case.sources.get(field)
        expected = case.issue_fields.get(field, [source] if source else [])
        assert right == expected, field


def test_only_one_amount_is_the_total():
    case = GOLDEN_CASES[-1]
    assert case.sources["cost"] == "Amt 3"
    amounts = [
        [SPECS["cost"].parser.parse(v).value for v in column(case, name)]
        for name in ("Amt 1", "Amt 2", "Amt 3")
    ]
    for labor, materials, total in zip(*amounts, strict=True):
        assert labor + materials == pytest.approx(total)


@each_case
def test_the_right_column_is_always_shortlisted(case):
    """Better one candidate too many than the right one missing."""
    context = build_mapping_context(RepairFields, read_table(case.path))
    for field in context.fields:
        listed = {c.column: c.compatibility for c in field.candidates}
        source = case.sources.get(field.field_name)
        if source is not None:
            assert listed[source] == "compatible"
        for name in case.issue_fields.get(field.field_name, []):
            partial = case.issue_kind(field.field_name) == "bad_values"
            assert listed[name] == ("partial" if partial else "compatible")


@each_case
def test_golden_plan_end_to_end(case):
    result = onboard(
        RepairFields,
        case.path,
        mapping_step=fixed_plan_step(case.plan()),
        onboarding_config=ONBOARDING_CONFIG,
    )
    assert result.status == case.expected_status
    kinds = sorted(issue.kind for issue in result.plan.issues)
    assert kinds == case.expected_issue_kinds
    score = score_case(RepairFields, case, result)
    assert score.correct_fields == score.fields
    assert "# " in render_report(result)
