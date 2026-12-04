"""60s 视频 5fps 实时链路基准测试。

本脚本对一段 60 秒、5fps（300 帧）的视频跑完整算法 pipeline（抽帧→矫正→检测/分割/跟踪
→完整鱼筛选→鱼体测量→弓背→发布），并采集每个阶段的耗时，用于回答：

  「实时录制时，从摄像头→本机、本机前端→算法业务端、算法各模块、算法→前端显示，
    各环节的时长分别是多少；60s 视频在 5fps 下所有模块的总时长；以及能否达到实时。」

用法（在项目根目录）：
  /home/dsl/miniconda3/envs/full/bin/python \
      algorithms/tests/realtime_60s_benchmark/run_benchmark.py \
      [--input-video algorithms/tests/realtime_60s_benchmark/input_60s_5fps.mp4] \
      [--video-id 20261130_0001] \
      [--device cuda] \
      [--keep-jobs]

运行后会在本目录 results/ 下写出：
  - pipeline.log          : pipeline 完整 stdout（含 grounded_sam 逐阶段 ms 统计）
  - stage_timings.json    : 从 pipeline_state.json 提取的各阶段耗时
  - summary.md            : 汇总结论（含各模块代码相对路径/作用/时长）
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ALGO = ROOT / "algorithms"
RESULTS_DIR = Path(__file__).resolve().parent / "results"
PYTHON = ROOT / "miniconda3"  # placeholder, replaced below


def _python() -> str:
    import sys as _s
    return _s.executable


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument(
        "--input-video",
        default=str(Path(__file__).resolve().parent / "input_60s_5fps.mp4"),
    )
    p.add_argument("--video-id", default="20261130_0001")
    p.add_argument("--device", default="cuda")
    p.add_argument("--video-fps", type=int, default=5)
    p.add_argument("--box-threshold", type=float, default=0.7)
    p.add_argument("--keep-jobs", action="store_true", help="保留 data/jobs/<vid> 中间目录")
    return p.parse_args()


def run(cmd: list[str], log_path: Path) -> int:
    print("$ " + " ".join(cmd))
    with open(log_path, "w", encoding="utf-8") as fp:
        proc = subprocess.Popen(
            cmd, stdout=fp, stderr=subprocess.STDOUT, text=True,
            cwd=str(ROOT),
        )
        return proc.wait()


def main() -> int:
    args = parse_args()
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    input_video = Path(args.input_video).expanduser().resolve()
    if not input_video.exists():
        print(f"[ERROR] 输入视频不存在：{input_video}")
        return 2

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = RESULTS_DIR / f"pipeline_{stamp}.log"

    # 清理历史 job/results 冲突目录（--overwrite 由 pipeline 自行清空）
    job_dir = ROOT / "data" / "jobs" / args.video_id
    result_dir = ROOT / "data" / "results" / args.video_id

    cmd = [
        _python(),
        "-m", "algorithms.tools.run_video_pipeline",
        "--video-id", args.video_id,
        "--input-video", str(input_video),
        "--video-fps", str(args.video_fps),
        "--device", args.device,
        "--box-threshold", str(args.box_threshold),
        "--overwrite",
    ]

    print(f"== 基准测试开始 {stamp} ==")
    print(f"input_video : {input_video}")
    print(f"video_id    : {args.video_id}")
    print(f"fps         : {args.video_fps}  device={args.device}  box_threshold={args.box_threshold}")
    t0 = time.perf_counter()
    rc = run(cmd, log_path)
    wall = time.perf_counter() - t0
    print(f"== 结束 rc={rc} wall={wall:.3f}s ==\n日志：{log_path}")

    # 提取 stage_timings
    state_path = job_dir / "state" / "pipeline_state.json"
    timing_out: dict = {
        "wall_seconds": round(wall, 3),
        "return_code": rc,
        "video_id": args.video_id,
        "input_video": str(input_video),
        "video_fps": args.video_fps,
        "device": args.device,
        "box_threshold": args.box_threshold,
    }
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        timing_out["status"] = state.get("status")
        timing_out["elapsed_seconds"] = state.get("elapsed_seconds")
        timing_out["stage_timings"] = state.get("stage_timings", {})
        timing_out["completed_stages"] = state.get("completed_stages", [])
        timing_out["failed_stage"] = state.get("failed_stage", "")
        timing_out["error_message"] = state.get("error_message", "")

    timing_json = RESULTS_DIR / f"stage_timings_{stamp}.json"
    timing_json.write_text(
        json.dumps(timing_out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"stage timings -> {timing_json}")

    # 汇总打印
    if "stage_timings" in timing_out:
        print("\n== 各阶段耗时 (pipeline_state.json) ==")
        for stage, t in timing_out["stage_timings"].items():
            print(f"  {stage:24s} {t.get('elapsed_seconds')} s")

    # 提取 grounded_sam 逐阶段 ms 统计
    if log_path.exists():
        lines = log_path.read_text(encoding="utf-8").splitlines()
        started = False
        print("\n== grounded_sam 逐阶段 steady-state 计时 ==")
        for ln in lines:
            if "per-stage steady-state timing" in ln:
                started = True
                continue
            if started:
                if ln.strip().startswith("===") or ln.strip() == "":
                    break
                print(ln)

    # 保留或清理 jobs 目录
    if not args.keep_jobs and job_dir.exists():
        shutil.rmtree(job_dir, ignore_errors=True)
        print(f"\n[cleanup] 已删除 {job_dir}")

    return rc


if __name__ == "__main__":
    raise SystemExit(main())
