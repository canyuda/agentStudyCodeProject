"""会话签发与有效期判断。"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass

SESSION_TTL_S = 30 * 60  # 会话有效期：30 分钟


@dataclass(frozen=True)
class Session:
    user_id: str
    token: str
    issued_at: float  # 签发时刻（Unix 秒）
    expires_at: float  # 失效时刻（Unix 秒）


def issue_session(user_id: str, *, now: float | None = None) -> Session:
    """为已通过鉴权的用户签发一个会话。"""
    issued_at = time.time() if now is None else now
    return Session(user_id=user_id, token=secrets.token_urlsafe(32), issued_at=issued_at, expires_at=issued_at + SESSION_TTL_S)


def is_active(session: Session, *, now: float | None = None) -> bool:
    """会话是否仍然有效：到达 expires_at 这一刻起失效。"""
    current = time.time() if now is None else now
    return current <= session.expires_at
