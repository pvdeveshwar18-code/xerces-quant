"""
At-rest encryption helper for XERCES secrets (broker API keys, webhook tokens).

Uses Fernet symmetric encryption when ``cryptography`` is available.
Key resolution order:
  1. ``XERCES_MASTER_KEY`` environment variable (base64 Fernet key)
  2. Auto-generated ``.xerces.key`` file under ``data_dir`` (gitignored)

Backward-compatible: legacy plaintext values are returned as-is on decrypt and
automatically encrypted on the next save.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

ENC_PREFIX = "enc:v1:"

try:
    from cryptography.fernet import Fernet, InvalidToken
    _HAS_CRYPTO = True
except Exception:
    Fernet = None  # type: ignore
    InvalidToken = Exception  # type: ignore
    _HAS_CRYPTO = False


def is_crypto_available() -> bool:
    return _HAS_CRYPTO


def is_encrypted(value: str) -> bool:
    return isinstance(value, str) and value.startswith(ENC_PREFIX)


def _get_fernet(key_dir: Optional[Path | str] = None):
    if not _HAS_CRYPTO:
        return None
    env_key = os.environ.get("XERCES_MASTER_KEY", "").strip()
    if env_key:
        try:
            return Fernet(env_key.encode("utf-8"))
        except Exception as exc:
            logger.warning("Invalid XERCES_MASTER_KEY; falling back to key file: %s", exc)

    if key_dir is None:
        env_dir = os.environ.get("XERCES_DATA_DIR")
        base = Path(env_dir) if env_dir else (Path(__file__).resolve().parent.parent / "data")
    else:
        base = Path(key_dir)
    base.mkdir(parents=True, exist_ok=True)
    key_file = base / ".xerces.key"

    if key_file.exists():
        raw_key = key_file.read_bytes().strip()
    else:
        raw_key = Fernet.generate_key()
        try:
            key_file.write_bytes(raw_key)
            try:
                os.chmod(key_file, 0o600)
            except Exception:
                pass
        except Exception as exc:
            logger.warning("Could not write key file %s: %s", key_file, exc)
            return None

    try:
        return Fernet(raw_key)
    except Exception as exc:
        logger.warning("Could not initialize Fernet cipher: %s", exc)
        return None


def encrypt_secret(plaintext: str, key_dir: Optional[Path | str] = None) -> str:
    """Encrypt a secret string with Fernet. Returns plaintext unchanged if unavailable."""
    if not isinstance(plaintext, str) or not plaintext:
        return plaintext
    if is_encrypted(plaintext):
        return plaintext
    cipher = _get_fernet(key_dir=key_dir)
    if cipher is None:
        return plaintext
    try:
        token = cipher.encrypt(plaintext.encode("utf-8")).decode("utf-8")
        return f"{ENC_PREFIX}{token}"
    except Exception as exc:
        logger.warning("Secret encryption failed: %s", exc)
        return plaintext


def decrypt_secret(payload: str, key_dir: Optional[Path | str] = None) -> str:
    """Decrypt an ``enc:v1:`` secret string. Plaintext inputs pass through untouched."""
    if not isinstance(payload, str) or not payload:
        return payload
    if not is_encrypted(payload):
        return payload
    cipher = _get_fernet(key_dir=key_dir)
    if cipher is None:
        logger.warning("Encrypted secret encountered but cryptography is unavailable.")
        return ""
    token = payload[len(ENC_PREFIX):].encode("utf-8")
    try:
        return cipher.decrypt(token).decode("utf-8")
    except InvalidToken:
        logger.warning("Failed to decrypt secret: key mismatch or corrupted token.")
        return ""
    except Exception as exc:
        logger.warning("Failed to decrypt secret: %s", exc)
        return ""
