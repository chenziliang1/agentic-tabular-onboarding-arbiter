"""
Target Schema of the distributor monthly sales report: one row per order, used
by the brand to compute distributor rebates.

Entry point: :class:`OrderFields`, the Field Def Enum.
"""

import enum

from ...api import (
    DateParser,
    EnumParser,
    FieldSpec,
    FloatParser,
    IntParser,
    Policy,
    StrParser,
    check_field_def_enum,
)


class OrderFields(enum.Enum):
    """
    The five fields of a distributor sales report, in result table column order.
    """

    order_id = FieldSpec(
        field_name="order_id",
        display_name="Order ID",
        description=(
            "The distributor's own sales order number, unique per row. "
            "Formats differ by distributor. Not the customer ID, not the SKU."
        ),
        parser=StrParser(),
        required=True,
        is_nullable=False,
        is_distinct=True,
        is_identifier=True,
        candidate_columns=(
            "order no",
            "order number",
            "order #",
            "so number",
            "sales order",
        ),
        keywords=("order", "invoice"),
    )
    order_date = FieldSpec(
        field_name="order_date",
        display_name="Order Date",
        description=("Date the order was placed. Not the ship or delivery date."),
        # US distributors: slash dates are month/day/year, never day/month/year.
        parser=DateParser(
            formats=("%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%d-%b-%Y", "%Y%m%d")
        ),
        required=True,
        is_nullable=False,
        candidate_columns=(
            "date",
            "order dt",
            "txn date",
            "transaction date",
            "sales date",
        ),
        keywords=("date",),
    )
    quantity = FieldSpec(
        field_name="quantity",
        display_name="Quantity",
        description="Number of cases sold on this order. A whole number.",
        parser=IntParser(allow_thousands_sep=True),
        required=True,
        is_nullable=False,
        candidate_columns=("qty", "units", "qty sold", "cases"),
        keywords=("qty", "quantity", "units"),
    )
    amount = FieldSpec(
        field_name="amount",
        display_name="Amount",
        description=(
            "Order total in USD after discount, excluding tax. Roughly quantity "
            "times unit price. Not the unit price, not the tax-inclusive total."
        ),
        parser=FloatParser(allow_thousands_sep=True, currency_symbols=("$", "USD")),
        required=True,
        is_nullable=False,
        candidate_columns=(
            "total",
            "net amount",
            "sales amount",
            "order total",
            "line total",
        ),
        keywords=("amount", "total"),
        # Rebates are computed from this field, so a mapping needs more confidence.
        review_threshold=0.85,
    )
    status = FieldSpec(
        field_name="status",
        display_name="Status",
        description="Order status. Only COMPLETED orders earn rebate.",
        parser=EnumParser(
            values=("COMPLETED", "CANCELLED", "RETURNED"),
            value_map={
                "done": "COMPLETED",
                "closed": "COMPLETED",
                "void": "CANCELLED",
            },
            keyword_map={
                "shipped": "COMPLETED",
                "delivered": "COMPLETED",
                "complete": "COMPLETED",
                "完成": "COMPLETED",
                "cancelled": "CANCELLED",
                "canceled": "CANCELLED",
                "cancel": "CANCELLED",
                "取消": "CANCELLED",
                "returned": "RETURNED",
                "return": "RETURNED",
                "refund": "RETURNED",
                "refunded": "RETURNED",
                "退货": "RETURNED",
            },
        ),
        required=False,
        is_nullable=True,
        candidate_columns=("order status", "state"),
        keywords=("status",),
        # Unrecognized statuses are set to null and reviewed by the rebate team.
        on_parse_error=Policy.SET_NULL,
    )


check_field_def_enum(OrderFields)
