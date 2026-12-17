"""
Onboarding settings of the tool rentals use case.

Entry point: :data:`ONBOARDING_CONFIG`.
"""

from ...api import FieldAgentConfig, FieldSizes, OnboardingConfig, ValidationConfig

#: Settings of every tool rentals onboarding run.
ONBOARDING_CONFIG = OnboardingConfig(
    field_agent=FieldAgentConfig(
        # Fields that are told apart by looking at them together.
        groups={
            "dates": (
                "booking_date",
                "pickup_date",
                "due_date",
                "return_date",
                "invoice_date",
            ),
            "counts": ("days_rented", "days_late", "weight"),
            "amounts": (
                "daily_rate",
                "deposit",
                "damage_fee",
                "tax_amount",
                "total_charge",
            ),
            "texts": ("condition_notes", "customer_statement"),
        }
    ),
    validation=ValidationConfig(
        field_orders=[
            ("booking_date", "pickup_date", "return_date", "invoice_date"),
            ("pickup_date", "due_date"),
            ("days_late", "days_rented"),
        ],
        field_sizes=[
            FieldSizes(smallest_first=("tax_amount", "total_charge")),
            FieldSizes(smallest_first=("daily_rate", "total_charge")),
            FieldSizes(smallest_first=("damage_fee", "total_charge")),
        ],
    ),
)
