# 实时推理系统改造阶段记录（real_time_system_stage）

> 本文件记录 **把现有「录制 → 停止后离线整视频 pipeline」改造为「录制过程中实时推理 + 大屏实时展示，
> 并移除离线入队」** 的实施进度与任务。
> 目标：让一个**没有本次对话上下文**的新会话，仅凭本文件即可继续实施、运行和验收。
> 最后更新：2026-11-27（P0-6 实时入主库 + P1 报表按需生成 + 浏览器检查完成）

---

## 0. 背景与目标

现状（改造前）：
- 录制时 `camera_yzt_service._capture_loop()` 用 OpenCV 读 MediaMTX 流，只把最新帧编码成 JPEG 存内存，
  同时另起 ffmpeg 写 10 秒 TS 分段；**录制结束**后才合并 MP4，再 `enqueue_algorithm_video_pipeline_from_video_task()`
  入 RQ 队列跑**整视频离线 pipeline**（`algorithms/tools/run_video_pipeline.py`，每次重新加载模型），
  结果最后才进大屏/报表。

目标（本次改造）：
1. **实时**：录制过程中，帧就被送去做推理，结果**实时显示在大屏**。
2. **以实时为主**：**移除离线入队**（停止录制后不再入 RQ 整视频离线任务），改为实时链路承担推理。
3. 保持系统**能正常运行**（录制、停止、数据、报表等不能崩）。

> 用户已明确：**“确实要移除离线，开启实时系统的改造。”**
> 迁移节奏建议：先让实时旁路稳定跑通 → 再关掉离线入队 → 最后处理结果持久化与报表一致性。

---

## 1. 关键前提（接续必读）

- 环境：复用 conda `full`（`/home/dsl/miniconda3/envs/full/bin/python`），不升级依赖。
- 数据库：本机 `fishuser:fishpassword123 @ 127.0.0.1:5432/fish_quality`（**不是** fish:fish@fishdb）。
- Redis：db0 给现有 RQ；**db1 + 前缀 `cloud_inference`** 给云端实时链路。
- 云端推理服务见 `cloud_development_stage.md`（目录 `cloud_inference/`）。
- 消息中间件选型：**Redis Streams**（本机 Redis 6.0 原生支持），不用 RocketMQ。
- 当前在 `feat/cloud-development` 分支，**所有改动未提交**。

---

## 2. 整体数据流（目标架构）

```
树莓派/MediaMTX(RTMP)
   │  OpenCV 读流
   ▼
camera_yzt_service._capture_loop()  ──每帧→JPEG bytes──┐
   │  (仍写 TS 分段 + 合并 MP4，供回放/存档)            │
   │                                                    │ 旁路(可开关/降采样/有界队列满即丢/失败隔离)
   │                                                    ▼
   │                            backend/app/services/realtime_frame_publisher.py
   │                                                    │ XADD
   │                                                    ▼
   │                                   Redis Stream: cloud_inference:stream:frames (db1)
   │                                                    │ 消费者组 inference-workers
   │                                                    ▼
   │                                   cloud_inference realtime worker
   │                                     └─> 常驻引擎(ViT/检测...) 推理
   │                                          └─> 算法侧 annotator 绘制结果帧(框/mask/ID)
   │                                                    │ XADD
   │                                                    ▼
   │                                   Redis Stream: cloud_inference:stream:results
   │                                                    │
   │                              WebSocket /api/v1/realtime/ws (经前端 /ci 代理)
   │                                                    ▼
   │                                    Dashboard.vue → RealtimeInferencePanel.vue
   ▼
停止录制时：**不再** enqueue 离线整视频 pipeline（本次要移除）
```

> 注：检测框/mask/ID 全部在**算法侧**随推理一起绘制成结果帧，经结果 Stream → WebSocket
> 回传大屏；**不需要新增后端检测框服务，前端也不做 canvas 叠框**。

---

## 3. 已完成的实时链路组件（当前状态）

### 3.1 后端录制旁路发布器（已完成）
- 文件：`backend/app/services/realtime_frame_publisher.py`（新增）
- 特性：旁路非阻塞、降采样（`FISH_REALTIME_PUBLISH_FPS`，默认 5）、有界队列（满即丢）、
  失败隔离（任何异常不影响录制）、可开关（默认关闭）。
- 已挂载点：`camera_yzt_service.py` 中 `last_frame_bytes = jpeg.tobytes()` 之后
  （约 1627 行附近），条件 `self._video_id and _write_video_enabled`。
- 开关环境变量：
  ```text
  FISH_REALTIME_INFERENCE_ENABLED=1        # 必须显式开启
  FISH_REALTIME_REDIS_URL=redis://127.0.0.1:6379/1
  FISH_REALTIME_REDIS_PREFIX=cloud_inference
  FISH_REALTIME_STREAM=frames
  FISH_REALTIME_PUBLISH_FPS=5
  ```
- 状态：`publisher.status()` 返回 published/dropped/errors/queue_size。

### 3.2 云端实时 worker + 总线（已完成）
- `cloud_inference/app/realtime/bus.py`：Redis Streams 封装
  （`ensure_group/read_frames/ack_frame/publish_result/read_results/latest_result_id/stats`）。
- `cloud_inference/app/realtime/worker.py`：`RealtimeWorker`，消费帧→常驻引擎推理→写结果 Stream；
  `lifespan` 中随服务启动/停止。模型由 `CLOUD_INFERENCE_REALTIME_MODEL`（默认 `vit_completeness`）决定。

### 3.3 WebSocket 推送（已完成）
- `cloud_inference/app/realtime/realtime_api.py`：
  - `POST /api/v1/realtime/frame`（HTTP 推帧，低频备用）
  - `GET  /api/v1/realtime/status`
  - `WS   /api/v1/realtime/ws?session_id=...`（大屏订阅；从末尾开始，避免回放历史）

### 3.4 前端大屏（已完成基础版）
- 新增：`frontend/src/components/dashboard/RealtimeInferencePanel.vue`
  （WebSocket 订阅、断线 3s 重连、按 session 过滤、展示逐帧 label/confidence）。
- 挂载：`Dashboard.vue` 录制态区域（`isCameraLive || state in starting/running`），
  `:session-id="currentVideoId"`。
- 代理：`frontend/vite.config.ts` 增加 `/ci` → `http://127.0.0.1:8100`，`rewrite ^/ci -> /api/v1`，`ws: true`。

### 3.5 已验证
- 端到端自测通过：`cloud_inference/tests/selftest.py`（13 passed）。
- 专项 e2e（可复跑思路）：录制发布器 submit N 帧 → worker → 结果 Stream，收到 N/N，label=incomplete。
- 前端 `npm run build` 通过。

---

## 4. 本次“移除离线 + 实时为主”要做的改造（TODO）

### P0-1 关闭离线入队（移除整视频离线 pipeline 触发）
位置：`backend/app/services/camera_yzt/camera_yzt_service.py` `stop_stream()` 内
（约 2233-2275 行）：`if not queue_algorithm: ... else: enqueue_algorithm_video_pipeline_from_video_task(...)`。
- 做法（推荐，可回滚）：新增设置 `FISH_OFFLINE_PIPELINE_ENABLED`（默认 **false**，即默认不再入队）。
  - 为 false 时：跳过 `enqueue_algorithm_video_pipeline_from_video_task`，记录事件/日志
    “offline pipeline disabled; realtime only”。
  - 为 true 时：保持旧行为（便于回滚/灰度）。
- 影响面必须同步处理（否则“系统不能正常运行”）：
  - `stop_stream` 之后的任务状态：原来靠 offline pipeline 把 `video_task` 从 recording→queued→processing→done。
    移除后若仍把状态置为 queued 会永远卡住 → **改为按实时结果直接置 `done`（或 `completed`）**，
    或保持 `recording`→停止后置 `done` 并写入实时汇总。
  - 报告生成：原 offline 成功后 `_generate_video_report_after_import` 才会生成 PDF/日报。
    移除后需要决定：实时结束是否仍生成报表（建议：停止时基于已入库的实时结果生成，或暂不生成并在文档标注）。
  - `recover_interrupted_recordings_on_startup()` 里也有 `enqueue_algorithm_video_pipeline_from_video_task`
    （约 3152/3174 行）：一起受 `FISH_OFFLINE_PIPELINE_ENABLED` 控制。
- 验收：停止录制后 `video_task` **不会**停在 queued/processing；无 RQ 新 job；日志明确显示离线已禁用。

### P0-2 实时结果持久化 —— ✅ 已完成（并入主库见 P0-6）
现状：cloud_inference 写 Redis Stream + WS，并持久化到隔离表 `ci_realtime_result`；
**并入主业务表通过 P0-6 的后端结果消费者完成**（见下）。
- 消费者 `backend/app/services/realtime_result_consumer.py` 把每条实时结果转换为
  `fish/video_task` 的增量 upsert（单条 upsert，非 delete+重插）。
- `video_id` 即录制 session（`currentVideoId` / `self._video_id`）。
- 稳定鱼身份靠 ByteTrack `track_id`（P0-4 已就绪）。

### P0-3 实时检测（让“鱼体指标”真正实时）—— ✅ 已完成
- 新增引擎适配器 `rfdetr_detect`（`cloud_inference/app/engine/adapters/rfdetr_detect.py`）：
  包装 `TensorRTRFDETRSegMedium.predict_batch`（固定 batch=64，接受 1..64），
  返回每帧鱼体 bbox + 真实二值 mask + 置信度。默认阈值由
  `CLOUD_INFERENCE_REALTIME_DETECT_THRESHOLD`（默认 0.3）控制。
- 新增引擎适配器 `fish_measure`（`cloud_inference/app/engine/adapters/fish_measure.py`）：
  复用 `algorithms.core.fish_condition.process_single_image`，用检测真实 mask 逐鱼算
  体长/去尾体长/体高/体重。输入 crop_b64 + mask_b64 + mm_per_pixel。
- 实时 worker 改为检测式编排（`cloud_inference/app/realtime/worker.py`）：
  解码 → rfdetr_detect → 逐鱼裁 crop+mask（用裁剪后的真实 mask）→ fish_measure →
  结果含 `fish_count` + 每条鱼 `bbox/body_length_cm/pred_weight_g...` → 推流+落库。
- `measure_enabled` 取决于标定文件 `data/calibration/current_calibration.json` 的 `mm_per_pixel`：
  未标定 → 仅检测（`measure_enabled=false`）；标定后 → 自动测量。
- 验收：合成鱼形图实测检测到 2 条鱼并逐鱼产出体长≈110cm/体重≈585g（临时标定验证后已清理）。

### P0-5 大屏显示「算法结果帧」—— ✅ 已完成
> 最终采用方案：检测框/mask/ID 全部在**算法侧**生成（复用原算法 `annotate_frame` 绘制），
> 不再新增后端检测框任务，也不由前端 canvas 叠框；算法侧直接回传**与 grounded_sam.mp4 一致的结果帧**，
> 前端只负责显示。

- `cloud_inference/app/realtime/annotator.py`：`RealtimeAnnotator`
  - 按 session 独立维护 `ByteTrackTracker`（trackers 库）
  - 复用原算法 `annotate_frame` + `split_detections_for_tracking` +
    `merge_tracked_and_untracked_detections`，绘制 mask 填充/轮廓/框/ID/置信度
  - **关键**：把 `grounded_sam_mmdet_batch_fix.TRACKING_INPUT_CONFIDENCE_THRESHOLD`
    与 ByteTrack 的 `track_activation_threshold/high_conf_det_threshold` 都对齐到
    `realtime_detect_threshold`(0.3)，否则低置信鱼恒为 -2（未跟踪），没有稳定 track_id
- worker 每帧：检测 → annotator 跟踪+标注 → 结果 `prediction.annotated_frame_b64`（JPEG base64）
  → 同时用带 track_id 的鱼做测量 → 推流 + 落库（落库时剔除 annotated_frame_b64，避免库膨胀）
- “检测 + 跟踪 + 叠框/标注”都在算法侧 worker 内完成，**不存在额外后端检测框服务**；
  前端只消费已绘制好的 `annotated_frame_b64`。
- 前端 `frontend/src/composables/useRealtimeAnnotatedFrame.ts`：订阅 WS 的 `annotated_frame_b64`，
  转 blob URL 显示；**超过 staleMs(默认2s) 无新标注帧自动回退原始轮询帧**（兜底不黑屏）
- `frontend/src/views/Dashboard.vue`：主画面在原始 `<img>` 之上叠一层 `.realtime-annotated-img`
  （position:absolute + object-fit:contain），有标注帧时覆盖显示
- 旧的前端叠框组件 `RealtimeDetectionOverlay.vue` 已弃用、不再引用（保留备查，可删）
- 实测：浏览器经 Vite 代理收到 annotated_frame_b64（~42KB），track_id 逐帧稳定 [0,1]

### P0-6 并入主系统 fish 表 —— ✅ 已完成
- 新增后端结果消费者 `backend/app/services/realtime_result_consumer.py`（随主后端 lifespan 启停）：
  - 订阅 `cloud_inference:stream:results`（db1），把逐帧检测结果按 **track_id 汇总** 写入主系统
    `fish` 表，并刷新 `video_task` 的 total/processed/complete/incomplete 汇总。
  - **复用** 单条 upsert：`pipeline_fish_to_db_fields()` + `upsert_fish_from_pipeline_item()`；
    **不使用** `import_pipeline_result_payload_to_db()` 的 delete+全量重插。
  - 鱼身份口径（用户已确认）：ByteTrack 逐帧跟踪。仅处理 `track_id >= 0` 的鱼（-1/-2 跳过）。
    每个 track_id 冻结“首次测得完整指标”的代表帧，后续帧不再覆盖（防抖动/回退）；
    指标缺失时先记为 `incomplete`，测得后升级 `done`。
  - 仅对存在的 `video_task` session 落库（防止任意 HTTP session 触发外键错误）；
    Redis/DB 异常全部隔离计数，不影响录制与大屏。
- `backend/app/main.py`：lifespan 启动/关闭接入消费者（env `FISH_REALTIME_RESULT_CONSUMER_ENABLED`，默认 true）。
- 验收：`selftest.py` 新增 2 项断言（realtime→fish、realtime→video_task summary），现 **13 passed**；
  真实帧链路实测 7 条鱼写入 `fish`、汇总同步正确。

### P1 报表/历史一致性 —— ✅ 已完成（按需生成，不做停止即自动生成）
- 决策：实时模式**停止时不自动生成 PDF/日报**（避免阻塞 stop、依赖 LibreOffice、且录制中数据仍在变化）；
  改为“按需生成”，已实测可用：`POST /api/reports/fish-quality/video-pdf/generate {video_id}` 可直接
  基于实时入库的 `fish` 数据生成视频报表（无需 `pipeline_result.json`，走 DB 回退）。
- `stats_5min`：仍按需重建（`_rebuild_stats_5min_for_video`），不做实时增量（事件幂等/时间桶未定义前保持现状）。

### P1 稳定性
- 断流重连（`FISH_CAMERA_RECONNECT_GRACE_SECONDS`）期间实时链路的表现：暂停推帧、恢复后继续同 session。
- 实时 worker 背压：帧流 `maxlen=200`（已设）；必要时按 session 丢弃旧帧保最新。
- GPU 争用：实时 + 录制共用 GPU；控制 `FISH_REALTIME_PUBLISH_FPS` 与云端 `gpu_budget_mb`。

### 实时相关配置键（cloud_inference/app/core/config.py）
| 键 | 默认 | 说明 |
| --- | --- | --- |
| `realtime_enabled` | true | 是否启用实时 worker |
| `realtime_detect` | true | 检测式编排；false 则降级整帧分类 |
| `realtime_detect_threshold` | 0.3 | 实时检测置信度阈值（同时对齐跟踪分流阈值） |
| `realtime_track_fps` | 2.0 | ByteTrack 逻辑帧率（≈推送帧率） |
| `realtime_mask_alpha` | 0.35 | 标注 mask 透明度 |
| `realtime_model` | vit_completeness | 非检测模式使用的模型 |
| `realtime_stream` / `realtime_result_stream` | frames / results | Redis Stream 名 |
| `realtime_consumer_group` | inference-workers | 消费组 |

> 环境变量前缀 `CLOUD_INFERENCE_`（如 `CLOUD_INFERENCE_REALTIME_DETECT_THRESHOLD`）。

---

## 5. 运行与验收方法（当前可用）

### 5.1 启动云端服务（实时 worker 随服务启动）
```bash
cd /home/dsl/code/B_fish_quality_dashboard
CLOUD_INFERENCE_ADMIN_API_KEY=<admin> ./cloud_inference/scripts/start.sh   # 默认 8100
```

### 5.2 开启录制端实时推送
```bash
export FISH_REALTIME_INFERENCE_ENABLED=1
export FISH_REALTIME_REDIS_URL=redis://127.0.0.1:6379/1
export FISH_REALTIME_REDIS_PREFIX=cloud_inference
export FISH_REALTIME_STREAM=frames
export FISH_REALTIME_PUBLISH_FPS=5
# 然后按原方式启动开发环境 ./start_dev.sh
```

### 5.3 自动化验证
```bash
# 云端服务全链路 + 真实模型
SELFTEST_PORT=8199 /home/dsl/miniconda3/envs/full/bin/python cloud_inference/tests/selftest.py
# 期望：结果：13 passed, 0 failed
```

### 5.4 手工验收（真实摄像头）
1. 开始录制，观察 Dashboard 右侧“云端实时推理”面板出现逐帧结果、状态=已连接。
2. 停止录制：确认**没有**新的 RQ 离线 job（`redis-cli -n 0 LRANGE rq:queue:fish 0 -1` 无新项），
   `video_task` 不停在 queued/processing。
3. 断开云端服务：录制不受影响（旁路失败隔离），面板显示未连接并自动重连。
4. 断流重连：恢复后同 session 继续出结果。

---

## 6. 变更文件清单（实时系统相关，均未提交）

修改：
- `backend/app/services/camera_yzt/camera_yzt_service.py`：
  - 录制循环插入旁路 `submit()`（已完成）；
  - 新增 `OFFLINE_PIPELINE_ENABLED` 常量（读 `FISH_OFFLINE_PIPELINE_ENABLED`，默认 false）；
  - `stop_stream()` 入队分支：`elif not OFFLINE_PIPELINE_ENABLED` 时跳过入队并记录事件（已完成）；
  - 启动恢复 `recover_interrupted_recordings_on_startup()`：同样按开关决定 queued 还是 done（已完成）。
- `frontend/src/views/Dashboard.vue`：引入并挂载 `RealtimeInferencePanel`（已完成）。
- `frontend/vite.config.ts`：`/ci` 代理（含 ws）（已完成）。
- `cloud_inference/app/models.py`：新增 `ci_realtime_result` 表（实时结果持久化）。
- `cloud_inference/app/realtime/worker.py`：消费后 `_persist()` 写 `ci_realtime_result`（best-effort）；
  已改为检测式编排（rfdetr_detect → fish_measure）。
- `cloud_inference/app/realtime/realtime_api.py`：新增
  `GET /api/v1/realtime/sessions/{session_id}/results`（历史+标签统计）。
- `cloud_inference/tests/selftest.py`：新增持久化 + rfdetr_detect + realtime→fish/video_task 断言。
- `cloud_inference/app/engine/engine.py`：注册 `rfdetr_detect`、`fish_measure` 适配器。
- `backend/app/main.py`：lifespan 启停实时结果消费者（`realtime_result_consumer`）。
- `frontend/src/views/Dashboard.vue`：`useRealtimeAnnotatedFrame` 初始化时机修正（避免 TDZ 崩溃）+
  录制提示文案改为“实时推理”（不再声称停止后入队算法）。

新增（P0-3）：
- `cloud_inference/app/engine/adapters/rfdetr_detect.py`（真实 TensorRT 检测）
- `cloud_inference/app/engine/adapters/fish_measure.py`（复用 fish_condition 逐鱼测量）

新增：
- `backend/app/services/realtime_frame_publisher.py`（已完成）
- `backend/app/services/realtime_result_consumer.py`（已完成，实时结果按 track_id 并入 fish/video_task）
- `frontend/src/components/dashboard/RealtimeInferencePanel.vue`（已完成，含持久化回填+统计）
- `frontend/src/composables/useRealtimeAnnotatedFrame.ts`（已完成，WS 标注帧显示）
- `cloud_inference/app/realtime/annotator.py`（已完成，逐帧跟踪+原算法标注帧）
- `frontend/src/components/dashboard/RealtimeDetectionOverlay.vue`（已弃用，不再引用，可删）

### 6.1 离线开关说明（重要）
- 环境变量：`FISH_OFFLINE_PIPELINE_ENABLED`（默认 **false** = 实时为主，不再入队离线）。
- 回滚：设 `FISH_OFFLINE_PIPELINE_ENABLED=1` 即恢复旧“停止后入队整视频离线 pipeline”。
- 已实测：默认 `False`，设 1 后为 `True`。

---

## 7. 关键风险与决策点（实施前务必确认）

1. **移除离线后 `video_task` 状态机**：不再有 offline pipeline 驱动 queued→done。
   必须明确：停止录制后状态如何流转（建议直接 `done`）、失败如何表达、`failed_stage/last_error` 口径。
2. **报表生成时机**：原依赖 offline 成功回调。实时为主后是否自动生成 PDF/日报？若不生成，
   `/api/reports/*` 与历史列表会出现“无报告”的情况，需要在 UI/文档说明或补一条“生成报告”动作。
3. **实时结果的数据模型口径**：
   - 无检测/跟踪时，`fish` 表怎么存？“每帧一条”还是“每条鱼一条”？`fish_id/track_id/fish_uid` 如何生成？
   - `stats_5min` 是否改为增量（需事件幂等 + 时间桶），还是保持停止后重建。
   - 必须避免 `Fish.created_at` 与 `VideoTask.created_at` 混用（见 PROJECT_CONTEXT 规则）。
4. **历史兼容**：旧视频仍走离线结果/JSON；实时为主的新视频数据结构可能不同，
   查询/报表/前端要能同时兼容，或明确只对新视频生效。
5. **GPU 争用**：实时检测（RF-DETR engine）+ 录制 + 其他算法共用 16GB 单卡，需压测。
6. **回滚**：所有离线相关改动必须保留 `FISH_OFFLINE_PIPELINE_ENABLED=1` 可快速回到旧链路。

---

## 8. 建议的实施顺序（低风险→高）

1. 完成 `cloud_development_stage.md` 的 P0（RF-DETR 适配器、实时编排、实时持久化接口）。
2. 后端加 `FISH_OFFLINE_PIPELINE_ENABLED` 开关，先在真实录制下让“实时链路 + 离线仍开”并行观察。
3. 实时结果落库（单条 upsert），核对与大屏一致。
4. 关闭离线（默认 false），验证 `video_task` 状态、报表、历史列表均正常。
5. 前端大屏增强（直接显示算法回传的结果帧 + 鱼指标展示，不在前端绘制检测框）。
6. 补稳定性（断流重连、背压、GPU 压测）与报表一致性。
7. 两阶段文档全部勾选完成后，统一提交到 `feat/cloud-development`（排除构建产物）。

---

## 9. 当前进度快照（每次更新请改这里）

- [x] 录制旁路发布器（非阻塞/降采样/有界队列/失败隔离/可开关）
- [x] cloud_inference 实时 worker + Redis Streams 总线 + WebSocket
- [x] Dashboard 实时面板（逐帧检测数/鱼体指标 + 持久化历史回填）+ Vite `/ci` 代理
- [x] 端到端自测通过（13 passed，含 RF-DETR 检测 + 实时持久化 + realtime→fish）
- [x] 离线入队开关化（`FISH_OFFLINE_PIPELINE_ENABLED`，默认 false）：stop_stream 与启动恢复两处均已接入
- [x] 实时结果持久化到 DB（`ci_realtime_result`，不污染主 fish 表）
- [x] **实时检测（P0-3 核心完成）**：
      - 新增引擎适配器 `rfdetr_detect`（真实 TensorRT engine，检测 bbox+mask+置信度）
      - 新增引擎适配器 `fish_measure`（复用 `fish_condition.process_single_image`，
        用检测真实 mask 逐鱼算 体长/去尾体长/体高/体重）
      - 实时 worker 改为「检测 → 逐鱼裁 crop+mask → 测量 → 结果(含 bbox+指标)」编排
      - 实测：检测到 2 条鱼并逐鱼产出 体长≈110cm/体重≈585g（合成图+临时标定验证）
- [x] **大屏显示算法结果帧（P0-5 完成，非前端叠框、非后端检测框任务）**：
      - 新增 `cloud_inference/app/realtime/annotator.py`：按 session 维护 ByteTrack 逐帧跟踪，
        复用原算法 `annotate_frame` 生成**与 grounded_sam.mp4 完全一致**的标注帧
        （mask 填充 + 轮廓 + 框 + ID + 置信度）
      - 实时结果 payload 回传 `annotated_frame_b64`（算法侧已绘好 mask/框/ID 的结果帧 JPEG），
        前端直接显示该帧替换原始画面；**无需额外后端检测框代码，也无需前端叠框**
      - 新增 `frontend/src/composables/useRealtimeAnnotatedFrame.ts`：WS 订阅标注帧，
        超时自动回退原始轮询帧（兜底）
      - 跟踪阈值对齐：把 `TRACKING_INPUT_CONFIDENCE_THRESHOLD` 与 ByteTrack 阈值都对齐到实时检测阈值(0.3)，
        否则低置信鱼会一直是 -2（未跟踪），无法形成稳定 track_id
      - 实测：逐帧 track_id 稳定（如 [0,1] 持续），标注帧 1280x720 含 mask/框/ID，浏览器经代理收到标注帧
- [x] **逐帧跟踪（P0-4 完成）**：ByteTrack 按 session 独立维护，track_id 逐帧稳定，随结果回传
- [x] **实时链路稳定性修复（本轮排查所得）**：
      - 消费组丢失自愈：worker 遇 NOGROUP 自动重建组，不再永久死循环（这是"已连接但 0 帧"的根因）
      - 消费语义修正：重建组用 `id="$"`（只消费新帧，**不回放历史积压**），否则旧 session 会拖垮实时性
      - 帧流积压限制：maxlen=200；录制端推送帧率默认 2fps（低于检测速度，保证追得上）
      - 大屏回看免鉴权：`GET /realtime/sessions/{id}/results` 放开只读鉴权（修复 401）
      - 前端面板：无标定时显示"置信xx%"而非"长--cm 重--g"，避免误导
- [x] **实时结果并入主系统业务表（P0-6 完成）**：
      - 新增 `backend/app/services/realtime_result_consumer.py`：订阅结果 Stream，
        按 track_id 汇总单条 upsert 到主 `fish` 表，刷新 `video_task` 汇总
      - `backend/app/main.py` lifespan 启停消费者；env `FISH_REALTIME_RESULT_CONSUMER_ENABLED`
      - 仅处理 track_id>=0；代表帧冻结；只对存在的 video_task 落库
- [x] **报表/历史一致性（P1 完成）**：实时模式停止不自动生成 PDF；按需
      `POST /api/reports/fish-quality/video-pdf/generate` 基于实时入库数据生成，已实测可用
- [x] **浏览器端新功能检查（已完成）**：
      - 修复 `useRealtimeAnnotatedFrame` 在 `currentVideoId` 声明前初始化导致的
        TDZ `ReferenceError`（会让整个 Dashboard setup 崩溃）——已移到 ref 声明之后
      - 修正 Dashboard 录制提示文案（不再声称“停止后自动入队算法”）
      - Chrome headless 实测：Dashboard 无异常；Vite `/ci` WS 代理连通，实时结果帧
        （annotated_frame_b64）逐帧到达浏览器
- [ ] 稳定性与 GPU 压测（断流重连、背压、单卡争用）
- [ ] 统一提交（两项任务全部完成且系统实测正常运行后）

> 当前“系统能正常运行”已达成，实时链路已具备**检测 + 逐鱼测量 + 逐帧跟踪**能力，并已
> **按 track_id 汇总写入主系统 fish 表**，可按需生成视频报表。
> 测量依赖标定文件 `data/calibration/current_calibration.json` 的 `mm_per_pixel`：
> 未标定时自动降级为“仅检测”，结果中 `measure_enabled=false`；标定后自动启用测量。
