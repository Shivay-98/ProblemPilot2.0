"""
Problem2Project AI — Database Setup (Async SQLAlchemy + SQLite)
"""
import logging
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from backend.config import settings

logger = logging.getLogger(__name__)


def normalize_database_url(raw_url: str) -> tuple[str, dict]:
    """
    Normalize DATABASE_URL for async SQLAlchemy drivers (aiosqlite / asyncpg).
    Handles postgres://, postgresql://, and sslmode query args safely for asyncpg.
    Returns (normalized_url, extra_connect_args).
    """
    url = (raw_url or "").strip()
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]

    extra_connect_args: dict = {}
    if url.startswith("postgresql+asyncpg://") and "?" in url:
        parsed = urlparse(url)
        qs = parse_qs(parsed.query, keep_blank_values=True)
        sslmode_vals = qs.pop("sslmode", None)
        qs.pop("channel_binding", None)  # asyncpg does not accept libpq's channel_binding kwarg
        if sslmode_vals:
            mode = sslmode_vals[0].lower()
            if mode in ("require", "verify-ca", "verify-full"):
                extra_connect_args["ssl"] = "require"
        new_query = urlencode({k: v[0] for k, v in qs.items()})
        url = urlunparse(parsed._replace(query=new_query))
    return url, extra_connect_args


async def close_db():
    """Cleanly dispose database connection pool on application shutdown."""
    await engine.dispose()


settings.setup_directories()

raw_db_url = settings.DATABASE_URL or f"sqlite+aiosqlite:///{(settings.DATA_DIR / 'problem2project.db').as_posix()}"
db_url, pg_connect_args = normalize_database_url(raw_db_url)

is_sqlite = db_url.startswith("sqlite")
engine_kwargs: dict = {"echo": settings.DEBUG}
if is_sqlite:
    engine_kwargs["connect_args"] = {"check_same_thread": False}
else:
    engine_kwargs["pool_pre_ping"] = True
    engine_kwargs["pool_size"] = 5
    engine_kwargs["max_overflow"] = 10
    if pg_connect_args:
        engine_kwargs["connect_args"] = pg_connect_args

engine = create_async_engine(db_url, **engine_kwargs)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


def safe_iso(val):
    """Safely format datetime value to ISO string whether it's a datetime object or already a string."""
    if val is None:
        return None
    if hasattr(val, "isoformat"):
        return val.isoformat()
    return str(val)


async def get_db() -> AsyncSession:
    """Dependency: yield a database session."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


async def init_db():
    """Create all tables, migrate schema additions, and seed default workspace user on startup."""
    async with engine.begin() as conn:
        from backend.models import user, project, research, approval, audit, deployment, benchmark, usage  # noqa
        await conn.run_sync(Base.metadata.create_all)

        # Automatic lightweight schema migration for existing SQLite databases
        def _migrate_schema(connection):
            if not is_sqlite:
                return
            try:
                # Check approvals table columns
                res = connection.exec_driver_sql("PRAGMA table_info(approvals)").fetchall()
                approval_cols = {row[1] for row in res}
                new_approval_cols = [
                    ("expires_at", "DATETIME"),
                    ("consumed", "BOOLEAN DEFAULT 0"),
                    ("consumed_at", "DATETIME"),
                    ("action_params", "JSON"),
                    ("action_params_hash", "VARCHAR(64)"),
                ]
                for col_name, col_type in new_approval_cols:
                    if col_name not in approval_cols:
                        connection.exec_driver_sql(f"ALTER TABLE approvals ADD COLUMN {col_name} {col_type}")

                # Check users table columns
                user_res = connection.exec_driver_sql("PRAGMA table_info(users)").fetchall()
                user_cols = {row[1] for row in user_res}
                if "github_oauth_state" not in user_cols:
                    connection.exec_driver_sql("ALTER TABLE users ADD COLUMN github_oauth_state VARCHAR(150)")

                # Check projects table columns
                project_res = connection.exec_driver_sql("PRAGMA table_info(projects)").fetchall()
                project_cols = {row[1] for row in project_res}
                if "current_stage" not in project_cols:
                    connection.exec_driver_sql("ALTER TABLE projects ADD COLUMN current_stage VARCHAR(30) DEFAULT 'architect'")
                if "research_report_id" not in project_cols:
                    connection.exec_driver_sql("ALTER TABLE projects ADD COLUMN research_report_id VARCHAR(36) REFERENCES research_reports(id)")

                # Check research_sessions table columns
                session_res = connection.exec_driver_sql("PRAGMA table_info(research_sessions)").fetchall()
                session_cols = {row[1] for row in session_res}
                new_session_cols = [
                    ("progress_pct", "INTEGER DEFAULT 0"),
                    ("current_step", "VARCHAR(100) DEFAULT 'queued'"),
                    ("step_message", "TEXT DEFAULT ''"),
                    ("search_mode", "VARCHAR(30) DEFAULT 'curated_fallback'"),
                    ("providers_attempted", "JSON DEFAULT '[]'"),
                    ("providers_diagnostics", "JSON DEFAULT '{}'"),
                    ("failover_occurred", "BOOLEAN DEFAULT 0"),
                ]
                for col_name, col_type in new_session_cols:
                    if col_name not in session_cols:
                        connection.exec_driver_sql(f"ALTER TABLE research_sessions ADD COLUMN {col_name} {col_type}")

                # Check research_sources table columns (Phase 1.7)
                source_res = connection.exec_driver_sql("PRAGMA table_info(research_sources)").fetchall()
                source_cols = {row[1] for row in source_res}
                new_source_cols = [
                    ("provider", "VARCHAR(50) DEFAULT 'unknown'"),
                    ("is_live", "BOOLEAN DEFAULT 0"),
                    ("content_extracted", "BOOLEAN DEFAULT 0"),
                    ("raw_snippet", "TEXT DEFAULT ''"),
                    ("retrieval_status", "VARCHAR(30) DEFAULT 'success'"),
                    ("extraction_error", "TEXT"),
                    ("supporting_passage", "TEXT DEFAULT ''"),
                ]
                for col_name, col_type in new_source_cols:
                    if col_name not in source_cols:
                        connection.exec_driver_sql(f"ALTER TABLE research_sources ADD COLUMN {col_name} {col_type}")

                # Check research_reports table columns (Phase 1.7)
                report_res = connection.exec_driver_sql("PRAGMA table_info(research_reports)").fetchall()
                report_cols = {row[1] for row in report_res}
                new_report_cols = [
                    ("search_mode", "VARCHAR(30) DEFAULT 'curated_fallback'"),
                    ("providers_diagnostics", "JSON DEFAULT '{}'"),
                    ("supporting_passages", "JSON DEFAULT '{}'"),
                    ("contradictions", "JSON DEFAULT '[]'"),
                ]
                for col_name, col_type in new_report_cols:
                    if col_name not in report_cols:
                        connection.exec_driver_sql(f"ALTER TABLE research_reports ADD COLUMN {col_name} {col_type}")

                # Remove legacy hardcoded development user from disk database
                connection.exec_driver_sql("DELETE FROM users WHERE email = 'developer@problempilot.ai' AND id = 'default-dev-user-0001'")
            except Exception as e:
                logger.error("SQLite schema migration failed: %s", e)
                raise

        await conn.run_sync(_migrate_schema)
