"""cloud_inference 数据库层（SQLAlchemy 2）。

使用独立的 ORM Base 和表前缀 ci_，默认复用现有 PostgreSQL 实例，
但与主系统表完全隔离（不冲突、不影响现有 video_task/fish 等表）。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from cloud_inference.app.core.config import get_settings


class Base(DeclarativeBase):
    """cloud_inference 独立 ORM 基类。"""


_engine = None
_SessionLocal: sessionmaker[Session] | None = None


def get_engine():
    global _engine
    if _engine is None:
        settings = get_settings()
        _engine = create_engine(
            settings.database_url,
            pool_pre_ping=True,
            pool_size=10,
            max_overflow=20,
            future=True,
        )
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(
            bind=get_engine(),
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
            class_=Session,
        )
    return _SessionLocal


def get_db() -> Iterator[Session]:
    """FastAPI 依赖：每请求一个 Session。"""
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    """脚本/后台线程使用的事务上下文。"""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def init_db() -> None:
    """建表（幂等）。"""
    # 确保模型已注册到 metadata
    from cloud_inference.app import models  # noqa: F401

    Base.metadata.create_all(bind=get_engine())
