"""
Onboarding settings of the shipment ledger use case.

Entry point: :data:`ONBOARDING_CONFIG`.
"""

from ...api import AgentConfig, OnboardingConfig, ValidationConfig

#: Settings of every shipment ledger onboarding run.
ONBOARDING_CONFIG = OnboardingConfig(
    agent=AgentConfig(
        cross_field_notes=[
            "net_amount plus tax_amount equals gross_amount in every row.",
        ],
    ),
    validation=ValidationConfig(
        field_orders=[("order_date", "ship_date", "delivery_date")],
    ),
)
