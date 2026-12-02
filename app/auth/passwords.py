"""Password hashing and account provisioning for application-managed users."""

import base64
import hashlib
import hmac
import secrets


_SCRYPT_N = 1 << 15
_SCRYPT_R = 8
_SCRYPT_P = 1
_SALT_BYTES = 16
_KEY_BYTES = 32
_MAX_PASSWORD_BYTES = 1024
_ROLES = {"admin", "support_agent", "support_reviewer"}


def hash_password(password: str) -> str:
    encoded = password.encode("utf-8")
    if not 12 <= len(encoded) <= _MAX_PASSWORD_BYTES:
        raise ValueError("Password must contain between 12 and 1024 UTF-8 bytes.")
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.scrypt(
        encoded, salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
        dklen=_KEY_BYTES, maxmem=64 * 1024 * 1024,
    )
    return "$".join((
        "scrypt", str(_SCRYPT_N), str(_SCRYPT_R), str(_SCRYPT_P),
        base64.urlsafe_b64encode(salt).decode("ascii"),
        base64.urlsafe_b64encode(digest).decode("ascii"),
    ))


def verify_password(password: str, password_hash: str) -> bool:
    try:
        algorithm, n, r, p, salt_value, digest_value = password_hash.split("$")
        if algorithm != "scrypt":
            return False
        n_value, r_value, p_value = int(n), int(r), int(p)
        if (n_value, r_value, p_value) != (_SCRYPT_N, _SCRYPT_R, _SCRYPT_P):
            return False
        salt = base64.urlsafe_b64decode(salt_value.encode("ascii"))
        expected = base64.urlsafe_b64decode(digest_value.encode("ascii"))
        if len(salt) != _SALT_BYTES or len(expected) != _KEY_BYTES:
            return False
        actual = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=n_value, r=r_value,
            p=p_value, dklen=_KEY_BYTES, maxmem=64 * 1024 * 1024,
        )
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError, UnicodeEncodeError):
        return False


_DUMMY_PASSWORD_HASH = hash_password("invalid-login-timing-value")


def normalize_email(email: str) -> str:
    normalized = email.strip().casefold()
    if len(normalized) > 255 or normalized.count("@") != 1 or any(char.isspace() for char in normalized):
        raise ValueError("A valid email address is required.")
    local, domain = normalized.split("@")
    if not local or not domain or "." not in domain:
        raise ValueError("A valid email address is required.")
    return normalized


def validate_role(role: str) -> str:
    if role not in _ROLES:
        raise ValueError("Role must be admin, support_agent, or support_reviewer.")
    return role


def dummy_password_hash() -> str:
    return _DUMMY_PASSWORD_HASH
