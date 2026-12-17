from contextlib import asynccontextmanager
from pathlib import Path

import structlog
from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.v1 import agents, approvals, env_config, events, health, models, observability, projects, tasks, workspace
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.security import verify_internal_token
from app.db.base import Base
from app.db.session import engine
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
    if settings.database_url.startswith("sqlite"):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    if settings.minio_endpoint:
        try:
            from app.services.storage_s3 import MinIOArtifactStorage

            await MinIOArtifactStorage().ensure_buckets()
        except Exception as exc:
            logger.warning("minio_storage_unavailable", error=str(exc))
    runner = WorkflowRunner.get()
    await runner.startup()
    yield
    await runner.shutdown()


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

_web_ui_dir = _resolve_web_ui_dir()
if _web_ui_dir is not None:
    app.mount("/ui", StaticFiles(directory=str(_web_ui_dir)), name="web-ui")

    @app.get("/", include_in_schema=False)
    async def serve_web_ui():
        return FileResponse(str(_web_ui_dir / "index.html"))
