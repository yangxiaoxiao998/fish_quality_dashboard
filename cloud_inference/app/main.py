"""cloud_inference FastAPI 应用入口。

启动：uvicorn cloud_inference.app.main:app --host 0.0.0.0 --port 8100
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from cloud_inference.app.api import admin, health, inference
from cloud_inference.app.core.config import get_settings
from cloud_inference.app.core.db import init_db
from cloud_inference.app.engine.engine import get_engine
from cloud_inference.app.realtime import realtime_api
from cloud_inference.app.realtime.worker import get_realtime_worker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("cloud_inference")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logger.info("cloud_inference starting (env=%s, device=%s)", settings.app_env, settings.device)
    init_db()
    engine = get_engine()
    engine.start()
    logger.info("engine started, models: %s", [m["name"] for m in engine.list_models()])
    if settings.realtime_enabled:
        get_realtime_worker().start()
        logger.info("realtime worker enabled")
    try:
        yield
    finally:
        logger.info("cloud_inference shutting down")
        if settings.realtime_enabled:
            get_realtime_worker().stop()
        get_engine().shutdown()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Cloud Vision Inference Service",
        version="1.0.0",
        description="多用户云端视觉推理平台：业务控制层 + 常驻推理引擎",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    prefix = f"/api/{settings.api_version}"
    app.include_router(health.router, prefix=prefix)
    app.include_router(inference.router, prefix=prefix)
    app.include_router(admin.router, prefix=prefix)
    app.include_router(realtime_api.router, prefix=prefix)
    return app


app = create_app()
