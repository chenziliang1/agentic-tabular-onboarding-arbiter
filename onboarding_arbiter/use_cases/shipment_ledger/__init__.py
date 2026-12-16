"""
A shipment ledger (fictional), the hard use case: fields that compete for the
same columns.
"""

from .config import ONBOARDING_CONFIG
from .golden import DATA_DIR, GOLDEN_CASES
from .schema import ShipmentFields

__all__ = ["DATA_DIR", "GOLDEN_CASES", "ONBOARDING_CONFIG", "ShipmentFields"]
