"""密码哈希与校验。"""

from __future__ import annotations

import hashlib
import hmac
import secrets

PBKDF2_ITERATIONS = 100_000
SALT_BYTES = 16
KEY_BYTES = 32


class PasswordError(Exception):
    """密码格式不合法。"""


def hash_password(password: str) -> str:
    """返回 "算法$迭代次数$盐$哈希" 形式的字符串，盐为 urlsafe base64。"""
    if not isinstance(password, str) or len(password) < 8:
        raise PasswordError("密码至少 8 个字符")
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """用常量时间比较校验密码；存储格式不合法时返回 False。"""
    try:
        algorithm, iterations, salt_hex, digest_hex = stored.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations))
        return hmac.compare_digest(candidate.hex(), digest_hex)
    except (ValueError, AttributeError):
        return False
