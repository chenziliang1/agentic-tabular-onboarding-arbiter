"""
Use case: finished rentals of a tool shop (fictional), in the size of a real
job: 22 fields, files of up to 80 columns and 6000 rows. The files are made on
demand; see :mod:`.make_data`, :mod:`.schema`, and :mod:`.golden`.
"""

from .config import ONBOARDING_CONFIG
from .golden import DATA_DIR, GOLDEN_CASES, golden_cases
from .schema import RentalFields

__all__ = [
    "DATA_DIR",
    "GOLDEN_CASES",
    "ONBOARDING_CONFIG",
    "RentalFields",
    "golden_cases",
]
