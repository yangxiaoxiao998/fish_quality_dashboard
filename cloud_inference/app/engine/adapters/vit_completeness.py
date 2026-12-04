"""ViT 完整性分类适配器。

底层复用 ``algorithms.core.vit_completeness.ViTCompletenessClassifier``，
使用真实权重 ``algorithms/pth/best_com_base.pth`` 与离线 ViT 缓存。
模型常驻显存，一次加载多次推理。
"""

from __future__ import annotations

import io
import sys
from pathlib import Path
from typing import Any

from cloud_inference.app.engine.adapters.base import BatchItem, ModelAdapter


def _ensure_algorithms_importable(project_root: Path) -> None:
    """让 ``algorithms.config`` 与 ``core`` 都可导入。"""
    algorithms_root = project_root / "algorithms"
    for p in (str(project_root), str(algorithms_root)):
        if p not in sys.path:
            sys.path.insert(0, p)


class ViTCompletenessAdapter(ModelAdapter):
    name = "vit_completeness"
    description = "ViT 鱼体完整性二分类（complete/incomplete），权重 best_com_base.pth"
    estimated_gpu_mb = 900

    def load(self, device: str) -> None:
        _ensure_algorithms_importable(self.models_dir.parent.parent)
        from algorithms.core.vit_completeness import ViTCompletenessClassifier

        self._clf = ViTCompletenessClassifier(
            checkpoint_path=self.models_dir / "best_com_base.pth",
            model_cache=self.models_dir / "cache" / "vit-base",
            device=device,
        )
        self.device = str(device)
        self._loaded = True

    def predict_batch(self, items: list[BatchItem]) -> list[dict[str, Any]]:
        if not self._loaded:
            raise RuntimeError("model not loaded")
        results: list[dict[str, Any]] = []
        for item in items:
            if item.image is None:
                results.append(
                    {"status": "failed", "error_message": "missing image"}
                )
                continue
            try:
                # classifier 需要文件路径，这里用内存 buffer 落临时不可取；
                # 直接调用其内部 transform+forward 以避免磁盘 IO。
                r = self._predict_pil(item.image)
                results.append(
                    {
                        "status": "done",
                        "label": r["label"],
                        "code": r["code"],
                        "confidence": r["confidence"],
                        "scores": r["scores"],
                        "is_complete": r["is_complete"],
                    }
                )
            except Exception as exc:  # noqa: BLE001
                results.append(
                    {"status": "failed", "error_message": str(exc)}
                )
        return results

    def _predict_pil(self, image) -> dict[str, Any]:
        """直接对 PIL 图执行分类，避免写临时文件。"""
        clf = self._clf
        torch_module = clf._runtime.torch  # type: ignore[attr-defined]
        tensor = clf._transform(image.convert("RGB"))  # type: ignore[attr-defined]
        with torch_module.inference_mode():
            inputs = tensor.unsqueeze(0).to(clf.device)  # type: ignore[attr-defined]
            logits = clf._model(inputs)  # type: ignore[attr-defined]
            probs = torch_module.softmax(logits, dim=1)[0].detach().cpu()
            conf, pred = probs.max(dim=0)
        code = int(pred.item())
        index_to_class = clf.index_to_class  # type: ignore[attr-defined]
        values = probs.tolist()
        scores = {
            index_to_class[i]: float(values[i]) for i in range(len(values))
        }
        label = index_to_class[code]
        return {
            "label": label,
            "code": code,
            "confidence": float(conf.item()),
            "scores": scores,
            "is_complete": label == "complete",
        }

    def unload(self) -> None:
        try:
            del self._clf  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        super().unload()
