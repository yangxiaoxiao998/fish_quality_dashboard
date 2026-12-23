"""实时链路消息总线（Redis Streams）。

为什么用 Redis Streams 而不是 RocketMQ：
- 本机已有 Redis 6.0（支持 Streams），无需引入 NameServer/Broker 等重型组件；
- Streams 原生支持消费者组、ACK、pending 重投、阻塞读、消息ID，满足帧管道需求；
- 零额外运维，与 cloud_inference 现有 redis 复用。

数据流：
  录制端 --XADD--> stream:frames --消费者组--> 推理 worker
  推理 worker --XADD--> stream:results --> WebSocket 广播给大屏
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from cloud_inference.app.core.config import get_settings
from cloud_inference.app.core.redis_client import get_redis


def _frame_key() -> str:
    s = get_settings()
    return f"{s.redis_prefix}:stream:{s.realtime_stream}"


def _result_key() -> str:
    s = get_settings()
    return f"{s.redis_prefix}:stream:{s.realtime_result_stream}"


def _group() -> str:
    return get_settings().realtime_consumer_group


def ensure_group() -> bool:
    """确保消费组存在。返回 True 表示本次新建。

    使用 id="$"：新建组时只消费“从现在起”的新帧，不回放历史积压。
    实时场景不需要处理旧帧，回放会导致严重滞后（旧 session 占满处理能力）。
    若消费组因清理/重启丢失，worker 会自愈重建并从新帧继续。
    """
    r = get_redis()
    try:
        r.xgroup_create(_frame_key(), _group(), id="$", mkstream=True)
        return True
    except Exception as exc:  # noqa: BLE001
        # BUSYGROUP: 已存在
        if "BUSYGROUP" in str(exc):
            _reclaim_orphan_pending(r)
            return False
        # 其它异常（如 key 类型）向上抛，让调用方记录
        raise


def _reclaim_orphan_pending(r) -> int:
    """清理「幽灵 pending」：XTRIM 物理删除帧后，那些已被消费但从未 ACK 的
    消息 id 永久残留在消费组 pending 里（idle 达数小时），污染 XPENDING 计数。

    本机 Redis 6.0.16 不支持 XAUTOCLAIM（6.2+），故用 XPENDING 枚举 pending id，
    再用 XRANGE 判断该 id 是否还存在于 Stream：已被 XTRIM 删除的（不存在）直接 XACK
    丢弃。仍在 Stream 中的合法 pending（正在处理的批次）保留，交给 worker 正常 ACK。
    返回清理条数。
    """
    try:
        pending = r.xpending_range(
            _frame_key(), _group(), min="-", max="+", count=10000,
        )
    except Exception as exc:  # noqa: BLE001
        logger = logging.getLogger("cloud_inference.realtime")
        logger.debug("reclaim orphan pending enumerate failed: %s", exc)
        return 0

    stale_ids: list[str] = []
    for entry in pending or []:
        mid = entry.get("message_id") if isinstance(entry, dict) else entry[0]
        if not mid:
            continue
        # 该消息已不在 Stream 中 => 幽灵 pending，可安全 XACK
        if not r.xrange(_frame_key(), mid, mid, count=1):
            stale_ids.append(mid)

    if not stale_ids:
        return 0
    # 分批 XACK，避免单次命令参数过长
    cleaned = 0
    for i in range(0, len(stale_ids), 500):
        batch = stale_ids[i : i + 500]
        r.xack(_frame_key(), _group(), *batch)
        cleaned += len(batch)
    return cleaned


def publish_frame(session_id: str, frame_id: int, jpeg_b64: str, extra: dict[str, Any] | None = None) -> str:
    """录制端调用：把一帧推入 Stream。"""
    r = get_redis()
    fields = {
        "session_id": session_id,
        "frame_id": str(frame_id),
        "ts": str(time.time()),
        "jpeg_b64": jpeg_b64,
    }
    if extra:
        fields["extra"] = json.dumps(extra, ensure_ascii=False)
    # 帧流是实时低延迟管道，历史积压只会拖慢/跳帧。maxlen 收敛到与积压保护
    # keep_latest 同量级，并用精确裁剪（Redis 6.0.16 approximate 按 100 条宏节点删）。
    return r.xadd(_frame_key(), fields, maxlen=64, approximate=False)


def read_frames(count: int = 64, block_ms: int = 1000) -> list[tuple[str, dict]]:
    """推理 worker 调用：读一批未消费帧（消费者组）。默认一次读满 64 帧攒批。"""
    r = get_redis()
    resp = r.xreadgroup(
        _group(), "worker-1",
        {_frame_key(): ">"},
        count=count, block=block_ms,
    )
    out: list[tuple[str, dict]] = []
    for _stream, entries in resp or []:
        for msg_id, fields in entries:
            out.append((msg_id, fields))
    return out


def trim_frame_stream_to(keep_latest: int) -> int:
    """把 frames 流裁剪到只保留最新 keep_latest 条，返回删除条数。

    积压保护用：消费端每次读取**之前**调用，把队列里积压的旧帧直接剪掉，
    只保留最新一批。旧帧被 XTRIM 物理删除，不再进入消费组，因此不会像
    `trim_stale_frames` 那样"读取后再丢弃"——后者仍会把旧帧读进内存、逐条
    解码/ACK，无法阻止 xreadgroup 一次性拉满旧帧，导致消费组 pending 顶到
    `realtime_detect_batch` 后就永远只能看到最旧的一批（历史积压优先）。

    - 首帧/启动延迟：开始录制前把上一轮残留的历史帧剪到 keep_latest，新帧
      不被旧帧遮挡，端到端延迟从「历史积压时长」收敛到「单批计算时延」。
    - 持续积压：生产 > 消费时，每次读取前剪掉旧帧，队列长度被钉在
      keep_latest 附近，延迟不会随时间无限拉长（跳帧/变慢的根因）。
    """
    r = get_redis()
    try:
        length = r.xlen(_frame_key())
    except Exception:  # noqa: BLE001
        return 0
    if length <= keep_latest:
        return 0
    # 必须用精确裁剪（approximate=False）：Redis 6.0.16 的 approximate 按宏节点
    # （stream-node-max-entries=100）整块删除，且 <100 条时完全不删，导致队列
    # 长期被钉在 ~100 帧而非 keep_latest，端到端延迟随积压线性拉长（变慢/跳帧/
    # 整段丢鱼）。队列量级很小（~百条），精确裁剪 O(length) 开销可忽略。
    return r.xtrim(_frame_key(), maxlen=keep_latest, approximate=False)


def read_frames_blocking(count: int = 128, block_ms: int = 6000) -> list[tuple[str, dict]]:
    """真正「攒满 count 帧」的阻塞读。

    xreadgroup 的 ``block`` 是「最多阻塞多久等待**下一条**新消息」，不是「攒多久」。
    所以不能用一次大 block 期望它攒满；这里用固定小步长（每步最多等 500ms）循环读，
    累计到 count 条或超过 block_ms 总超时。

    - 攒满 count：立即返回，交给 rfdetr_detect 做 batch=count 推理；
    - 超时但不足 count：返回已攒到的帧（避免帧率低时迟迟不出结果）。
    """
    r = get_redis()
    out: list[tuple[str, dict]] = []
    deadline = time.time() + block_ms / 1000.0
    step_ms = 500
    while len(out) < count:
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        this_block = min(step_ms, int(remaining * 1000))
        if this_block < 1:
            break
        resp = r.xreadgroup(
            _group(), "worker-1",
            {_frame_key(): ">"},
            count=count - len(out), block=this_block,
        )
        got = False
        for _stream, entries in resp or []:
            for msg_id, fields in entries:
                out.append((msg_id, fields))
                got = True
        if not got:
            # 本步超时无新消息；若已攒到 >=1 条，避免空转等待过久，直接返回
            if out:
                break
    return out


def ack_frame(msg_id: str) -> None:
    get_redis().xack(_frame_key(), _group(), msg_id)


def trim_stale_frames(
    entries: list[tuple[str, dict]], keep_latest: int = 64,
) -> list[tuple[str, dict]]:
    """丢弃过量最旧帧，只保留最新 keep_latest 帧。

    生产速率超过消费能力时，frames 流会积压大量旧帧；若照单全收逐批处理，
    端到端延迟会随积压线性拉长（表现为大屏画面一直滞后、跳帧、回溯）。
    这里保留最新若干帧直接处理，把延迟收敛到单批计算时延。

    注意：entries 已按 Stream 内消息 ID 顺序（旧→新）排列；被丢弃的旧帧由
    调用方统一 ACK（不重投），避免重复消费。
    """
    if not entries:
        return entries
    if len(entries) <= keep_latest:
        return entries
    return entries[-keep_latest:]


def trim_frames_stream(keep_latest: int = 256) -> int:
    """把 frames 流裁剪到只保留最新 keep_latest 条，返回删除条数。

    用于录制空闲/开始时清理历史积压，避免旧 session 帧污染下一轮。
    """
    r = get_redis()
    try:
        length = r.xlen(_frame_key())
    except Exception:  # noqa: BLE001
        return 0
    if length <= keep_latest:
        return 0
    return r.xtrim(_frame_key(), maxlen=keep_latest, approximate=False)


def publish_result(result: dict[str, Any], maxlen: int = 500) -> str:
    """把推理结果写入结果 Stream，供 WebSocket 广播。

    maxlen 从 5000 降到 500：结果流无人消费/无裁剪，5000 条会永久占据 Redis 内存
    （实测长期打满）。大屏只从末尾读取，500 条足够覆盖回看与短时断线重连。
    """
    r = get_redis()
    fields = {"ts": str(time.time()), "data": json.dumps(result, ensure_ascii=False)}
    return r.xadd(_result_key(), fields, maxlen=maxlen, approximate=False)


def read_results(last_id: str = "$", count: int = 50, block_ms: int = 1000) -> list[tuple[str, dict]]:
    """WebSocket 订阅端调用：从指定 id 之后读结果。"""
    r = get_redis()
    resp = r.xread({_result_key(): last_id}, count=count, block=block_ms)
    out: list[tuple[str, dict]] = []
    for _stream, entries in resp or []:
        for msg_id, fields in entries:
            out.append((msg_id, fields))
    return out


def latest_result_id() -> str:
    r = get_redis()
    info = r.xrevrange(_result_key(), count=1)
    if info:
        return info[0][0]
    return "0-0"


def stats() -> dict[str, Any]:
    r = get_redis()
    return {
        "frame_stream": _frame_key(),
        "result_stream": _result_key(),
        "frame_len": r.xlen(_frame_key()),
        "result_len": r.xlen(_result_key()),
        "group": _group(),
    }
