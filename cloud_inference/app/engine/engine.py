"""常驻推理引擎核心。

设计要点（对应两类多用户需求中的"计算层"）：
- **模型常驻**：模型只加载一份，多用户请求共享同一实例，避免显存浪费与碎片。
- **动态批处理**：短时间窗口内多个用户的请求合并成一批推理，提高 GPU 吞吐。
- **GPU 预算 + LRU**：显存超预算时按最久未用卸载，保证单卡可用。
- **用户身份与计算资源解耦**：这里只关心"计算"，用户配额在业务层已完成。

工作模型：
- 每个模型一个独立 worker 线程 + 输入队列；
- 调用方提交请求到队列并等待 future；
- worker 按 ``max_batch_size`` 和 ``batch_max_wait_ms`` 攒批后调用适配器。
"""

from __future__ import annotations

import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any

from cloud_inference.app.core.config import get_settings
from cloud_inference.app.engine.adapters.base import BatchItem, ModelAdapter
from cloud_inference.app.engine.adapters.fish_measure import FishMeasureAdapter
from cloud_inference.app.engine.adapters.rfdetr_detect import RFDetrDetectAdapter
from cloud_inference.app.engine.adapters.vit_completeness import ViTCompletenessAdapter
from cloud_inference.app.engine.adapters.weight_catboost import WeightCatBoostAdapter
from cloud_inference.app.engine.adapters.wound_damage import WoundDamageAdapter


def build_adapters(models_dir) -> dict[str, ModelAdapter]:
    adapters: list[ModelAdapter] = [
        ViTCompletenessAdapter(models_dir),
        WoundDamageAdapter(models_dir),
        WeightCatBoostAdapter(models_dir),
        RFDetrDetectAdapter(models_dir),
        FishMeasureAdapter(models_dir),
    ]
    return {a.name: a for a in adapters}


@dataclass
class _Job:
    item: BatchItem
    future: Future


@dataclass
class _ModelWorker:
    adapter: ModelAdapter
    in_q: "queue.Queue[_Job | None]" = field(default_factory=queue.Queue)
    thread: threading.Thread | None = None
    last_used: float = field(default_factory=time.time)


class InferenceEngine:
    """单进程常驻多模型推理引擎。"""

    def __init__(self) -> None:
        settings = get_settings()
        self.settings = settings
        self.adapters = build_adapters(settings.models_dir)
        self._workers: dict[str, _ModelWorker] = {}
        self._lock = threading.RLock()
        # 已加载模型的显存预算跟踪
        self._gpu_used_mb = 0

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> None:
        """服务启动时可选预热（默认不预热全部模型，按需加载）。"""
        # 预加载轻量 ViT，保证首次请求低延迟；其余按需加载
        for name in self.settings.preload_models:
            self._ensure_loaded(name)

    def shutdown(self) -> None:
        with self._lock:
            for name in list(self._workers.keys()):
                self._stop_worker(name)
            for adapter in self.adapters.values():
                if adapter.loaded:
                    adapter.unload()

    # ------------------------------------------------------------------
    # 模型加载 / LRU 卸载
    # ------------------------------------------------------------------
    def _ensure_loaded(self, name: str) -> _ModelWorker:
        adapter = self.adapters[name]
        with self._lock:
            worker = self._workers.get(name)
            if worker is not None and adapter.loaded:
                worker.last_used = time.time()
                return worker

            # 显存预算检查
            need = adapter.estimated_gpu_mb
            if self.settings.device.startswith("cuda") and need > 0:
                self._make_room(need, exclude=name)

            adapter.load(self.settings.device)
            worker = _ModelWorker(adapter=adapter)
            t = threading.Thread(
                target=self._worker_loop,
                args=(worker,),
                name=f"engine-{name}",
                daemon=True,
            )
            worker.thread = t
            t.start()
            self._workers[name] = worker
            if self.settings.device.startswith("cuda"):
                self._gpu_used_mb += need
            return worker

    def _make_room(self, need_mb: int, *, exclude: str) -> None:
        """显存不足时按最久未用卸载，直到腾出足够空间。"""
        budget = self.settings.gpu_budget_mb
        while self._gpu_used_mb + need_mb > budget:
            candidates = [
                (n, w.last_used)
                for n, w in self._workers.items()
                if n != exclude and w.adapter.estimated_gpu_mb > 0
            ]
            if not candidates:
                break  # 无法再腾，交给 CUDA 决定
            victim = min(candidates, key=lambda x: x[1])[0]
            self._stop_worker(victim)

    def _stop_worker(self, name: str) -> None:
        worker = self._workers.pop(name, None)
        if worker is None:
            return
        # 通知线程退出
        worker.in_q.put(None)
        if worker.thread is not None:
            worker.thread.join(timeout=10)
        worker.adapter.unload()
        if self.settings.device.startswith("cuda"):
            self._gpu_used_mb = max(
                0, self._gpu_used_mb - worker.adapter.estimated_gpu_mb
            )
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    # 推理入口
    # ------------------------------------------------------------------
    def predict(
        self, model: str, items: list[BatchItem], timeout: float = 30.0
    ) -> list[dict[str, Any]]:
        if model not in self.adapters:
            raise KeyError(f"unknown model: {model}")
        worker = self._ensure_loaded(model)
        worker.last_used = time.time()

        futures: list[Future] = []
        for item in items:
            fut: Future = Future()
            worker.in_q.put(_Job(item=item, future=fut))
            futures.append(fut)

        results: list[dict[str, Any]] = []
        for fut in futures:
            try:
                results.append(fut.result(timeout=timeout))
            except Exception as exc:  # noqa: BLE001
                results.append({"status": "failed", "error_message": str(exc)})
        return results

    def _worker_loop(self, worker: _ModelWorker) -> None:
        """单个模型的工作线程：攒批 → 推理 → 回填 future。"""
        adapter = worker.adapter
        max_bs = max(1, self.settings.max_batch_size)
        wait_s = max(0.0, self.settings.batch_max_wait_ms / 1000.0)

        while True:
            try:
                first = worker.in_q.get()
            except Exception:  # noqa: BLE001
                continue
            if first is None:
                return  # 退出信号

            batch: list[_Job] = [first]
            deadline = time.time() + wait_s
            while len(batch) < max_bs:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                try:
                    nxt = worker.in_q.get(timeout=remaining)
                except queue.Empty:
                    break
                if nxt is None:
                    # 退出信号：先处理完当前批，再退出
                    worker.in_q.put(None)
                    break
                batch.append(nxt)

            worker.last_used = time.time()
            try:
                outputs = adapter.predict_batch([j.item for j in batch])
            except Exception as exc:  # noqa: BLE001
                for j in batch:
                    if not j.future.done():
                        j.future.set_result(
                            {"status": "failed", "error_message": str(exc)}
                        )
                continue

            if len(outputs) != len(batch):
                outputs = [
                    {"status": "failed", "error_message": "batch size mismatch"}
                ] * len(batch)

            for j, out in zip(batch, outputs):
                if not j.future.done():
                    j.future.set_result(out)

    # ------------------------------------------------------------------
    # 状态查询
    # ------------------------------------------------------------------
    def list_models(self) -> list[dict[str, Any]]:
        out = []
        for name, adapter in self.adapters.items():
            w = self._workers.get(name)
            out.append(
                {
                    "name": name,
                    "loaded": adapter.loaded,
                    "device": adapter.device,
                    "gpu_memory_mb": adapter.estimated_gpu_mb,
                    "last_used": w.last_used if w else None,
                    "description": adapter.description,
                }
            )
        return out

    def stats(self) -> dict[str, Any]:
        return {
            "device": self.settings.device,
            "gpu_budget_mb": self.settings.gpu_budget_mb,
            "gpu_used_mb": self._gpu_used_mb,
            "loaded_models": [n for n, w in self._workers.items() if w.adapter.loaded],
            "max_batch_size": self.settings.max_batch_size,
            "batch_max_wait_ms": self.settings.batch_max_wait_ms,
        }


_engine: InferenceEngine | None = None
_engine_lock = threading.Lock()


def get_engine() -> InferenceEngine:
    global _engine
    if _engine is None:
        with _engine_lock:
            if _engine is None:
                _engine = InferenceEngine()
    return _engine
