#!/usr/bin/env python3
"""Build a fixed-batch TensorRT engine from the RF-DETR ONNX export.

Designed for:
  - TensorRT 10.8.x
  - NVIDIA RTX 5060 Ti
  - ONNX input: (-1, 3, 432, 432)
  - Runtime input: (batch, 3, 432, 432)

Supported precisions:
  - fp16  : FP16 mixed precision (previous default)
  - int8  : INT8 implicit quantization with entropy-v2 calibration
  - int8-fp16 : INT8 with FP16 fallback for layers TensorRT refuses to quantize

INT8 calibration images are sampled from the real input distribution: video
frames (``--calib-source``/``--calib-source-dir``) are optionally warped with the
current perspective calibration, then resized/normalized exactly like the
runtime pre-processing so the activation ranges match inference.

The previous engine is backed up only after the new engine has been built and
successfully deserialized.
"""

from __future__ import annotations

import argparse
import gc
import json
import random
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable

import numpy as np

try:
    import tensorrt as trt
except ImportError as exc:
    raise SystemExit(
        "TensorRT is not installed in the current Python environment.\n"
        "Activate the full environment first: conda activate full"
    ) from exc


EXPECTED_TRT_MAJOR_MINOR = (10, 8)
EXPECTED_ONNX_SHAPE = (-1, 3, 432, 432)
FIXED_BATCH_SIZE = 64
FIXED_INPUT_SHAPE = (FIXED_BATCH_SIZE, 3, 432, 432)
GIB = 1024**3
MIB = 1024**2

# ImageNet normalization used by the runtime pre-processing
# (``TensorRTRFDETRSegMedium._preprocess_batch``). Calibration must use the same
# pipeline so INT8 activation ranges match what the engine sees at inference.
IMAGENET_MEANS = np.asarray([0.485, 0.456, 0.406], dtype=np.float32)
IMAGENET_STDS = np.asarray([0.229, 0.224, 0.225], dtype=np.float32)
SUPPORTED_PRECISIONS = ("fp16", "int8", "int8-fp16")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Convert RF-DETR ONNX to a TensorRT 10.8 engine (FP16 or INT8) "
            "with a fixed batch size."
        )
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=FIXED_BATCH_SIZE,
        help="fixed batch size for the engine (default 64; use 128 for larger batching)",
    )
    parser.add_argument(
        "--precision",
        choices=SUPPORTED_PRECISIONS,
        default="fp16",
        help=(
            "fp16=FP16 mixed precision; int8=pure INT8 with FP16 fallback "
            "disabled; int8-fp16=INT8 plus FP16 fallback for unsupported layers"
        ),
    )
    parser.add_argument(
        "--onnx",
        type=Path,
        default=Path(
            "algorithms/pth/output_onnx_dynamic/rfdetr-seg-medium.onnx"
        ),
        help="input ONNX path",
    )
    parser.add_argument(
        "--engine",
        type=Path,
        default=None,
        help=(
            "output TensorRT engine path; defaults to "
            "rfdetr-seg-medium-b<batch>-<precision>.engine next to the ONNX"
        ),
    )
    parser.add_argument(
        "--workspace-gib",
        type=float,
        default=8.0,
        help="TensorRT workspace upper limit in GiB (default: 8)",
    )
    parser.add_argument(
        "--calib-source",
        type=Path,
        action="append",
        default=None,
        help=(
            "video or image used for INT8 calibration (repeatable). "
            "Videos are sampled; images are used directly."
        ),
    )
    parser.add_argument(
        "--calib-source-dir",
        type=Path,
        action="append",
        default=None,
        help=(
            "directory scanned recursively for calibration images "
            "(jpg/png/bmp); repeatable"
        ),
    )
    parser.add_argument(
        "--calib-frames",
        type=int,
        default=256,
        help="number of calibration frames to collect (default 256)",
    )
    parser.add_argument(
        "--calib-warp",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "warp calibration frames with the current perspective calibration "
            "before resizing, matching the real-time pipeline (default: on)"
        ),
    )
    parser.add_argument(
        "--calib-cache",
        type=Path,
        default=None,
        help=(
            "calibration cache path; defaults to <engine>.calib.cache. "
            "Reused across builds when present"
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="enable verbose TensorRT logs",
    )
    args = parser.parse_args()

    if args.engine is None:
        precision_tag = args.precision.replace("-", "_")
        args.engine = args.onnx.with_name(
            f"rfdetr-seg-medium-b{args.batch_size}-{precision_tag}.engine"
        )
    if args.calib_cache is None:
        args.calib_cache = args.engine.with_name(args.engine.name + ".calib.cache")
    if args.precision in ("int8", "int8-fp16") and not (
        args.calib_source or args.calib_source_dir
    ):
        parser.error(
            "INT8 build requires --calib-source and/or --calib-source-dir "
            "for calibration images."
        )
    if args.calib_frames <= 0:
        parser.error("--calib-frames must be greater than zero")
    return args


def as_shape(values: Iterable[int]) -> tuple[int, ...]:
    return tuple(int(value) for value in values)


def parse_version(version: str) -> tuple[int, int]:
    try:
        parts = version.split(".")
        return int(parts[0]), int(parts[1])
    except (IndexError, ValueError) as exc:
        raise RuntimeError(f"Cannot parse TensorRT version: {version}") from exc


def print_rule(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def print_network_outputs(network: trt.INetworkDefinition) -> None:
    print("ONNX outputs:")
    for index in range(network.num_outputs):
        tensor = network.get_output(index)
        print(
            f"  [{index}] name={tensor.name}, "
            f"shape={as_shape(tensor.shape)}, dtype={tensor.dtype}"
        )


def _iter_calibration_images(
    sources: list[Path] | None,
    source_dirs: list[Path] | None,
) -> list[Path]:
    image_exts = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff", ".webp"}
    video_exts = {".mp4", ".avi", ".mov", ".mkv", ".webm"}
    images: list[Path] = []
    videos: list[Path] = []

    def _classify(path: Path) -> None:
        suffix = path.suffix.lower()
        if suffix in image_exts:
            images.append(path)
        elif suffix in video_exts:
            videos.append(path)

    for source in sources or []:
        source = source.expanduser().resolve()
        if source.is_dir():
            for path in sorted(source.rglob("*")):
                if path.is_file():
                    _classify(path)
        elif source.is_file():
            _classify(source)
        else:
            raise FileNotFoundError(f"Calibration source not found: {source}")

    for directory in source_dirs or []:
        directory = directory.expanduser().resolve()
        if not directory.is_dir():
            raise FileNotFoundError(f"Calibration dir not found: {directory}")
        for path in sorted(directory.rglob("*")):
            if path.is_file():
                _classify(path)

    if not images and not videos:
        raise FileNotFoundError(
            "No calibration images/videos found in the provided sources."
        )
    # Videos are cheapest to sample many frames from, so prefer them first.
    return videos + images


def _load_calibration_spec() -> tuple[np.ndarray, int, int] | None:
    """Load the perspective matrix + output canvas size used by the runtime."""
    algorithms_root = Path(__file__).resolve().parents[1]
    if str(algorithms_root) not in sys.path:
        sys.path.insert(0, str(algorithms_root))
    try:
        from core.calibration_config import (  # type: ignore[import-not-found]
            candidate_transform_json_paths,
            normalize_transform_matrix,
        )
    except Exception:
        return None

    for path in candidate_transform_json_paths():
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        try:
            matrix = normalize_transform_matrix(data.get("transform_matrix"))
        except Exception:
            continue
        out_w = data.get("output_width") or data.get("pixel_length")
        out_h = data.get("output_height") or data.get("vertical_distance")
        try:
            out_w = int(out_w)
            out_h = int(out_h)
        except (TypeError, ValueError):
            continue
        if out_w > 0 and out_h > 0:
            return np.asarray(matrix, dtype=np.float64), out_w, out_h
    return None


def _to_calibration_rgb(
    frame_bgr: np.ndarray,
    spec: tuple[np.ndarray, int, int] | None,
    warp: bool,
) -> np.ndarray:
    import cv2

    if warp and spec is not None:
        matrix, out_w, out_h = spec
        try:
            frame_bgr = cv2.warpPerspective(
                frame_bgr,
                matrix,
                (out_w, out_h),
                flags=cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=(0, 0, 0),
            )
        except Exception:
            pass
    rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
    resized = cv2.resize(
        rgb,
        (FIXED_INPUT_SHAPE[3], FIXED_INPUT_SHAPE[2]),
        interpolation=cv2.INTER_LINEAR,
    )
    return np.ascontiguousarray(resized, dtype=np.uint8)


def collect_calibration_frames(
    sources: list[Path],
    count: int,
    spec: tuple[np.ndarray, int, int] | None,
    warp: bool,
) -> list[np.ndarray]:
    """Collect ``count`` resized RGB frames from videos/images for calibration."""
    import cv2

    frames: list[np.ndarray] = []
    video_paths = [p for p in sources if p.suffix.lower() in {".mp4", ".avi", ".mov", ".mkv", ".webm"}]
    image_paths = [p for p in sources if p not in video_paths]

    # Split the budget across videos, reading evenly spaced frames from each.
    if video_paths:
        per_video = max(1, count // len(video_paths))
        for video_path in video_paths:
            if len(frames) >= count:
                break
            cap = cv2.VideoCapture(str(video_path))
            if not cap.isOpened():
                print(f"[calib] WARN: cannot open video {video_path}")
                continue
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            wanted = min(per_video, count - len(frames))
            if total <= 0:
                indexes = list(range(wanted))
            else:
                step = max(1, total // wanted)
                indexes = [min(total - 1, i * step) for i in range(wanted)]
            got = 0
            for frame_index in indexes:
                cap.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
                ok, frame = cap.read()
                if not ok or frame is None:
                    continue
                frames.append(_to_calibration_rgb(frame, spec, warp))
                got += 1
                if len(frames) >= count:
                    break
            cap.release()
            print(f"[calib] {video_path.name}: {got} frames")

    if len(frames) < count and image_paths:
        random.Random(0).shuffle(image_paths)
        for image_path in image_paths:
            if len(frames) >= count:
                break
            frame = cv2.imread(str(image_path), cv2.IMREAD_COLOR)
            if frame is None:
                continue
            frames.append(_to_calibration_rgb(frame, spec, warp))

    if not frames:
        raise RuntimeError("Calibration frame collection produced zero frames.")
    if len(frames) < count:
        print(f"[calib] WARN: only collected {len(frames)}/{count} frames")
    print(f"[calib] collected {len(frames)} calibration frames")
    return frames


class RfdetrInt8Calibrator(trt.IInt8EntropyCalibrator2):
    """Entropy-v2 calibrator feeding pre-processed frames from a device buffer."""

    def __init__(
        self,
        frames: list[np.ndarray],
        cache_path: Path,
        input_shape: tuple[int, int, int, int],
        batch_size: int = 8,
    ) -> None:
        super().__init__()
        self._frames = frames
        self._cache_path = Path(cache_path)
        self._input_shape = tuple(int(v) for v in input_shape)
        self._batch_size = max(1, min(int(batch_size), self._input_shape[0]))
        self._cursor = 0
        self._device_tensor = None

    def get_batch_size(self) -> int:  # noqa: N802 (TensorRT API)
        return self._batch_size

    def get_batch(self, names):  # noqa: N802 (TensorRT API)
        if self._cursor >= len(self._frames):
            return None

        import torch

        chunk = self._frames[self._cursor : self._cursor + self._batch_size]
        self._cursor += len(chunk)

        batch = np.empty(self._input_shape, dtype=np.float32)
        for index, rgb in enumerate(chunk):
            image = rgb.astype(np.float32) / 255.0
            image = (image - IMAGENET_MEANS) / IMAGENET_STDS
            batch[index] = np.transpose(image, (2, 0, 1))
        # Pad the tail batch by repeating the last real frame.
        for index in range(len(chunk), self._batch_size):
            batch[index] = batch[len(chunk) - 1]

        if self._device_tensor is None:
            self._device_tensor = torch.empty(
                self._input_shape, dtype=torch.float32, device="cuda"
            )
        self._device_tensor.copy_(torch.from_numpy(batch), non_blocking=False)
        torch.cuda.synchronize()
        return [int(self._device_tensor.data_ptr())]

    def read_calibration_cache(self):  # noqa: N802 (TensorRT API)
        if self._cache_path.is_file():
            print(f"[calib] reusing cache: {self._cache_path}")
            return self._cache_path.read_bytes()
        return None

    def write_calibration_cache(self, cache):  # noqa: N802 (TensorRT API)
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._cache_path.write_bytes(bytes(cache))
        print(f"[calib] wrote cache: {self._cache_path}")


def validate_engine(
    engine_file: Path,
    logger: trt.ILogger,
    input_name: str,
    input_shape: tuple[int, ...],
) -> None:
    print("\n[4/5] Deserializing and validating the new engine...")

    runtime = trt.Runtime(logger)
    engine_bytes = engine_file.read_bytes()
    engine = runtime.deserialize_cuda_engine(engine_bytes)
    if engine is None:
        raise RuntimeError("The newly built engine could not be deserialized")

    profile = tuple(
        as_shape(shape)
        for shape in engine.get_tensor_profile_shape(input_name, 0)
    )
    expected_profile = (
        input_shape,
        input_shape,
        input_shape,
    )

    print("Engine profile:")
    print("  min:", profile[0])
    print("  opt:", profile[1])
    print("  max:", profile[2])

    if profile != expected_profile:
        raise RuntimeError(
            "The engine profile is not fixed batch: "
            f"expected={expected_profile}, actual={profile}"
        )

    context = engine.create_execution_context()
    if context is None:
        raise RuntimeError("Could not create a TensorRT execution context")

    declared_shape = as_shape(engine.get_tensor_shape(input_name))
    if -1 in declared_shape:
        if not context.set_input_shape(input_name, input_shape):
            raise RuntimeError(
                f"Could not set runtime input shape to {input_shape}"
            )

    runtime_shape = as_shape(context.get_tensor_shape(input_name))
    print("Declared input shape:", declared_shape)
    print("Runtime input shape: ", runtime_shape)
    if runtime_shape != input_shape:
        raise RuntimeError(
            "Unexpected runtime input shape: "
            f"expected={input_shape}, actual={runtime_shape}"
        )

    print("Engine I/O tensors:")
    for index in range(engine.num_io_tensors):
        name = engine.get_tensor_name(index)
        print(
            f"  [{index}] name={name}, "
            f"shape={as_shape(context.get_tensor_shape(name))}, "
            f"dtype={engine.get_tensor_dtype(name)}, "
            f"mode={engine.get_tensor_mode(name)}"
        )

    del context
    del engine
    del runtime


def build_engine(args: argparse.Namespace) -> Path:
    onnx_path = args.onnx.expanduser().resolve()
    engine_path = args.engine.expanduser().resolve()
    temporary_path = engine_path.with_name(engine_path.name + ".building")

    input_shape = (int(args.batch_size), 3, 432, 432)

    if args.workspace_gib <= 0:
        raise ValueError("--workspace-gib must be greater than zero")
    if parse_version(trt.__version__) != EXPECTED_TRT_MAJOR_MINOR:
        raise RuntimeError(
            "This script requires TensorRT 10.8.x; "
            f"the current version is {trt.__version__}"
        )
    if not onnx_path.is_file():
        raise FileNotFoundError(f"ONNX file not found: {onnx_path}")

    engine_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path.unlink(missing_ok=True)

    severity = trt.Logger.VERBOSE if args.verbose else trt.Logger.INFO
    logger = trt.Logger(severity)
    trt.init_libnvinfer_plugins(logger, "")

    is_int8 = args.precision in ("int8", "int8-fp16")

    print_rule("TensorRT engine build configuration")
    print("TensorRT version: ", trt.__version__)
    print("ONNX:             ", onnx_path)
    print("Engine:           ", engine_path)
    print("Input shape:      ", input_shape)
    print("Precision:        ", args.precision)
    print("Workspace limit:  ", f"{args.workspace_gib:g} GiB")

    builder = trt.Builder(logger)
    if builder is None:
        raise RuntimeError("Could not create a TensorRT builder")
    if not builder.platform_has_fast_fp16:
        raise RuntimeError("The current GPU does not report fast FP16 support")
    if is_int8 and not builder.platform_has_fast_int8:
        raise RuntimeError("The current GPU does not report fast INT8 support")

    network_flags = 1 << int(
        trt.NetworkDefinitionCreationFlag.EXPLICIT_BATCH
    )
    network = builder.create_network(network_flags)
    parser = trt.OnnxParser(network, logger)

    print("\n[1/5] Parsing ONNX...")
    if not parser.parse_from_file(str(onnx_path)):
        errors = "\n".join(
            str(parser.get_error(index))
            for index in range(parser.num_errors)
        )
        raise RuntimeError(f"ONNX parsing failed:\n{errors}")

    if network.num_inputs != 1:
        names = [
            network.get_input(index).name
            for index in range(network.num_inputs)
        ]
        raise RuntimeError(
            f"Expected exactly one ONNX input, found {network.num_inputs}: {names}"
        )

    input_tensor = network.get_input(0)
    input_name = input_tensor.name
    onnx_shape = as_shape(input_tensor.shape)
    print("ONNX input name: ", input_name)
    print("ONNX input shape:", onnx_shape)
    print("ONNX input dtype:", input_tensor.dtype)
    print_network_outputs(network)

    if onnx_shape != EXPECTED_ONNX_SHAPE:
        raise RuntimeError(
            "Unexpected ONNX input shape: "
            f"expected={EXPECTED_ONNX_SHAPE}, actual={onnx_shape}"
        )

    print(f"\n[2/5] Configuring fixed {args.precision} profile...")
    config = builder.create_builder_config()
    workspace_bytes = int(args.workspace_gib * GIB)
    config.set_memory_pool_limit(trt.MemoryPoolType.WORKSPACE, workspace_bytes)

    calibrator = None
    if args.precision == "fp16":
        config.set_flag(trt.BuilderFlag.FP16)
    else:
        config.set_flag(trt.BuilderFlag.INT8)
        if args.precision == "int8-fp16":
            # Allow FP16 fallback for layers TensorRT declines to quantize.
            config.set_flag(trt.BuilderFlag.FP16)
        sources = _iter_calibration_images(
            args.calib_source, args.calib_source_dir
        )
        spec = _load_calibration_spec() if args.calib_warp else None
        if args.calib_warp and spec is None:
            print("[calib] WARN: no perspective calibration found; "
                  "calibrating on unwarped frames")
        frames = collect_calibration_frames(
            sources,
            int(args.calib_frames),
            spec,
            bool(args.calib_warp),
        )
        calibrator = RfdetrInt8Calibrator(
            frames,
            args.calib_cache,
            input_shape=input_shape,
        )
        config.int8_calibrator = calibrator
        print(f"[calib] entropy-v2 calibrator ready ({len(frames)} frames)")

    profile = builder.create_optimization_profile()
    # TensorRT 10.8 Python API returns None from set_shape() on success.
    # Do not use its return value as a Boolean; validate the stored shapes.
    profile.set_shape(
        input_name,
        input_shape,
        input_shape,
        input_shape,
    )

    actual_profile = tuple(
        as_shape(shape) for shape in profile.get_shape(input_name)
    )
    expected_profile = (
        input_shape,
        input_shape,
        input_shape,
    )
    if actual_profile != expected_profile or not profile:
        raise RuntimeError(
            "Invalid TensorRT optimization profile: "
            f"expected={expected_profile}, actual={actual_profile}"
        )

    if config.add_optimization_profile(profile) < 0:
        raise RuntimeError("Could not add the TensorRT optimization profile")

    print("Profile min:", actual_profile[0])
    print("Profile opt:", actual_profile[1])
    print("Profile max:", actual_profile[2])

    print("\n[3/5] Building the engine; this can take several minutes...")
    started_at = time.monotonic()
    serialized_engine = builder.build_serialized_network(network, config)
    elapsed = time.monotonic() - started_at
    if serialized_engine is None:
        raise RuntimeError(
            "TensorRT engine build failed; inspect the TensorRT log above"
        )

    temporary_path.write_bytes(bytes(serialized_engine))
    print(f"Build time: {elapsed:.2f} seconds")
    print(f"Temporary engine size: {temporary_path.stat().st_size / MIB:.2f} MiB")

    del serialized_engine
    del calibrator
    del profile
    del config
    del parser
    del network
    del builder
    gc.collect()

    validate_engine(temporary_path, logger, input_name, input_shape)

    print("\n[5/5] Publishing validated engine...")
    if engine_path.exists():
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = engine_path.with_name(
            f"{engine_path.name}.previous_{timestamp}.bak"
        )
        shutil.copy2(engine_path, backup_path)
        print("Previous engine backup:", backup_path)

    temporary_path.replace(engine_path)
    print_rule("TensorRT engine build succeeded")
    print("Output:       ", engine_path)
    print("Size:         ", f"{engine_path.stat().st_size / MIB:.2f} MiB")
    print("Input shape:  ", input_shape)
    print("Precision:    ", args.precision)
    if is_int8:
        print("Calib cache:  ", args.calib_cache)
    return engine_path


def main() -> int:
    args = parse_args()
    temporary_path = args.engine.expanduser().resolve().with_name(
        args.engine.expanduser().resolve().name + ".building"
    )
    try:
        build_engine(args)
    except KeyboardInterrupt:
        temporary_path.unlink(missing_ok=True)
        print("\nBuild interrupted; temporary engine removed.", file=sys.stderr)
        return 130
    except Exception as exc:
        temporary_path.unlink(missing_ok=True)
        print(f"\n[ERROR] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())