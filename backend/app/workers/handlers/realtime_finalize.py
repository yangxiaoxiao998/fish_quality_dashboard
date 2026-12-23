"""
realtime_finalize.py - RQ handler：录制结束后的轻量收尾。

实时链路（cloud_inference）在录制过程中已完成检测、跟踪、逐帧标注、五维测量，
并把每条鱼的首帧 crop/mask 与标注帧落盘到 data/jobs/<video_id>/。本 handler 在录制
结束后补上实时链路缺失的部分：

1. 完整性判断（ViT）或按 force_all_complete 跳过 → 整理 complete_match / incomplete_match；
2. 五维指标 + 肥满度 + 体表破损 → measurement CSV；
3. 弓背指标回填；
4. 发布到 data/results/<video_id>/ 并写入 pipeline_state.json（阶段耗时）。

全程不重跑 GPU 检测，避免录制结束后再次争用 GPU/CPU。
"""
from __future__ import annotations

import logging
from typing import Any

from app.repositories import session_repo
from app.repositories.db import SessionLocal
from app.services import algorithm_cli_service, algorithm_result_service

logger = logging.getLogger("realtime_finalize")


def _mark_failed(video_id: str | None, error: str) -> None:
    if not video_id:
        return
    try:
        db = SessionLocal()
        try:
            session_repo.update_video_task_status(
                db,
                video_id=video_id,
                status="failed",
                last_error=(error or "realtime finalize failed")[:2000],
            )
        finally:
            db.close()
    except Exception:
        logger.exception("mark video_task failed: %s", video_id)


def run_realtime_finalize(
    *,
    task_video_id: str | None = None,
    input_video: str = "",
    force_all_complete: bool = False,
) -> dict[str, Any]:
    """录制结束后触发实时收尾。

    返回 dict：ok / video_id / report_result / pipeline_result 等。
    收尾失败**不**覆盖实时推理已写入的 fish 数据，但会记录错误。
    """
    if not task_video_id or not input_video:
        return {
            "ok": False,
            "skipped": True,
            "video_id": task_video_id,
            "error": "task_video_id / input_video is empty",
        }

    result = algorithm_cli_service.run_realtime_finalize_cli(
        video_id=task_video_id,
        input_video=input_video,
        force_all_complete=force_all_complete,
    )

    if not result.get("ok"):
        # 收尾失败：保留实时推理已入库的鱼数据，但记录错误到 video_task。
        error = result.get("error_message") or result.get("stderr") or "realtime finalize failed"
        _mark_failed(task_video_id, error)
        return {
            "ok": False,
            "video_id": task_video_id,
            "status": "failed",
            "error": error,
            "log_path": result.get("log_path"),
            "returncode": result.get("returncode"),
        }

    # 收尾成功：用 pipeline_result.json 全量覆盖导入数据库，
    # 把 crop_image_path / fish_uid / condition_factor / surface_damage_ratio 补全。
    pipeline_result = result.get("pipeline_result") or {}
    import_result: dict[str, Any] = {"ok": False, "error": "skipped"}
    if pipeline_result:
        db = SessionLocal()
        try:
            import_result = algorithm_result_service.import_pipeline_result_payload_to_db(
                db,
                pipeline_result,
                commit=True,
                expected_video_id=task_video_id,
            )
        except Exception as exc:
            logger.exception("import finalize pipeline_result failed: %s", task_video_id)
            import_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        finally:
            db.close()

    if import_result and import_result.get("ok"):
        try:
            db = SessionLocal()
            try:
                session_repo.update_video_task_status(
                    db, video_id=task_video_id, status="done"
                )
            finally:
                db.close()
        except Exception:
            logger.exception("mark video_task done failed: %s", task_video_id)
    else:
        # CLI 成功但入库失败：必须把任务标成 failed，否则会一直停在 processing，
        # 前端持续提示"仍在运行中"。实时推理旧数据仍保留，不删除。
        _mark_failed(
            task_video_id,
            f"finalize import failed: {(import_result or {}).get('error') or 'unknown'}",
        )

    # 生成视频鱼品质报告（DOCX + PDF）。
    report_result: dict[str, Any] = {"ok": False, "skipped": True, "error": "skipped"}
    try:
        from app.workers.handlers.algorithm_video_pipeline import (
            _generate_video_report_after_import,
            _generate_daily_report_after_task,
        )

        report_result = _generate_video_report_after_import(task_video_id)
        daily_report_result = _generate_daily_report_after_task(task_video_id)
    except Exception as exc:
        logger.exception("generate report failed: %s", task_video_id)
        daily_report_result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    return {
        "ok": bool(import_result and import_result.get("ok")),
        "video_id": task_video_id,
        "status": "done",
        "import_result": import_result,
        "report_result": report_result,
        "daily_report_result": daily_report_result,
        "log_path": result.get("log_path"),
        "returncode": result.get("returncode"),
    }
