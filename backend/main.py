"""
Problem2Project AI — Main FastAPI Application
"""
import logging
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Depends, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import SQLAlchemyError

from backend.config import settings
from backend.database import init_db, close_db, get_db, is_sqlite

# Configure logging
logging.basicConfig(
    level=logging.DEBUG if settings.DEBUG else logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events."""
    logger.info(f"Starting {settings.APP_NAME} (env={settings.APP_ENV})")
    settings.validate_production_security()
    if settings.is_production and "localhost" in (settings.FRONTEND_URL or "").lower():
        logger.warning(
            "FRONTEND_URL is set to '%s' in production. Set FRONTEND_URL to your Vercel URL so CORS and GitHub OAuth redirects work properly.",
            settings.FRONTEND_URL,
        )
    settings.setup_directories()
    await init_db()
    logger.info("Database initialized (dialect=%s)", "sqlite" if is_sqlite else "postgresql")
    logger.info(f"AI configured: {settings.ai_configured} ({settings.AI_PROVIDER})")
    logger.info(f"Search configured: {settings.search_configured} ({settings.SEARCH_PROVIDER})")
    logger.info(f"GitHub configured: {settings.github_configured} (callback={settings.GITHUB_REDIRECT_URI})")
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
_allowed_origins = settings.effective_cors_origins
_dev_origin_regex = (
    r"https?://(localhost|127\.0\.0\.1)(:\d+)?"
    if not settings.is_production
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


def _sanitize_error_message(raw_msg: str) -> str:
    """Strip any accidental API keys/tokens from error messages surfaced to clients."""
    import re
    msg = str(raw_msg or "An unexpected server error occurred.")
    for secret_val in (
        settings.OPENROUTER_API_KEY,
        settings.GOOGLE_API_KEY,
        settings.GEMINI_API_KEY,
        settings.GOOGLE_AI_STUDIO_API_KEY,
        settings.ANTHROPIC_API_KEY,
        settings.SECRET_KEY,
        settings.GITHUB_CLIENT_SECRET,
    ):
        if secret_val and len(secret_val) > 6 and secret_val in msg:
            msg = msg.replace(secret_val, "***REDACTED***")
    msg = re.sub(r"sk-[A-Za-z0-9\-_]{10,}", "***REDACTED***", msg)
    return msg[:600]


from backend.services.workspace_builder import WorkspaceGenerationError


@app.exception_handler(WorkspaceGenerationError)
async def workspace_generation_exception_handler(request: Request, exc: WorkspaceGenerationError):
    safe_msg = _sanitize_error_message(exc.message)
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": safe_msg,
            "error": safe_msg,
            "code": exc.error_code,
            "stage": exc.stage,
            "recoverable": exc.recoverable,
            "diagnostics": exc.diagnostics,
        },
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={
            "detail": "Invalid request payload.",
            "error": "Invalid request payload.",
            "code": "REQUEST_VALIDATION_ERROR",
            "errors": exc.errors()[:10],
        },
    )


@app.exception_handler(SQLAlchemyError)
async def sqlalchemy_exception_handler(request: Request, exc: SQLAlchemyError):
    err_type = type(exc).__name__
    logger.error("Unhandled database error (%s) on %s %s: %s", err_type, request.method, request.url.path, exc, exc_info=True)
    return JSONResponse(
        status_code=500,
        content={
            "detail": "A database operation failed cleanly and was rolled back. Please retry.",
            "error": "Database operation failed",
            "error_type": err_type,
            "code": "DATABASE_ERROR",
            "recoverable": True,
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.error("Unhandled exception on %s %s: %s", request.method, request.url.path, exc, exc_info=True)
    return JSONResponse(
        status_code=500,
        content={
            "detail": "An unexpected internal error occurred. Detailed diagnostics have been logged server-side.",
            "error": "Internal server error",
            "code": "INTERNAL_SERVER_ERROR",
            "recoverable": True,
        },
    )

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


# ── API Health Checks ────────────────────────────────────────────────────────
@app.get("/api/health")
async def health(db: AsyncSession = Depends(get_db)):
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
        "dialect": "sqlite" if is_sqlite else "postgresql",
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


@app.get("/api/health/ready")
async def readiness(db: AsyncSession = Depends(get_db)):
    """Database connectivity readiness probe for Render health checks and load balancers."""
    try:
        await db.execute(text("SELECT 1"))
        return {
            "status": "ready",
            "database": "ok",
            "dialect": "sqlite" if is_sqlite else "postgresql",
            "environment": settings.APP_ENV,
        }
    except Exception as exc:
        logger.error("Readiness database check failed: %s", exc)
        return JSONResponse(
            status_code=503,
            content={"status": "unready", "database": "error"},
        )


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


# ── Static Files (Legacy Frontend Optional in Production) ────────────────────
frontend_dir = Path(__file__).resolve().parent.parent / "frontend"

if settings.SERVE_LEGACY_FRONTEND and frontend_dir.exists():
    app.mount("/assets", StaticFiles(directory=str(frontend_dir / "assets")), name="assets")
    app.mount("/css", StaticFiles(directory=str(frontend_dir / "css")), name="css")
    app.mount("/js", StaticFiles(directory=str(frontend_dir / "js")), name="js")

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        """Serve the SPA for all non-API routes."""
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API endpoint not found")
        # Check if a static file exists
        file_path = frontend_dir / full_path
        if file_path.is_file():
            return FileResponse(str(file_path))
        # Fall back to index.html for SPA routing
        return FileResponse(str(frontend_dir / "index.html"))
else:
    @app.get("/")
    async def api_root():
        """Root metadata endpoint when Next.js frontend is hosted separately (e.g. Vercel)."""
        return {
            "service": settings.APP_NAME,
            "status": "online",
            "environment": settings.APP_ENV,
            "frontend_url": settings.FRONTEND_URL,
            "health": "/api/health",
            "readiness": "/api/health/ready",
        }
