"""认证与 API Key 管理。

API Key 只以 SHA256 存储；明文仅在创建时返回一次。
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from cloud_inference.app.core.config import get_settings
from cloud_inference.app.core.db import get_db
from cloud_inference.app.models import User


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def generate_key() -> str:
    # sk-<48 hex>
    return "sk-" + secrets.token_hex(24)


def key_prefix(raw: str) -> str:
    return raw[:10] + "****"


@dataclass
class AuthContext:
    user: User
    is_admin: bool = False


def _admin_key() -> str:
    return get_settings().admin_api_key.strip()


def get_current_user(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    db: Session = Depends(get_db),
) -> AuthContext:
    """校验 API Key，返回租户上下文。管理员 key 也返回一个虚拟管理员。"""

    settings = get_settings()
    admin = _admin_key()

    if not x_api_key:
        if settings.allow_anonymous:
            # 开发模式：匿名映射到一个固定 guest 用户
            guest = db.execute(
                select(User).where(User.username == "__guest__")
            ).scalar_one_or_none()
            if guest is None:
                guest = User(
                    username="__guest__",
                    api_key_hash=hash_key("__guest_anonymous__"),
                    api_key_prefix="anon",
                )
                db.add(guest)
                db.commit()
            return AuthContext(user=guest, is_admin=False)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing X-API-Key",
        )

    if admin and secrets.compare_digest(x_api_key, admin):
        # 管理员：用一个不落库的轻量对象
        admin_user = User(
            id=0,
            username="__admin__",
            api_key_hash="",
            api_key_prefix="admin",
            rate_per_minute=0,
            daily_request_quota=0,
            daily_image_quota=0,
            max_inflight=0,
        )
        return AuthContext(user=admin_user, is_admin=True)

    h = hash_key(x_api_key)
    user = db.execute(select(User).where(User.api_key_hash == h)).scalar_one_or_none()
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid or inactive API key",
        )
    return AuthContext(user=user, is_admin=False)


def require_admin(ctx: AuthContext = Depends(get_current_user)) -> AuthContext:
    if not ctx.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="admin API key required",
        )
    return ctx
