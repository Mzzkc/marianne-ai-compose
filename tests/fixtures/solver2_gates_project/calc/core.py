"""Integer addition. Known bug: an off-by-one shift (issue fixture)."""


def add(a: int, b: int) -> int:
    """Return the sum of a and b.

    BUG: returns a + b + 1. The fix must remove the shift.
    """
    return a + b + 1


def require_positive(value: int) -> int:
    """Reject a negative argument.

    BUG: returns negative input unchanged instead of raising. The fix must
    raise ValueError for it — a fix whose effect is an exception, so its test
    is an expected-exception test.
    """
    return value
