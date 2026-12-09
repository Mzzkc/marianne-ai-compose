"""Baseline tests: green before the fix and must stay green after it."""

from calc import core


def test_add_commutative() -> None:
    assert core.add(2, 3) == core.add(3, 2)


def test_fixture_unit(numbers: dict) -> None:
    assert numbers["unit"] == "int"
