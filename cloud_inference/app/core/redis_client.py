"""Redis 客户端 + 限流/配额/并发控制。

限流与配额在请求进入推理引擎之前完成，避免不合规请求占用 GPU。
"""

from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass

import redis

from cloud_inference.app.core.config import get_settings


_redis_client: redis.Redis | None = None


def get_redis() -> redis.Redis:
    global _redis_client
    if _redis_client is None:
        settings = get_settings()
        _redis_client = redis.Redis.from_url(
            settings.redis_url, decode_responses=True
        )
    return _redis_client


def _key(*parts: str) -> str:
    return ":".join((get_settings().redis_prefix, *parts))


def _today() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


@dataclass
class LimitDecision:
    allowed: bool
    reason: str = ""
    retry_after: int = 0
    remaining: int = 0


class RateLimiter:
    """固定窗口分钟级限流（Redis INCR + EXPIRE）。"""

    def check(self, user_id: int, limit_per_minute: int) -> LimitDecision:
        if limit_per_minute <= 0:
            return LimitDecision(allowed=True)
        r = get_redis()
        # 按分钟窗口，key 含时间片
        window = int(time.time() // 60)
        k = _key("ratelimit", str(user_id), str(window))
        pipe = r.pipeline()
        pipe.incr(k, 1)
        pipe.expire(k, 120)
        count, _ = pipe.execute()
        count = int(count)
        if count > limit_per_minute:
            # 距离下一分钟窗口秒数
            retry_after = 60 - int(time.time() % 60)
            return LimitDecision(
                allowed=False,
                reason=f"rate limit exceeded ({limit_per_minute}/min)",
                retry_after=retry_after,
            )
        return LimitDecision(allowed=True, remaining=max(0, limit_per_minute - count))


class ConcurrencyGuard:
    """用户级最大在途请求数（Redis 计数器 + 超时兜底）。"""

    def acquire(self, user_id: int, max_inflight: int) -> bool:
        if max_inflight <= 0:
            return True
        r = get_redis()
        k = _key("inflight", str(user_id))
        # 用 Lua 原子判断+自增
        lua = """
        local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
        if cur >= tonumber(ARGV[1]) then return 0 end
        redis.call('INCR', KEYS[1])
        redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
        return 1
        """
        return bool(r.eval(lua, 1, k, max_inflight, 300))

    def release(self, user_id: int) -> None:
        r = get_redis()
        k = _key("inflight", str(user_id))
        lua = """
        local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
        if cur > 0 then redis.call('DECR', KEYS[1]) end
        return 1
        """
        r.eval(lua, 1, k)


class QuotaChecker:
    """每日请求数/图片数配额（Redis 计数，DB 记录长期真值）。"""

    def check_and_add(
        self, user_id: int, requests: int, images: int,
        daily_request_quota: int, daily_image_quota: int,
    ) -> LimitDecision:
        r = get_redis()
        day = _today()
        req_k = _key("quota", "req", str(user_id), day)
        img_k = _key("quota", "img", str(user_id), day)
        # 先判断
        cur_req = int(r.get(req_k) or 0)
        cur_img = int(r.get(img_k) or 0)
        if daily_request_quota > 0 and cur_req + requests > daily_request_quota:
            return LimitDecision(
                allowed=False,
                reason=f"daily request quota exceeded ({cur_req}/{daily_request_quota})",
            )
        if daily_image_quota > 0 and cur_img + images > daily_image_quota:
            return LimitDecision(
                allowed=False,
                reason=f"daily image quota exceeded ({cur_img}/{daily_image_quota})",
            )
        # 计数
        pipe = r.pipeline()
        pipe.incr(req_k, requests)
        pipe.incr(img_k, images)
        pipe.expire(req_k, 90000)
        pipe.expire(img_k, 90000)
        pipe.execute()
        return LimitDecision(
            allowed=True,
            remaining=max(0, daily_request_quota - (cur_req + requests))
            if daily_request_quota > 0 else -1,
        )

    def snapshot(self, user_id: int) -> dict[str, int]:
        r = get_redis()
        day = _today()
        return {
            "day": day,
            "requests": int(r.get(_key("quota", "req", str(user_id), day)) or 0),
            "images": int(r.get(_key("quota", "img", str(user_id), day)) or 0),
        }
