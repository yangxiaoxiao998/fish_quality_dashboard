"""录制帧实时推送到云端推理服务（旁路，可开关，不阻塞录制）。

设计要点：
- **旁路**：只读取采集线程已有的 JPEG bytes，绝不影响录制/写盘主流程；
- **降采样**：默认按 REALTIME_PUBLISH_FPS 抽帧（25fps 录制 → 约 5fps 上传）；
- **非阻塞**：有界队列 + 后台守护线程，队列满直接丢弃，绝不反压采集循环；
- **可开关**：FISH_REALTIME_INFERENCE_ENABLED=1 才启用；关闭时零开销；
- **失败隔离**：任何 Redis 异常都吞掉并计数，绝不影响录制。

发布的目标 Stream 与 cloud_inference 的 realtime worker 约定一致：
  redis db 与前缀取自环境变量，默认 db=1、prefix=cloud_inference、stream=frames。
"""

from __future__ import annotations

import base64
import os
import queue
import threading
import time
from typing import Optional

try:
    import redis as _redis
except Exception:  # noqa: BLE001
    _redis = None


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


class RealtimeFramePublisher:
    """把采集帧异步推送到 Redis Stream，供 cloud_inference 实时推理。"""

    def __init__(self) -> None:
        self.enabled = _env_bool("FISH_REALTIME_INFERENCE_ENABLED", False)
        self.redis_url = os.getenv(
            "FISH_REALTIME_REDIS_URL", "redis://127.0.0.1:6379/1"
        )
        self.prefix = os.getenv("FISH_REALTIME_REDIS_PREFIX", "cloud_inference")
        self.stream = os.getenv("FISH_REALTIME_STREAM", "frames")
        # 每秒推送帧数（相对录制 fps 降采样）。检测端 batch=64 实测 ~10fps，
        # 生产端推送必须 ≤ 消费能力，否则 frames 流持续积压导致端到端延迟拉长。
        # 默认 10fps，与环境变量 FISH_REALTIME_PUBLISH_FPS 对齐。
        try:
            self.publish_fps = max(0.5, float(os.getenv("FISH_REALTIME_PUBLISH_FPS", "5")))
        except ValueError:
            self.publish_fps = 5.0
        # 有界队列：至少容纳 2 个 batch(64) 的帧，避免 25fps 下频繁丢帧
        self._queue: "queue.Queue[tuple[str, int, bytes]]" = queue.Queue(maxsize=256)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._client = None
        self._last_ts = 0.0
        self._min_interval = 1.0 / self.publish_fps
        self.published = 0
        self.dropped = 0
        self.errors = 0
        if self.enabled:
            self._start()

    @property
    def _stream_key(self) -> str:
        return f"{self.prefix}:stream:{self.stream}"

    def _start(self) -> None:
        if _redis is None:
            print("[realtime] WARN: redis 模块不可用，实时推送禁用")
            self.enabled = False
            return
        try:
            self._client = _redis.Redis.from_url(
                self.redis_url, decode_responses=True
            )
            self._client.ping()
        except Exception as exc:  # noqa: BLE001
            print(f"[realtime] WARN: Redis 连接失败，实时推送禁用: {exc!r}")
            self._client = None
            self.enabled = False
            return
        self._thread = threading.Thread(
            target=self._loop, name="realtime-frame-publisher", daemon=True
        )
        self._thread.start()
        print(
            f"[realtime] 实时推送已启用：stream={self._stream_key} "
            f"publish_fps={self.publish_fps}"
        )

    def submit(self, session_id: str, jpeg_bytes: bytes, frame_index: int) -> None:
        """采集线程调用：非阻塞提交一帧（已做降采样 + 队列满即丢）。"""
        if not self.enabled or self._client is None:
            return
        now = time.monotonic()
        if now - self._last_ts < self._min_interval:
            return
        self._last_ts = now
        try:
            self._queue.put_nowait((session_id, frame_index, jpeg_bytes))
        except queue.Full:
            self.dropped += 1

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                session_id, frame_index, jpeg = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                b64 = base64.b64encode(jpeg).decode("ascii")
                self._client.xadd(
                    self._stream_key,
                    {
                        "session_id": session_id,
                        "frame_id": str(frame_index),
                        "ts": str(time.time()),
                        "jpeg_b64": b64,
                    },
                    # 帧流是实时低延迟管道，历史积压只会拖慢/跳帧。maxlen 收敛到与
                    # 积压保护 keep_latest 同量级，并用精确裁剪（Redis 6.0.16
                    # approximate 按 stream-node-max-entries=100 的宏节点整块删，
                    # 且 <100 条不删，会导致队列被钉在 ~100 帧、延迟线性拉长）。
                    maxlen=64,
                    approximate=False,
                )
                self.published += 1
            except Exception:  # noqa: BLE001
                self.errors += 1

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "publish_fps": self.publish_fps,
            "stream": self._stream_key,
            "published": self.published,
            "dropped": self.dropped,
            "errors": self.errors,
            "queue_size": self._queue.qsize(),
        }


_publisher: Optional[RealtimeFramePublisher] = None
_lock = threading.Lock()


def get_realtime_publisher() -> RealtimeFramePublisher:
    global _publisher
    if _publisher is None:
        with _lock:
            if _publisher is None:
                _publisher = RealtimeFramePublisher()
    return _publisher
