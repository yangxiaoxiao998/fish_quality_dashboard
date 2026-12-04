"""请求/响应 schema。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class PredictImage(BaseModel):
    """单张图像输入：base64 或 data URL。"""

    image_b64: str = Field(..., description="JPEG/PNG 的 base64 或 data:image/...;base64,")
    image_id: str | None = None


class PredictRequest(BaseModel):
    model: str = Field(..., description="模型名，如 vit_completeness")
    images: list[PredictImage] = Field(..., min_length=1, max_length=64)
    # 模型相关参数（如 wound 需要的 mask_b64）
    params: dict[str, Any] = Field(default_factory=dict)
    async_mode: bool = Field(default=False, description="true 则立即返回 task_id")


class PredictResultItem(BaseModel):
    image_id: str | None = None
    status: Literal["done", "failed"] = "done"
    result: dict[str, Any] = Field(default_factory=dict)
    error_message: str = ""


class PredictResponse(BaseModel):
    task_id: str
    model: str
    results: list[PredictResultItem] = Field(default_factory=list)
    latency_ms: float = 0.0


class AsyncTaskResponse(BaseModel):
    task_id: str
    status: str


class TaskDetail(BaseModel):
    task_id: str
    model: str
    status: str
    input_count: int
    latency_ms: float | None = None
    created_at: str | None = None
    finished_at: str | None = None
    error_message: str | None = None


class ModelInfo(BaseModel):
    name: str
    loaded: bool
    device: str
    gpu_memory_mb: int | None = None
    last_used: float | None = None
    description: str = ""


class CreateUserRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=64)
    rate_per_minute: int | None = None
    daily_request_quota: int | None = None
    daily_image_quota: int | None = None
    max_inflight: int | None = None


class CreateUserResponse(BaseModel):
    user_id: int
    username: str
    api_key: str = Field(..., description="仅此一次返回，请妥善保存")
