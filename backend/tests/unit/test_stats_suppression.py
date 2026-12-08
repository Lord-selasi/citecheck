"""M1.0d (owner, 2026-12-08): statistics never show a count below 5."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.stats.suppression import MIN_COUNT, suppress_count, suppress_group, suppress_rate


@pytest.mark.parametrize(("value", "shown"), [(0, None), (1, None), (4, None), (5, 5), (12, 12)])
def test_counts_below_five_are_suppressed(value: int, shown: int | None) -> None:
    assert suppress_count(value) == shown


def test_single_small_cell_cannot_be_recovered_by_subtraction() -> None:
    group = suppress_group({"Accra Central": 40, "Tema": 9, "Ho": 2})
    assert group.total == 51
    assert group.cells == {"Accra Central": 40, "Tema": None, "Ho": None}


def test_two_small_cells_already_protect_each_other() -> None:
    group = suppress_group({"A": 30, "B": 3, "C": 1})
    assert group.cells == {"A": 30, "B": None, "C": None}
    assert group.total == 34


def test_small_total_suppressed() -> None:
    group = suppress_group({"A": 2, "B": 1})
    assert group.total is None
    assert group.cells == {"A": None, "B": None}


@pytest.mark.parametrize(
    ("num", "den", "shown"),
    [(5, 10, 0.5), (4, 100, None), (96, 100, None), (0, 50, None), (20, 50, 0.4)],
)
def test_rates_hide_small_counts_on_either_side(num: int, den: int, shown: float | None) -> None:
    assert suppress_rate(num, den) == shown


def test_invalid_input_rejected() -> None:
    with pytest.raises(ValueError, match="negative"):
        suppress_count(-1)
    with pytest.raises(ValueError, match="invalid"):
        suppress_rate(5, 4)


@given(st.dictionaries(st.text(min_size=1, max_size=5), st.integers(0, 60), max_size=8))
def test_no_published_value_is_below_five(counts: dict[str, int]) -> None:
    group = suppress_group(counts)
    published = [v for v in [*group.cells.values(), group.total] if v is not None]
    assert all(v >= MIN_COUNT for v in published)


@given(st.dictionaries(st.text(min_size=1, max_size=5), st.integers(0, 60), min_size=1, max_size=8))
def test_hidden_cell_never_derivable_from_total(counts: dict[str, int]) -> None:
    """With the total shown, never exactly one hidden cell (it would equal total - rest)."""
    group = suppress_group(counts)
    hidden = [k for k, v in group.cells.items() if v is None]
    if group.total is not None:
        assert len(hidden) != 1


@given(st.integers(0, 500), st.integers(0, 500))
def test_published_rate_parts_are_never_small(a: int, b: int) -> None:
    num, den = min(a, b), max(a, b)
    rate = suppress_rate(num, den)
    if rate is not None:
        assert num >= MIN_COUNT
        assert den - num >= MIN_COUNT
