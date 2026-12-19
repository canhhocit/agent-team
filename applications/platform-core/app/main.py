import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import structlog
from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import inspect, text

from app.api.v1 import (
    agents,
    approvals,
    capabilities,
    env_config,
    epics,
    events,
    health,
    models,
    observability,
    projects,
    settings,
    tasks,
    workspace,
)
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.security import verify_internal_token
from app.db.base import Base
from app.db.session import engine
from app.models.tables import Epic, EpicSubtask
from app.services.cleanup_service import CleanupService
from app.services.workflow_runner import WorkflowRunner

logger = structlog.get_logger(__name__)


def _resolve_web_ui_dir() -> Path | None:
    candidates = [
        Path("/app/web-ui"),
        Path(__file__).resolve().parents[2] / "web-ui",
    ]
    for candidate in candidates:
        if candidate.is_dir() and (candidate / "index.html").is_file():
            return candidate
    return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    runner = WorkflowRunner.get()
    cleanup_task: asyncio.Task | None = None
    try:
        async with engine.begin() as conn:
            if settings.database_url.startswith("sqlite"):
                await conn.run_sync(Base.metadata.create_all)
            else:
                await conn.run_sync(
                    lambda sync_conn: Epic.__table__.create(sync_conn, checkfirst=True)
                )
                await conn.run_sync(
                    lambda sync_conn: EpicSubtask.__table__.create(sync_conn, checkfirst=True)
                )
            has_tasks_table = await conn.run_sync(
                lambda sync_conn: inspect(sync_conn).has_table("tasks")
            )
            if has_tasks_table:
                task_columns = await conn.run_sync(
                    lambda sync_conn: {
                        column["name"]
                        for column in inspect(sync_conn).get_columns("tasks")
                    }
                )
                if "failure_reason" not in task_columns:
                    await conn.execute(
                        text("ALTER TABLE tasks ADD COLUMN failure_reason TEXT")
                    )
                task_migrations = {
                    "plan_only": "BOOLEAN NOT NULL DEFAULT FALSE",
                    "base_commit_sha": "VARCHAR(64)",
                    "srs_document": "TEXT",
                    "planned_files_json": "JSON NOT NULL DEFAULT '[]'",
                    "api_contract_json": "JSON",
                    "qa_status": "VARCHAR(32)",
                    "qa_summary": "TEXT",
                    "qa_profiles_json": "JSON",
                    "browser_qa_json": "JSON",
                    "git_delivery_json": "JSON",
                    "epic_id": "UUID REFERENCES epics(id) ON DELETE SET NULL",
                    "epic_seq_order": "INTEGER",
                    "max_tokens_override": "INTEGER",
                }
                for column, sql_type in task_migrations.items():
                    if column not in task_columns:
                        await conn.execute(
                            text(f"ALTER TABLE tasks ADD COLUMN {column} {sql_type}")
                        )
        if settings.minio_endpoint:
            try:
                from app.services.storage_s3 import MinIOArtifactStorage

                await MinIOArtifactStorage().ensure_buckets()
            except Exception as exc:
                logger.warning("minio_storage_unavailable", error=str(exc))
        await runner.startup()
        if settings.cleanup_enabled:
            cleanup_task = asyncio.create_task(
                CleanupService(
                    root=settings.cleanup_root,
                    max_age_days=settings.cleanup_max_age_days,
                    max_size_mb=settings.cleanup_max_size_mb,
                    interval_hours=settings.cleanup_interval_hours,
                ).run_forever(),
                name="ai-team-cleanup",
            )
        yield
    finally:
        if cleanup_task is not None:
            cleanup_task.cancel()
            try:
                await cleanup_task
            except asyncio.CancelledError:
                pass
        try:
            await runner.shutdown()
        finally:
            await engine.dispose()


app = FastAPI(
    title="AI-Team Platform Core",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(env_config.public_setup_router, prefix="/api/v1")

v1_deps = [Depends(verify_internal_token)]
app.include_router(projects.router, prefix="/api/v1", dependencies=v1_deps)
app.include_router(tasks.router, prefix="/api/v1", dependencies=v1_deps)
app.include_router(models.router, prefix="/api/v1", dependencies=v1_deps)
app.include_router(agents.router, prefix="/api/v1", dependencies=v1_deps)
app.include_router(approvals.router, prefix="/api/v1", dependencies=v1_deps)
app.include_router(observability.router, prefix="/api/v1", dependencies=v1_deps)
app.include_router(workspace.router, prefix="/api/v1", dependencies=v1_deps)
app.include_router(events.router, prefix="/api/v1", dependencies=v1_deps)
app.include_router(env_config.router, prefix="/api/v1", dependencies=v1_deps)
app.include_router(capabilities.router, prefix="/api/v1", dependencies=v1_deps)
app.include_router(capabilities.project_router, prefix="/api/v1", dependencies=v1_deps)
app.include_router(settings.router, prefix="/api/v1", dependencies=v1_deps)
app.include_router(epics.router, prefix="/api/v1", dependencies=v1_deps)

_web_ui_dir = _resolve_web_ui_dir()
if _web_ui_dir is not None:
    app.mount("/ui", StaticFiles(directory=str(_web_ui_dir)), name="web-ui")

    @app.get("/", include_in_schema=False)
    async def serve_web_ui():
        return FileResponse(str(_web_ui_dir / "index.html"))
