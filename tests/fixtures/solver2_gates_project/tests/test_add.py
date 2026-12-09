"""NEW tests for the off-by-one bug. Both must be red before the fix."""

from calc import core
from support import format as fmt_mod


def test_add_ints() -> None:
    assert core.add(2, 3) == 5


def test_add_documented_golden(golden: dict) -> None:
    assert fmt_mod.fmt(core.add(2, 3)) == golden["add-2-3"]
