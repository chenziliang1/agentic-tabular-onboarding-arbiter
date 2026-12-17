"""
Use case: repair requests of a property manager (fictional). Two of its fields
are free text written by people, and the files hold more such columns than the
schema wants. See :mod:`.schema` and :mod:`.golden`.
"""

from .config import ONBOARDING_CONFIG
from .golden import DATA_DIR, GOLDEN_CASES
from .schema import RepairFields

__all__ = ["DATA_DIR", "GOLDEN_CASES", "ONBOARDING_CONFIG", "RepairFields"]
