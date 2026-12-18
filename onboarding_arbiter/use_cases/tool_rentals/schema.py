"""
Target Schema of finished tool rentals (fictional): one row per rental. It has
the size of a real job: 22 fields, eight of them required, two of those long
texts. Many fields have neighbors of the same type, in the schema and in the
files.

Entry point: :class:`RentalFields`, the Field Def Enum.
"""

import enum

from ...api import (
    BoolParser,
    DateParser,
    EnumParser,
    FieldSpec,
    FloatParser,
    IntParser,
    StrParser,
    check_field_def_enum,
)

_DATE = DateParser(formats=("%Y-%m-%d", "%m/%d/%Y", "%d-%b-%Y"))
_MONEY = FloatParser(
    allow_thousands_sep=True, currency_symbols=("$", "USD"), allow_parentheses=True
)


class RentalFields(enum.Enum):
    """
    The 22 fields of a finished rental, in result table column order.
    """

    rental_id = FieldSpec(
        field_name="rental_id",
        display_name="Rental ID",
        description="Number of the rental contract, unique per row. Not the number of the quote or of the invoice.",
        parser=StrParser(),
        required=True,
        is_nullable=False,
        is_distinct=True,
        is_identifier=True,
        candidate_columns=("rental no", "contract no"),
        keywords=("rental", "contract"),
    )
    customer_code = FieldSpec(
        field_name="customer_code",
        display_name="Customer Code",
        description="Account of the customer who rented the machine, a letter and five digits. Not the account the bill goes to, when that is another one.",
        parser=StrParser(regex=r"[A-Z]\d{5}"),
        required=True,
        is_nullable=False,
        candidate_columns=("customer no", "customer account"),
        keywords=("customer", "cust"),
    )
    store = FieldSpec(
        field_name="store",
        display_name="Store",
        description="Store that handed the machine out, such as WST-3. Not the store it was brought back to.",
        parser=StrParser(regex=r"[A-Z]{3}-\d"),
        required=False,
        candidate_columns=("pickup store",),
        keywords=("store", "branch"),
    )
    category = FieldSpec(
        field_name="category",
        display_name="Category",
        description="Kind of machine.",
        parser=EnumParser(
            values=(
                "CUTTING",
                "DRILLING",
                "LIFTING",
                "EARTHMOVING",
                "POWER",
                "CLEANING",
            ),
            value_map={
                "cut": "CUTTING",
                "saws": "CUTTING",
                "drl": "DRILLING",
                "drills": "DRILLING",
                "lft": "LIFTING",
                "lifts": "LIFTING",
                "ert": "EARTHMOVING",
                "digging": "EARTHMOVING",
                "pwr": "POWER",
                "generators and air": "POWER",
                "cln": "CLEANING",
                "washers": "CLEANING",
            },
        ),
        required=True,
        candidate_columns=("machine category",),
        keywords=("category",),
    )
    serial_no = FieldSpec(
        field_name="serial_no",
        display_name="Serial No",
        description="Serial number of the machine, given by its maker. Not the model, not the shop's own asset tag. A machine is rented many times.",
        parser=StrParser(),
        examples=("18K402771", "07K915330"),
        required=False,
        candidate_columns=("serial number",),
        keywords=("serial",),
    )
    booking_date = FieldSpec(
        field_name="booking_date",
        display_name="Booking Date",
        description="Date the customer reserved the machine. Not the date of the quote.",
        parser=_DATE,
        required=False,
        keywords=("booking", "booked"),
    )
    pickup_date = FieldSpec(
        field_name="pickup_date",
        display_name="Pickup Date",
        description="Date the machine left the store.",
        parser=_DATE,
        required=True,
        is_nullable=False,
        candidate_columns=("date out",),
        keywords=("pickup",),
    )
    due_date = FieldSpec(
        field_name="due_date",
        display_name="Due Date",
        description="Date the machine was agreed to be back. Not the date it did come back.",
        parser=_DATE,
        required=False,
        keywords=("due",),
    )
    return_date = FieldSpec(
        field_name="return_date",
        display_name="Return Date",
        description="Date the machine did come back, early, on time, or late. Not the date agreed on.",
        parser=_DATE,
        required=True,
        is_nullable=False,
        candidate_columns=("date returned",),
        keywords=("return", "returned"),
    )
    invoice_date = FieldSpec(
        field_name="invoice_date",
        display_name="Invoice Date",
        description="Date of the invoice, which is written once the machine is back.",
        parser=_DATE,
        required=False,
        keywords=("invoice", "invoiced"),
    )
    days_rented = FieldSpec(
        field_name="days_rented",
        display_name="Days Rented",
        description="Days from pickup to return, both counted, so never less than 1. Not the days agreed on.",
        parser=IntParser(),
        required=False,
        keywords=("days",),
    )
    days_late = FieldSpec(
        field_name="days_late",
        display_name="Days Late",
        description="Days the machine came back after the due date; 0 when it was on time or early.",
        parser=IntParser(),
        required=False,
        keywords=("late", "overdue"),
    )
    weight = FieldSpec(
        field_name="weight",
        display_name="Weight",
        description="Weight of the machine in kilograms.",
        parser=FloatParser(
            allow_thousands_sep=True, units={"kg": 1, "t": 1000, "lb": 0.45359237}
        ),
        required=False,
        keywords=("weight",),
        examples=("38.5 kg", "85 lb"),
        counter_examples={"900 kg max": "what a machine can carry"},
    )
    daily_rate = FieldSpec(
        field_name="daily_rate",
        display_name="Daily Rate",
        description="Price for one day of this machine in USD, before tax.",
        parser=_MONEY,
        required=False,
        keywords=("rate",),
    )
    deposit = FieldSpec(
        field_name="deposit",
        display_name="Deposit",
        description="Money held as security in USD, which the customer gets back. Not part of the total.",
        parser=_MONEY,
        required=False,
        keywords=("deposit",),
    )
    damage_fee = FieldSpec(
        field_name="damage_fee",
        display_name="Damage Fee",
        description="Charged for damage in USD, before tax; 0 or empty when there was none. Not what the repair cost the shop.",
        parser=_MONEY,
        required=False,
        keywords=("damage",),
    )
    tax_amount = FieldSpec(
        field_name="tax_amount",
        display_name="Tax Amount",
        description="Sales tax on the rental in USD.",
        parser=_MONEY,
        required=False,
        candidate_columns=("sales tax",),
        keywords=("tax",),
    )
    total_charge = FieldSpec(
        field_name="total_charge",
        display_name="Total Charge",
        description="All the customer has to pay for the rental in USD: rent and every fee, less the discount, plus tax. The deposit is not in it.",
        parser=_MONEY,
        required=True,
        candidate_columns=("total due",),
        keywords=("total",),
    )
    payment_method = FieldSpec(
        field_name="payment_method",
        display_name="Payment Method",
        description="How the customer pays.",
        parser=EnumParser(
            values=("CARD", "CASH", "TRANSFER", "ACCOUNT"),
            value_map={
                "credit card": "CARD",
                "cc": "CARD",
                "csh": "CASH",
                "wire": "TRANSFER",
                "bank": "TRANSFER",
                "on account": "ACCOUNT",
                "acct": "ACCOUNT",
            },
        ),
        required=False,
        keywords=("payment", "paid by"),
    )
    insured = FieldSpec(
        field_name="insured",
        display_name="Insured",
        description="Whether the customer bought the protection plan against damage and theft for this rental.",
        parser=BoolParser(),
        required=False,
        candidate_columns=("protection plan",),
        keywords=("insured", "insurance", "protection"),
    )
    condition_notes = FieldSpec(
        field_name="condition_notes",
        display_name="Condition Notes",
        description=(
            "What the yard found on the machine when it came back, in the words of "
            "the person who checked it. Not what the workshop repaired afterward, "
            "not what the customer says about the machine."
        ),
        parser=StrParser(),
        required=True,
        is_long_text=True,
        keywords=("condition", "inspection"),
        examples=(
            "Left wheel bent, grease on the handle. Motor runs, but the switch sticks. Cable and bag complete.",
        ),
        counter_examples={
            "Straightened the wheel and fitted a new switch. Back in stock.": "what the workshop did, not what the yard found",
        },
    )
    customer_statement = FieldSpec(
        field_name="customer_statement",
        display_name="Customer Statement",
        description=(
            "What the customer says about using the machine and about anything that "
            "went wrong with it, in the customer's words, at the return. Empty when "
            "the customer had nothing to say. Not a review of the shop."
        ),
        parser=StrParser(),
        required=True,
        is_long_text=True,
        keywords=("statement", "customer"),
        examples=(
            "We only mixed plaster with it. On Sunday the switch began to stick and I had to pull the plug.",
        ),
        counter_examples={
            "Friendly staff and fair prices, but the line was long.": "a review of the shop",
        },
    )


check_field_def_enum(RentalFields)
