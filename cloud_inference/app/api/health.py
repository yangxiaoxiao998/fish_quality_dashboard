"""健康检查与模型目录。"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from cloud_inference.app.core.auth import AuthContext, get_current_user
from cloud_inference.app.core.db import get_engine as get_db_engine
from cloud_inference.app.core.redis_client import get_redis
from cloud_inference.app.engine.engine import get_engine
from cloud_inference.app.schemas import ModelInfo

router = APIRouter(tags=["health"])


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}


@router.get("/ready")
def ready() -> dict:
    """就绪检查：数据库与 Redis 可用。"""
    checks = {"database": False, "redis": False}
    try:
        with get_db_engine().connect() as conn:
            conn.exec_driver_sql("SELECT 1")
        checks["database"] = True
    except Exception:  # noqa: BLE001
        pass
    try:
        checks["redis"] = bool(get_redis().ping())
    except Exception:  # noqa: BLE001
        pass
    ok = all(checks.values())
    return {"ready": ok, "checks": checks}


@router.get("/models", response_model=list[ModelInfo])
def list_models(ctx: AuthContext = Depends(get_current_user)) -> list[ModelInfo]:
    """普通用户可查看可用模型列表（不含敏感信息）。"""
    engine = get_engine()
    return [
        ModelInfo(
            name=m["name"],
            loaded=m["loaded"],
            device=m["device"],
            gpu_memory_mb=m["gpu_memory_mb"],
            last_used=None,
            description=m["description"],
        )
        for m in engine.list_models()
    ]
