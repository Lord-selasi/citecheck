"""Small-count suppression for supervisor and admin statistics (owner decision M1.0d).

stats.read_unit and stats.read_all return aggregates only, and no published figure may let
someone single out an individual:

1. Primary: any count below MIN_COUNT (including 0) is shown as suppressed (None, rendered
   "<5").
2. Totals: a group total below MIN_COUNT is suppressed.
3. Secondary: when a group total is shown and exactly one cell is suppressed, that cell
   could be recovered by subtraction, so the next-smallest cell is suppressed too.
4. Rates: a rate is shown only when its numerator and the rest of its denominator are
   both at least MIN_COUNT (otherwise the rate reveals a small count).

Every stats query in the app goes through these functions before leaving the server.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

MIN_COUNT: Final = 5

Suppressed = int | None  # None means "fewer than MIN_COUNT"


@dataclass(frozen=True, slots=True)
class SuppressedGroup:
    cells: dict[str, Suppressed]
    total: Suppressed


def suppress_count(value: int) -> Suppressed:
    if value < 0:
        raise ValueError("counts cannot be negative")
    return value if value >= MIN_COUNT else None


def suppress_group(counts: Mapping[str, int], *, show_total: bool = True) -> SuppressedGroup:
    """Suppress one group of counts that share a total (e.g. questions per unit)."""
    for value in counts.values():
        if value < 0:
            raise ValueError("counts cannot be negative")
    cells: dict[str, Suppressed] = {k: suppress_count(v) for k, v in counts.items()}
    total_value = sum(counts.values())
    total = suppress_count(total_value) if show_total else None

    if total is not None:
        hidden = [k for k, v in cells.items() if v is None]
        if len(hidden) == 1:
            visible = sorted(
                (k for k, v in cells.items() if v is not None), key=lambda k: (counts[k], k)
            )
            if visible:
                cells[visible[0]] = None
            else:  # nothing else to hide: hide the total instead
                total = None
    return SuppressedGroup(cells=cells, total=total)


def suppress_rate(numerator: int, denominator: int) -> float | None:
    """A share such as the refusal rate, or None when it would reveal a small count."""
    if numerator < 0 or denominator < 0 or numerator > denominator:
        raise ValueError("invalid rate parts")
    if numerator < MIN_COUNT or denominator - numerator < MIN_COUNT:
        return None
    return numerator / denominator
