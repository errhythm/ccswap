"""Format quota readings at the display boundary. Inputs are always percent used."""

from contextvars import ContextVar
from enum import StrEnum


class QuotaDisplay(StrEnum):
    USED = "used"
    REMAINING = "remaining"
    BOTH = "both"
    NONE = "none"

    def includes(self, part: "QuotaDisplay") -> bool:
        return self == part or self == QuotaDisplay.BOTH

    def toggle(self, part: "QuotaDisplay") -> "QuotaDisplay":
        other = QuotaDisplay.REMAINING if part == QuotaDisplay.USED else QuotaDisplay.USED
        if self.includes(part):
            return other if self.includes(other) else QuotaDisplay.NONE
        return QuotaDisplay.BOTH if self.includes(other) else part

    def percent(self, used: float) -> float:
        """A single gauge fills in the direction of the first displayed figure."""
        if self == QuotaDisplay.REMAINING:
            return min(100.0, max(0.0, 100.0 - used))
        return used

    def label(
        self, used: float | None, *, width: int = 0, show_used: bool = False, number_format: str = ".0f",
    ) -> str:
        if self == QuotaDisplay.NONE:
            return ""
        if not isinstance(used, (int, float)):
            return "?".rjust(width + 1)
        figures = []
        if self.includes(QuotaDisplay.USED):
            figure = f"{used:{width}{number_format}}%"
            figures.append(f"{figure} used" if show_used or self == QuotaDisplay.BOTH else figure)
        if self.includes(QuotaDisplay.REMAINING):
            left = QuotaDisplay.REMAINING.percent(used)
            figures.append(f"{left:{0 if figures else width}{number_format}}% left")
        return " / ".join(figures)

    def switch_point(self, used: float) -> str:
        """A threshold stays editable even when quota readings are hidden."""
        if self == QuotaDisplay.NONE:
            return QuotaDisplay.USED.label(used, show_used=True, number_format=".10g")
        return self.label(used, number_format=".10g")


# A CLI override belongs to this invocation. Long-lived views resolve it when they start.
quota_display_override: ContextVar[QuotaDisplay | None] = ContextVar("quota_display", default=None)
