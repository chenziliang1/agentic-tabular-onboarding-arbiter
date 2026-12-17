"""
Random choices for the generators of sample files.
"""

import random
import typing as T


class Dice:
    """
    Random choices built on ``random()`` alone, the one method whose numbers
    Python promises to keep across versions.
    """

    def __init__(self, seed: str):
        self._random = random.Random(seed).random

    def number(self, low: int, high: int) -> int:
        """A whole number from low to high, both included."""
        return low + int(self._random() * (high - low + 1))

    def pick(self, options: T.Sequence[T.Any]) -> T.Any:
        """One of the options."""
        return options[self.number(0, len(options) - 1)]

    def some(self, options: T.Sequence[T.Any], count: int) -> list[T.Any]:
        """Different options, in random order."""
        left = list(options)
        return [left.pop(self.number(0, len(left) - 1)) for _ in range(count)]
