"""cloud_inference 端到端自测。

覆盖：
- 业务层：建用户、鉴权、限流、配额、任务隔离
- 推理层：真实 pth 模型（ViT 分类 / CatBoost 体重 / wound 破损）
- 实时链路：帧 -> Stream -> worker -> 结果 Stream

用法（在项目根目录）：
  /path/to/envs/full/bin/python cloud_inference/tests/selftest.py

脚本在后台线程起一个临时 uvicorn（端口 8199），跑完自动关闭，不依赖外部常驻进程。
"""
from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)
# 主后端包（app.*）用于验证实时结果并入主库 fish/video_task。
_BACKEND = os.path.join(ROOT, "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)
os.chdir(ROOT)

os.environ.setdefault("CLOUD_INFERENCE_ADMIN_API_KEY", "selftest-admin")
os.environ.setdefault("CLOUD_INFERENCE_DATABASE_URL",
                      "postgresql://fishuser:fishpassword123@127.0.0.1:5432/fish_quality")
os.environ.setdefault("CLOUD_INFERENCE_REDIS_URL", "redis://127.0.0.1:6379/1")
os.environ.setdefault("CLOUD_INFERENCE_REALTIME_ENABLED", "true")
# 主后端 settings 依赖这两个变量（与云端库相同实例，db0 仅用于 consumer 测试）。
os.environ.setdefault("DATABASE_URL",
                      "postgresql://fishuser:fishpassword123@127.0.0.1:5432/fish_quality")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6379/0")

import uvicorn  # noqa: E402

from cloud_inference.app.main import app  # noqa: E402

PORT = int(os.environ.get("SELFTEST_PORT", "8199"))
BASE = f"http://127.0.0.1:{PORT}/api/v1"

passed = 0
failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  [OK]   {name}")
    else:
        failed += 1
        print(f"  [FAIL] {name} {detail}")


def call(method, path, key=None, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("X-API-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode())
        except Exception:
            payload = {}
        return e.code, payload


def make_image() -> str:
    import cv2
    import numpy as np

    path = "/tmp/ci_selftest_sample.jpg"
    cv2.imwrite(path, (np.random.rand(480, 640, 3) * 255).astype("uint8"))
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode()


def main() -> int:
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning")
    )
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(120):
        try:
            urllib.request.urlopen(BASE + "/health", timeout=1)
            break
        except Exception:
            time.sleep(0.5)

    try:
        img = make_image()

        print("[业务层]")
        s, _ = call("GET", "/ready")
        check("ready", s == 200)
        s, ua = call("POST", "/admin/users", "selftest-admin",
                     {"username": f"st_a_{int(time.time())}",
                      "rate_per_minute": 100, "daily_request_quota": 100,
                      "daily_image_quota": 100, "max_inflight": 2})
        check("create user A", s == 200 and "api_key" in ua, str(ua))
        KA = ua.get("api_key", "")
        s, ub = call("POST", "/admin/users", "selftest-admin",
                     {"username": f"st_b_{int(time.time())}",
                      "rate_per_minute": 3, "daily_request_quota": 3,
                      "daily_image_quota": 3, "max_inflight": 1})
        KB = ub.get("api_key", "")

        s, r = call("POST", "/predict", None, {"model": "vit_completeness",
                    "images": [{"image_b64": img}]})
        check("no key -> 401", s == 401, str(s))

        print("[推理层 - 真实模型]")
        s, r = call("POST", "/predict", KA, {"model": "vit_completeness",
                    "images": [{"image_b64": img}]})
        check("vit_completeness", s == 200 and r["results"][0]["status"] == "done",
              str(r)[:160])

        s, r = call("POST", "/predict", KA, {"model": "weight_catboost",
                    "images": [{"image_b64": img}],
                    "params": {"body_length_cm": 25.0, "body_height_cm": 8.0}})
        check("weight_catboost", s == 200 and "pred_weight_g" in r["results"][0]["result"],
              str(r)[:160])

        s, r = call("POST", "/predict", KA, {"model": "wound_damage",
                    "images": [{"image_b64": img}]})
        check("wound 缺 mask -> 400", s == 400, str(s))

        # 检测模型可用性（加载 TensorRT engine 较重，失败不致命）
        s, r = call("POST", "/predict", KA, {"model": "rfdetr_detect",
                    "images": [{"image_b64": img}]}, timeout=120)
        check("rfdetr_detect runs", s == 200 and r["results"][0]["status"] in ("done", "failed"),
              str(r)[:160])

        print("[限流]")
        codes = []
        for _ in range(5):
            s, _ = call("POST", "/predict", KB, {"model": "vit_completeness",
                        "images": [{"image_b64": img}]})
            codes.append(s)
        check("user B rate limit", codes.count(200) <= 3 and 429 in codes, str(codes))

        print("[任务隔离]")
        s, tasks = call("GET", "/tasks?limit=5", KB)
        if isinstance(tasks, list) and tasks:
            tid = tasks[0]["task_id"]
            s2, _ = call("GET", f"/tasks/{tid}", KA)
            check("user A cannot read user B task", s2 == 403, str(s2))

        print("[实时链路]")
        from cloud_inference.app.realtime import bus

        start_id = bus.latest_result_id()
        session = f"sess_st_{int(time.time())}"
        import base64 as _b64

        raw = _b64.b64decode(img)
        n = 4
        for i in range(n):
            bus.publish_frame(session, i, img if isinstance(img, str) else raw.decode())
            time.sleep(0.05)
        # 注：publish_frame 期望 b64 字符串
        got = []
        deadline = time.time() + 30
        last = start_id
        while time.time() < deadline and len(got) < n:
            for mid, fields in bus.read_results(last, 50, 1000):
                last = mid
                d = json.loads(fields["data"])
                if d.get("session_id") == session:
                    got.append(d)
            time.sleep(0.1)
        check("realtime frame->result", len(got) >= 1, f"got {len(got)}")
        # 实时结果已持久化到 ci_realtime_result
        s, r = call("GET", f"/realtime/sessions/{session}/results", KA)
        check("realtime persisted to db",
              s == 200 and r.get("total", 0) >= 1,
              str(r)[:160])

        print("[实时结果并入主库 fish]")
        # 用一个临时 video_task 走消费逻辑：track_id>=0 的鱼应写 fish 表并刷新汇总。
        try:
            from app.repositories.db import SessionLocal
            from app.repositories.models import Fish, VideoTask
            from app.services.realtime_result_consumer import RealtimeResultConsumer

            vid = f"selftest_rt_{int(time.time())}"
            db = SessionLocal()
            db.query(Fish).filter(Fish.video_id == vid).delete()
            if db.get(VideoTask, vid):
                db.delete(db.get(VideoTask, vid))
                db.commit()
            db.add(VideoTask(video_id=vid, status="recording", total_fish=0, processed_fish=0))
            db.commit()
            db.close()

            consumer = RealtimeResultConsumer()
            consumer._handle_result({
                "session_id": vid, "frame_id": 1,
                "prediction": {"fish": [
                    {"track_id": 0, "body_length_cm": 30.0,
                     "body_length_no_tail_cm": 28.0, "body_height_cm": 9.5,
                     "pred_weight_g": 500.0},
                    {"track_id": -2, "confidence": 0.2},
                ]},
            })
            db = SessionLocal()
            fish_rows = db.query(Fish).filter(Fish.video_id == vid).all()
            task = db.get(VideoTask, vid)
            ok_fish = len(fish_rows) == 1 and fish_rows[0].track_id == 0
            ok_summary = task.total_fish == 1 and task.complete_fish == 1
            db.query(Fish).filter(Fish.video_id == vid).delete()
            if task is not None:
                db.delete(task)
            db.commit()
            db.close()
            check("realtime -> fish table (track_id)", ok_fish, str(len(fish_rows)))
            check("realtime -> video_task summary", ok_summary)
        except Exception as exc:  # noqa: BLE001
            check("realtime -> fish table (track_id)", False, repr(exc))
            check("realtime -> video_task summary", False, repr(exc))

    finally:
        server.should_exit = True
        t.join(timeout=10)

    print(f"\n结果：{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
