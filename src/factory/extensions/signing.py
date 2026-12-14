"""Signed links to extension output (design §19.4, ADR-19).

Extension pages (e.g. Archify's HTML) are third-party output. They're served under ``/x/`` with
a per-file signature instead of the API token, so a page can't read or reuse the token, and the
signature is useless anywhere else. Links expire after ``TTL`` seconds.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from factory.core.paths import FactoryPaths

KEY_FILE = "ext-view.key"
TTL = 3600


def _key(paths: FactoryPaths) -> bytes:
    paths.ensure()
    f = paths.secrets / KEY_FILE
    if not f.exists() or not f.read_text().strip():
        f.write_text(secrets.token_hex(32) + "\n")
        f.chmod(0o600)
    return f.read_text().strip().encode()


def _mac(key: bytes, path: str, expires: int) -> str:
    return hmac.new(key, f"{expires}:{path}".encode(), hashlib.sha256).hexdigest()[:32]


def sign(paths: FactoryPaths, path: str, *, now: float | None = None) -> str:
    """``sig`` for ``path`` (the URL path below ``/x/``)."""
    expires = int((now or time.time()) + TTL)
    return f"{expires}.{_mac(_key(paths), path, expires)}"


def verify(paths: FactoryPaths, path: str, sig: str, *, now: float | None = None) -> bool:
    try:
        expires_s, mac = sig.split(".", 1)
        expires = int(expires_s)
    except ValueError:
        return False
    if expires < (now or time.time()):
        return False
    return hmac.compare_digest(mac, _mac(_key(paths), path, expires))
