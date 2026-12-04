"""体表破损 Mask R-CNN 适配器。

真实权重 ``algorithms/pth/maskrcnn_resnet50_fpn_v2-wound.pth``。
需要图像 + 鱼体 mask 才能算破损率；mask 通过 ``params['mask_b64']`` 传入。
"""

from __future__ import annotations

import base64
import io
from typing import Any

import numpy as np
from PIL import Image

from cloud_inference.app.engine.adapters.base import BatchItem, ModelAdapter


def _b64_to_array(b64: str) -> np.ndarray:
    if "," in b64 and b64.strip().startswith("data:"):
        b64 = b64.split(",", 1)[1]
    raw = base64.b64decode(b64)
    img = Image.open(io.BytesIO(raw))
    arr = np.array(img.convert("L"))
    return arr


class WoundDamageAdapter(ModelAdapter):
    name = "wound_damage"
    description = "Mask R-CNN 体表破损率（需 image + mask），权重 maskrcnn_resnet50_fpn_v2-wound.pth"
    estimated_gpu_mb = 1200

    def load(self, device: str) -> None:
        import torch

        # surface_damage 用裸 ``config.paths``，需把 algorithms 加进 sys.path
        import sys

        algorithms_root = str(self.models_dir.parent)
        if algorithms_root not in sys.path:
            sys.path.insert(0, algorithms_root)
        from core.surface_damage import load_wound_model

        self._device = device
        self._model = load_wound_model(
            checkpoint_path=self.models_dir / "maskrcnn_resnet50_fpn_v2-wound.pth",
            device=device,
        )
        # 自适应：若请求 cuda 但不可用，surface_damage 内部可能已回退
        self.device = "cuda" if torch.cuda.is_available() and str(device).startswith("cuda") else "cpu"
        self._loaded = True

    def predict_batch(self, items: list[BatchItem]) -> list[dict[str, Any]]:
        if not self._loaded:
            raise RuntimeError("model not loaded")
        # 延迟导入，复用官方 analyze_surface_damage
        import sys

        algorithms_root = str(self.models_dir.parent)
        if algorithms_root not in sys.path:
            sys.path.insert(0, algorithms_root)
        from core.surface_damage import analyze_surface_damage

        results: list[dict[str, Any]] = []
        for item in items:
            if item.image is None:
                results.append({"status": "failed", "error_message": "missing image"})
                continue
            mask_b64 = item.params.get("mask_b64")
            if not mask_b64:
                results.append(
                    {
                        "status": "failed",
                        "error_message": "wound_damage requires params.mask_b64 (fish mask)",
                    }
                )
                continue
            try:
                mask_arr = _b64_to_array(mask_b64)
                # analyze_surface_damage 需要文件路径；这里用内存蒙版无法直接调用，
                # 故在内存中复算，逻辑与官方保持一致。
                result = self._analyze(item.image, mask_arr)
                results.append(result)
            except Exception as exc:  # noqa: BLE001
                results.append({"status": "failed", "error_message": str(exc)})
        return results

    def _analyze(self, image: Image.Image, fish_mask_np: np.ndarray) -> dict[str, Any]:
        """与 core.surface_damage.analyze_surface_damage 等价的内存实现。"""
        import torch
        import torch.nn.functional as F
        from torchvision.transforms import functional as TF

        fish_area_px = int(np.sum(fish_mask_np > 0))
        if fish_area_px <= 0:
            return {
                "status": "failed",
                "error_message": "fish mask area is zero",
                "surface_damage_ratio": None,
            }

        img = image.convert("RGB")
        orig_w, orig_h = img.size
        train_sz = 512
        min_side = min(orig_w, orig_h)
        scale = train_sz / float(min_side)
        new_w, new_h = int(round(orig_w * scale)), int(round(orig_h * scale))
        input_img = img.resize((new_w, new_h))
        tensor = TF.to_tensor(input_img)[None].to(self._device)

        with torch.no_grad():
            output = self._model(tensor)

        out0 = {
            k: (v.detach().cpu() if hasattr(v, "detach") else v)
            for k, v in output[0].items()
        }
        keep = out0["scores"] >= 0.5
        total_wound_area = 0
        if keep.any():
            raw_masks = out0["masks"][keep]
            pred_masks_full = F.interpolate(
                raw_masks, size=(orig_h, orig_w), mode="bilinear", align_corners=False
            ).squeeze(1)
            pred_masks_full = (pred_masks_full > 0.5).bool()
            pred_labels = out0["labels"][keep]
            for i in range(len(pred_labels)):
                if int(pred_labels[i]) != 1:  # 1 == wound
                    continue
                wound_mask_np = pred_masks_full[i].numpy()
                valid = np.logical_and(wound_mask_np, fish_mask_np > 0)
                area = int(np.sum(valid))
                if area > 0:
                    total_wound_area += area

        ratio = total_wound_area / fish_area_px
        return {
            "status": "done",
            "surface_damage_ratio": round(float(ratio), 6),
            "surface_damage_percent": round(float(ratio * 100.0), 4),
            "wound_area_px": int(total_wound_area),
            "fish_area_px": int(fish_area_px),
        }

    def unload(self) -> None:
        try:
            del self._model  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        super().unload()
