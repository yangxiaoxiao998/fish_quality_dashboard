"""测量前端(本机) -> 算法业务端 -> 前端显示 的通信环节时长（与算法计算分离）。

方法：向 cloud_inference 的 Redis 结果流注入合成结果（不跑算法），
通过与浏览器相同的 Vite /ci WebSocket 代理订阅，测：
  - publish(Redis) -> 客户端收到（纯通信+WS 轮询+代理）
分别测小 payload（纯 JSON）与大 payload（带 ~900KB annotated_frame_b64）。
"""
import asyncio, json, time, uuid, io, base64, sys
import websockets, redis
import numpy as np, cv2

REDIS = "redis://127.0.0.1:6379/1"
r = redis.Redis.from_url(REDIS, decode_responses=True)

# 生成与实时标注帧同量级的大 payload
img = (np.random.rand(720, 1280, 3) * 255).astype("uint8")
ok, enc = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
BIG_B64 = base64.b64encode(enc.tobytes()).decode()


async def measure(ws_url, label, with_frame, n=12):
    sid = "comm_" + uuid.uuid4().hex[:8]
    lat = []
    async with websockets.connect(ws_url, max_size=None) as ws:
        await asyncio.sleep(0.3)
        for i in range(n):
            fid = 5000000 + i
            pred = {"fish": [{"bbox": [0,0,1,1], "confidence": 0.9, "track_id": 0}], "fish_count": 1}
            if with_frame:
                pred["annotated_frame_b64"] = BIG_B64
            payload = {"session_id": sid, "frame_id": fid, "src_ts": time.time(),
                       "model": "probe", "status": "done", "prediction": pred}
            t0 = time.time()
            r.xadd("cloud_inference:stream:results",
                   {"ts": str(t0), "data": json.dumps(payload)},
                   maxlen=5000, approximate=True)
            deadline = time.time() + 8
            while time.time() < deadline:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=8)
                except asyncio.TimeoutError:
                    break
                t1 = time.time()
                try:
                    m = json.loads(raw)
                except Exception:
                    continue
                if m.get("type") != "result" or not m.get("data"):
                    continue
                d = m["data"]
                if d.get("session_id") == sid and int(d.get("frame_id", -1)) == fid:
                    lat.append((t1 - t0) * 1000.0)
                    break
            await asyncio.sleep(0.05)
    lat.sort()
    if lat:
        k = len(lat)
        p = lambda q: lat[min(k-1, int(k*q))]
        print(f"[{label}] n={k} publish->client: p50={p(0.5):.1f}ms p90={p(0.9):.1f}ms max={lat[-1]:.1f}ms")
    else:
        print(f"[{label}] no samples")


async def main():
    await measure("ws://127.0.0.1:5173/ci/realtime/ws", "小payload(纯JSON)   ", with_frame=False)
    await measure("ws://127.0.0.1:5173/ci/realtime/ws", "大payload(~900KB标注帧)", with_frame=True)


asyncio.run(main())
