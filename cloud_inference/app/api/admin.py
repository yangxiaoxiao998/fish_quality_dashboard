"""管理员 API：用户/配额管理、模型与引擎状态、用量统计。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from cloud_inference.app.core.auth import (
    AuthContext,
    generate_key,
    get_current_user,
    hash_key,
    key_prefix,
    require_admin,
)
from cloud_inference.app.core.config import get_settings
from cloud_inference.app.core.db import get_db
from cloud_inference.app.core.redis_client import QuotaChecker
from cloud_inference.app.engine.engine import get_engine
from cloud_inference.app.models import User
from cloud_inference.app.schemas import (
    CreateUserRequest,
    CreateUserResponse,
    ModelInfo,
)

router = APIRouter(prefix="/admin", tags=["admin"])

_quota = QuotaChecker()


@router.post("/users", response_model=CreateUserResponse)
def create_user(
    req: CreateUserRequest,
    _: AuthContext = Depends(require_admin),
    db: Session = Depends(get_db),
) -> CreateUserResponse:
    s = get_settings()
    existing = db.execute(
        select(User).where(User.username == req.username)
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(status_code=409, detail="username already exists")

    raw_key = generate_key()
    user = User(
        username=req.username,
        api_key_hash=hash_key(raw_key),
        api_key_prefix=key_prefix(raw_key),
        rate_per_minute=req.rate_per_minute or s.default_rate_per_minute,
        daily_request_quota=req.daily_request_quota or s.default_daily_request_quota,
        daily_image_quota=req.daily_image_quota or s.default_daily_image_quota,
        max_inflight=req.max_inflight or s.default_max_inflight,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return CreateUserResponse(
        user_id=user.id, username=user.username, api_key=raw_key
    )


@router.get("/users")
def list_users(
    _: AuthContext = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[dict]:
    users = db.execute(select(User).order_by(User.id)).scalars().all()
    out = []
    for u in users:
        usage = _quota.snapshot(u.id)
        out.append(
            {
                "user_id": u.id,
                "username": u.username,
                "api_key_prefix": u.api_key_prefix,
                "is_active": u.is_active,
                "rate_per_minute": u.rate_per_minute,
                "daily_request_quota": u.daily_request_quota,
                "daily_image_quota": u.daily_image_quota,
                "max_inflight": u.max_inflight,
                "usage_today": usage,
            }
        )
    return out


@router.post("/users/{user_id}/active")
def set_user_active(
    user_id: int,
    active: bool,
    _: AuthContext = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")
    user.is_active = active
    db.commit()
    return {"user_id": user_id, "is_active": active}


@router.get("/models", response_model=list[ModelInfo])
def list_models(_: AuthContext = Depends(require_admin)) -> list[ModelInfo]:
    engine = get_engine()
    return [ModelInfo(**m) for m in engine.list_models()]


@router.get("/engine/stats")
def engine_stats(_: AuthContext = Depends(require_admin)) -> dict:
    return get_engine().stats()


@router.get("/me/usage")
def my_usage(ctx: AuthContext = Depends(get_current_user)) -> dict:
    """当前用户查询自己的用量。"""
    return {
        "user_id": ctx.user.id,
        "username": ctx.user.username,
        "usage_today": _quota.snapshot(ctx.user.id),
        "quota": {
            "rate_per_minute": ctx.user.rate_per_minute,
            "daily_request_quota": ctx.user.daily_request_quota,
            "daily_image_quota": ctx.user.daily_image_quota,
            "max_inflight": ctx.user.max_inflight,
        },
    }
