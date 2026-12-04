"""实时链路队列/时延诊断监控脚本。

目的：定位「消费端推帧不连续 / 视频流队列 1024 帧满了」的根因。

采样指标（每秒一次）：
- 视频流队列（Redis Stream frames）长度 / 首尾消息时间跨度（积压时长）
- 生产端发布器状态（发布帧数 / 丢帧数 / 内部队列大小）
- 消费端 worker 状态（processed / detect 批大小 / measure_cached）
- 结果流（results）长度与最新结果 src_ts → 端到端时延
- 各环节耗时：生产队列填充耗时、检测批耗时、逐帧标注/测量耗时、推前端(结果流)时延

用法：
  /home/dsl/miniconda3/envs/full/bin/python \
      algorithms/tests/realtime_queue_diag/monitor_live.py \
      [--duration 60] [--out results/sample.jsonl]
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.request
from pathlib import Path

import redis


def _http_json(url: str, timeout: float = 5.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except Exception as exc:  # noqa: BLE001
        return {"_error": str(exc)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=float, default=60.0)
    ap.add_argument("--out", default="results/sample.jsonl")
    ap.add_argument("--backend", default="http://127.0.0.1:8000")
    ap.add_argument("--ci", default="http://127.0.0.1:8100")
    ap.add_argument("--ci-key", default="dev-admin-key")
    ap.add_argument("--redis", default="redis://127.0.0.1:6379/1")
    args = ap.parse_args()

    out_path = Path(__file__).resolve().parent / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)

    r = redis.Redis.from_url(args.redis, decode_responses=True)

    start = time.time()
    n = 0
    prev_worker = None
    prev_wall = None

    with open(out_path, "w", encoding="utf-8") as f:
        while time.time() - start < args.duration:
            wall = time.time()
            rec = {"wall": round(wall, 3)}

            # 1) 视频流队列
            frames_key = "cloud_inference:stream:frames"
            results_key = "cloud_inference:stream:results"
            try:
                rec["frames_len"] = r.xlen(frames_key)
                rec["results_len"] = r.xlen(results_key)
                first = r.xrange(frames_key, count=1)
                last = r.xrevrange(frames_key, count=1)
                if first and last:
                    ft = float(first[0][1].get("ts", 0) or 0)
                    lt = float(last[0][1].get("ts", 0) or 0)
                    rec["frames_span_s"] = round(lt - ft, 3)
                    rec["frames_first_ts"] = ft
                    rec["frames_last_ts"] = lt
                # 最新结果端到端时延
                last_res = r.xrevrange(results_key, count=1)
                if last_res:
                    data = json.loads(last_res[0][1].get("data", "{}"))
                    src_ts = float(data.get("src_ts", 0) or 0)
                    res_ts = float(last_res[0][1].get("ts", 0) or 0)
                    rec["result_e2e_lag_s"] = round(res_ts - src_ts, 3)
                    rec["result_session"] = data.get("session_id")
                    rec["result_frame_id"] = data.get("frame_id")
            except Exception as exc:  # noqa: BLE001
                rec["frames_error"] = str(exc)

            # 2) 生产端发布器状态
            cam = _http_json(f"{args.backend}/api/camera_yzt/status")
            pub = cam.get("realtime_publisher") or {}
            rec["camera_state"] = cam.get("state")
            rec["camera_video_id"] = cam.get("current_video_id")
            rec["publisher"] = {
                "enabled": pub.get("enabled"),
                "publish_fps": pub.get("publish_fps"),
                "published": pub.get("published"),
                "dropped": pub.get("dropped"),
                "errors": pub.get("errors"),
                "queue_size": pub.get("queue_size"),
            }

            # 3) 消费端 worker 状态
            try:
                req = urllib.request.Request(
                    f"{args.ci}/api/v1/realtime/status",
                    headers={"X-API-Key": args.ci_key},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    ci = json.loads(resp.read().decode())
                w = ci.get("worker") or {}
                rec["worker"] = {
                    "processed": w.get("processed"),
                    "errors": w.get("errors"),
                    "detected_fish": w.get("detected_fish"),
                    "measure_ok": w.get("measure_ok"),
                    "measure_cached": w.get("measure_cached"),
                    "detect_batch": w.get("detect_batch"),
                    "batch_overlap": w.get("batch_overlap"),
                }
                if prev_worker is not None and prev_wall is not None:
                    dt = wall - prev_wall
                    if dt > 0:
                        rec["worker_throughput_fps"] = round(
                            (w.get("processed", 0) - prev_worker.get("processed", 0)) / dt, 3
                        )
                        rec["worker_measure_rate"] = round(
                            (w.get("measure_ok", 0) - prev_worker.get("measure_ok", 0)) / dt, 3
                        )
                prev_worker = w
                prev_wall = wall
            except Exception as exc:  # noqa: BLE001
                rec["worker_error"] = str(exc)

            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            n += 1
            time.sleep(1.0)

    print(f"sampled {n} points -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
