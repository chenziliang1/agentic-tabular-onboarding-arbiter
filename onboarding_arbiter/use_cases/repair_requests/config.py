"""
Onboarding settings of the repair requests use case.

Entry point: :data:`ONBOARDING_CONFIG`.
"""

from ...api import FieldAgentConfig, OnboardingConfig, ValidationConfig

#: Settings of every repair requests onboarding run.
ONBOARDING_CONFIG = OnboardingConfig(
    field_agent=FieldAgentConfig(
        groups={
            "dates": ("reported_date", "due_date", "completed_date"),
            "effort": ("cost", "labor_hours"),
            "texts": ("problem_description", "work_performed"),
        }
    ),
    validation=ValidationConfig(field_orders=[("reported_date", "completed_date")]),
)
