from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.pool import NullPool
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings


def create_database_engine(database_url: str) -> AsyncEngine:
    is_sqlite = database_url.startswith("sqlite")
    engine_kwargs: dict[str, Any] = {"pool_pre_ping": not is_sqlite}

    if is_sqlite:
        if ":///" in database_url:
            db_file = database_url.split(":///", 1)[1].split("?", 1)[0]
            if db_file and db_file != ":memory:":
                Path(db_file).parent.mkdir(parents=True, exist_ok=True)
        engine_kwargs["poolclass"] = NullPool
    else:
        engine_kwargs.update({"pool_size": 10, "max_overflow": 10})

    database_engine = create_async_engine(database_url, **engine_kwargs)

    if is_sqlite:
        @event.listens_for(database_engine.sync_engine, "connect")
        def _configure_sqlite_connection(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()

    return database_engine


engine = create_database_engine(get_settings().database_url)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        yield session
