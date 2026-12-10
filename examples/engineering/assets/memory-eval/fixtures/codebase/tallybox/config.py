"""Configuration defaults for tallybox."""
import os

DEFAULT_PORT = 7421
ROTATE_BYTES = 5 * 1024 * 1024
KEEP_ROTATED = 3


def home() -> str:
    """The ledger directory: TALLYBOX_HOME, else ~/.tallybox."""
    return os.environ.get("TALLYBOX_HOME") or os.path.expanduser("~/.tallybox")


def ledger_path() -> str:
    return os.path.join(home(), "ledger.jsonl")
