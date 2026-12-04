# 云端推理服务开发阶段记录（cloud_development_stage）

> 本文件记录 **cloud_inference 多用户云端视觉推理平台** 的开发进度与待办。
> 目标：让一个**没有本次对话上下文**的新会话，仅凭本文件就能继续开发、运行与验收。
> 最后更新：2026-11-27（实时结果并入主库 fish/video_task + 浏览器检查完成）

---

## 0. 一句话现状

`cloud_inference/` 已完成一个**可运行、已实测通过**的多用户云端推理服务：
业务控制层（FastAPI：认证/限流/配额/任务/权限隔离）+ 常驻推理引擎（模型常驻、动态批处理、GPU 预算 LRU），
已接入 `algorithms/pth` 的 **6 个真实能力**（ViT 完整性、破损 MaskRCNN、CatBoost 体重、RF-DETR 检测、鱼体几何测量，以及实时逐帧跟踪标注），
并含 Redis Streams 实时链路、WebSocket 推送、实时结果持久化（独立表 `ci_realtime_result`），
以及后端结果消费者把实时结果按 track_id 并入主系统 `fish/video_task`（可按需生成视频报表）。
**尚未提交任何 Git 改动**（按用户要求，待实时系统改造完成且系统正常运行后再提交）。

> 自测现状：`cloud_inference/tests/selftest.py` → **13 passed, 0 failed**。

---

## 1. 关键前提（必须先知道）

### 1.1 运行环境（不要升级、不要污染）
- Python：**复用现有 conda 环境 `full`**（`/home/dsl/miniconda3/envs/full/bin/python`）。
  - 已装且**不得改动版本**：fastapi 0.134 / starlette 0.52 / pydantic 2.12 / pydantic-settings 2.13 /
    sqlalchemy 2.0.47 / psycopg 3.3 / psycopg2-binary 2.9 / redis 7.2 / rq 2.7 / numpy 2.2 /
    opencv 4.11 / torch 2.7.0+cu128 / torchvision 0.22 / transformers 4.38 / catboost 1.2 /
    scikit-learn 1.7 / pandas 2.3 / **tensorrt 10.8** / websockets 16。
  - **没有**安装：reportlab、onnxruntime（不要引入，除非明确需要且不影响现有）。
- GPU：RTX 5060 Ti 16GB。**与现有录制/离线 pipeline 共用同一块 GPU**，务必控制显存预算。
- Git 分支：`feat/cloud-development`（远程 `yangxiaoxiao998/fish_quality_dashboard`）。
  **当前所有改动未提交**。

### 1.2 真实外部依赖（实测确认）
- PostgreSQL：本机实际凭据为 **`fishuser:fishpassword123 @ 127.0.0.1:5432/fish_quality`**
  （注意：不是 `fish:fish@fishdb`，README/旧脚本里的 fish/fishdb 是错的）。
- Redis：本机 6379 可用，版本 6.0.16（**支持 Streams**）。
  - 现有 RQ 用 **db 0**；cloud_inference 用 **db 1**，key 前缀 `cloud_inference`，互不干扰。

### 1.3 数据隔离（零冲突原则）
- 数据库：云端服务所有表用 **`ci_` 前缀**（`ci_user` / `ci_task` / `ci_usage_daily`），与主系统的
  `video_task` / `fish` 等表**同库不同表**，绝不影响主系统。
- Redis：独立 db 1 + 前缀 `cloud_inference`。

---

## 2. 目录与文件地图

```text
cloud_inference/
├── __init__.py
├── README.md                      # 面向部署者的完整说明（架构/接口/实时/启动）
├── app/
│   ├── __init__.py
│   ├── main.py                    # FastAPI 入口；lifespan: init_db + engine.start + realtime worker
│   ├── models.py                  # ORM: ci_user / ci_task / ci_usage_daily
│   ├── core/
│   │   ├── __init__.py
│   │   ├── config.py              # Settings（环境变量，前缀 CLOUD_INFERENCE_）
│   │   ├── db.py                  # SQLAlchemy engine/session；Base；init_db()
│   │   ├── auth.py                # API Key 认证（只存 SHA256）；admin key；require_admin
│   │   ├── redis_client.py        # RateLimiter / ConcurrencyGuard / QuotaChecker（Redis Lua）
│   │   └── images.py              # base64/data URL -> PIL
│   ├── engine/
│   │   ├── __init__.py
│   │   ├── engine.py              # InferenceEngine：常驻多模型 + 动态批处理 + GPU 预算 LRU
│   │   └── adapters/
│   │       ├── __init__.py
│   │       ├── base.py            # ModelAdapter 抽象 / BatchItem
│   │       ├── vit_completeness.py# 适配 algorithms.core.vit_completeness（best_com_base.pth）
│   │       ├── wound_damage.py    # 适配 core.surface_damage（maskrcnn-...-wound.pth）
│   │       └── weight_catboost.py # 适配 catboost_full_model.pkl（[体长,体高]->体重）
│   ├── api/
│   │   ├── __init__.py
│   │   ├── inference.py           # /predict /predict/async /tasks  （业务校验在引擎之前）
│   │   ├── admin.py               # /admin/users /admin/models /admin/engine/stats /me/usage
│   │   └── health.py              # /health /ready /models
│   ├── realtime/
│   │   ├── __init__.py
│   │   ├── bus.py                 # Redis Streams 总线（frames/results、消费者组、ACK）
│   │   ├── worker.py              # 实时 worker：消费帧->常驻引擎推理->写结果 Stream
│   │   └── realtime_api.py        # POST /realtime/frame  GET /realtime/status  WS /realtime/ws
│   └── schemas/
│       └── __init__.py            # Pydantic 请求/响应模型
├── scripts/
│   └── start.sh                   # 启动脚本（复用 full 环境；默认 0.0.0.0:8100）
└── tests/
    └── selftest.py                # 端到端自测（后台起临时 uvicorn，跑完自动关）
```

---

## 3. 架构（两层，对应两类多用户需求）

```
客户端 / Dashboard
  │  HTTP(推理/任务/管理)  + WebSocket(实时结果)
  ▼
FastAPI 业务控制层 ── PostgreSQL(ci_*) ── Redis(限流/配额/Streams db1)
  │  认证 · 分钟级限流 · 每日请求/图片配额 · 最大在途并发 · 任务 · 权限隔离
  ▼
常驻推理引擎 ── 模型加载一次 · 多用户共享 · 动态批处理 · GPU 预算 LRU
  │
GPU（与主系统共用）
```

设计原则：**用户身份 ≠ 计算资源**。用户共享模型/GPU，但配额/任务/权限各自独立；
**绝不为每用户单独起模型实例**。

### 3.1 业务控制层（已在引擎之前完成，避免无效请求占 GPU）
- 认证：`X-API-Key` → SHA256 查 `ci_user`；管理员用 `CLOUD_INFERENCE_ADMIN_API_KEY`。
- 限流：Redis 固定分钟窗口（`RateLimiter`）。
- 并发：用户级最大在途（`ConcurrencyGuard`，Lua 原子）。
- 配额：每日请求数/图片数（`QuotaChecker`，Redis 计数，UTC 日切）。
- 任务：`ci_task` 记录；查任务时非管理员只能看自己的（403）。
- 模型前置校验：`wound_damage` 需 `params.mask_b64`；`weight_catboost` 需
  `params.body_length_cm/body_height_cm`；缺参数直接 400，**不触发模型加载**（省显存）。

### 3.2 常驻推理引擎
- 每模型一个 worker 线程 + 输入队列；按 `max_batch_size` / `batch_max_wait_ms` 攒批。
- 显存预算 `gpu_budget_mb`（默认 12000）；超预算按 LRU 卸载最久未用模型。
- 启动预热：`preload_models_csv`（默认 `vit_completeness`）。
- 状态：`GET /api/v1/admin/engine/stats`。

### 3.3 真实模型适配器
| 模型名 | 权重 | 说明 |
| --- | --- | --- |
| `vit_completeness` | `algorithms/pth/best_com_base.pth` + `cache/vit-base` | 完整性二分类；已实测可推理 |
| `wound_damage` | `maskrcnn_resnet50_fpn_v2-wound.pth` | 破损率；需 image + mask |
| `weight_catboost` | `catboost_full_model.pkl`（dict: model+scaler） | [体长cm,体高cm]->体重g |
| `rfdetr_detect` | `output_onnx_dynamic/rfdetr-seg-medium-b64-fp16.engine` | RF-DETR 检测+分割（TensorRT，固定 batch=64），返回 bbox+mask+置信度 |
| `fish_measure` | 复用 `fish_condition.process_single_image` | 鱼体几何测量：体长/去尾体长/体高/体重；需 crop+mask+mm_per_pixel |

> 适配器注意：`vit_completeness` 用 `from algorithms.config...`；`surface_damage` 用裸 `from config...`，
> 所以适配器会同时把项目根与 `algorithms/` 加入 `sys.path`。改动 import 时要保持导入可用。

---

## 4. 如何运行

```bash
cd /home/dsl/code/B_fish_quality_dashboard

# 启动（复用 full 环境；默认监听 0.0.0.0:8100）
CLOUD_INFERENCE_ADMIN_API_KEY=<管理员密钥> ./cloud_inference/scripts/start.sh
```

关键环境变量（都有默认值）：

```text
CLOUD_INFERENCE_ADMIN_API_KEY    管理员 key（不设则管理接口不可用）
CLOUD_INFERENCE_DATABASE_URL     默认 postgresql://fishuser:fishpassword123@127.0.0.1:5432/fish_quality
CLOUD_INFERENCE_REDIS_URL        默认 redis://127.0.0.1:6379/1
CLOUD_INFERENCE_DEVICE           默认 cuda
CLOUD_INFERENCE_GPU_BUDGET_MB    默认 12000
CLOUD_INFERENCE_MAX_BATCH_SIZE   默认 16
CLOUD_INFERENCE_BATCH_MAX_WAIT_MS 默认 20
CLOUD_INFERENCE_REALTIME_ENABLED 默认 true
CLOUD_INFERENCE_REALTIME_MODEL   默认 vit_completeness
```

- 文档：`http://127.0.0.1:8100/docs`
- 健康：`GET /api/v1/health`；就绪：`GET /api/v1/ready`

### 4.1 本机当前实际常驻方式（systemd --user，已配置）
```bash
# 云端推理服务（8100）
systemctl --user status  ci-inference.service
systemctl --user restart ci-inference.service

# 源码版主系统（后端8000/前端5173/MediaMTX）
systemctl --user status  fish-quality-source.service
systemctl --user restart fish-quality-source.service

# 单元文件位置
# ~/.config/systemd/user/ci-inference.service
# ~/.config/systemd/user/fish-quality-source.service
```
- `ci-inference.service` 关键环境变量：
  `CLOUD_INFERENCE_ADMIN_API_KEY=dev-admin-key`、
  `CLOUD_INFERENCE_DATABASE_URL=postgresql://fishuser:fishpassword123@127.0.0.1:5432/fish_quality`、
  `CLOUD_INFERENCE_REDIS_URL=redis://127.0.0.1:6379/1`、
  `CLOUD_INFERENCE_DEVICE=cuda`、`CLOUD_INFERENCE_REALTIME_DETECT=true`。
- 管理接口调试用 `X-API-Key: dev-admin-key`。

### 4.2 环境依赖的已知前提（本机已处理）
- full 环境缺若干 user-site 包，已复制进环境 site-packages：
  `typing_extensions / async_timeout / httpx / httpcore / h11 / aiofiles / uvloop /
  exceptiongroup / annotated_types / annotated_doc / typing_inspection`。
  若重建环境，需重新安装这些（worker 启动依赖 redis→async_timeout 等）。
- full 环境已软链系统 node/npm（v20.20.2）：`envs/full/bin/{node,npm,npx} -> /usr/bin/...`。
- PostgreSQL 真实凭据：`fishuser:fishpassword123 @ fish_quality`（不是 fish:fish@fishdb）。
- `stop_dev.sh` 的 pkill 已改为 `[u]vicorn app.main:app`（精确），避免误杀 cloud_inference。

> 注意：在自动化 shell 里用后台常驻会因工具回收进程而失败；推荐 systemd --user 单元，
> 或用 `cloud_inference/tests/selftest.py`（自包含起停）。

---

## 5. 如何测试（当前已通过）

```bash
cd /home/dsl/code/B_fish_quality_dashboard
SELFTEST_PORT=8199 /home/dsl/miniconda3/envs/full/bin/python cloud_inference/tests/selftest.py
```

期望输出末尾：`结果：13 passed, 0 failed`。覆盖：
- ready、建用户A/B、无 key→401
- 真实 ViT 分类、真实 CatBoost 体重、wound 缺 mask→400
- user_b 限流（3/min → 出现 429）
- 任务隔离（A 读 B 任务→403）
- 实时链路（帧→Stream→worker→结果 Stream 收到结果）

> 自测会写入 `ci_user/ci_task` 与 redis db1。清理：
> ```bash
> PGPASSWORD=fishpassword123 psql -h 127.0.0.1 -U fishuser -d fish_quality \
>   -c "DELETE FROM ci_task; DELETE FROM ci_usage_daily; DELETE FROM ci_user;"
> redis-cli -n 1 FLUSHDB
> ```

---

## 6. 接口清单

### 业务层（用户，`X-API-Key`）
- `POST /api/v1/predict` 同步推理
- `POST /api/v1/predict/async` 异步，返回 task_id
- `GET  /api/v1/tasks/{id}` / `GET /api/v1/tasks`
- `GET  /api/v1/models`
- `POST /api/v1/realtime/frame` / `GET /api/v1/realtime/status` / `WS /api/v1/realtime/ws`

### 管理（管理员 key）
- `POST /api/v1/admin/users`（返回一次性 api_key）
- `GET  /api/v1/admin/users`（含当日用量）
- `POST /api/v1/admin/users/{id}/active`
- `GET  /api/v1/admin/models` / `GET /api/v1/admin/engine/stats`
- `GET  /api/v1/admin/me/usage`（普通用户也可调用查自己）

---

## 7. 云开发待办（TODO）

按优先级排序，供后续会话继续：

### P0（与实时系统改造衔接，见 real_time_system_stage.md）
- [x] **检测模型适配器**：`rfdetr_detect` 已接入 RF-DETR（TensorRT，batch=64），输出 bbox+mask+置信度。
- [x] **实时多模型编排**：`worker.py` 已实现「检测 → 逐鱼裁 crop+mask → fish_measure 测量」。
- [x] **实时结果并入主业务表**：后端结果消费者 `backend/app/services/realtime_result_consumer.py`
      订阅结果 Stream，按 ByteTrack `track_id` 汇总、单条 upsert 到主系统 `fish` 表并刷新 `video_task` 汇总；
      随主后端 lifespan 启停（`FISH_REALTIME_RESULT_CONSUMER_ENABLED`，默认 true）。
      隔离表 `ci_realtime_result` 仍保留用于大屏历史回看。
- [x] **实时结果帧回传大屏**：检测框/mask/ID 由算法侧 `realtime/annotator.py` 复用原算法
      `annotate_frame` 直接绘制到结果帧，随结果 Stream → WebSocket 回传前端大屏显示；
      **无需新增后端检测框服务，也无需前端 canvas overlay 绘制**。

### P1（工程化）
- [ ] 用量长期真值：`ci_usage_daily` 已建表但当前用量以 Redis 为准；定期落库。
- [ ] 模型热更新/版本号；`/admin/models` 增加版本与更新时间。
- [ ] 异步任务结果查询（目前 async 只落 ci_task 状态，未存 results 明细）。
- [ ] 指标导出 `/metrics`（Prometheus 文本格式，无第三方库手写即可）。
- [ ] 优雅关闭：worker 退出信号已有，补充在途请求 drain。
- [ ] 鉴权增强：JWT/OAuth 可选；当前仅单管理员 key + 用户 key。

### P2（可选/规模化）
- [ ] Ray Serve 适配：当前是进程内常驻引擎；若要分布式，抽 `EngineBackend` 接口加 Ray 实现。
- [ ] RocketMQ/Kafka：仅在多机房/超大规模时替换 `realtime/bus.py`（当前 Redis Streams 足够）。

---

## 8. 已知限制与坑

1. **不要用 fish:fish@fishdb**（不存在）；用 fishuser@fish_quality。
2. 自动化 shell 后台进程易被回收；用自测脚本或 systemd，不要依赖 `&`。
3. RF-DETR TensorRT engine 与 GPU/TRT 版本强绑定（RTX 5060 Ti + TRT 10.8）；换机需用
   `algorithms/tools/build_rfdetr_trt108.py` 从 onnx 重建。
4. 适配器里的模型常驻会占显存；与录制/离线共用 GPU，改动时注意 `gpu_budget_mb`。
5. ViT 分类 `predict_path` 需要文件；适配器已改为**内存直推**（`_predict_pil`），勿退回到写临时文件。

---

## 9. 变更文件清单（云端开发相关，均未提交）

新增（untracked）：
- `cloud_inference/**`（整目录）
- `backend/app/services/realtime_frame_publisher.py`
- `backend/app/services/realtime_result_consumer.py`（实时结果并入主 fish/video_task）

修改（modified，云端相关部分）：
- 见 `real_time_system_stage.md` 第 6 节（实时系统改动汇总）。

> 提交策略：等“云端开发 + 实时系统改造”两项全部完成、系统实测正常运行后，再统一提交到
> `feat/cloud-development`。届时注意 **不要** 提交 `frontend/stats.html`、`*.tsbuildinfo` 等构建产物。
