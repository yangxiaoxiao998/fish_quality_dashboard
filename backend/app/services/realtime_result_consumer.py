"""实时推理结果消费者（把 cloud_inference 实时结果并入主系统业务表）。

设计：
- cloud_inference 只负责推理并把结果写到 Redis Stream
  ``<prefix>:stream:<result_stream>``（默认 db1 / cloud_inference / results）。
- 本消费者（运行在主后端进程内）订阅该 Stream，把逐帧检测结果按 **track_id 汇总**
  单条 upsert 到主系统 ``fish`` 表，并刷新 ``video_task`` 汇总字段。
- 严格复用现有单条 upsert：``pipeline_fish_to_db_fields`` + ``upsert_fish_from_pipeline_item``，
  **不使用** ``import_pipeline_result_payload_to_db`` 的 delete+全量重插。

鱼身份口径（用户已确认）：逐帧 ByteTrack 跟踪，track_id 稳定。
- 仅消费 track_id >= 0 的鱼（-1/-2 为未跟踪/未确认，跳过，避免多鱼挤进同一 fish_id）。
- 每个 track_id 只保留“首次测到完整指标”的代表帧：
  已存在且已有测量值的鱼不再被后续帧覆盖（避免抖动/回退）。
- 指标缺失（未标定 / 测量失败）时状态记为 ``incomplete``；测得指标记为 ``done``。

隔离与安全：
- 只有 video_task 存在的 session 才落库（避免 HTTP 任意 session 触发外键错误）。
- Redis/DB 任何异常都吞掉并计数，绝不影响录制与实时大屏。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Optional

logger = logging.getLogger("realtime_result_consumer")


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


class RealtimeResultConsumer:
    """单线程、daemon、幂等 start/stop 的实时结果消费者。"""

    def __init__(self) -> None:
        self.enabled = _env_bool("FISH_REALTIME_RESULT_CONSUMER_ENABLED", True)
        self.redis_url = os.getenv(
            "FISH_REALTIME_REDIS_URL", "redis://127.0.0.1:6379/1"
        )
        self.prefix = os.getenv("FISH_REALTIME_REDIS_PREFIX", "cloud_inference")
        self.result_stream = os.getenv("FISH_REALTIME_RESULT_STREAM", "results")

        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._running = False
        self._client = None

        self.processed_frames = 0
        self.written_fish = 0
        self.skipped = 0
        self.errors = 0

    @property
    def _stream_key(self) -> str:
        return f"{self.prefix}:stream:{self.result_stream}"

    def start(self) -> None:
        if not self.enabled or self._running:
            return
        try:
            import redis as _redis

            self._client = _redis.Redis.from_url(
                self.redis_url, decode_responses=True
            )
            self._client.ping()
        except Exception as exc:  # noqa: BLE001
            logger.warning("realtime result consumer disabled (redis unavailable): %r", exc)
            self._client = None
            self.enabled = False
            return

        self._stop.clear()
        self._running = True
        self._thread = threading.Thread(
            target=self._loop, name="realtime-result-consumer", daemon=True
        )
        self._thread.start()
        logger.info(
            "realtime result consumer started: stream=%s -> fish/video_task",
            self._stream_key,
        )

    def stop(self) -> None:
        if not self._running:
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self._running = False
        self._thread = None
        logger.info("realtime result consumer stopped")

    # ------------------------------------------------------------------
    def _loop(self) -> None:
        # 从当前末尾开始，只消费新结果，不回放历史积压。
        last_id = "$"
        while not self._stop.is_set():
            try:
                resp = self._client.xread(
                    {self._stream_key: last_id}, count=50, block=1000
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("realtime result xread failed: %r", exc)
                self.errors += 1
                time.sleep(1)
                continue

            for _stream, entries in resp or []:
                for msg_id, fields in entries:
                    last_id = msg_id
                    try:
                        data = json.loads(fields.get("data", "{}"))
                    except Exception:  # noqa: BLE001
                        self.errors += 1
                        continue
                    try:
                        self._handle_result(data)
                    except Exception as exc:  # noqa: BLE001
                        self.errors += 1
                        logger.warning("realtime result handle failed: %r", exc)

    def _handle_result(self, data: dict[str, Any]) -> None:
        session_id = str(data.get("session_id") or "").strip()
        if not session_id:
            return
        prediction = data.get("prediction") or {}
        fish_items = prediction.get("fish") or []
        if not isinstance(fish_items, list) or not fish_items:
            return

        frame_id = data.get("frame_id")
        try:
            frame_index = int(frame_id) if frame_id is not None else None
        except (TypeError, ValueError):
            frame_index = None

        from app.repositories.db import SessionLocal
        from app.repositories.models import Fish, VideoTask
        from app.services.algorithm_result_service import (
            pipeline_fish_to_db_fields,
            upsert_fish_from_pipeline_item,
        )

        measured = 0
        upserted = 0
        db = SessionLocal()
        try:
            task = db.get(VideoTask, session_id)
            if task is None:
                # 非正式录制 session（如手工 HTTP 推帧）：不落主库。
                self.skipped += 1
                return

            for entry in fish_items:
                if not isinstance(entry, dict):
                    continue
                track_id = entry.get("track_id")
                try:
                    track_id = int(track_id)
                except (TypeError, ValueError):
                    continue
                if track_id < 0:
                    self.skipped += 1
                    continue

                has_measure = entry.get("body_length_cm") is not None
                body_length_cm = entry.get("body_length_cm")
                pred_weight_g = entry.get("pred_weight_g")
                # 实时链路未单独回传肥满度，这里按与算法一致的口径补算：
                # condition_factor = 体重(g) / 体长(cm)^3 * 100。
                condition_factor = None
                if body_length_cm is not None and pred_weight_g is not None:
                    try:
                        bl = float(body_length_cm)
                        if bl > 0:
                            condition_factor = round(float(pred_weight_g) / (bl ** 3) * 100.0, 4)
                    except (TypeError, ValueError, ZeroDivisionError):
                        condition_factor = None
                item = {
                    "video_id": session_id,
                    "track_id": track_id,
                    "frame_index": frame_index,
                    "status": "done" if has_measure else "incomplete",
                    "body_length_cm": body_length_cm,
                    "body_length_no_tail_cm": entry.get("body_length_no_tail_cm"),
                    "body_height_cm": entry.get("body_height_cm"),
                    "pred_weight_g": pred_weight_g,
                    "condition_factor": condition_factor,
                    "surface_damage_ratio": entry.get("surface_damage_ratio"),
                }
                fields = pipeline_fish_to_db_fields(item)
                fish_id = fields["fish_id"]

                existing = db.get(Fish, fish_id)
                if (
                    existing is not None
                    and existing.status == "done"
                    and existing.body_length_cm is not None
                ):
                    # 已冻结代表帧的完整测量，后续帧不再覆盖（防抖动/回退）。
                    continue

                upsert_fish_from_pipeline_item(db, item)
                upserted += 1
                if has_measure:
                    measured += 1

            if upserted:
                self._refresh_summary(db, session_id)
                db.commit()
                self.written_fish += upserted
                if measured:
                    self.processed_frames += 1
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _refresh_summary(db: Any, video_id: str) -> None:
        """按 fish 表实时重算 video_task 汇总计数（不改变任务状态）。"""
        from sqlalchemy import func, select
        from app.repositories.models import Fish, VideoTask

        task = db.get(VideoTask, video_id)
        if task is None:
            return
        # SessionLocal 关闭了 autoflush：必须显式 flush 才能让本帧新增的
        # fish 行进入下面按 video_id 的 COUNT 查询，否则汇总会漏算。
        db.flush()
        counts = db.execute(
            select(Fish.status, func.count())
            .where(Fish.video_id == video_id)
            .group_by(Fish.status)
        ).all()
        count_map = {str(row[0]): int(row[1]) for row in counts}
        total = sum(count_map.values())
        task.total_fish = total
        task.processed_fish = total
        task.complete_fish = count_map.get("done", 0) + count_map.get("complete", 0)
        task.incomplete_fish = count_map.get("incomplete", 0)
        task.failed_fish = count_map.get("failed", 0)

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "running": self._running,
            "stream": self._stream_key,
            "processed_frames": self.processed_frames,
            "written_fish": self.written_fish,
            "skipped": self.skipped,
            "errors": self.errors,
        }


_consumer: Optional[RealtimeResultConsumer] = None
_lock = threading.Lock()


def get_realtime_result_consumer() -> RealtimeResultConsumer:
    global _consumer
    if _consumer is None:
        with _lock:
            if _consumer is None:
                _consumer = RealtimeResultConsumer()
    return _consumer
