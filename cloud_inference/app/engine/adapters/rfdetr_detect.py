"""RF-DETR 检测适配器。

底层复用 ``algorithms.core.grounded_sam_mmdet_batch_fix.TensorRTRFDETRSegMedium``，
默认权重 ``algorithms/pth/output_onnx_dynamic/rfdetr-seg-medium-b4-int8_fp16.engine``
（TensorRT 10.8 / RTX 5060 Ti 构建，固定 batch=4，接受 1..4 并内部补齐；
可用 ``CLOUD_INFERENCE_RFDETR_ENGINE`` 切回 ``*-b4-fp16.engine``）。

输出每个样本的检测框 + 掩码 + 置信度，供实时编排裁鱼、测量、跟踪。
"""

from __future__ import annotations

import sys
from typing import Any

import numpy as np

from cloud_inference.app.engine.adapters.base import BatchItem, ModelAdapter


class RFDetrDetectAdapter(ModelAdapter):
    name = "rfdetr_detect"
    description = (
        "RF-DETR 鱼体检测+分割（TensorRT INT8+FP16，固定 batch=4），"
        "权重 rfdetr-seg-medium-b4-int8_fp16.engine"
    )
    estimated_gpu_mb = 2500

    def load(self, device: str) -> None:
        import torch

        # grounded_sam 模块用裸/包式混合导入，把项目根与 algorithms 都加入 path
        project_root = str(self.models_dir.parent.parent)
        algorithms_root = str(self.models_dir.parent)
        for p in (project_root, algorithms_root):
            if p not in sys.path:
                sys.path.insert(0, p)

        from algorithms.core.grounded_sam_mmdet_batch_fix import load_rfdetr_model

        from cloud_inference.app.core.config import get_settings

        settings = get_settings()
        engine_path = (
            self.models_dir
            / "output_onnx_dynamic"
            / settings.rfdetr_engine
        )
        self._model = load_rfdetr_model(engine_path, use_fp16=True)
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self._loaded = True

    def predict_batch(self, items: list[BatchItem]) -> list[dict[str, Any]]:
        if not self._loaded:
            raise RuntimeError("model not loaded")

        # 收集有效 RGB 图
        images: list[np.ndarray] = []
        idx: list[int] = []
        results: list[dict[str, Any]] = [{"status": "failed"}] * len(items)
        for i, item in enumerate(items):
            if item.image is None:
                results[i] = {"status": "failed", "error_message": "missing image"}
                continue
            rgb = np.asarray(item.image.convert("RGB"))
            images.append(rgb)
            idx.append(i)

        if not images:
            return results

        threshold = 0.5
        if items and items[idx[0]].params:
            try:
                threshold = float(items[idx[0]].params.get("threshold", 0.5))
            except (TypeError, ValueError):
                threshold = 0.5

        dets_list = self._model.predict_batch(images, threshold=threshold)

        for j, i in enumerate(idx):
            det = dets_list[j]
            fish_list: list[dict[str, Any]] = []
            det_arrays: dict[str, Any] = {}
            if det is not None and len(det) > 0:
                xyxy = det.xyxy
                conf = (
                    det.confidence
                    if det.confidence is not None
                    else np.ones(len(xyxy), dtype=np.float32)
                )
                masks = det.mask
                class_ids = (
                    det.class_id
                    if det.class_id is not None
                    else np.zeros(len(xyxy), dtype=np.int64)
                )
                # 保留原始数组，供上层做逐帧跟踪 + 标注（与 grounded_sam 可视化一致）
                det_arrays = {
                    "xyxy": np.asarray(xyxy, dtype=np.float32),
                    "confidence": np.asarray(conf, dtype=np.float32),
                    "class_id": np.asarray(class_ids, dtype=np.int64),
                    "mask": np.asarray(masks, dtype=bool) if masks is not None else None,
                }
                for k in range(len(xyxy)):
                    x1, y1, x2, y2 = [float(v) for v in xyxy[k]]
                    entry: dict[str, Any] = {
                        "bbox": [x1, y1, x2, y2],
                        "confidence": float(conf[k]),
                        "class_id": int(class_ids[k]),
                    }
                    if masks is not None:
                        m = masks[k]
                        ys, xs = np.where(m)
                        if len(xs) > 0:
                            entry["mask_bbox"] = [
                                int(xs.min()), int(ys.min()),
                                int(xs.max()), int(ys.max()),
                            ]
                        # 回传该鱼的二值掩码（uint8 0/255），供裁 crop+mask 测量
                        entry["mask"] = (m.astype(np.uint8) * 255)
                    fish_list.append(entry)
            results[i] = {
                "status": "done",
                "count": len(fish_list),
                "fish": fish_list,
                "image_size": (int(images[j].shape[1]), int(images[j].shape[0])),
                "det_arrays": det_arrays,
            }
        return results

    def unload(self) -> None:
        try:
            del self._model  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        super().unload()
