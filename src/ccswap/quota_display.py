"""Format quota readings at the display boundary. Inputs are always percent used."""

from contextvars import ContextVar
from enum import StrEnum


class QuotaDisplay(StrEnum):
    USED = "used"
    REMAINING = "remaining"

    def percent(self, used: float) -> float:
        if self == QuotaDisplay.REMAINING:
            return min(100.0, max(0.0, 100.0 - used))
        return used

    def label(self, used: float | None, *, width: int = 0, show_used: bool = False) -> str:
        if not isinstance(used, (int, float)):
            return "?".rjust(width + 1)
        figure = f"{self.percent(used):{width}.0f}%"
        if self == QuotaDisplay.REMAINING:
            return f"{figure} left"
        return f"{figure} used" if show_used else figure


# A CLI override belongs to this invocation. Long-lived views resolve it when they start.
quota_display_override: ContextVar[QuotaDisplay | None] = ContextVar("quota_display", default=None)
