# cloud_inference — 多用户云端视觉推理平台

独立的云端视觉推理服务，采用「业务控制层（FastAPI）+ 常驻推理引擎」两层架构，
与你现有的 `backend/`、`algorithms/` **完全隔离运行**（独立目录、独立 API、`ci_` 表前缀、独立 Redis db），
可直接作为现有单机推理的云端升级方案。

## 一、为什么要两层

设计原则：**用户身份与计算资源是两个维度**。

- 用户 A、B **共享**同一份常驻模型和 GPU（省显存、不碎片）；
- 但 A、B 的**配额、限流、任务、数据权限各自独立**；
- **绝不为每个用户单独起模型实例**（会爆显存、碎片化）。

```
客户端 / Dashboard
   │  HTTP(推理/任务/管理)  +  WebSocket(实时结果)
   ▼
FastAPI 业务控制层 ── PostgreSQL(ci_user/ci_task) ── Redis(限流/配额/Streams)
   │   认证 · 限流 · 配额 · 在途并发 · 任务 · 权限隔离
   ▼
常驻推理引擎  ── 模型加载一次 · 多用户共享 · 动态批处理 · GPU 预算 LRU
   │
GPU (复用本机 RTX 5060 Ti)
```

- **业务控制层**负责「谁能用、能用多少」：API Key 认证、Redis 分钟级限流、每日请求/图片配额、
  最大在途并发、任务记录与用户隔离。所有校验都在**进入引擎之前**完成，避免不合规请求占用 GPU。
- **推理引擎层**负责「怎么算」：模型常驻显存只加载一次，多用户请求共享；短窗口动态攒批提高吞吐；
  显存超预算时按 LRU 卸载最久未用模型。

## 二、已接入的真实模型（`algorithms/pth`）

| 模型名 | 底层权重 | 用途 | 输入 |
| --- | --- | --- | --- |
| `vit_completeness` | `best_com_base.pth` + `cache/vit-base` | 鱼体完整性二分类 complete/incomplete | image |
| `wound_damage` | `maskrcnn_resnet50_fpn_v2-wound.pth` | 体表破损率 | image + `params.mask_b64` |
| `weight_catboost` | `catboost_full_model.pkl` | 体长/体高 → 体重(g) | `params.body_length_cm` + `body_height_cm` |

模型均复用你现有 full conda 环境，**不升级、不改动**任何已装依赖。

## 三、复用现有环境与数据（零冲突）

- Python 依赖：直接用 `full` conda 环境（fastapi/sqlalchemy/psycopg/redis/torch/transformers/catboost/tensorrt 等已装）。
- 数据库：复用本机 PostgreSQL，但全部用 `ci_` 前缀独立表（`ci_user/ci_task/ci_usage_daily`）。
- Redis：使用 **db 1**（现有 RQ 用 db 0），key 前缀 `cloud_inference`，互不干扰。

## 四、启动

```bash
# 复用本机 full 环境
CONDA_ENV_DIR=/home/<user>/miniconda3/envs/full \
CLOUD_INFERENCE_ADMIN_API_KEY=<你的管理员密钥> \
./cloud_inference/scripts/start.sh

# 默认监听 0.0.0.0:8100，接口前缀 /api/v1
```

必配环境变量（均可选，有默认值）：

```text
CLOUD_INFERENCE_ADMIN_API_KEY   管理员 key（管理接口用；不设则禁用管理）
CLOUD_INFERENCE_DATABASE_URL    默认 postgresql://fishuser:fishpassword123@127.0.0.1:5432/fish_quality
CLOUD_INFERENCE_REDIS_URL       默认 redis://127.0.0.1:6379/1
CLOUD_INFERENCE_DEVICE          默认 cuda
CLOUD_INFERENCE_GPU_BUDGET_MB   默认 12000（显存预算，超出触发 LRU 卸载）
CLOUD_INFERENCE_MAX_BATCH_SIZE  默认 16
CLOUD_INFERENCE_REALTIME_ENABLED 默认 true
```

- 接口文档：`http://127.0.0.1:8100/docs`
- 健康：`GET /api/v1/health`，就绪：`GET /api/v1/ready`

## 五、核心接口

### 业务层（普通用户，需 `X-API-Key`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/predict` | 同步推理（进入前完成认证/限流/配额/并发） |
| POST | `/api/v1/predict/async` | 异步推理，立即返回 task_id |
| GET | `/api/v1/tasks/{id}` | 查任务（仅能查自己的） |
| GET | `/api/v1/tasks` | 列出自己的任务 |
| GET | `/api/v1/models` | 可用模型列表 |
| GET | `/api/v1/realtime/ws` | WebSocket 订阅实时推理结果 |

### 管理（需管理员 key）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/admin/users` | 创建用户，返回一次性 API Key |
| GET | `/api/v1/admin/users` | 用户列表 + 用量 |
| POST | `/api/v1/admin/users/{id}/active` | 启用/禁用 |
| GET | `/api/v1/admin/models` | 模型加载状态 |
| GET | `/api/v1/admin/engine/stats` | 引擎/显存/批处理状态 |

## 六、快速验证

```bash
B=http://127.0.0.1:8100/api/v1
A="X-API-Key: <ADMIN_KEY>"

# 1) 建用户，拿到 api_key（只返回一次）
curl -s -X POST $B/admin/users -H "$A" -H 'Content-Type: application/json' \
  -d '{"username":"alice","rate_per_minute":30,"daily_request_quota":1000,"max_inflight":4}'

# 2) 用用户 key 做真实 ViT 推理（把图片转 base64）
KEY="sk-...."
IMG=$(base64 -w0 your.jpg)
curl -s -X POST $B/predict -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d "{\"model\":\"vit_completeness\",\"images\":[{\"image_b64\":\"$IMG\"}]}"
```

## 七、实时链路（录制 → 推理 → 大屏）

对应「录制过程中就送到算法服务处理，并实时展示到大屏」的需求。

数据流（Redis Streams）：

```
录制采集线程
  └─(旁路, 可开关, 有界队列, 满则丢帧)─> stream:frames
                                          │  消费者组 inference-workers
                                          ▼
                              cloud_inference realtime worker
                                └─> 常驻引擎(ViT) 推理
                                          │
                                          ▼
                                    stream:results
                                          │
                              WebSocket /realtime/ws
                                          ▼
                                    Dashboard 大屏
```

**为什么用 Redis Streams 而不是 RocketMQ：**
- 本机已有 Redis 6.0（原生支持 Streams：消费者组、ACK、pending 重投、阻塞读），
  无需引入 NameServer/Broker 等重型组件，零额外运维；
- 你的实时场景是「帧 → 推理」低延迟管道，Streams 完全胜任；
- 若未来要多机房/超大规模/事务消息，再迁 Kafka/RocketMQ，届时只需替换 `realtime/bus.py`。

**录制端接入（已内置，可开关）：**

`backend/app/services/realtime_frame_publisher.py` 已挂到 `camera_yzt_service._capture_loop`，
默认关闭。开启方式：

```bash
export FISH_REALTIME_INFERENCE_ENABLED=1
export FISH_REALTIME_REDIS_URL=redis://127.0.0.1:6379/1
export FISH_REALTIME_REDIS_PREFIX=cloud_inference
export FISH_REALTIME_STREAM=frames
export FISH_REALTIME_PUBLISH_FPS=5      # 25fps 录制按 5fps 上传，降低 GPU 压力
```

特点：**旁路非阻塞**（有界队列满即丢帧，绝不拖慢录制）、**降采样**、**失败隔离**（任何异常不影响录制）。

**大屏接入：**

`frontend/src/components/dashboard/RealtimeInferencePanel.vue` 已挂到 `Dashboard.vue` 录制态区域，
通过 Vite 代理 `/ci` → `cloud_inference:8100` 的 WebSocket 实时显示逐帧推理结论。
`vite.config.ts` 已添加 `/ci` 代理（含 `ws: true`）。

## 八、与现有离线 pipeline 的关系

- 实时链路是**旁路增强**：录制中逐帧展示推理结论；
- 现有「停止后整段视频离线 pipeline」（RQ + `run_video_pipeline`）保持不动，继续产出精确的
  整视频测量、报表、入库。二者互补，实时结果不替代离线精算。
- 若要逐步把离线模型也迁到常驻引擎，可在引擎中新增对应 adapter，复用同一套业务层配额/限流。

## 九、目录结构

```text
cloud_inference/
├── app/
│   ├── core/          配置 / DB / Redis 限流配额 / 认证 / 图像工具
│   ├── engine/        常驻引擎 + 模型适配器(vit/wound/weight)
│   ├── api/           推理 / 管理 / 健康 路由
│   ├── realtime/      Redis Streams 总线 + 实时 worker + WebSocket
│   ├── models.py      ci_ 前缀 ORM
│   └── main.py        FastAPI 入口
└── scripts/start.sh   启动脚本
```

## 十、安全须知

- API Key 仅存 SHA256，明文只在创建时返回一次。
- 生产务必设置 `CLOUD_INFERENCE_ADMIN_API_KEY`，并保持 `CLOUD_INFERENCE_ALLOW_ANONYMOUS=false`（默认）。
- 数据库凭据请通过环境变量覆盖，不要提交到仓库。
