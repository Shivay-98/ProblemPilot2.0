"""
Production container startup entrypoint for Render.
Idempotently reconciles Alembic migrations on Neon PostgreSQL, then execs Uvicorn.
"""
import asyncio
import logging
import os
import subprocess
import sys

from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import create_async_engine

from backend.config import settings
from backend.database import normalize_database_url, get_migration_database_url

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("backend.start")


async def _needs_alembic_stamp() -> bool:
    """Return True when tables already exist without an alembic_version table."""
    raw_url = (
        get_migration_database_url(settings.DATABASE_URL, allow_env_override=True)
        or f"sqlite+aiosqlite:///{(settings.DATA_DIR / 'problem2project.db').as_posix()}"
    )
    db_url, connect_args = normalize_database_url(raw_url)
    engine = create_async_engine(db_url, connect_args=connect_args)
    try:
        async with engine.connect() as conn:
            def _inspect_tables(sync_conn):
                insp = inspect(sync_conn)
                has_users = insp.has_table("users")
                has_alembic = insp.has_table("alembic_version")
                return has_users and not has_alembic
            return await conn.run_sync(_inspect_tables)
    finally:
        await engine.dispose()


def _run_migrations() -> None:
    """Stamp existing pre-Alembic databases cleanly, otherwise upgrade to head."""
    if asyncio.run(_needs_alembic_stamp()):
        logger.info("Existing database schema detected without alembic_version; stamping head...")
        subprocess.run([sys.executable, "-m", "alembic", "stamp", "head"], check=True)
    else:
        logger.info("Running Alembic database migrations (upgrade head)...")
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True)


def main() -> None:
    settings.validate_production_security()
    settings.setup_directories()
    _run_migrations()

    port = (os.environ.get("PORT") or str(settings.PORT) or "8000").strip()
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "backend.main:app",
        "--host",
        "0.0.0.0",
        "--port",
        port,
        "--proxy-headers",
        "--forwarded-allow-ips=*",
    ]
    logger.info("Starting Uvicorn API server on 0.0.0.0:%s", port)
    os.execvp(sys.executable, cmd)


if __name__ == "__main__":
    main()
