"""登录入口：校验密码后签发会话。"""

from __future__ import annotations

from .password import verify_password
from .session import Session, issue_session

# 演示用的用户表：用户名 → 密码哈希（由 password.hash_password 生成）
DEMO_USERS: dict[str, str] = {}


class LoginError(Exception):
    """用户不存在或密码错误。出于安全考虑，两种情况给出相同的错误。"""


def authenticate(username: str, password: str, *, users: dict[str, str] | None = None, now: float | None = None) -> Session:
    """校验用户名与密码，成功则签发会话；失败抛 LoginError，不区分是哪一项出错。"""
    table = DEMO_USERS if users is None else users
    stored = table.get(username)
    if stored is None or not verify_password(password, stored):
        raise LoginError("用户名或密码错误")
    return issue_session(username, now=now)
