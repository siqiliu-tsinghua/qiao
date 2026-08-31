"""Owner password hashing.

scrypt from the standard library — qiao verifies exactly one password, so there
is no reason to take a dependency on argon2 or passlib for it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

# Cost parameters. n is the dominant one; 2**14 keeps a single verification in
# the tens of milliseconds, which is irrelevant for a login page and expensive
# for anyone grinding a stolen hash.
_N = 2**14
_R = 8
_P = 1
_DKLEN = 32
_SALT_BYTES = 16

_PREFIX = "scrypt"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hash_password(password: str) -> str:
    """Hash *password* into a self-describing string safe to store on disk."""
    if not password:
        raise ValueError("password must not be empty")
    salt = secrets.token_bytes(_SALT_BYTES)
    dk = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=_N, r=_R, p=_P, dklen=_DKLEN
    )
    return f"{_PREFIX}${_N}${_R}${_P}${_b64(salt)}${_b64(dk)}"


def verify_password(password: str, encoded: str) -> bool:
    """Check *password* against an encoded hash, in constant time.

    Returns False rather than raising on a malformed hash: a corrupted config
    should lock the owner out, not crash the authorization endpoint.
    """
    try:
        prefix, n_s, r_s, p_s, salt_s, dk_s = encoded.split("$")
        if prefix != _PREFIX:
            return False
        n, r, p = int(n_s), int(r_s), int(p_s)
        salt, expected = _unb64(salt_s), _unb64(dk_s)
    except (ValueError, TypeError):
        return False

    try:
        actual = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected)
        )
    except ValueError:
        return False
    return hmac.compare_digest(actual, expected)
