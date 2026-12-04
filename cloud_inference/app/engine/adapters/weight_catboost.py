"""体重预测 CatBoost 适配器。

真实权重 ``algorithms/pth/catboost_full_model.pkl``（dict: model + scaler）。
输入特征 [body_length_cm, body_height_cm]，输出预测体重（克）。
不需要图像，纯数值推理，无 GPU 占用。
"""

from __future__ import annotations

from typing import Any

import numpy as np

from cloud_inference.app.engine.adapters.base import BatchItem, ModelAdapter


class WeightCatBoostAdapter(ModelAdapter):
    name = "weight_catboost"
    description = "CatBoost 体重回归（输入体长/体高 → 体重），权重 catboost_full_model.pkl"
    estimated_gpu_mb = 0

    def load(self, device: str) -> None:
        import joblib

        pkg = joblib.load(self.models_dir / "catboost_full_model.pkl")
        self._model = pkg["model"]
        self._scaler = pkg["scaler"]
        self.device = "cpu"
        self._loaded = True

    def predict_batch(self, items: list[BatchItem]) -> list[dict[str, Any]]:
        if not self._loaded:
            raise RuntimeError("model not loaded")
        rows: list[list[float]] = []
        idx: list[int] = []
        results: list[dict[str, Any]] = [{"status": "failed"}] * len(items)
        for i, item in enumerate(items):
            p = item.params
            try:
                bl = float(p["body_length_cm"])
                bh = float(p["body_height_cm"])
                rows.append([bl, bh])
                idx.append(i)
            except Exception as exc:  # noqa: BLE001
                results[i] = {
                    "status": "failed",
                    "error_message": f"need params.body_length_cm & body_height_cm: {exc}",
                }
        if rows:
            arr = self._scaler.transform(np.array(rows, dtype=float))
            preds = self._model.predict(arr)
            for j, i in enumerate(idx):
                results[i] = {
                    "status": "done",
                    "pred_weight_g": float(preds[j]),
                }
        return results

    def unload(self) -> None:
        try:
            del self._model, self._scaler  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        super().unload()
