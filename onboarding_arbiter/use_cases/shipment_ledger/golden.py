"""
Golden answers of the hard cases. In each file several target fields want the
same column, and only the relations between columns settle it, or show that
nothing can.

Entry point: :data:`GOLDEN_CASES`, one per file in :data:`DATA_DIR`.
"""

from pathlib import Path

from ...api import GoldenCase

#: Folder of the sample files.
DATA_DIR = Path(__file__).absolute().parent / "data"


def _case(name: str, sources: dict[str, str | None], **kwargs) -> GoldenCase:
    status = "needs_review" if kwargs.get("issue_fields") else "success"
    return GoldenCase(
        path=DATA_DIR / name,
        sources={"order_id": "Order No", **sources},
        expected_status=status,
        **kwargs,
    )


#: Golden answers of the sample files, in file order.
GOLDEN_CASES: list[GoldenCase] = [
    # "Amount" is the gross one here: Subtotal + VAT = Amount in every row.
    _case(
        "01-amount-is-gross.tsv",
        {
            "order_date": "Ordered",
            "ship_date": "Shipped",
            "delivery_date": "Delivered",
            "net_amount": "Subtotal",
            "tax_amount": "VAT",
            "gross_amount": "Amount",
        },
    ),
    # "Amount" is the net one here: Amount + GST = Payable in every row.
    _case(
        "02-amount-is-net.tsv",
        {
            "order_date": "Ordered",
            "ship_date": "Shipped",
            "delivery_date": None,
            "net_amount": "Amount",
            "tax_amount": "GST",
            "gross_amount": "Payable",
        },
    ),
    # Names say nothing, the order of the dates and the sum of the amounts do.
    _case(
        "03-only-relations.tsv",
        {
            "order_date": "Date B",
            "ship_date": "Date C",
            "delivery_date": "Date A",
            "net_amount": "Value 2",
            "tax_amount": "Value 3",
            "gross_amount": "Value 1",
        },
    ),
    # The two dates are in no consistent order: only the provider knows.
    _case(
        "04-dates-undecidable.tsv",
        {
            "delivery_date": None,
            "net_amount": "Net",
            "tax_amount": "Tax",
            "gross_amount": "Gross",
        },
        issue_fields={
            "order_date": ["Date 1", "Date 2"],
            "ship_date": ["Date 1", "Date 2"],
        },
        expected_issue_kinds=["ambiguous", "ambiguous"],
    ),
    # The third date is when the invoice is due. No delivery date exists.
    _case(
        "05-decoy-date.tsv",
        {
            "order_date": "Date",
            "ship_date": "Dispatch Date",
            "delivery_date": None,
            "net_amount": "Net Value",
            "tax_amount": "Sales Tax",
            "gross_amount": "Invoice Total",
        },
    ),
]
