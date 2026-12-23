"""实时推理 worker（检测 → 指标编排）。

流程（每帧）：
  1. 解码 JPEG → RGB
  2. rfdetr_detect 检测鱼体（bbox + mask + confidence）
  3. 对每条检测到的鱼：
     - 裁 crop 图 + 剪 mask
     - fish_measure 计算体长/去尾体长/体高/体重（需 mm_per_pixel 标定）
     - （可选）vit_completeness 判定完整性
  4. 组装结果（含 bbox + 每条鱼指标）→ 写结果 Stream + WebSocket 广播 + 落库 ci_realtime_result

计算资源由常驻引擎统一管理（模型只加载一次，多用户/session 共享）。
mm_per_pixel 从系统标定文件读取；缺失时降级为“仅检测 + 完整性”，跳过测量并在结果中注明。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import queue
import threading
import time
from collections import defaultdict
from typing import Any

import numpy as np
from PIL import Image

from cloud_inference.app.core.config import get_settings
from cloud_inference.app.core.db import session_scope
from cloud_inference.app.engine.adapters.base import BatchItem
from cloud_inference.app.engine.engine import get_engine
from cloud_inference.app.models import RealtimeFrameResult
from cloud_inference.app.realtime import bus
from cloud_inference.app.realtime.annotator import RealtimeAnnotator

logger = logging.getLogger("cloud_inference.realtime")


def _b64_to_pil(b64: str) -> Image.Image | None:
    try:
        raw = base64.b64decode(b64.split(",", 1)[-1])
        img = Image.open(io.BytesIO(raw))
        img.load()
        return img.convert("RGB")
    except Exception:  # noqa: BLE001
        return None


def _pil_to_b64(img: Image.Image, fmt: str = "JPEG") -> str:
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _np_to_b64_mask(mask: np.ndarray) -> str:
    arr = (mask.astype(np.uint8) > 0).astype(np.uint8) * 255
    img = Image.fromarray(arr, mode="L")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class RealtimeWorker:
    def __init__(self) -> None:
        self.settings = get_settings()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._processed = 0
        self._errors = 0
        self._detected_fish = 0
        self._measure_ok = 0
        self._measure_cached = 0
        # 每条鱼(track_id)只测一次：session_id -> {track_id: 测量结果}
        self._measure_cache: dict[str, dict[int, dict[str, Any]]] = {}
        self._measure_cache_lock = threading.Lock()
        self._max_measure_sessions = 16
        # 跨批跟踪衔接：session_id -> (上一批末帧 fields, 上一批末帧 PIL 图)
        # 相邻批重叠 1 帧，下一批开头重放上一批末帧，保证 ByteTrack 轨迹在批边界不断裂。
        self._session_overlap: dict[str, tuple[dict, Any]] = {}
        self._overlap_lock = threading.Lock()
        self._mm_per_pixel = self._load_mm_per_pixel()
        try:
            import sys
            project_root = str(self.settings.project_root)
            algorithms_root = str(self.settings.algorithms_root)
            for p in (project_root, algorithms_root):
                if p not in sys.path:
                    sys.path.insert(0, p)
        except Exception:  # noqa: BLE001
            pass
        # 传送带透视矫正：整帧 warp 到标定画布，只展示传送带区域（裁掉画外杂物）。
        # 缺标定 / 矩阵无效 / 配置关闭时，_belt_warp() 返回 None，退化为整幅原图。
        self._belt_warp_cache = self._load_belt_warp()
        self._annotator = RealtimeAnnotator(
            fps=self.settings.realtime_track_fps,
            mask_alpha=self.settings.realtime_mask_alpha,
            track_conf_threshold=self.settings.realtime_detect_threshold,
        )
        # 标注渲染已改为**同步**（随结构化结果一起、同一线程、同一消息内发布），
        # 从根本上消除异步渲染带来的三类问题：
        #   1. 跳帧：异步线程"保最新丢中间帧"导致大量帧从未渲染；
        #   2. 回溯：多渲染线程完成顺序不定，旧帧晚于新帧发布，且 src_ts 缺失；
        #   3. 慢：渲染队列堆积 + 结构化/标注两条消息各自乱序。
        # 同步模式下，检测主循环逐帧「track + 画框 + JPEG + 发布」，保证
        # frame_id / src_ts 严格有序、无重复、无乱序，且每条结果自带正确时间戳。
        self._render_dropped = 0
        self._rendered = 0
        self._annotate_skipped = 0
        # 阶段耗时统计（毫秒）：分桶累计，用于端到端时间分析。
        # 键：b64_decode / detect / annotate / jpeg_encode / measure_crop / measure / publish / persist
        self._stage_ms: dict[str, list[float]] = defaultdict(list)
        self._stage_max_samples = 600
        self._measure_async_queue: "queue.Queue[tuple[str, int, BatchItem] | None]" = queue.Queue(maxsize=256)
        self._measure_threads: list[threading.Thread] = []
        self._measure_stop = threading.Event()
        self._measure_submitted = 0
        # 录制中落盘去重：每个 session 已落盘首帧的 track_id（保证一条鱼只存一帧）。
        self._persisted_tracks: dict[str, set[int]] = {}
        self._persisted_tracks_lock = threading.Lock()
        self._start_measure_workers()

    # ------------------------------------------------------------------
    # 录制中落盘：把每条鱼首帧 crop/mask 与标注帧写到 data/jobs/<video_id>/，
    # 作为录制结束后「轻量收尾」（完整性/肥满度/grounded_sam.mp4）的输入。
    # 只做少量磁盘 IO，不做任何 CPU/GPU 密集计算。
    # ------------------------------------------------------------------
    def _media_output_dirs(self, video_id: str):
        if not getattr(self.settings, "realtime_persist_media", True):
            return None, None
        if not video_id:
            return None, None
        try:
            import sys
            project_root = str(self.settings.project_root)
            algorithms_root = str(self.settings.algorithms_root)
            for p in (project_root, algorithms_root):
                if p not in sys.path:
                    sys.path.insert(0, p)
            from config.paths import (
                ensure_dir,
                video_annotated_frames_dir,
                video_first_match_dir,
            )
            first = video_first_match_dir(video_id)
            annotated = video_annotated_frames_dir(video_id)
            ensure_dir(first)
            ensure_dir(annotated)
            return first, annotated
        except Exception as exc:  # noqa: BLE001
            logger.warning("media persist dirs failed: %s", exc)
            return None, None

    def _record_stage(self, name: str, ms: float) -> None:
        """记录一次阶段耗时（毫秒），供 stats() 输出分桶统计。"""
        try:
            buf = self._stage_ms[name]
            if len(buf) < self._stage_max_samples:
                buf.append(ms)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    def _load_mm_per_pixel(self) -> float | None:
        try:
            import sys
            project_root = str(self.settings.project_root)
            algorithms_root = str(self.settings.algorithms_root)
            for p in (project_root, algorithms_root):
                if p not in sys.path:
                    sys.path.insert(0, p)
            from algorithms.core.calibration_config import load_mm_per_pixel
            v = load_mm_per_pixel()
            if v:
                logger.info("realtime mm_per_pixel from calibration: %s", v)
            else:
                logger.warning(
                    "realtime: no calibration mm_per_pixel found; "
                    "measurement will be skipped until calibration is done"
                )
            return v
        except Exception as exc:  # noqa: BLE001
            logger.warning("realtime: load mm_per_pixel failed: %s", exc)
            return None

    def _load_belt_warp(self) -> dict[str, Any] | None:
        """读取系统标定透视矩阵与输出画布尺寸，供整帧矫正到传送带区域。

        返回 dict(matrix, width, height) 或 None（无标定/矩阵无效/开关关闭）。
        纯读取，绝不写任何配置；失败静默退化，不影响现有检测链路。
        """
        if not getattr(self.settings, "realtime_warp_to_belt", True):
            return None
        try:
            import json as _json
            import numpy as _np

            from algorithms.core.calibration_config import (
                candidate_transform_json_paths,
                normalize_transform_matrix,
            )

            for path in candidate_transform_json_paths():
                if not path.exists():
                    continue
                try:
                    data = _json.loads(path.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(data, dict):
                    continue
                try:
                    matrix = normalize_transform_matrix(
                        data.get("transform_matrix")
                    )
                except Exception:  # noqa: BLE001
                    continue
                out_w = data.get("output_width")
                out_h = data.get("output_height")
                if out_w is None:
                    out_w = data.get("pixel_length")
                if out_h is None:
                    out_h = data.get("vertical_distance")
                try:
                    out_w = int(out_w)
                    out_h = int(out_h)
                except (TypeError, ValueError):
                    out_w = None
                    out_h = None
                if not out_w or not out_h or out_w <= 0 or out_h <= 0:
                    logger.warning(
                        "realtime belt warp: calibration missing output size in %s",
                        path,
                    )
                    return None
                matrix_np = _np.asarray(matrix, dtype=_np.float32)
                margin = self._load_belt_margins(data, out_w, out_h)
                logger.info(
                    "realtime belt warp enabled: %dx%d from %s (crop margins="
                    "l%d r%d t%d b%d)",
                    out_w,
                    out_h,
                    path,
                    margin["left"],
                    margin["right"],
                    margin["top"],
                    margin["bottom"],
                )
                return {
                    "matrix": matrix_np,
                    "width": out_w,
                    "height": out_h,
                    "margin": margin,
                }
        except Exception as exc:  # noqa: BLE001
            logger.warning("realtime belt warp: load failed: %s", exc)
        return None

    @staticmethod
    def _load_belt_margins(
        data: dict, out_w: int, out_h: int
    ) -> dict[str, int]:
        """从标定 JSON 读取展示裁剪边距；缺失/非法时全 0（不裁剪）。

        画布 = 传送带本体 + 安全边距。``canvas_margin_*`` 是标定直接写入的
        边距像素；老配置缺失时用 ``pixel_length``/``vertical_distance``
        反推：belt = output - 2 * margin。
        """

        def _as_int(value: Any) -> int:
            try:
                v = int(value)
            except (TypeError, ValueError):
                return 0
            return v if v > 0 else 0

        left = _as_int(data.get("canvas_margin_left_px"))
        right = _as_int(data.get("canvas_margin_right_px"))
        top = _as_int(data.get("canvas_margin_top_px"))
        bottom = _as_int(data.get("canvas_margin_bottom_px"))

        if left == 0 and right == 0 and top == 0 and bottom == 0:
            belt_w = _as_int(data.get("pixel_length"))
            belt_h = _as_int(data.get("vertical_distance"))
            if 0 < belt_w < out_w:
                left = right = (out_w - belt_w) // 2
            if 0 < belt_h < out_h:
                top = bottom = (out_h - belt_h) // 2

        # 防御：裁剪后必须至少保留 2px。
        if left + right >= out_w:
            left = right = 0
        if top + bottom >= out_h:
            top = bottom = 0
        return {"left": left, "right": right, "top": top, "bottom": bottom}

    def _warp_frame_to_belt(self, img: Image.Image) -> Image.Image:
        """把整帧透视矫正到传送带画布；未启用/失败时原样返回。"""
        spec = self._belt_warp_cache
        if not spec:
            return img
        try:
            import cv2
            import numpy as np

            arr = np.asarray(img.convert("RGB"))
            warped = cv2.warpPerspective(
                arr,
                spec["matrix"],
                (spec["width"], spec["height"]),
                flags=cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=(0, 0, 0),
            )
            return Image.fromarray(warped, mode="RGB")
        except Exception as exc:  # noqa: BLE001
            logger.warning("realtime belt warp: frame warp failed: %s", exc)
            return img

    def start(self) -> None:
        bus.ensure_group()
        self._thread = threading.Thread(
            target=self._loop, name="realtime-worker", daemon=True
        )
        self._thread.start()
        logger.info("realtime worker started (detect=%s)", self.settings.realtime_detect)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._measure_stop.set()
        try:
            for _ in self._measure_threads:
                self._measure_async_queue.put_nowait(None)
        except Exception:  # noqa: BLE001
            pass
        for t in self._measure_threads:
            t.join(timeout=5)

    # ------------------------------------------------------------------
    # 异步测量
    # ------------------------------------------------------------------
    def _start_measure_workers(self) -> None:
        if not getattr(self.settings, "realtime_measure_async", True):
            return
        n = max(1, int(getattr(self.settings, "realtime_measure_workers", 2)))
        for i in range(n):
            t = threading.Thread(
                target=self._measure_loop, name=f"realtime-measure-{i}", daemon=True
            )
            t.start()
            self._measure_threads.append(t)

    def _measure_loop(self) -> None:
        engine = get_engine()
        while not self._measure_stop.is_set():
            try:
                item = self._measure_async_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            session_id, track_id, batch_item = item
            try:
                outs = engine.predict("fish_measure", [batch_item])
                out = outs[0] if outs else {}
                if out.get("status") == "done":
                    values = {
                        "body_length_cm": out.get("body_length_cm"),
                        "body_length_no_tail_cm": out.get("body_length_no_tail_cm"),
                        "body_height_cm": out.get("body_height_cm"),
                        "pred_weight_g": out.get("pred_weight_g"),
                    }
                    with self._measure_cache_lock:
                        cache = self._measure_cache.setdefault(session_id, {})
                        cache[int(track_id)] = values
                    self._measure_ok += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("async measure failed: %s", exc)

    def _submit_measure(self, session_id: str, track_id: int, batch_item: BatchItem) -> None:
        """把一条新鱼的测量提交后台线程池。"""
        if not getattr(self.settings, "realtime_measure_async", True):
            return
        try:
            self._measure_async_queue.put_nowait((session_id, track_id, batch_item))
            self._measure_submitted += 1
        except queue.Full:
            pass

    # ------------------------------------------------------------------
    def _loop(self) -> None:
        engine = get_engine()
        nogroup_retries = 0
        while not self._stop.is_set():
            # 积压保护（读取前裁剪）：消费能力跟不上生产时，frames 流会持续积压，
            # 历史旧帧会优先占满 xreadgroup 的消费窗口，把端到端延迟拉到
            # 「历史积压时长」（这是初始延迟一分多钟 + 随时间变慢/跳帧的根因）。
            # 在读取前直接把 frames 流剪到只保留最新 realtime_backlog_keep_latest
            # 帧：旧帧被 XTRIM 物理删除，不再进入消费组，延迟被收敛到单批计算时延，
            # 且队列长度被钉在上限附近，不会随时间无限增长。
            try:
                bus.trim_frame_stream_to(
                    keep_latest=self.settings.realtime_backlog_keep_latest
                )
            except Exception:  # noqa: BLE001
                pass

            try:
                block_ms = int(self.settings.realtime_detect_batch_wait_s * 1000)
                entries = bus.read_frames_blocking(
                    count=self.settings.realtime_detect_batch, block_ms=block_ms
                )
                nogroup_retries = 0
            except Exception as exc:  # noqa: BLE001
                msg = str(exc)
                # 消费组/流可能因清理或重启丢失，自愈重建，避免永久 NOGROUP 死循环
                if "NOGROUP" in msg or "no such key" in msg.lower():
                    nogroup_retries += 1
                    try:
                        bus.ensure_group()
                    except Exception:  # noqa: BLE001
                        pass
                    if nogroup_retries % 10 == 1:
                        logger.warning(
                            "read_frames NOGROUP, recreated consumer group (retry=%d)",
                            nogroup_retries,
                        )
                    time.sleep(0.5)
                    continue
                logger.warning("read_frames failed: %s", exc)
                time.sleep(1)
                continue

            if not entries:
                continue

            # 攒批：把本批读到的帧按 session 分组，逐 session 送检测批推理。
            # 这里简单按读取顺序累积，直到达到 realtime_detect_batch 或读完本批。
            # 每帧处理失败不影响 ACK（避免重复消费死循环）。
            self._process_batch(engine, entries)
            for msg_id, _fields in entries:
                bus.ack_frame(msg_id)

    # ------------------------------------------------------------------
    def _process_batch(self, engine, entries: list[tuple[str, dict]]) -> None:
        """对一批帧做批量检测 + 逐帧跟踪/标注/测量。

        检测按批（rfdetr_detect 一次推理 realtime_detect_batch 张图），
        跟踪/标注/测量仍逐帧串行（ByteTrack 需要顺序帧、测量按 track_id 去重）。
        """
        items: list[tuple[str, dict]] = []
        for msg_id, fields in entries:
            items.append((msg_id, fields))

        # 按 session 分组，保证同 session 帧顺序送入 ByteTrack
        from collections import defaultdict

        by_session: dict[str, list[dict]] = defaultdict(list)
        for msg_id, fields in items:
            by_session[fields.get("session_id", "")].append(fields)

        for session_id, sess_fields in by_session.items():
            self._process_session_batch(engine, session_id, sess_fields)

    def _process_session_batch(self, engine, session_id: str, fields_list: list[dict]) -> None:
        """同一 session 的一批帧：先批量检测，再逐帧跟踪/标注/测量。

        相邻批重叠 1 帧：本批开头先重放上一批末帧（同一 session），保证 ByteTrack
        轨迹在批边界不断裂。重放帧只用于跟踪衔接，不重复发布结果/落库。
        """
        batch_size = max(1, self.settings.realtime_detect_batch)
        overlap = max(0, min(int(self.settings.realtime_batch_overlap), batch_size - 1))

        # 取出上一批末帧（用于重叠）
        prev_fields, prev_img = None, None
        with self._overlap_lock:
            prev = self._session_overlap.get(session_id)
            if prev is not None:
                prev_fields, prev_img = prev

        # 合并重叠帧 + 新帧，再按 batch_size 切分
        combined: list[tuple[dict, Any]] = []
        if prev_fields is not None and prev_img is not None:
            combined.append((prev_fields, prev_img))
        for fields in fields_list:
            t0 = time.perf_counter()
            img = _b64_to_pil(fields.get("jpeg_b64", ""))
            self._record_stage("b64_decode", (time.perf_counter() - t0) * 1000)
            if img is None:
                self._errors += 1
                continue
            img = self._warp_frame_to_belt(img)
            combined.append((fields, img))

        # 按 batch_size 切分
        for start in range(0, len(combined), batch_size):
            chunk = combined[start : start + batch_size]
            if not chunk:
                continue
            fields_imgs = [c for c in chunk]
            images = [img for _f, img in fields_imgs]
            fields = [f for f, _img in fields_imgs]

            # 批量检测
            det_outs: list[dict] = []
            if self.settings.realtime_detect:
                items = [
                    BatchItem(
                        image=img,
                        params={"threshold": self.settings.realtime_detect_threshold},
                    )
                    for img in images
                ]
                t0 = time.perf_counter()
                det_outs = engine.predict("rfdetr_detect", items)
                detect_ms = (time.perf_counter() - t0) * 1000
                # 记录到批内每一帧（均摊）
                for _ in images:
                    self._record_stage("detect", detect_ms / len(images))
            else:
                det_outs = engine.predict(
                    self.settings.realtime_model,
                    [BatchItem(image=img) for img in images],
                )

            # 逐帧处理。首帧若是重放的重叠帧，只跑跟踪（不发布结果/落库）。
            is_overlap_frame = prev_fields is not None and prev_img is not None
            for i, fields_item in enumerate(fields):
                img = images[i]
                frame_id = int(fields_item.get("frame_id", "0") or 0)
                src_ts = float(fields_item.get("ts", "0") or 0)
                det_out = det_outs[i] if i < len(det_outs) else {}
                skip_publish = is_overlap_frame and i == 0

                try:
                    self._process_frame(
                        engine, session_id, frame_id, src_ts, img, det_out,
                        skip_publish=skip_publish,
                    )
                except Exception as exc:  # noqa: BLE001
                    self._errors += 1
                    logger.warning("process frame failed: %s", exc)

            # 记住本批末帧，供下一批重叠
            last_fields, last_img = fields_imgs[-1]
            with self._overlap_lock:
                self._session_overlap[session_id] = (last_fields, last_img)
            prev_fields, prev_img = None, None  # 之后批次不再做重放标记

    def _process_frame(
        self, engine, session_id: str, frame_id: int, src_ts: float,
        img: Image.Image, det_out: dict, skip_publish: bool = False,
    ) -> None:
        model_used = "rfdetr_detect" if self.settings.realtime_detect else self.settings.realtime_model
        fish_results: list[dict[str, Any]] = []
        status = "done"
        err = ""
        annotated_jpeg_b64: str | None = None

        if self.settings.realtime_detect:
            if det_out.get("status") != "done":
                status = "failed"
                err = det_out.get("error_message", "detect failed")
            else:
                try:
                    # 统计裁剪：先剔除与传送带矩形无交集的检测，让跟踪/计数/
                    # 测量/落盘都只针对传送带内（含跨边）的鱼。
                    det_arrays = self._filter_det_arrays_to_belt(
                        det_out.get("det_arrays") or {}
                    )
                    # 同步渲染：track + 画框 + JPEG 编码 + 随本帧结构化结果一起发布。
                    # 保证 frame_id / src_ts 严格有序、无跳帧、无回溯。
                    t0 = time.perf_counter()
                    annotated_jpeg_b64, tracked_fish = self._annotate_frame(
                        session_id, frame_id, img, det_arrays
                    )
                    self._record_stage("annotate", (time.perf_counter() - t0) * 1000)
                    t0 = time.perf_counter()
                    fish_results = self._measure_fish(
                        engine, img, tracked_fish, session_id, frame_id
                    )
                    self._record_stage("measure", (time.perf_counter() - t0) * 1000)
                    self._rendered += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning("annotate/track failed, fallback to detect-only: %s", exc)
                    fallback_fish = self._filter_fish_to_belt(
                        det_out.get("fish", [])
                    )
                    fish_results = self._measure_fish(
                        engine, img, fallback_fish, session_id, frame_id
                    )
                self._detected_fish += len(fish_results)
        else:
            # 分类模式：det_out 已由引擎返回
            status = det_out.get("status", "done")
            err = det_out.get("error_message", "")
            fish_results = []

        self._processed += 1
        prediction: dict[str, Any] = {
            "fish": fish_results,
            "fish_count": len(fish_results),
            "measure_enabled": self._mm_per_pixel is not None,
            "frame_width": img.size[0],
            "frame_height": img.size[1],
        }
        if annotated_jpeg_b64:
            prediction["annotated_frame_b64"] = annotated_jpeg_b64
        if not self.settings.realtime_detect:
            prediction.update({k: v for k, v in det_out.items() if k not in ("status", "error_message")})

        # 重叠帧只用于跟踪衔接，不发布结果、不落库（避免重复帧推给大屏）
        if skip_publish:
            return

        result = {
            "session_id": session_id,
            "frame_id": frame_id,
            "src_ts": src_ts,
            "model": model_used,
            "status": status,
            "prediction": prediction,
            "error_message": err,
        }
        t0 = time.perf_counter()
        try:
            bus.publish_result(result)
        except Exception as exc:  # noqa: BLE001
            logger.warning("publish_result failed: %s", exc)
        self._record_stage("publish", (time.perf_counter() - t0) * 1000)
        t0 = time.perf_counter()
        self._persist(result, prediction)
        self._record_stage("persist", (time.perf_counter() - t0) * 1000)

    def _annotate_frame(
        self, session_id: str, frame_id: int, img: Image.Image,
        det_arrays: dict,
    ) -> tuple[str | None, list[dict[str, Any]]]:
        """逐帧跟踪 + 原算法标注，返回 (标注帧 JPEG base64, 带 track_id 的鱼列表)。

        跟踪始终逐帧执行（ByteTrack 依赖顺序帧）；仅「画框 + JPEG 编码」按
        realtime_annotate_every 节流：非渲染帧只跑 track()（不画框、不编码），
        省去逐帧 annotate_frame 绘制 + cv2.imencode 的 CPU 串行开销。前端用最近
        一张标注帧保持画面。
        """
        import cv2

        rgb = np.asarray(img.convert("RGB"))
        frame_bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)

        every = max(1, int(getattr(self.settings, "realtime_annotate_every", 1)))
        if every > 1 and frame_id % every != 0:
            # 只跟踪不渲染：track() 返回带 track_id 的鱼列表，merged 不用于画框
            tracked_fish, _merged = self._annotator.track(
                session_id, frame_id, det_arrays
            )
            self._annotate_skipped += 1
            return None, tracked_fish

        annotated_bgr, tracked_fish = self._annotator.annotate(
            session_id, frame_id, frame_bgr, det_arrays
        )
        # 展示裁剪：只保留传送带矩形，去掉标定安全边距。检测/坐标仍基于整画布，
        # 因此测量与跨边鱼不受影响；这里只影响编码与落盘的展示帧。
        annotated_bgr = self._crop_to_belt(annotated_bgr)
        # 转 JPEG base64
        ok, enc = cv2.imencode(".jpg", annotated_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        b64 = base64.b64encode(enc.tobytes()).decode("ascii") if ok else None
        # 录制中落盘标注帧，供录制结束后合成 grounded_sam.mp4（不额外编码，直接写 JPEG）
        self._persist_annotated_frame(session_id, frame_id, annotated_bgr)
        return b64, tracked_fish

    def _belt_bounds(self, width: int, height: int) -> tuple[float, float, float, float] | None:
        """传送带矩形在整画布坐标系内的 (x1, y1, x2, y2)。

        未启用统计裁剪 / 无标定 / 无 margin 时返回 None（不过滤）。
        """
        if not getattr(self.settings, "realtime_count_belt_only", True):
            return None
        spec = self._belt_warp_cache
        if not spec:
            return None
        margin = spec.get("margin")
        if not margin:
            return None
        x1 = float(margin["left"])
        y1 = float(margin["top"])
        x2 = float(width - margin["right"])
        y2 = float(height - margin["bottom"])
        if x2 - x1 < 2 or y2 - y1 < 2:
            return None
        return x1, y1, x2, y2

    @staticmethod
    def _box_intersects(
        bbox: Any, bounds: tuple[float, float, float, float]
    ) -> bool:
        """bbox 与传送带矩形是否有交集（任一重叠即保留）。"""
        try:
            bx1, by1, bx2, by2 = [float(v) for v in bbox[:4]]
        except (TypeError, ValueError, IndexError):
            return False
        x1, y1, x2, y2 = bounds
        return bx1 <= x2 and bx2 >= x1 and by1 <= y2 and by2 >= y1

    def _filter_det_arrays_to_belt(self, det_arrays: dict) -> dict:
        """只保留与传送带矩形有交集的检测（供跟踪/计数/测量）。

        判定为 bbox 与传送带矩形重叠即保留，因此横跨传送带边缘、部分落在
        安全边距带里的鱼仍会计入；完全落在带外（无交集）的才丢弃。
        无坐标/未启用时原样返回。
        """
        if not det_arrays:
            return det_arrays
        xyxy = det_arrays.get("xyxy")
        if xyxy is None or len(xyxy) == 0:
            return det_arrays
        try:
            arr = np.asarray(xyxy, dtype=np.float32)
        except Exception:  # noqa: BLE001
            return det_arrays
        spec = self._belt_warp_cache
        width = int(spec["width"]) if spec else None
        height = int(spec["height"]) if spec else None
        if not width or not height:
            return det_arrays
        bounds = self._belt_bounds(width, height)
        if bounds is None:
            return det_arrays
        x1, y1, x2, y2 = bounds
        keep = (
            (arr[:, 0] <= x2)
            & (arr[:, 2] >= x1)
            & (arr[:, 1] <= y2)
            & (arr[:, 3] >= y1)
        )
        if bool(keep.all()):
            return det_arrays
        if not bool(keep.any()):
            out = dict(det_arrays)
            out["xyxy"] = arr[:0]
            for key in ("confidence", "class_id"):
                value = det_arrays.get(key)
                if value is not None:
                    out[key] = np.asarray(value)[:0]
            mask = det_arrays.get("mask")
            if mask is not None:
                out["mask"] = np.asarray(mask)[:0]
            return out
        out = dict(det_arrays)
        out["xyxy"] = arr[keep]
        for key in ("confidence", "class_id"):
            value = det_arrays.get(key)
            if value is not None:
                out[key] = np.asarray(value)[keep]
        mask = det_arrays.get("mask")
        if mask is not None:
            out["mask"] = np.asarray(mask)[keep]
        return out

    def _filter_fish_to_belt(self, fish_list: list[dict]) -> list[dict]:
        """fallback 模式：按 bbox 与传送带矩形是否有交集过滤鱼列表。"""
        if not fish_list:
            return fish_list
        spec = self._belt_warp_cache
        if not spec:
            return fish_list
        bounds = self._belt_bounds(int(spec["width"]), int(spec["height"]))
        if bounds is None:
            return fish_list
        return [f for f in fish_list if self._box_intersects(f.get("bbox"), bounds)]

    def _crop_to_belt(self, annotated_bgr):
        """按标定安全边距裁掉传送带以外区域，只保留传送带矩形。

        未启用 / 无标定 / 无 margin / 尺寸不匹配时原样返回，绝不破坏展示。
        """
        if not getattr(self.settings, "realtime_crop_to_belt", True):
            return annotated_bgr
        spec = self._belt_warp_cache
        if not spec:
            return annotated_bgr
        margin = spec.get("margin")
        if not margin:
            return annotated_bgr
        left = margin["left"]
        right = margin["right"]
        top = margin["top"]
        bottom = margin["bottom"]
        if left == 0 and right == 0 and top == 0 and bottom == 0:
            return annotated_bgr
        try:
            h, w = annotated_bgr.shape[:2]
            x1 = left
            y1 = top
            x2 = w - right
            y2 = h - bottom
            if x2 - x1 < 2 or y2 - y1 < 2:
                return annotated_bgr
            return annotated_bgr[y1:y2, x1:x2].copy()
        except Exception as exc:  # noqa: BLE001
            logger.warning("realtime belt crop failed: %s", exc)
            return annotated_bgr

    def _persist_annotated_frame(
        self, session_id: str, frame_id: int, annotated_bgr,
    ) -> None:
        if not getattr(self.settings, "realtime_persist_media", True):
            return
        try:
            _first, annotated_dir = self._media_output_dirs(session_id)
            if annotated_dir is None:
                return
            from config.naming import make_annotated_frame_name
            import cv2
            target = annotated_dir / make_annotated_frame_name(int(frame_id))
            if not target.exists():
                cv2.imwrite(str(target), annotated_bgr)
        except Exception as exc:  # noqa: BLE001
            logger.warning("persist annotated frame failed: %s", exc)

    def _persist_fish_sample(
        self, session_id: str, track_id: int, frame_id: int,
        crop, sub_mask,
    ) -> None:
        """落盘每条鱼的首帧 crop/mask（同一 track_id 只保留一帧）。

        关键：离线 pipeline 按 ``data/jobs/<id>/crop_images/first_match`` 里的
        crop/mask 对判定"一条鱼"。若这里每个 track_id 的每一帧都落盘，收尾阶段会
        把同一条鱼的多帧当成多条鱼，导致 CSV 出现重复 ``fish_id``，入库时
        （import_pipeline_result_payload_to_db 的 duplicate fish_id 校验）直接失败。
        因此每个 session 的每个 track_id 只落盘一次首帧。
        """
        if not getattr(self.settings, "realtime_persist_media", True):
            return
        if track_id is None or int(track_id) < 0:
            return
        tid = int(track_id)
        try:
            with self._persisted_tracks_lock:
                persisted = self._persisted_tracks.setdefault(session_id, set())
                if tid in persisted:
                    return
                persisted.add(tid)
                # 防止集合随 session 无界增长：超过上限时丢弃最旧的 session。
                while len(self._persisted_tracks) > self._max_measure_sessions:
                    oldest = next(iter(self._persisted_tracks))
                    if oldest == session_id:
                        break
                    self._persisted_tracks.pop(oldest, None)
            first_dir, _ann = self._media_output_dirs(session_id)
            if first_dir is None:
                return
            from config.naming import make_fish_crop_name, make_fish_mask_name
            import cv2
            crop_path = first_dir / make_fish_crop_name(tid, int(frame_id))
            mask_path = first_dir / make_fish_mask_name(tid, int(frame_id))
            rgb = np.asarray(crop.convert("RGB"))
            bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
            cv2.imwrite(str(crop_path), bgr)
            cv2.imwrite(str(mask_path), sub_mask)
        except Exception as exc:  # noqa: BLE001
            # 落盘失败：从未持久化集合回滚，允许后续帧重试首帧落盘。
            try:
                with self._persisted_tracks_lock:
                    self._persisted_tracks.get(session_id, set()).discard(tid)
            except Exception:  # noqa: BLE001
                pass
            logger.warning("persist fish sample failed: %s", exc)

    def _measure_fish(
        self, engine, img: Image.Image, dets: list[dict],
        session_id: str, frame_id: int,
    ) -> list[dict[str, Any]]:
        w, h = img.size
        arr = np.asarray(img)
        results: list[dict[str, Any]] = []
        measure_items: list[BatchItem] = []
        measure_index: list[int] = []

        cache = self._measure_cache.get(session_id, {}) if self.settings.realtime_measure_once else {}

        for det in dets:
            bbox = det.get("bbox")
            if not bbox:
                continue
            x1, y1, x2, y2 = [int(round(v)) for v in bbox]
            x1 = max(0, min(x1, w - 1)); x2 = max(x1 + 1, min(x2, w))
            y1 = max(0, min(y1, h - 1)); y2 = max(y1 + 1, min(y2, h))

            track_id = det.get("track_id")
            tid: int | None = int(track_id) if track_id is not None else None
            fish_entry: dict[str, Any] = {
                "bbox": [x1, y1, x2, y2],
                "confidence": det.get("confidence"),
                "status": "done",
            }
            if tid is not None:
                fish_entry["track_id"] = tid

            # 每条鱼只测一次：同 track_id 已缓存成功测量则直接复用，
            # 不再裁剪/编码/跑 fish_measure（这是实时吞吐上不去的主因）。
            if (
                self.settings.realtime_measure_once
                and tid is not None
                and tid >= 0
                and tid in cache
            ):
                cached = cache[tid]
                fish_entry.update(cached)
                self._measure_cached += 1
                results.append(fish_entry)
                continue

            if self._mm_per_pixel:
                crop = img.crop((x1, y1, x2, y2))
                # 用检测/跟踪出的真实鱼体掩码，裁到 bbox 区域（几何测量必须用真实轮廓）
                full_mask = det.get("mask")
                if full_mask is not None:
                    full_mask = np.asarray(full_mask)
                    if full_mask.shape[:2] == (h, w):
                        sub_mask = full_mask[y1:y2, x1:x2]
                    else:
                        # mask 尺寸与帧不一致时退回 bbox 矩形
                        sub_mask = np.full((y2 - y1, x2 - x1), 255, dtype=np.uint8)
                else:
                    sub_mask = np.full((y2 - y1, x2 - x1), 255, dtype=np.uint8)

                # 录制中落盘该鱼首帧 crop/mask（供录制结束后完整性/肥满度收尾使用）
                if tid is not None and int(tid) >= 0:
                    self._persist_fish_sample(
                        session_id, int(tid), frame_id, crop, sub_mask,
                    )

                item = BatchItem(
                    image=None,
                    params={
                        "crop_b64": _pil_to_b64(crop),
                        "mask_b64": _np_to_b64_mask(sub_mask),
                        "mm_per_pixel": self._mm_per_pixel,
                        "track_id": tid if tid is not None else len(results),
                        "frame_index": frame_id,
                    },
                )

                if getattr(self.settings, "realtime_measure_async", True):
                    # 异步：提交后台测量，主循环立即返回（本帧不带测量值，
                    # 下一帧同 track_id 命中缓存后自动回填）。
                    if tid is not None and int(tid) >= 0:
                        self._submit_measure(session_id, int(tid), item)
                    results.append(fish_entry)
                    continue

                measure_items.append(item)
                measure_index.append(len(results))
            results.append(fish_entry)

        if measure_items:
            outs = engine.predict("fish_measure", measure_items)
            for pos, ri in enumerate(measure_index):
                out = outs[pos]
                if out.get("status") == "done":
                    values = {
                        "body_length_cm": out.get("body_length_cm"),
                        "body_length_no_tail_cm": out.get("body_length_no_tail_cm"),
                        "body_height_cm": out.get("body_height_cm"),
                        "pred_weight_g": out.get("pred_weight_g"),
                    }
                    results[ri].update(values)
                    self._measure_ok += 1
                    # 写入缓存：该 track_id 之后复用，不再重复测量
                    tid = results[ri].get("track_id")
                    if (
                        self.settings.realtime_measure_once
                        and tid is not None
                        and int(tid) >= 0
                    ):
                        cache[int(tid)] = dict(values)
                else:
                    results[ri]["measure_error"] = out.get("error_message", "")

        if self.settings.realtime_measure_once:
            self._measure_cache[session_id] = cache
            # 防止缓存随 session 无界增长：超过上限时丢弃最旧的 session
            if len(self._measure_cache) > self._max_measure_sessions:
                with self._measure_cache_lock:
                    while len(self._measure_cache) > self._max_measure_sessions:
                        oldest = next(iter(self._measure_cache))
                        self._measure_cache.pop(oldest, None)
        return results

    def drop_session(self, session_id: str) -> None:
        """录制结束/清理时释放该 session 的测量缓存与跟踪器。"""
        with self._measure_cache_lock:
            self._measure_cache.pop(session_id, None)
        with self._overlap_lock:
            self._session_overlap.pop(session_id, None)
        with self._persisted_tracks_lock:
            self._persisted_tracks.pop(session_id, None)
        try:
            self._annotator.drop_session(session_id)
        except Exception:  # noqa: BLE001
            pass

    def _persist(self, result: dict, prediction: dict) -> None:
        try:
            label = None
            conf = None
            if isinstance(prediction, dict):
                label = prediction.get("label")
                conf = prediction.get("confidence")
                if label is None and prediction.get("fish_count") is not None:
                    label = f"fish_count:{prediction.get('fish_count')}"
            # 标注帧 base64 体积大，不入库；只存结构化结果
            slim = {k: v for k, v in prediction.items() if k != "annotated_frame_b64"}
            with session_scope() as db:
                db.add(
                    RealtimeFrameResult(
                        session_id=result["session_id"],
                        frame_id=int(result["frame_id"]),
                        model=result["model"],
                        status=result["status"],
                        label=label,
                        confidence=conf,
                        payload_json=json.dumps(slim, ensure_ascii=False, default=str),
                        error_message=result.get("error_message") or "",
                        src_ts=result.get("src_ts"),
                    )
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("persist realtime result failed: %s", exc)

    def stats(self) -> dict:
        import statistics as _stats

        stage_stats: dict[str, dict] = {}
        for name, samples in self._stage_ms.items():
            if not samples:
                continue
            stage_stats[name] = {
                "count": len(samples),
                "avg_ms": round(_stats.mean(samples), 2),
                "median_ms": round(_stats.median(samples), 2),
                "p90_ms": round(_stats.quantiles(samples, n=10)[8], 2) if len(samples) >= 10 else None,
                "max_ms": round(max(samples), 2),
            }
        return {
            "running": self._thread is not None and self._thread.is_alive(),
            "processed": self._processed,
            "errors": self._errors,
            "detected_fish": self._detected_fish,
            "measure_ok": self._measure_ok,
            "measure_cached": self._measure_cached,
            "measure_once": self.settings.realtime_measure_once,
            "measure_cache_sessions": len(self._measure_cache),
            "detect_batch": self.settings.realtime_detect_batch,
            "batch_overlap": getattr(self.settings, "realtime_batch_overlap", 1),
            "annotate_async": False,
            "annotate_every": getattr(self.settings, "realtime_annotate_every", 1),
            "annotate_skipped": self._annotate_skipped,
            "measure_async": getattr(self.settings, "realtime_measure_async", True),
            "measure_submitted": self._measure_submitted,
            "render_rendered": self._rendered,
            "render_dropped": self._render_dropped,
            "detect": self.settings.realtime_detect,
            "detect_threshold": self.settings.realtime_detect_threshold,
            "measure_enabled": self._mm_per_pixel is not None,
            "mm_per_pixel": self._mm_per_pixel,
            "belt_warp": (
                {
                    "width": self._belt_warp_cache["width"],
                    "height": self._belt_warp_cache["height"],
                    "crop": self._belt_warp_cache.get("margin"),
                    "crop_to_belt": bool(
                        getattr(self.settings, "realtime_crop_to_belt", True)
                    ),
                    "count_belt_only": bool(
                        getattr(self.settings, "realtime_count_belt_only", True)
                    ),
                }
                if self._belt_warp_cache
                else None
            ),
            "model": "rfdetr_detect" if self.settings.realtime_detect else self.settings.realtime_model,
            "stage_stats_ms": stage_stats,
        }


_worker: RealtimeWorker | None = None
_lock = threading.Lock()


def get_realtime_worker() -> RealtimeWorker:
    global _worker
    if _worker is None:
        with _lock:
            if _worker is None:
                _worker = RealtimeWorker()
    return _worker
