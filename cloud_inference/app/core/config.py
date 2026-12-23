"""cloud_inference 配置。

所有配置来自环境变量，复用现有 full conda 环境，不升级任何已装依赖。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_project_root() -> Path:
    # 本文件位于 <root>/cloud_inference/app/core/config.py
    return Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    """推理服务配置。环境变量前缀可选，直接读取同名变量。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="CLOUD_INFERENCE_",
        extra="ignore",
        case_sensitive=False,
    )

    # 基础
    host: str = "0.0.0.0"
    port: int = 8100
    app_env: str = "dev"
    api_version: str = "v1"

    # 外部依赖（默认与本机现有 PostgreSQL/Redis 共用实例，使用独立库/前缀隔离）
    database_url: str = "postgresql://fishuser:fishpassword123@127.0.0.1:5432/fish_quality"
    redis_url: str = "redis://127.0.0.1:6379/1"
    # Redis key 前缀，避免与现有 RQ 队列冲突
    redis_prefix: str = "cloud_inference"

    # 路径
    project_root: Path = _default_project_root()

    # 鉴权
    # 管理员 key，用于创建/管理普通用户；未设置则禁用管理接口
    admin_api_key: str = ""
    # 是否允许匿名（仅开发调试；生产必须 False）
    allow_anonymous: bool = False

    # 业务层默认配额（可在创建用户时覆盖）
    default_rate_per_minute: int = 30
    default_daily_request_quota: int = 5000
    default_daily_image_quota: int = 20000
    default_max_inflight: int = 4

    # 引擎
    device: str = "cuda"
    # 单次动态批处理最大样本数（rfdetr 引擎 batch=128，提到 128 才能吃满算力）
    max_batch_size: int = 128
    # 批处理攒批最长等待（毫秒）
    batch_max_wait_ms: int = 20
    # GPU 常驻模型预算（MB）；超过则按 LRU 卸载最久未用模型
    gpu_budget_mb: int = 12000
    # 模型空闲多少秒后允许被 LRU 卸载（0=不自动卸载，仅预算超限时卸载）
    model_idle_unload_seconds: int = 600
    # 启动时预加载的模型名（逗号分隔），空表示全部按需加载
    preload_models_csv: str = "vit_completeness"

    # RF-DETR TensorRT 引擎文件名（相对 models_dir/output_onnx_dynamic/）。
    # 实时链路用 batch=4 引擎（b4）。实测固定 batch 引擎无论喂几帧都补齐到固定
    # batch 执行：b64 固定开销 ~340ms（消费上限 ~3fps），b4 单帧仅 ~33ms（可轻松
    # 追平 5fps 推帧），端到端延迟降到 ~1s 内。大 batch 引擎(b64/b128)只适合离线吞吐。
    # INT8（int8-fp16 混合）引擎实测单帧中位 16.97ms vs FP16 19.67ms（约 1.16x），
    # 检测数量与 FP16 基本一致（IoU>=0.5 匹配率 >0.97）。用 INT8 引擎；若需回退，
    # 改回 "rfdetr-seg-medium-b4-fp16.engine" 即可（两者 I/O 形状完全一致）。
    rfdetr_engine: str = "rfdetr-seg-medium-b4-int8_fp16.engine"

    @property
    def preload_models(self) -> list[str]:
        return [m.strip() for m in self.preload_models_csv.split(",") if m.strip()]

    # 实时链路（Redis Streams）
    realtime_stream: str = "frames"
    realtime_result_stream: str = "results"
    realtime_consumer_group: str = "inference-workers"
    # 实时链路默认使用的模型
    realtime_model: str = "vit_completeness"
    # 是否启用检测式实时编排（rfdetr_detect -> fish_measure）。为 False 时降级为整帧分类。
    realtime_detect: bool = True
    # 实时检测置信度阈值（当前上调到 0.7，抑制低置信误检；可用环境变量覆盖）
    realtime_detect_threshold: float = 0.7
    # 逐帧跟踪帧率（ByteTrack 逻辑帧率，影响轨迹存活；与推送帧率接近即可）。
    # 必须与录制端 FISH_REALTIME_PUBLISH_FPS 对齐（默认 5），否则 lost_track_buffer
    # 会被错误换算成极短时间窗口，导致鱼短暂丢失就释放轨迹、track_id 暴涨，
    # 进而拆散主库 fish 汇总（同一条鱼被写成多条）。
    realtime_track_fps: float = 5.0
    # 标注 mask 透明度（与原 grounded_sam 一致，0~1）
    realtime_mask_alpha: float = 0.35
    # 是否启用实时 worker（消费录制帧）
    realtime_enabled: bool = True
    # 每条鱼（track_id）只测量一次：同一 session 内同 track_id 复用首次测量结果，
    # 避免每帧每条鱼都重复跑 fish_measure（这是实时吞吐上不去的主因）。
    # 设为 false 可回退到旧的“每帧每鱼都测”。
    realtime_measure_once: bool = True
    # 实时检测攒批大小：消费端把队列里积攒的帧合并成一批交给 rfdetr_detect。
    # 引擎固定 batch=4（config.rfdetr_engine），喂 1..4 帧均补齐 4 执行，计算量相同。
    # 实测 batch=4 时帧差稳定(5-6)无丢帧、画面最流畅；batch=2 反而因 worker 循环
    # 固定开销占比上升导致周期丢帧。取 4。
    realtime_detect_batch: int = 4
    # 攒批最长等待（秒）：队列里不足 realtime_detect_batch 时最多等这么久再送推理。
    # 源流 ~4.5fps 下攒满 4 帧需 ~0.9s；取 0.3s 作为低帧率兜底，保证延迟有界。
    realtime_detect_batch_wait_s: float = 0.3
    # 相邻批重叠 1 帧：上一批最后一帧在下一批开头重复送入 ByteTrack，保证轨迹不断裂。
    # 但小 batch 下重叠帧会重复推理（浪费算力）且产生重复发布风险。批已很小（4 帧），
    # ByteTrack 按 lost_track_buffer=30 帧容忍丢失，无需跨批重叠。取 0 关闭。
    realtime_batch_overlap: int = 0
    # 标注帧渲染模式：true=异步（多线程，但会跳帧/回溯/乱序，已废弃）；
    # false=同步（随结构化结果同一线程同一消息发布，严格有序，默认）。
    realtime_annotate_async: bool = False
    # 标注帧渲染节流：每 N 帧才生成一次标注帧（JPEG 编码）。其余帧只发布结构化结果，
    # 前端用最近一张标注帧保持画面。跟踪与测量不受影响（始终逐帧执行）。
    # 1=每帧渲染。实测 every=3 时画面刷新率仅 ~2fps 且间隔不均（0.2~2.6s 跳变），
    # 肉眼表现为"一卡一卡"——这是视觉卡顿的主因，非丢帧。b4 引擎检测已足够快，
    # 每帧 cv2.imencode 仅 ~66ms，改为 1（每帧渲染）保证画面连续流畅。
    realtime_annotate_every: int = 1
    # 异步渲染线程数（仅 realtime_annotate_async=true 时生效，保留兼容）
    realtime_render_workers: int = 2
    # 积压保护：消费跟不上生产时，**读取前**把 frames 流裁剪到只保留最新 N 帧
    # （旧帧 XTRIM 物理删除），把端到端延迟收敛到单批计算时延，队列长度被钉在
    # 该上限附近，不会随时间无限增长（这是「初始延迟高 + 随时间变慢/跳帧」的根因）。
    # 积压保护上限。小 batch（4）+ 短等待（0.3s）下，队列基本不会积压；
    # 取 8（约 2 个 batch），一旦超过即丢弃旧帧保最新，把延迟收敛到单批时延。
    realtime_backlog_keep_latest: int = 8
    # 测量异步：新鱼（首次出现的 track_id）的 fish_measure 移到后台线程池，
    # 主循环不被逐鱼测量阻塞（否则一帧 5 条新鱼串行测量 1.7s 会拖垮消费速率）。
    # 测量结果异步写回 measure_cache，下一帧起该 track_id 命中缓存。
    realtime_measure_async: bool = True
    # 测量线程池大小（fish_measure 纯 CPU，可并行）
    realtime_measure_workers: int = 2
    # 是否在检测前按系统标定透视矩阵把整帧矫正到传送带矩形画布：
    # 只展示传送带区域、裁掉画外杂物（黑边为标定安全边距）。缺标定或矩阵无效时
    # 自动退化为整幅原图检测（旧行为），不影响现有功能。
    realtime_warp_to_belt: bool = True
    # 展示裁剪：矫正画布 = 传送带本体 + 安全边距，标注帧若整张输出仍会保留
    # 传送带以外的边距区域。开启后按标定 canvas_margin_* 在编码/落盘前裁掉
    # 四周边距，只展示传送带矩形。检测仍跑整张画布，不影响跨边鱼检测与测量。
    # 缺少 margin 元数据时自动不裁剪。
    realtime_crop_to_belt: bool = True
    # 统计裁剪：只把与传送带矩形有交集的鱼纳入跟踪/计数/测量/落盘。
    # 与传送带矩形无交集的检测视为画外杂物，不参与计数（点选交集判定）。
    # 需要标定 margin 元数据；缺失时不过滤（保留全部检测）。
    realtime_count_belt_only: bool = True
    # 录制中是否把每条鱼的首帧 crop/mask 与标注帧落盘到 data/jobs/<video_id>/。
    # 落盘产物是录制结束后"轻量收尾"（完整性/肥满度/grounded_sam.mp4）的输入，
    # 只在录制时做少量磁盘 IO，不做任何 CPU/GPU 密集计算。
    realtime_persist_media: bool = True

    @property
    def models_dir(self) -> Path:
        return self.project_root / "algorithms" / "pth"

    @property
    def algorithms_root(self) -> Path:
        return self.project_root / "algorithms"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
