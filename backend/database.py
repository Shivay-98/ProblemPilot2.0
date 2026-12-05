"""
Problem2Project AI — Database Setup (Async SQLAlchemy: PostgreSQL + SQLite)
"""
import json
import logging
import math
import os
from typing import Any, Optional
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from backend.config import settings

logger = logging.getLogger(__name__)


def _sanitize_json_value(obj: Any) -> Any:
    """Recursively sanitize values so PostgreSQL JSON accepts them without NaN/Infinity/NUL errors."""
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, str):
        return obj.replace("\x00", "")
    if isinstance(obj, dict):
        return {
            (k.replace("\x00", "") if isinstance(k, str) else k): _sanitize_json_value(v)
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_value(v) for v in obj]
    return obj


def _pg_json_serializer(obj: Any) -> str:
    """JSON serializer for PostgreSQL JSON columns rejecting NaN/Infinity and coercing datetimes/UUIDs."""
    return json.dumps(_sanitize_json_value(obj), allow_nan=False, default=str)


def safe_db_str(value: Any, max_len: Optional[int] = None, default: Optional[str] = "") -> Optional[str]:
    """Coerce value to a PostgreSQL-safe string (handles None, strips NUL bytes, truncates to VARCHAR limit)."""
    if value is None:
        if default is None:
            return None
        text = default
    elif isinstance(value, str):
        text = value
    else:
        text = str(value)
    text = text.replace("\x00", "")
    if max_len is not None and max_len >= 0:
        text = text[:max_len]
    return text


def get_migration_database_url(raw_url: str, *, allow_env_override: bool = True) -> str:
    """Return direct (non-pooler) URL for Alembic DDL migrations on Neon when available."""
    if allow_env_override:
        direct_url = os.environ.get("DIRECT_DATABASE_URL", "").strip()
        if direct_url:
            return direct_url
    url = (raw_url or "").strip()
    if not url or url.startswith("sqlite"):
        return url
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if "-pooler." in host and host.lower().endswith(".neon.tech"):
        new_netloc = parsed.netloc.replace("-pooler.", ".", 1)
        return urlunparse(parsed._replace(netloc=new_netloc))
    return url


def normalize_database_url(raw_url: str) -> tuple[str, dict]:
    """
    Normalize DATABASE_URL for async SQLAlchemy drivers (aiosqlite / asyncpg).
    Handles postgres://, postgresql://, postgresql+psycopg2://, sqlite:///,
    Neon/PgBouncer pooler settings, and sslmode/channel_binding query args.
    Returns (normalized_url, extra_connect_args).
    """
    url = (raw_url or "").strip()
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]
    elif url.startswith("postgresql+psycopg2://"):
        url = "postgresql+asyncpg://" + url[len("postgresql+psycopg2://"):]
    elif url.startswith("sqlite:///") and not url.startswith("sqlite+aiosqlite:///"):
        url = "sqlite+aiosqlite:///" + url[len("sqlite:///"):]

    extra_connect_args: dict = {}
    if url.startswith("postgresql+asyncpg://"):
        parsed = urlparse(url)
        pgbouncer_param = False
        if "?" in url:
            qs = parse_qs(parsed.query, keep_blank_values=True)
            sslmode_vals = qs.pop("sslmode", None)
            qs.pop("channel_binding", None)  # asyncpg does not accept libpq's channel_binding kwarg
            pgbouncer_vals = qs.pop("pgbouncer", None)
            if pgbouncer_vals and pgbouncer_vals[0].lower() in ("1", "true", "yes"):
                pgbouncer_param = True
            if sslmode_vals:
                mode = sslmode_vals[0].lower()
                if mode in ("require", "verify-ca", "verify-full"):
                    extra_connect_args["ssl"] = "require"
                elif mode == "disable":
                    extra_connect_args["ssl"] = False
            new_query = urlencode({k: v[0] for k, v in qs.items()})
            url = urlunparse(parsed._replace(query=new_query))
        host = (parsed.hostname or "").lower()
        # Neon's -pooler (PgBouncer transaction pooling) breaks asyncpg's default prepared statement cache
        if pgbouncer_param or "-pooler" in host or host.endswith(".neon.tech"):
            extra_connect_args["statement_cache_size"] = 0
        if settings.DATABASE_SSL is True and "ssl" not in extra_connect_args:
            extra_connect_args["ssl"] = "require"
        elif settings.DATABASE_SSL is False:
            extra_connect_args["ssl"] = False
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
    engine_kwargs["pool_recycle"] = settings.DATABASE_POOL_RECYCLE
    engine_kwargs["pool_size"] = settings.DATABASE_POOL_SIZE
    engine_kwargs["max_overflow"] = settings.DATABASE_MAX_OVERFLOW
    engine_kwargs["json_serializer"] = _pg_json_serializer
    connect_args = dict(pg_connect_args or {})
    connect_args.setdefault("statement_cache_size", 0)
    engine_kwargs["connect_args"] = connect_args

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
    """Dependency: yield a database session and roll back cleanly on errors."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def seed_default_quota_policies(session: AsyncSession) -> None:
    """Ensure default tier quota policies (free, pro, enterprise) exist idempotently."""
    from backend.models.usage import QuotaPolicy
    from backend.services.quota_service import DEFAULT_TIER_LIMITS

    existing_tiers = set((await session.execute(select(QuotaPolicy.tier))).scalars().all())
    added = False
    for tier_name, limits in DEFAULT_TIER_LIMITS.items():
        if tier_name not in existing_tiers:
            session.add(QuotaPolicy(tier=tier_name, **limits))
            added = True
    if added:
        await session.commit()


async def init_db():
    """Create all tables, migrate schema additions, and seed default quota policies on startup."""
    async with engine.begin() as conn:
        import backend.models  # noqa: F401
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

    async with AsyncSessionLocal() as session:
        await seed_default_quota_policies(session)
