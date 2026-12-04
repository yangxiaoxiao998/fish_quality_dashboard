#!/usr/bin/env bash
# cloud_inference 启动脚本
#
# 用法：
#   ./cloud_inference/scripts/start.sh
#   CONDA_ENV_DIR=/path/envs/full PORT=8100 ./cloud_inference/scripts/start.sh
#
# 复用现有 full conda 环境，不安装/升级任何依赖。

set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
cd "$PROJECT_ROOT"

CONDA_ENV_NAME="${CONDA_ENV_NAME:-full}"
CONDA_ENV_DIR="${CONDA_ENV_DIR:-/home/$USER/miniconda3/envs/$CONDA_ENV_NAME}"
PY="$CONDA_ENV_DIR/bin/python"

if [[ ! -x "$PY" ]]; then
    echo "[ERROR] Python not found: $PY"
    echo "[HINT] 指定环境：CONDA_ENV_DIR=/path/to/env/bin/python 的父目录"
    exit 1
fi

export PYTHONPATH="$PROJECT_ROOT:${PYTHONPATH:-}"
# 复用本机 PostgreSQL/Redis；cloud_inference 用独立 redis db(1) 与 ci_ 表前缀隔离
# 注意：数据库凭据以本机实际为准，默认 fishuser/fishpassword123 @ fish_quality
export CLOUD_INFERENCE_DATABASE_URL="${CLOUD_INFERENCE_DATABASE_URL:-postgresql://fishuser:fishpassword123@127.0.0.1:5432/fish_quality}"
export CLOUD_INFERENCE_REDIS_URL="${CLOUD_INFERENCE_REDIS_URL:-redis://127.0.0.1:6379/1}"
export CLOUD_INFERENCE_HOST="${CLOUD_INFERENCE_HOST:-0.0.0.0}"
export CLOUD_INFERENCE_PORT="${CLOUD_INFERENCE_PORT:-8100}"
export CLOUD_INFERENCE_DEVICE="${CLOUD_INFERENCE_DEVICE:-cuda}"

echo "[cloud_inference] project : $PROJECT_ROOT"
echo "[cloud_inference] python  : $PY"
echo "[cloud_inference] db      : $CLOUD_INFERENCE_DATABASE_URL"
echo "[cloud_inference] redis   : $CLOUD_INFERENCE_REDIS_URL"
echo "[cloud_inference] listen  : $CLOUD_INFERENCE_HOST:$CLOUD_INFERENCE_PORT"

exec "$PY" -m uvicorn \
    cloud_inference.app.main:app \
    --host "$CLOUD_INFERENCE_HOST" \
    --port "$CLOUD_INFERENCE_PORT"
