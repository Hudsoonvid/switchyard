"""Encryption at rest for account secrets (API keys, OAuth tokens).

Secrets are encrypted with Fernet (AES-128-CBC + HMAC). The master key comes
from SWITCHYARD_MASTER_KEY, or is generated once into <data_dir>/master.key
with owner-only permissions. Lose that file and stored secrets are gone, so
back it up together with the database.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken


class SecretBox:
    def __init__(self, data_dir: Path, master_key: str = ""):
        if master_key:
            key = self._normalise(master_key)
        else:
            path = data_dir / "master.key"
            if path.exists():
                key = path.read_bytes().strip()
            else:
                key = Fernet.generate_key()
                path.write_bytes(key)
                try:
                    os.chmod(path, 0o600)
                except OSError:  # Windows: best effort
                    pass
        self._fernet = Fernet(key)

    @staticmethod
    def _normalise(raw: str) -> bytes:
        raw_b = raw.encode()
        try:
            Fernet(raw_b)
            return raw_b
        except (ValueError, TypeError):
            # Any passphrase works: derive a proper Fernet key from it.
            digest = hashlib.sha256(raw_b).digest()
            return base64.urlsafe_b64encode(digest)

    def seal(self, payload: dict[str, Any]) -> str:
        return self._fernet.encrypt(json.dumps(payload).encode()).decode()

    def open(self, token: str | None) -> dict[str, Any]:
        if not token:
            return {}
        try:
            return json.loads(self._fernet.decrypt(token.encode()))
        except InvalidToken as exc:  # wrong master key
            raise RuntimeError(
                "Could not decrypt a stored secret. Is SWITCHYARD_MASTER_KEY / master.key the same one "
                "that was used when the account was added?"
            ) from exc


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_router_key() -> str:
    return "sy-" + secrets.token_urlsafe(32)


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 240_000)
    return f"pbkdf2${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt, _ = stored.split("$", 2)
    except ValueError:
        return False
    return hmac.compare_digest(hash_password(password, salt), stored)


def mask(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) <= 10:
        return "•" * len(secret)
    return f"{secret[:5]}…{secret[-4:]}"
