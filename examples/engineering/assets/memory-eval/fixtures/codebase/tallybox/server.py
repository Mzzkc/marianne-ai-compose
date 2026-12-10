"""HTTP front of tallybox."""
import hmac
import logging

log = logging.getLogger("tallybox.server")
MAX_BODY = 64 * 1024


def check_key(supplied: str, expected: str) -> bool:
    """Compare the X-Tally-Key header in constant time."""
    return hmac.compare_digest(supplied.encode(), expected.encode())


def handle(method: str, path: str, body: bytes, key_ok: bool):
    if path == "/healthz" and method == "GET":
        return 200, "ok"
    if len(body) > MAX_BODY:
        return 413, "body too large"
    if not key_ok:
        return 401, "bad key"
    return 202, "queued"
