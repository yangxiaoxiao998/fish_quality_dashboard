"""推理 API 路由。

业务控制层职责在此体现：
- 认证（get_current_user）
- 限流 / 并发 / 配额（进入引擎前完成）
- 任务记录（用户隔离）
- 结果查询（只能读自己的任务）
"""

from __future__ import annotations

import datetime as dt
import threading
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from cloud_inference.app.core.auth import AuthContext, get_current_user
from cloud_inference.app.core.db import get_db, session_scope
from cloud_inference.app.core.images import ImageDecodeError, b64_to_pil
from cloud_inference.app.core.redis_client import (
    ConcurrencyGuard,
    QuotaChecker,
    RateLimiter,
)
from cloud_inference.app.engine.adapters.base import BatchItem
from cloud_inference.app.engine.engine import get_engine
from cloud_inference.app.models import Task
from cloud_inference.app.schemas import (
    AsyncTaskResponse,
    PredictRequest,
    PredictResponse,
    PredictResultItem,
    TaskDetail,
)

router = APIRouter(tags=["inference"])

_rate = RateLimiter()
_conc = ConcurrencyGuard()
_quota = QuotaChecker()

# 模型必需参数（进引擎前校验，避免无谓加载）
_REQUIRED_PARAMS: dict[str, list[str]] = {
    "wound_damage": ["mask_b64"],
    "weight_catboost": ["body_length_cm", "body_height_cm"],
}


def _run_predictions(ctx: AuthContext, req: PredictRequest) -> PredictResponse:
    """核心执行：解码 → 引擎批量推理。调用前已完成业务校验。"""
    t0 = time.perf_counter()
    task_id = "task_" + uuid.uuid4().hex[:20]

    # 模型级前置校验：缺必要参数的样本在进引擎前就拒绝，避免白白占用显存加载模型
    required = _REQUIRED_PARAMS.get(req.model)
    if required and not all(k in req.params for k in required):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"model '{req.model}' requires params: {', '.join(required)}",
        )

    items: list[BatchItem] = []
    index_map: list[int] = []
    results: list[PredictResultItem] = [
        PredictResultItem(status="failed", error_message="not processed")
        for _ in req.images
    ]

    for i, im in enumerate(req.images):
        try:
            pil = b64_to_pil(im.image_b64)
        except ImageDecodeError as exc:
            results[i] = PredictResultItem(
                image_id=im.image_id, status="failed", error_message=str(exc)
            )
            continue
        params = dict(req.params)
        items.append(BatchItem(image=pil, params=params))
        index_map.append(i)

    engine = get_engine()
    if items:
        outputs = engine.predict(req.model, items)
        for idx, out in zip(index_map, outputs):
            results[idx] = PredictResultItem(
                image_id=req.images[idx].image_id,
                status=out.get("status", "done"),
                result={
                    k: v
                    for k, v in out.items()
                    if k not in ("status", "error_message", "det_arrays", "mask")
                },
                error_message=out.get("error_message", ""),
            )

    latency_ms = (time.perf_counter() - t0) * 1000.0
    return PredictResponse(
        task_id=task_id, model=req.model, results=results, latency_ms=latency_ms
    )


def _persist_task(
    ctx: AuthContext, task_id: str, model: str, input_count: int,
    status: str, latency_ms: float | None, error: str | None = None,
) -> None:
    with session_scope() as db:
        db.add(
            Task(
                id=task_id,
                user_id=ctx.user.id,
                model=model,
                status=status,
                input_count=input_count,
                latency_ms=latency_ms,
                error_message=error,
                finished_at=dt.datetime.now(dt.timezone.utc),
            )
        )


def _async_run(ctx_user_id: int, task_id: str, model: str, req: PredictRequest) -> None:
    """后台线程执行异步任务（用于 async_mode=true）。"""
    try:
        # 复用一个轻量上下文
        from cloud_inference.app.models import User

        class _Ctx:
            def __init__(self, uid: int) -> None:
                self.user = User(id=uid, username="", api_key_hash="")

        with session_scope() as db:
            db.add(
                Task(id=task_id, user_id=ctx_user_id, model=model,
                     status="running", input_count=len(req.images))
            )
        resp = _run_predictions(_Ctx(ctx_user_id), req)  # type: ignore[arg-type]
        with session_scope() as db:
            task = db.get(Task, task_id)
            if task is not None:
                task.status = "done"
                task.latency_ms = resp.latency_ms
                task.finished_at = dt.datetime.now(dt.timezone.utc)
    except Exception as exc:  # noqa: BLE001
        with session_scope() as db:
            task = db.get(Task, task_id)
            if task is not None:
                task.status = "failed"
                task.error_message = str(exc)
                task.finished_at = dt.datetime.now(dt.timezone.utc)


@router.post("/predict", response_model=PredictResponse)
def predict(
    req: PredictRequest,
    ctx: AuthContext = Depends(get_current_user),
) -> PredictResponse:
    """同步推理。业务层校验全部在进入引擎前完成。"""

    user = ctx.user
    if req.model not in get_engine().adapters:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"unknown model: {req.model}",
        )

    n_images = len(req.images)

    # 管理员跳过限额
    if not ctx.is_admin:
        # 1) 限流
        d = _rate.check(user.id, user.rate_per_minute)
        if not d.allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=d.reason,
                headers={"Retry-After": str(d.retry_after)},
            )
        # 2) 每日配额
        q = _quota.check_and_add(
            user.id, 1, n_images,
            user.daily_request_quota, user.daily_image_quota,
        )
        if not q.allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=q.reason
            )
        # 3) 在途并发
        if not _conc.acquire(user.id, user.max_inflight):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"max inflight requests exceeded ({user.max_inflight})",
            )

    try:
        resp = _run_predictions(ctx, req)
        _persist_task(
            ctx, resp.task_id, req.model, n_images,
            "done" if all(r.status == "done" for r in resp.results) else "partial",
            resp.latency_ms,
        )
        return resp
    finally:
        if not ctx.is_admin:
            _conc.release(user.id)


@router.post("/predict/async", response_model=AsyncTaskResponse)
def predict_async(
    req: PredictRequest,
    ctx: AuthContext = Depends(get_current_user),
) -> AsyncTaskResponse:
    """异步推理：立即返回 task_id，后台执行。"""
    req.async_mode = True
    user = ctx.user
    if req.model not in get_engine().adapters:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"unknown model: {req.model}",
        )
    task_id = "task_" + uuid.uuid4().hex[:20]
    threading.Thread(
        target=_async_run, args=(user.id, task_id, req.model, req),
        daemon=True,
    ).start()
    return AsyncTaskResponse(task_id=task_id, status="queued")


@router.get("/tasks/{task_id}", response_model=TaskDetail)
def get_task(
    task_id: str,
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TaskDetail:
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    # 数据权限：非管理员只能看自己的任务
    if not ctx.is_admin and task.user_id != ctx.user.id:
        raise HTTPException(status_code=403, detail="forbidden")
    return TaskDetail(
        task_id=task.id,
        model=task.model,
        status=task.status,
        input_count=task.input_count,
        latency_ms=task.latency_ms,
        created_at=task.created_at.isoformat() if task.created_at else None,
        finished_at=task.finished_at.isoformat() if task.finished_at else None,
        error_message=task.error_message,
    )


@router.get("/tasks", response_model=list[TaskDetail])
def list_tasks(
    limit: int = 20,
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[TaskDetail]:
    stmt = select(Task).order_by(Task.created_at.desc()).limit(min(limit, 200))
    if not ctx.is_admin:
        stmt = (
            select(Task)
            .where(Task.user_id == ctx.user.id)
            .order_by(Task.created_at.desc())
            .limit(min(limit, 200))
        )
    tasks = db.execute(stmt).scalars().all()
    return [
        TaskDetail(
            task_id=t.id,
            model=t.model,
            status=t.status,
            input_count=t.input_count,
            latency_ms=t.latency_ms,
            created_at=t.created_at.isoformat() if t.created_at else None,
            finished_at=t.finished_at.isoformat() if t.finished_at else None,
            error_message=t.error_message,
        )
        for t in tasks
    ]
