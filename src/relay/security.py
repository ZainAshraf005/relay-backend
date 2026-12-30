from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from cryptography.fernet import Fernet, InvalidToken

from relay.config import get_settings


def hash_password(password: str) -> str:
    """Hash a password using stdlib scrypt (no fragile native password deps)."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=32,
    )
    return f"scrypt${base64.b64encode(salt).decode()}${base64.b64encode(derived).decode()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, salt_b64, expected_b64 = stored_hash.split("$", 2)
        if algo != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(expected_b64)
    except Exception:
        return False
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=len(expected),
    )
    return hmac.compare_digest(derived, expected)


def create_access_token(
    *,
    subject: str,
    role: str,
    email: str,
    expires_minutes: int | None = None,
) -> str:
    settings = get_settings()
    ttl = expires_minutes if expires_minutes is not None else settings.jwt_expire_minutes
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": subject,
        "role": role,
        "email": email,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=ttl)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict[str, Any]:
    settings = get_settings()
    return jwt.decode(
        token,
        settings.jwt_secret_key,
        algorithms=[settings.jwt_algorithm],
    )


def _get_fernet() -> Fernet | None:
    key = get_settings().session_encryption_key.strip()
    if not key:
        return None
    return Fernet(key.encode("utf-8"))


def encrypt_secret(plaintext: str) -> str:
    fernet = _get_fernet()
    if fernet is None:
        # Store obfuscation marker clearly so operators know encryption key is unset.
        return f"plain:{plaintext}"
    token = fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")
    return f"fernet:{token}"


def decrypt_secret(stored: str) -> str:
    if stored.startswith("plain:"):
        return stored.removeprefix("plain:")
    if stored.startswith("fernet:"):
        fernet = _get_fernet()
        if fernet is None:
            raise RuntimeError("SESSION_ENCRYPTION_KEY is required to decrypt stored value")
        try:
            return fernet.decrypt(stored.removeprefix("fernet:").encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise RuntimeError("Failed to decrypt stored secret with current key") from exc
    return stored
