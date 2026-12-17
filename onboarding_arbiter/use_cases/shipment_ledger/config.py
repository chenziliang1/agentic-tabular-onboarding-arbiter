"""
Onboarding settings of the shipment ledger use case.

Entry point: :data:`ONBOARDING_CONFIG`.
"""

from ...api import FieldSizes, FieldSum, OnboardingConfig, ValidationConfig

#: Settings of every shipment ledger onboarding run.
ONBOARDING_CONFIG = OnboardingConfig(
    validation=ValidationConfig(
        field_orders=[("order_date", "ship_date", "delivery_date")],
        field_sums=[FieldSum(parts=("net_amount", "tax_amount"), total="gross_amount")],
        field_sizes=[
            FieldSizes(smallest_first=("tax_amount", "net_amount", "gross_amount"))
        ],
    ),
)
