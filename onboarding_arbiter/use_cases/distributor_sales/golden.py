"""
Golden answers of the mock files: what a correct onboarding of each file looks
like. Used as unit test expectations, with a fixed plan instead of the agent,
and as the evaluation set of the integration tests, with the real agent.

Entry point: :data:`GOLDEN_CASES`, one per file in :data:`DATA_DIR`.
"""

from pathlib import Path

from ...api import GoldenCase
from ...api import get_golden_case as _get_golden_case

#: Folder of the mock files.
DATA_DIR = Path(__file__).absolute().parent / "data"

#: Golden answers of the mock files, in file order.
GOLDEN_CASES: list[GoldenCase] = [
    GoldenCase(
        path=DATA_DIR / "01-clean.tsv",
        sources={
            "order_id": "order_id",
            "order_date": "order_date",
            "quantity": "quantity",
            "amount": "amount",
            "status": None,
        },
        expected_status="success",
    ),
    GoldenCase(
        path=DATA_DIR / "02-renamed.tsv",
        sources={
            "order_id": "Order No.",
            "order_date": "Txn Date",
            "quantity": "Qty",
            "amount": "Total ($)",
            "status": "State",
        },
        expected_status="success",
    ),
    GoldenCase(
        path=DATA_DIR / "03-dirty-values.tsv",
        sources={
            "order_id": "Order ID",
            "order_date": "Order Date",
            "quantity": "Quantity",
            "amount": "Amount",
            "status": "Status",
        },
        expected_status="partial",
        # The quantity 44.0 of row 12 is the whole number 44: the row is loaded.
        expected_quarantine=5,
        expected_warnings=3,
        expected_infos=1,
    ),
    GoldenCase(
        path=DATA_DIR / "04-ambiguous.tsv",
        sources={
            "order_id": "Ref",
            "quantity": "Units",
            "amount": "Amount",
            "status": "Status",
        },
        issue_fields={"order_date": ["Date 1", "Date 2"]},
        expected_status="needs_review",
        expected_issue_kinds=["ambiguous"],
    ),
    GoldenCase(
        path=DATA_DIR / "05-broken.tsv",
        sources={
            "order_id": "Order Number",
            "order_date": "Order Date",
            "amount": "Amount",
            "status": "Status",
        },
        issue_fields={"quantity": []},
        issue_kinds={"order_id": "duplicate_identifier"},
        expected_status="needs_review",
        expected_issue_kinds=["duplicate_identifier", "no_candidate"],
    ),
    GoldenCase(
        path=DATA_DIR / "06-large-clean.tsv",
        sources={
            "order_id": "Order ID",
            "order_date": "Order Date",
            "quantity": "Qty",
            "amount": "Total",
            "status": "Status",
        },
        expected_status="success",
    ),
    GoldenCase(
        path=DATA_DIR / "07-large-sparse-errors.tsv",
        sources={
            "order_id": "Order ID",
            "order_date": "Order Date",
            "quantity": "Quantity",
            "amount": "Amount",
            "status": "Status",
        },
        expected_status="partial",
        expected_quarantine=4,
        expected_warnings=3,
        expected_infos=1,
    ),
    GoldenCase(
        path=DATA_DIR / "08-large-threshold-edge.tsv",
        sources={
            "order_id": "Order ID",
            "quantity": "Quantity",
            "amount": "Amount",
            "status": "Status",
        },
        issue_fields={"order_date": ["Order Date"]},
        issue_kinds={"order_date": "bad_values"},
        expected_status="needs_review",
        expected_issue_kinds=["bad_values"],
    ),
]


def get_golden_case(filename: str) -> GoldenCase:
    """
    The golden case of one mock file.

    :raises KeyError: if there is no such mock file.
    """
    return _get_golden_case(GOLDEN_CASES, filename)
