"""
Target Schema of a shipment ledger (fictional). The fields come in groups that
want the same columns: three dates, and three amounts. Looking at one field at
a time is often not enough here; looking at all of them usually is.

Entry point: :class:`ShipmentFields`, the Field Def Enum.
"""

import enum

from ...api import DateParser, FieldSpec, FloatParser, StrParser, check_field_def_enum

_DATE = DateParser(formats=("%Y-%m-%d", "%m/%d/%Y"))
_MONEY = FloatParser(allow_thousands_sep=True, currency_symbols=("$", "USD"))


class ShipmentFields(enum.Enum):
    """
    The seven fields of a shipment ledger, in result table column order.
    """

    order_id = FieldSpec(
        field_name="order_id",
        display_name="Order ID",
        description="The seller's order number, unique per row.",
        parser=StrParser(),
        required=True,
        is_nullable=False,
        is_distinct=True,
        is_identifier=True,
        candidate_columns=("order no", "order number"),
        keywords=("order",),
    )
    order_date = FieldSpec(
        field_name="order_date",
        display_name="Order Date",
        description="Date the customer placed the order. Not the ship date, not the delivery date.",
        parser=_DATE,
        required=True,
        is_nullable=False,
        keywords=("date",),
    )
    ship_date = FieldSpec(
        field_name="ship_date",
        display_name="Ship Date",
        description="Date the goods left the warehouse. Not the date they arrived.",
        parser=_DATE,
        required=True,
        is_nullable=False,
        keywords=("date",),
    )
    delivery_date = FieldSpec(
        field_name="delivery_date",
        display_name="Delivery Date",
        description="Date the goods arrived at the customer. Many ledgers do not record it.",
        parser=_DATE,
        required=False,
        keywords=("date",),
    )
    net_amount = FieldSpec(
        field_name="net_amount",
        display_name="Net Amount",
        description="Order value before tax.",
        parser=_MONEY,
        required=True,
        is_nullable=False,
        keywords=("amount",),
    )
    tax_amount = FieldSpec(
        field_name="tax_amount",
        display_name="Tax Amount",
        description="Tax charged on the order, as money. Not a tax rate.",
        parser=_MONEY,
        required=False,
        keywords=("tax",),
    )
    gross_amount = FieldSpec(
        field_name="gross_amount",
        display_name="Gross Amount",
        description="Order value including tax: what the customer pays.",
        parser=_MONEY,
        required=True,
        is_nullable=False,
        keywords=("amount",),
    )


check_field_def_enum(ShipmentFields)
