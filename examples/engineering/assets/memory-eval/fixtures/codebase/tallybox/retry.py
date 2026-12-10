"""Retry policy for outbound tally pushes."""
MAX_ATTEMPTS = 4
BASE_DELAY_MS = 250


def delay_ms(attempt: int) -> int:
    """Exponential backoff: 250, 500, 1000 ms."""
    return BASE_DELAY_MS * (2 ** (attempt - 1))
