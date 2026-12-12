"""Values a browser carries for Apchi, signed so it cannot change them.

A session and an SSO login in progress both live in a cookie rather than in storage, so Apchi
keeps no state about who is signed in. The cost: signing out clears the browser's copy, and a
copy somebody kept works until it expires. `auth_session_hours` bounds that.
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from pydantic import BaseModel

#: The cookies Apchi sets.
SESSION_COOKIE = "apchi_session"
LOGIN_COOKIE = "apchi_login"


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _signature(key: str, payload: str) -> str:
    return _encode(hmac.new(key.encode(), payload.encode(), hashlib.sha256).digest())


def sign(key: str, content: dict[str, Any], seconds: float) -> str:
    payload = _encode(json.dumps({**content, "exp": time.time() + seconds}).encode())
    return f"{payload}.{_signature(key, payload)}"


def read(key: str, value: str) -> dict[str, Any] | None:
    """The signed content, or None when it is forged, malformed or expired."""
    payload, _, signature = value.partition(".")
    if not signature or not hmac.compare_digest(signature, _signature(key, payload)):
        return None
    try:
        content: dict[str, Any] = json.loads(_decode(payload))
    except ValueError:
        return None
    if content.pop("exp", 0) <= time.time():
        return None
    return content


class PendingLogin(BaseModel):
    """What an SSO login must remember while the browser is at the provider."""

    state: str
    nonce: str
    code_verifier: str


def pending() -> PendingLogin:
    return PendingLogin(
        state=secrets.token_urlsafe(32),
        nonce=secrets.token_urlsafe(32),
        code_verifier=secrets.token_urlsafe(32),
    )
