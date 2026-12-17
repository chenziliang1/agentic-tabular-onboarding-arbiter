"""
Golden answers of the repair request files. The structured fields are mostly
easy; the two long texts have to be found among up to four others by reading
them.

Entry point: :data:`GOLDEN_CASES`, one per file in :data:`DATA_DIR`.
"""

from pathlib import Path

from ...api import GoldenCase

#: Folder of the sample files; :mod:`.make_data` writes them.
DATA_DIR = Path(__file__).absolute().parent / "data"


def _case(name: str, sources: dict[str, str | None], **kwargs) -> GoldenCase:
    status = "needs_review" if kwargs.get("issue_fields") else "success"
    return GoldenCase(
        path=DATA_DIR / name, sources=sources, expected_status=status, **kwargs
    )


#: Golden answers of the sample files, in file order.
GOLDEN_CASES: list[GoldenCase] = [
    # The names say it all.
    _case(
        "01-clear-names.tsv",
        {
            "request_id": "Ticket No",
            "building": "Building",
            "reported_date": "Date Reported",
            "due_date": "Due Date",
            "completed_date": "Date Completed",
            "priority": "Priority",
            "cost": "Total Cost",
            "labor_hours": "Labor Hours",
            "problem_description": "Problem Description",
            "work_performed": "Work Performed",
        },
    ),
    # Text 1 to Text 5: only reading them tells which is which.
    _case(
        "02-vague-names.tsv",
        {
            "request_id": "Ref",
            "building": "Site",
            "reported_date": "Opened",
            "due_date": None,
            "completed_date": "Closed",
            "priority": "Level",
            "cost": "Sum",
            "labor_hours": None,
            "problem_description": "Text 4",
            "work_performed": "Text 2",
        },
    ),
    # Description, Problem Type and Resolution are short codes; the texts are
    # in Notes and Remarks.
    _case(
        "03-misleading-names.tsv",
        {
            "request_id": "Request No",
            "building": "Building Code",
            "reported_date": "Reported",
            "due_date": None,
            "completed_date": "Finished",
            "priority": "Urgency",
            "cost": "Cost",
            "labor_hours": None,
            "problem_description": "Notes",
            "work_performed": "Remarks",
        },
    ),
    # Both texts are there, but in every second row they have changed places.
    _case(
        "04-mixed-up-texts.tsv",
        {
            "request_id": "Request ID",
            "building": "Building",
            "reported_date": "Reported Date",
            "due_date": None,
            "completed_date": "Completed Date",
            "priority": "Priority",
            "cost": "Repair Cost",
            "labor_hours": None,
        },
        issue_fields={
            "problem_description": ["Entry A", "Entry B"],
            "work_performed": ["Entry A", "Entry B"],
        },
        expected_issue_kinds=["ambiguous", "ambiguous"],
    ),
    # Nobody wrote down what was done; a tenant's opinion is not a substitute.
    _case(
        "05-no-work-text.tsv",
        {
            "request_id": "Ticket Number",
            "building": "Building",
            "reported_date": "Date Reported",
            "due_date": None,
            "completed_date": "Date Completed",
            "priority": "Priority",
            "cost": "Cost",
            "labor_hours": None,
            "problem_description": "What is wrong?",
        },
        issue_fields={"work_performed": []},
        expected_issue_kinds=["no_candidate"],
    ),
    # Two in five values of Done are a week, not a date: a partial candidate.
    _case(
        "06-partly-dates.tsv",
        {
            "request_id": "Ticket No",
            "building": "Site",
            "reported_date": "Logged",
            "due_date": None,
            "priority": "Priority",
            "cost": "Cost",
            "labor_hours": None,
            "problem_description": "Issue",
            "work_performed": "Report",
        },
        issue_fields={"completed_date": ["Done"]},
        issue_kinds={"completed_date": "bad_values"},
        expected_issue_kinds=["bad_values"],
    ),
    # 49 columns, with six dates, three amounts and six long texts.
    _case(
        "07-wide.tsv",
        {
            "request_id": "Case",
            "building": "Object",
            "reported_date": "Logged",
            "due_date": "Promised",
            "completed_date": "Finished",
            "priority": "Class",
            "cost": "Amt 3",
            "labor_hours": "Time on Site",
            "problem_description": "Caller Statement",
            "work_performed": "Visit Report",
        },
    ),
]
