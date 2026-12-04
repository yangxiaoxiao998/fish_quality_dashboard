"""鱼体几何测量适配器。

复用 ``algorithms.core.fish_condition.process_single_image``（真实几何/体重算法），
对单条鱼 crop + mask 计算：含尾全长、去尾体长、体高、体重、肥满度。

输入：``params["crop_b64"]``（鱼体裁剪图）+ ``params["mask_b64"]``（二值鱼体掩码），
必需 ``params["mm_per_pixel"]``（标定比例，来自 current_calibration.json）。
因底层函数基于文件路径读写，适配器会落临时文件后调用并清理。
"""

from __future__ import annotations

import base64
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from cloud_inference.app.engine.adapters.base import BatchItem, ModelAdapter


def _b64_to_bytes(b64: str) -> bytes:
    if "," in b64 and b64.strip().startswith("data:"):
        b64 = b64.split(",", 1)[1]
    return base64.b64decode(b64)


class FishMeasureAdapter(ModelAdapter):
    name = "fish_measure"
    description = "鱼体几何测量（体长/去尾体长/体高/体重/肥满度），复用 fish_condition"
    estimated_gpu_mb = 0  # 纯 CPU 计算

    def load(self, device: str) -> None:
        project_root = str(self.models_dir.parent.parent)
        algorithms_root = str(self.models_dir.parent)
        for p in (project_root, algorithms_root):
            if p not in sys.path:
                sys.path.insert(0, p)
        # 触发模块导入以尽早暴露依赖问题
        from algorithms.core.fish_condition import process_single_image  # noqa: F401

        self.device = "cpu"
        self._tmp_root = Path(tempfile.gettempdir()) / "ci_fish_measure"
        self._tmp_root.mkdir(parents=True, exist_ok=True)
        self._loaded = True

    def predict_batch(self, items: list[BatchItem]) -> list[dict[str, Any]]:
        if not self._loaded:
            raise RuntimeError("model not loaded")
        from algorithms.core.fish_condition import process_single_image

        results: list[dict[str, Any]] = []
        for item in items:
            p = item.params or {}
            crop_b64 = p.get("crop_b64")
            mask_b64 = p.get("mask_b64")
            mm_per_pixel = p.get("mm_per_pixel")
            track_id = int(p.get("track_id", 0))
            frame_index = int(p.get("frame_index", 0))
            if not crop_b64 or not mask_b64:
                results.append(
                    {"status": "failed",
                     "error_message": "fish_measure requires params.crop_b64 and params.mask_b64"}
                )
                continue
            if not mm_per_pixel:
                results.append(
                    {"status": "failed",
                     "error_message": "fish_measure requires params.mm_per_pixel"}
                )
                continue
            try:
                results.append(
                    self._measure_one(
                        process_single_image,
                        crop_b64, mask_b64, float(mm_per_pixel),
                        track_id, frame_index,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                results.append({"status": "failed", "error_message": str(exc)})
        return results

    def _measure_one(
        self, fn, crop_b64: str, mask_b64: str,
        mm_per_pixel: float, track_id: int, frame_index: int,
    ) -> dict[str, Any]:
        work = self._tmp_root / f"job_{os.getpid()}_{time.time_ns()}"
        work.mkdir(parents=True, exist_ok=True)
        crop_path = work / "crop.jpg"
        mask_path = work / "mask.png"
        out_root = work / "out"
        try:
            # crop: 直接写原图字节
            crop_path.write_bytes(_b64_to_bytes(crop_b64))
            # mask: 解码为灰度二值图
            m = Image.open(__import__("io").BytesIO(_b64_to_bytes(mask_b64))).convert("L")
            m_arr = (np.array(m) > 127).astype(np.uint8) * 255
            Image.fromarray(m_arr, mode="L").save(mask_path)

            out = fn(
                image_path=crop_path,
                mask_path=mask_path,
                output_root=out_root,
                mm_per_pixel=mm_per_pixel,
                track_id=track_id,
                frame_index=frame_index,
            )
            return {
                "status": "done",
                "body_length_cm": out.get("body_length_cm"),
                "body_length_no_tail_cm": out.get("body_length_no_tail_cm"),
                "body_height_cm": out.get("body_height_cm"),
                "pred_weight_g": out.get("pred_weight_g"),
            }
        finally:
            # 清理临时目录（几何图不保留）
            try:
                import shutil
                shutil.rmtree(work, ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass

    def unload(self) -> None:
        super().unload()
