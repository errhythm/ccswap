"""Format quota readings at the display boundary. Inputs are always percent used."""

from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum


class QuotaDirection(StrEnum):
    USED = "used"
    REMAINING = "remaining"

    def percent(self, used: float) -> float:
        if self == QuotaDirection.REMAINING:
            return min(100.0, max(0.0, 100.0 - used))
        return used


class QuotaLabels(StrEnum):
    NONE = "none"
    USED = "used"
    LEFT = "left"
    BOTH = "both"

    def includes(self, word: str) -> bool:
        return self == word or self == QuotaLabels.BOTH

    def toggle(self, word: str) -> "QuotaLabels":
        if word not in (QuotaLabels.USED, QuotaLabels.LEFT):
            raise ValueError(f"Unknown quota label: {word}")
        other = QuotaLabels.LEFT if word == QuotaLabels.USED else QuotaLabels.USED
        if self.includes(word):
            return other if self.includes(other) else QuotaLabels.NONE
        return QuotaLabels.BOTH if self.includes(other) else QuotaLabels(word)


@dataclass(frozen=True)
class QuotaDisplay:
    direction: QuotaDirection = QuotaDirection.USED
    labels: QuotaLabels = QuotaLabels.LEFT
    bars: bool = True  # ui.usageBars: draw a bar per window (colour terminals only)

    def percent(self, used: float) -> float:
        return self.direction.percent(used)

    def label(self, used: float | None, *, width: int = 0, number_format: str = ".0f") -> str:
        if not isinstance(used, (int, float)):
            return "?".rjust(width + 1)
        word = "left" if self.direction == QuotaDirection.REMAINING else "used"
        figure = f"{self.percent(used):{width}{number_format}}%"
        return f"{figure} {word}" if self.labels.includes(word) else figure

    def cell(self, used: float | None, *, width: int = 0) -> str:
        """``label`` plus, on a colour terminal with bars on, a severity-coloured
        bar. Plain ``label`` text everywhere else (piped, NO_COLOR, bars off)."""
        from ccswap.printer import usage_cell  # printer imports nothing from here

        text = self.label(used, width=width)
        if not self.bars or not isinstance(used, (int, float)):
            return text
        return usage_cell(text, used, self.percent(used))

    def switch_point(self, used: float) -> str:
        return self.label(used, number_format=".10g")


quota_display_override: ContextVar[QuotaDirection | None] = ContextVar("quota_direction", default=None)
