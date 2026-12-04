"""实时逐帧跟踪 + 标注（与 grounded_sam.mp4 可视化一致）。

复用原算法的：
- ``supervision`` Detections 结构
- ``ByteTrackTracker``（trackers 库）
- ``annotate_frame``（mask 填充 + 轮廓 + 框 + ID + 置信度，完全一致的绘制）

按 session 维护独立跟踪器，逐帧 update，输出与离线 grounded_sam 视频相同的标注帧。
"""

from __future__ import annotations

import logging
import threading
from typing import Any

import numpy as np

logger = logging.getLogger("cloud_inference.annotator")


class _SessionTracker:
    def __init__(self, fps: float, conf_threshold: float = 0.3) -> None:
        from trackers import ByteTrackTracker

        # 阈值与实时检测阈值对齐：分流阈值、激活阈值、高置信阈值统一取配置值，
        # 保证被 predict_batch(threshold) 保留下来的检测都能进入跟踪并形成稳定 track_id。
        self.tracker = ByteTrackTracker(
            lost_track_buffer=30,
            frame_rate=fps,
            track_activation_threshold=conf_threshold,
            minimum_consecutive_frames=1,
            minimum_iou_threshold=0.1,
            high_conf_det_threshold=conf_threshold,
        )
        self.last_frame_id = -1


class RealtimeAnnotator:
    """按 session 维护 ByteTrack，逐帧生成标注帧。"""

    def __init__(self, fps: float = 10.0, mask_alpha: float = 0.35, track_conf_threshold: float = 0.3) -> None:
        self.fps = fps
        self.mask_alpha = mask_alpha
        self.track_conf_threshold = track_conf_threshold
        self._sessions: dict[str, _SessionTracker] = {}
        self._lock = threading.Lock()
        self._sv = None
        self._annotate = None
        self._model_stub = None

    def _ensure_imports(self) -> None:
        if self._sv is not None:
            return
        import supervision as sv
        import algorithms.core.grounded_sam_mmdet_batch_fix as gsm

        # 让分流阈值与实时检测阈值对齐（默认 0.3）：离线默认 0.6 会把实时低置信鱼
        # 全部归为“未跟踪(-2)”，导致无法形成稳定 track_id。
        gsm.TRACKING_INPUT_CONFIDENCE_THRESHOLD = self.track_conf_threshold

        self._sv = sv
        self._annotate = gsm.annotate_frame
        self._split = gsm.split_detections_for_tracking
        self._merge = gsm.merge_tracked_and_untracked_detections

        class _ModelStub:
            class_names = ["fish"]

        self._model_stub = _ModelStub()

    def _get_session(self, session_id: str) -> _SessionTracker:
        with self._lock:
            s = self._sessions.get(session_id)
            if s is None:
                s = _SessionTracker(self.fps, self.track_conf_threshold)
                self._sessions[session_id] = s
            return s

    def drop_session(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)

    def track(
        self, session_id: str, frame_id: int, det_arrays: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], Any | None]:
        """只做 ByteTrack 跟踪（必须串行、快），返回 (fish_out, merged_detections)。

        - fish_out：带 track_id 的鱼列表（供测量/持久化）。
        - merged_detections：sv.Detections（含 tracker_id/mask），供后台渲染线程画标注帧。
          无检测时为 None。
        """
        self._ensure_imports()
        sv = self._sv
        session = self._get_session(session_id)

        xyxy = det_arrays.get("xyxy")
        if xyxy is None or len(xyxy) == 0:
            empty = sv.Detections.empty()
            session.tracker.update(empty)
            session.last_frame_id = frame_id
            return [], None

        conf = det_arrays.get("confidence")
        class_id = det_arrays.get("class_id")
        mask = det_arrays.get("mask")

        detections = sv.Detections(
            xyxy=np.asarray(xyxy, dtype=np.float32),
            confidence=np.asarray(conf, dtype=np.float32) if conf is not None else None,
            class_id=np.asarray(class_id, dtype=np.int64) if class_id is not None else None,
            mask=np.asarray(mask, dtype=bool) if mask is not None else None,
        )

        tracking_candidates, untracked = self._split(detections)
        tracked = session.tracker.update(tracking_candidates)
        merged = self._merge(tracked, untracked)

        fish_out: list[dict[str, Any]] = []
        tracker_ids = (
            np.asarray(merged.tracker_id, dtype=np.int64)
            if merged.tracker_id is not None
            else np.full(len(merged), -1, dtype=np.int64)
        )
        for k in range(len(merged)):
            b = merged.xyxy[k]
            entry: dict[str, Any] = {
                "bbox": [float(b[0]), float(b[1]), float(b[2]), float(b[3])],
                "confidence": float(merged.confidence[k]) if merged.confidence is not None else None,
                "track_id": int(tracker_ids[k]),
            }
            if merged.mask is not None:
                entry["mask"] = (np.asarray(merged.mask[k], dtype=np.uint8) * 255)
            fish_out.append(entry)

        session.last_frame_id = frame_id
        return fish_out, merged

    def render(self, frame_bgr: np.ndarray, detections: Any) -> np.ndarray:
        """纯画框（annotate_frame），无跟踪状态，线程安全、可异步调用。"""
        self._ensure_imports()
        if detections is None:
            return frame_bgr
        return self._annotate(
            frame_bgr.copy(), detections, self._model_stub, self.mask_alpha
        )

    def annotate(
        self, session_id: str, frame_id: int, frame_bgr: np.ndarray,
        det_arrays: dict[str, Any],
    ) -> tuple[np.ndarray, list[dict[str, Any]]]:
        """对一帧做跟踪 + 标注，返回 (标注后的 BGR 帧, 带 track_id 的鱼列表)。

        保留用于向后兼容；实时链路已改用 track() + 异步 render()。
        """
        fish_out, merged = self.track(session_id, frame_id, det_arrays)
        annotated = self.render(frame_bgr, merged)
        return annotated, fish_out
