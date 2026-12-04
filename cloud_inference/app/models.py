"""cloud_inference ORM 模型。

表名统一 ``ci_`` 前缀，与主系统隔离。
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from cloud_inference.app.core.db import Base


class User(Base):
    """推理服务用户（租户）。"""

    __tablename__ = "ci_user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # 只存 API Key 的 SHA256，绝不明文存储
    api_key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # 用于展示的前缀，例如 sk_abcd****
    api_key_prefix: Mapped[str] = mapped_column(String(16), default="")

    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # 配额
    rate_per_minute: Mapped[int] = mapped_column(Integer, default=30)
    daily_request_quota: Mapped[int] = mapped_column(Integer, default=5000)
    daily_image_quota: Mapped[int] = mapped_column(Integer, default=20000)
    max_inflight: Mapped[int] = mapped_column(Integer, default=4)

    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    tasks: Mapped[list["Task"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class Task(Base):
    """推理任务记录。每个请求/批任务一条，用户间严格隔离。"""

    __tablename__ = "ci_task"

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("ci_user.id", ondelete="CASCADE"), index=True
    )
    model: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    # queued / running / done / failed

    input_count: Mapped[int] = mapped_column(Integer, default=0)
    output_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)

    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)

    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    finished_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    user: Mapped["User"] = relationship(back_populates="tasks")


class UsageDaily(Base):
    """用户每日用量计数（配额真值，按 UTC 日切）。"""

    __tablename__ = "ci_usage_daily"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("ci_user.id", ondelete="CASCADE"), index=True
    )
    day: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD
    request_count: Mapped[int] = mapped_column(BigInteger, default=0)
    image_count: Mapped[int] = mapped_column(BigInteger, default=0)


class RealtimeFrameResult(Base):
    """实时链路逐帧推理结果（隔离存储，不写主系统 fish 表）。

    每条对应一次 session 的一帧推理；供大屏历史回看与统计。
    与主系统 fish 表解耦，避免在缺少检测/跟踪时污染鱼体数据。
    """

    __tablename__ = "ci_realtime_result"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(String(64), index=True)
    frame_id: Mapped[int] = mapped_column(BigInteger, index=True)
    model: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), default="done")
    # 分类 label（如 complete/incomplete）；无则空
    label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 完整预测 JSON（不含大字段）
    payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 录制端帧时间戳（秒，epoch）
    src_ts: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
