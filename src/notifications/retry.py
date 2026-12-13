"""How hard to try, and how long to wait between attempts.

Brief section 2.6: "An SMS or email that fails is retried 3 times, then marked
undelivered." Three attempts, each wait longer than the last.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int = 3
    base_delay_seconds: float = 0.5
    factor: float = 2.0

    def delay_for(self, attempt: int) -> float:
        """How long to wait after attempt ``attempt`` (1 for the first) failed."""
        return self.base_delay_seconds * (self.factor ** (attempt - 1))
