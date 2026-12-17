"""
Golden answers of the tool rental files. :mod:`.make_data` knows what every
column holds, and tests compare the two.

Entry point: :data:`GOLDEN_CASES`, one per file in :data:`DATA_DIR`.
"""

from pathlib import Path

from ...api import GoldenCase, iter_field_specs
from .schema import RentalFields

#: Folder of the sample files; :mod:`.make_data` writes them.
DATA_DIR = Path(__file__).absolute().parent / "data"

FIELD_NAMES = [spec.field_name for spec in iter_field_specs(RentalFields)]


def _case(path: Path, columns: str, **kwargs) -> GoldenCase:
    """
    :param columns: one column per field, in schema order, separated by "|";
        "-" for a field without one, "?" for a field in ``issue_fields``.
    """
    named = dict(zip(FIELD_NAMES, map(str.strip, columns.split("|")), strict=True))
    return GoldenCase(
        path=path,
        sources={
            name: None if column == "-" else column
            for name, column in named.items()
            if column != "?"
        },
        **{"expected_status": "success", **kwargs},
    )


def golden_cases(folder: Path = DATA_DIR) -> list[GoldenCase]:
    """
    The golden cases of the files in a folder, in file order.
    """
    return [
        # 60 columns from Excel, and the names say it all.
        _case(
            folder / "01-clear-names.xlsx",
            "Rental No | Customer No | Pickup Store | Machine Category | Serial Number"
            "| Booking Date | Pickup Date | Due Date | Return Date | Invoice Date"
            "| Days Rented | Days Late | Weight (kg) | Daily Rate | Deposit | Damage Fee"
            "| Sales Tax | Total Due | Payment Method | Protection Plan"
            "| Condition Notes | Customer Statement",
        ),
        # Twelve rows have no day of pickup.
        _case(
            folder / "02-abbreviations.tsv",
            "RNT NO | CUST | ST OUT | CAT | SER | DT BKD | DT OUT | DT DUE | DT IN | DT INV"
            "| DYS OUT | DYS LT | WT | RT DAY | DEP | DMG | TX | TOT | PAY | INS"
            "| YD CHK | CUST STMT",
            expected_status="partial",
            expected_quarantine=12,
            expected_warnings=1,
        ),
        # Span 2 is Out to In, Sum 3 is Sum 2 and Levy, and the texts must be read.
        _case(
            folder / "03-vague-names.csv",
            "Ref 2 | Renter | From | Group | Maker No | Reserved | Out | Planned | In | Billed"
            "| Span 2 | Over | Mass | Per Day | Held | Breakage | Levy | Sum 3"
            "| Settled By | Cover | Text 5 | Text 2",
        ),
        # 80 columns. Names that fit a field exactly hold something else: what the
        # other columns say shows that Return Date is the day agreed on, and that
        # Due Date is when the invoice is to be paid. Code has doubts about four
        # right columns: Days is named as much like days_rented as Days Out, and
        # the columns Category, Weight, and Deposit hold no such values.
        _case(
            folder / "04-misleading-names.tsv",
            "Document | Renter Account | Handed Out By | Line | Maker Number"
            "| Reserved On | Left Store | Return Date | Checked In | Invoice Date"
            "| Days Out | Days Late | Machine kg | Day Price | Security Held"
            "| Charged for Breakage | Added Tax | Amount Payable | Settled With"
            "| Plan Bought | Yard Sheet | Said at Return",
            expected_status="needs_review",
            issue_kinds={
                "category": "bad_values",
                "days_rented": "ambiguous",
                "weight": "bad_values",
                "deposit": "bad_values",
            },
            expected_issue_kinds=["ambiguous", *["bad_values"] * 3],
        ),
        # Nobody wrote down what the customer said, and a review of the shop is no
        # substitute. A third of the totals are words.
        _case(
            folder / "05-missing-and-bad.tsv",
            "Contract No | Customer No | Store | Category | Serial No | Booked | Date Out"
            "| Date Due | Date Returned | Date Invoiced | - | Days Late | Machine Weight"
            "| Daily Rate | Deposit | Damage Charge | - | ? | Paid By | -"
            "| Inspection Notes | ?",
            expected_status="needs_review",
            issue_fields={"total_charge": ["Total Charge"], "customer_statement": []},
            issue_kinds={"total_charge": "bad_values"},
            expected_issue_kinds=["bad_values", "no_candidate"],
        ),
        # One of Back 1 and Back 2 is the day agreed on, and nothing says which.
        _case(
            folder / "06-undecidable-dates.tsv",
            "Contract No | Customer No | Pickup Store | Category | Serial No | Date Booked"
            "| Date Out | ? | ? | - | - | - | Weight | - | Deposit | Damage Fee"
            "| Sales Tax | Total Charge | Payment Method | Protection Plan"
            "| Yard Check | Customer Statement",
            expected_status="needs_review",
            issue_fields={
                "due_date": ["Back 1", "Back 2"],
                "return_date": ["Back 1", "Back 2"],
            },
            expected_issue_kinds=["ambiguous", "ambiguous"],
        ),
    ]


#: Golden answers of the sample files, in file order.
GOLDEN_CASES: list[GoldenCase] = golden_cases()
