"""模型适配器抽象接口。

每个适配器封装一个 algorithms/pth 下的真实模型：
- 负责一次性加载（常驻）
- 提供批量推理
- 声明显存预算，供引擎做 LRU 卸载
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image


@dataclass
class BatchItem:
    """批量中的一个样本。"""

    image: Image.Image | None = None
    params: dict[str, Any] = field(default_factory=dict)


class ModelAdapter(ABC):
    """模型适配器基类。"""

    name: str = ""
    description: str = ""
    # 估计显存占用（MB），用于 GPU 预算与 LRU
    estimated_gpu_mb: int = 0

    def __init__(self, models_dir: Path) -> None:
        self.models_dir = models_dir
        self._loaded = False
        self.device = "cpu"

    @property
    def loaded(self) -> bool:
        return self._loaded

    @abstractmethod
    def load(self, device: str) -> None:
        """加载模型到指定设备（只加载一次）。"""

    @abstractmethod
    def predict_batch(self, items: list[BatchItem]) -> list[dict[str, Any]]:
        """对一个批次做推理，返回与 items 等长的结果列表。"""

    def unload(self) -> None:
        """释放模型与显存。"""
        self._loaded = False
