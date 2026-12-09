"""Integer addition. Known bug: an off-by-one shift (issue fixture)."""


def add(a: int, b: int) -> int:
    """Return the sum of a and b.

    BUG: returns a + b + 1. The fix must remove the shift.
    """
    return a + b + 1
