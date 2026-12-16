"""
BrightLeaf Tea distributor monthly sales reports (fictional), an example use
case: its Target Schema, its onboarding settings, and the golden answers of its
sample files.
"""

from .config import ONBOARDING_CONFIG
from .golden import DATA_DIR, GOLDEN_CASES, get_golden_case
from .schema import OrderFields

__all__ = [
    "DATA_DIR",
    "GOLDEN_CASES",
    "ONBOARDING_CONFIG",
    "OrderFields",
    "get_golden_case",
]
