"""实时链路 API：WebSocket 推送推理结果 + 帧接入 + 状态。

面向大屏：前端通过 WebSocket 订阅 ``/api/v1/realtime/ws``，实时接收推理结果。
面向录制端：通过 HTTP ``POST /api/v1/realtime/frame`` 或直接向 Redis Stream 写帧。
"""
from __future__ import annotations

import asyncio
import base64
import logging

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cloud_inference.app.core.auth import AuthContext, get_current_user
from cloud_inference.app.core.config import get_settings
from cloud_inference.app.core.db import get_db
from cloud_inference.app.models import RealtimeFrameResult
from cloud_inference.app.realtime import bus
from cloud_inference.app.realtime.worker import get_realtime_worker

logger = logging.getLogger("cloud_inference.realtime.api")

router = APIRouter(prefix="/realtime", tags=["realtime"])


class FramePush(BaseModel):
    session_id: str
    frame_id: int
    jpeg_b64: str
    extra: dict | None = None


@router.post("/frame")
def push_frame(
    body: FramePush,
    ctx: AuthContext = Depends(get_current_user),
) -> dict:
    """录制端推一帧（HTTP 方式；高频场景建议直接写 Redis Stream）。"""
    msg_id = bus.publish_frame(
        body.session_id, body.frame_id, body.jpeg_b64, body.extra
    )
    return {"ok": True, "msg_id": msg_id, "session_id": body.session_id}


@router.get("/status")
def realtime_status(ctx: AuthContext = Depends(get_current_user)) -> dict:
    settings = get_settings()
    return {
        "enabled": settings.realtime_enabled,
        "worker": get_realtime_worker().stats(),
        "bus": bus.stats(),
        "ws_url": f"/api/{settings.api_version}/realtime/ws",
    }


@router.get("/sessions/{session_id}/results")
def list_session_results(
    session_id: str,
    limit: int = 100,
    db: Session = Depends(get_db),
) -> dict:
    """查询某个录制会话（video_id）已持久化的实时推理结果。

    只读、按 video_id 查询、供内部大屏回看；不做鉴权（大屏为内部页面）。
    如需对外暴露，请改回 get_current_user 并配置前端 X-API-Key。
    """
    limit = max(1, min(limit, 1000))
    rows = (
        db.execute(
            select(RealtimeFrameResult)
            .where(RealtimeFrameResult.session_id == session_id)
            .order_by(RealtimeFrameResult.frame_id.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    total = db.execute(
        select(func.count())
        .select_from(RealtimeFrameResult)
        .where(RealtimeFrameResult.session_id == session_id)
    ).scalar_one()
    # 标签计数（用于大屏聚合，如 complete/incomplete 数量）
    label_rows = db.execute(
        select(RealtimeFrameResult.label, func.count())
        .where(RealtimeFrameResult.session_id == session_id)
        .group_by(RealtimeFrameResult.label)
    ).all()
    counts = {str(lbl): int(cnt) for lbl, cnt in label_rows}
    return {
        "session_id": session_id,
        "total": int(total),
        "label_counts": counts,
        "items": [
            {
                "frame_id": r.frame_id,
                "model": r.model,
                "status": r.status,
                "label": r.label,
                "confidence": r.confidence,
                "error_message": r.error_message,
                "src_ts": r.src_ts,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


@router.websocket("/ws")
async def realtime_ws(websocket: WebSocket) -> None:
    """大屏订阅：从结果 Stream 读取并推送。可按 session_id 过滤。

    连接时：
    - 若带 session_id：先回看该 session 最近的结果（避免页面晚打开时看不到已有结果）；
    - 之后从当前末尾继续实时推送。
    """
    await websocket.accept()
    session_filter = websocket.query_params.get("session_id")
    last_id = bus.latest_result_id()
    try:
        await websocket.send_json({"type": "connected", "last_id": last_id})

        # 回看：先补发该 session 最近已产生的结果（仅 DB 有持久化时）
        if session_filter:
            try:
                recent = await asyncio.to_thread(_recent_session_results, session_filter, 20)
                for item in recent:
                    await websocket.send_json({"type": "result", "data": item})
            except Exception as exc:  # noqa: BLE001
                logger.warning("ws backfill failed: %s", exc)

        while True:
            # 并发等待「有结果可读」与「客户端断开」两件事，任一先发生即退出循环。
            # 只 await send_json 无法感知断开：uvicorn websockets 后端在连接关闭后
            # send 不会抛 WebSocketDisconnect，导致该 ASGI task 永远不结束，进而
            # 拖住 uvicorn 优雅关闭（_wait_tasks_to_complete 永远等不到 task 完成）。
            read_task = asyncio.ensure_future(
                asyncio.to_thread(bus.read_results, last_id, 50, 1000)
            )
            recv_task = asyncio.ensure_future(websocket.receive_text())
            done, pending = await asyncio.wait(
                (read_task, recv_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()

            # 客户端断开（receive_text 抛 WebSocketDisconnect）→ 退出循环
            if recv_task in done:
                try:
                    recv_task.result()
                except WebSocketDisconnect:
                    break
                except Exception:  # noqa: BLE001
                    break
                # 收到普通客户端消息：非断开，忽略并继续读结果
                continue

            # read_task 先完成：拿到一批结果并推送
            try:
                entries = read_task.result() or []
            except Exception as exc:  # noqa: BLE001
                logger.warning("ws result read failed: %s", exc)
                break

            for msg_id, fields in entries:
                last_id = msg_id
                import json

                data = json.loads(fields.get("data", "{}"))
                if session_filter and data.get("session_id") != session_filter:
                    continue
                await websocket.send_json({"type": "result", "data": data})
    except WebSocketDisconnect:
        return
    except Exception as exc:  # noqa: BLE001
        logger.warning("ws error: %s", exc)
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass


def _recent_session_results(session_id: str, limit: int) -> list[dict]:
    """从 ci_realtime_result 读取某 session 最近的结果，转为 WS 推送格式。"""
    from cloud_inference.app.core.db import get_session_factory
    from cloud_inference.app.models import RealtimeFrameResult

    session = get_session_factory()()
    try:
        rows = (
            session.query(RealtimeFrameResult)
            .filter(RealtimeFrameResult.session_id == session_id)
            .order_by(RealtimeFrameResult.frame_id.desc())
            .limit(limit)
            .all()
        )
        import json as _json

        out = []
        for r in rows:
            try:
                payload = _json.loads(r.payload_json or "{}")
            except Exception:  # noqa: BLE001
                payload = {}
            out.append(
                {
                    "session_id": r.session_id,
                    "frame_id": r.frame_id,
                    "src_ts": r.src_ts,
                    "model": r.model,
                    "status": r.status,
                    "prediction": payload,
                    "error_message": r.error_message or "",
                }
            )
        # 时间正序（旧→新）回放
        out.reverse()
        return out
    finally:
        session.close()
