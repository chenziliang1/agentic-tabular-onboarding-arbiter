"""
Target Schema of repair requests in rented buildings (fictional): one row per
request. Eight fields are required: six structured ones, and two long texts
that only their content tells apart from the other texts in a file.

Entry point: :class:`RepairFields`, the Field Def Enum.
"""

import enum

from ...api import (
    DateParser,
    EnumParser,
    FieldSpec,
    FloatParser,
    StrParser,
    check_field_def_enum,
)

_DATE = DateParser(formats=("%Y-%m-%d", "%m/%d/%Y", "%d-%b-%Y"))


class RepairFields(enum.Enum):
    """
    The ten fields of a repair request, in result table column order.
    """

    request_id = FieldSpec(
        field_name="request_id",
        display_name="Request ID",
        description="Number of the repair request, unique per row. Not the asset tag, not the invoice number.",
        parser=StrParser(),
        required=True,
        is_nullable=False,
        is_distinct=True,
        is_identifier=True,
        candidate_columns=("ticket no", "ticket number", "request no"),
        keywords=("request", "ticket"),
    )
    building = FieldSpec(
        field_name="building",
        display_name="Building",
        description="Code of the building where the problem is, such as NW-04. Not the depot the technician comes from.",
        parser=StrParser(regex=r"[A-Z]{2}-\d{2}"),
        required=True,
        is_nullable=False,
        candidate_columns=("building code", "site"),
        keywords=("building", "site"),
    )
    reported_date = FieldSpec(
        field_name="reported_date",
        display_name="Reported Date",
        description="Date the problem was reported, which opened the request.",
        parser=_DATE,
        required=True,
        is_nullable=False,
        candidate_columns=("date reported",),
        keywords=("reported",),
    )
    due_date = FieldSpec(
        field_name="due_date",
        display_name="Due Date",
        description="Date by which the repair was promised. Many files do not have it.",
        parser=_DATE,
        required=False,
        keywords=("due",),
    )
    completed_date = FieldSpec(
        field_name="completed_date",
        display_name="Completed Date",
        description="Date the repair was finished. Not the date it was promised for, not the date it was invoiced.",
        parser=_DATE,
        required=True,
        candidate_columns=("date completed",),
        keywords=("completed",),
    )
    priority = FieldSpec(
        field_name="priority",
        display_name="Priority",
        description="How urgent the request is.",
        parser=EnumParser(
            values=("LOW", "NORMAL", "URGENT"),
            value_map={
                "p1": "URGENT",
                "p2": "NORMAL",
                "p3": "LOW",
                "emergency": "URGENT",
                "high": "URGENT",
                "medium": "NORMAL",
                "standard": "NORMAL",
            },
        ),
        required=True,
        candidate_columns=("urgency",),
        keywords=("priority",),
    )
    cost = FieldSpec(
        field_name="cost",
        display_name="Cost",
        description="Total cost of the repair in USD: labor plus materials.",
        parser=FloatParser(allow_thousands_sep=True, currency_symbols=("$", "USD")),
        required=True,
        candidate_columns=("total cost", "repair cost"),
        keywords=("cost",),
    )
    labor_hours = FieldSpec(
        field_name="labor_hours",
        display_name="Labor Hours",
        description="Hours the technician worked on the repair. Many files do not have it.",
        parser=FloatParser(),
        required=False,
        keywords=("hours",),
    )
    problem_description = FieldSpec(
        field_name="problem_description",
        display_name="Problem Description",
        description=(
            "What is wrong, in the words of the person who reported it, before "
            "anyone came to look. Not how to get in, not the category of the "
            "problem, not what was done about it."
        ),
        parser=StrParser(),
        required=True,
        is_long_text=True,
        keywords=("problem", "description", "issue"),
    )
    work_performed = FieldSpec(
        field_name="work_performed",
        display_name="Work Performed",
        description=(
            "What the technician found and did, in the technician's own words. "
            "Not the tenant's opinion of the visit, not scheduling remarks, not "
            "a one-word result."
        ),
        parser=StrParser(),
        required=True,
        is_long_text=True,
        keywords=("work", "repair", "resolution"),
    )


check_field_def_enum(RepairFields)
