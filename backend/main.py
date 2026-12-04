"""
Problem2Project AI — Main FastAPI Application
"""
import logging
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Depends
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.database import init_db, close_db, get_db

# Configure logging
logging.basicConfig(
    level=logging.DEBUG if settings.DEBUG else logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events."""
    logger.info(f"Starting {settings.APP_NAME}")
    settings.validate_production_security()
    settings.setup_directories()
    await init_db()
    logger.info("Database initialized")
    logger.info(f"AI configured: {settings.ai_configured} ({settings.AI_PROVIDER})")
    logger.info(f"Search configured: {settings.search_configured} ({settings.SEARCH_PROVIDER})")
    logger.info(f"GitHub configured: {settings.github_configured}")
    yield
    logger.info("Shutting down - cleaning up running sandbox processes")
    from backend.services.execution_engine import execution_engine
    execution_engine.cleanup_all()
    await close_db()
    logger.info("Sandbox processes and DB connections cleaned up")


app = FastAPI(
    title=settings.APP_NAME,
    description="AI platform that discovers real-world problems and helps build solutions",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS — secure origins for browser with credentials
_allowed_origins = list(dict.fromkeys([*settings.CORS_ORIGINS, settings.FRONTEND_URL]))
_dev_origin_regex = (
    r"https?://(localhost|127\.0\.0\.1)(:\d+)?"
    if settings.APP_ENV.lower() != "production"
    else None
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_origin_regex=_dev_origin_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

from backend.middleware.rate_limiter import RateLimiterMiddleware

# Rate Limiter & Payload Size Governance Middleware
app.add_middleware(RateLimiterMiddleware)

@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("X-XSS-Protection", "1; mode=block")
    return response

# ── API Routers ──────────────────────────────────────────────────────────────
from backend.routers import auth, research, projects, approvals, discover, orchestrator, integrations, preview, editor, benchmarks, admin

app.include_router(auth.router)
app.include_router(admin.router)
app.include_router(research.router)
app.include_router(discover.router)
app.include_router(projects.router)
app.include_router(approvals.router)
app.include_router(orchestrator.router)
app.include_router(integrations.router)
app.include_router(preview.router)
app.include_router(editor.router)
app.include_router(benchmarks.router)


# ── API Health Check ─────────────────────────────────────────────────────────
@app.get("/api/health")
async def health(db: AsyncSession = Depends(get_db)):
    from sqlalchemy import text
    db_status = "connected"
    overall_status = "healthy"
    try:
        await db.execute(text("SELECT 1"))
    except Exception as e:
        logger.error(f"Health check DB failure: {e}")
        db_status = "error"
        overall_status = "degraded"

    return {
        "status": overall_status,
        "service": settings.APP_NAME,
        "environment": settings.APP_ENV,
        "database": db_status,
        "integrations": {
            "ai": {
                "configured": settings.ai_configured,
                "provider": settings.AI_PROVIDER,
                "google_studio_configured": bool(settings.effective_google_api_key),
                "openrouter_configured": bool(settings.OPENROUTER_API_KEY),
            },
            "search": {"configured": settings.search_configured, "provider": settings.SEARCH_PROVIDER},
            "github": {"configured": settings.github_configured},
        },
    }


@app.get("/api/audit")
async def get_audit_alias(
    category: str = None,
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    user = Depends(auth.get_user_from_token),
):
    """Alias for audit log retrieval."""
    from backend.routers.approvals import list_audit_trail
    return await list_audit_trail(category=category, limit=limit, user=user, db=db)


# ── Static Files (Frontend) ─────────────────────────────────────────────────
frontend_dir = Path(__file__).resolve().parent.parent / "frontend"

if frontend_dir.exists():
    app.mount("/assets", StaticFiles(directory=str(frontend_dir / "assets")), name="assets")
    app.mount("/css", StaticFiles(directory=str(frontend_dir / "css")), name="css")
    app.mount("/js", StaticFiles(directory=str(frontend_dir / "js")), name="js")

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        """Serve the SPA for all non-API routes."""
        if full_path == "api" or full_path.startswith("api/"):
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail="API endpoint not found")
        # Check if a static file exists
        file_path = frontend_dir / full_path
        if file_path.is_file():
            return FileResponse(str(file_path))
        # Fall back to index.html for SPA routing
        return FileResponse(str(frontend_dir / "index.html"))
