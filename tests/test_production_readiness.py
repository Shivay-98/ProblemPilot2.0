"""
Production Readiness Verification Tests (Render Backend + Vercel Frontend + Neon PostgreSQL).
"""
import json
import os
import shutil
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, inspect, select, delete
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.schema import CreateTable

import backend.models  # noqa: F401
from backend.config import Settings, _FALLBACK_SECRET
from backend.database import (
    AsyncSessionLocal,
    Base,
    _pg_json_serializer,
    get_migration_database_url,
    init_db,
    normalize_database_url,
    safe_db_str,
)
from backend.middleware.rate_limiter import RateLimiterMiddleware
from backend.models.approval import Approval, WorkflowState
from backend.models.audit import AuditLog
from backend.models.project import EditorPlan, Project, ProjectFile
from backend.models.usage import QuotaPolicy
from backend.models.user import User
from backend.routers import editor as editor_router
from backend.security import create_access_token, hash_password
from backend.services.execution_engine import ProjectProcess
from backend.services.workspace_builder import WorkspaceBuilder


def test_normalize_database_url_variants():
    url1, args1 = normalize_database_url(
        "postgres://u:p@ep-demo.neon.tech:5432/neondb?sslmode=require&channel_binding=require"
    )
    assert url1 == "postgresql+asyncpg://u:p@ep-demo.neon.tech:5432/neondb"
    assert args1.get("ssl") == "require"

    url2, args2 = normalize_database_url("postgresql://u:p@localhost:5432/app")
    assert url2 == "postgresql+asyncpg://u:p@localhost:5432/app"
    assert args2 == {}

    url3, args3 = normalize_database_url("sqlite:///./data/test.db")
    assert url3 == "sqlite+aiosqlite:///./data/test.db"
    assert args3 == {}


def test_production_settings_validation_and_render_defaults():
    # Missing/ephemeral SECRET_KEY in production must fail
    bad = Settings(
        APP_ENV="production",
        SECRET_KEY=_FALLBACK_SECRET,
        GITHUB_TOKEN_ENCRYPTION_KEY="b" * 32,
        GITHUB_OAUTH_STATE_SECRET="c" * 32,
        _env_file=None,
    )
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        bad.validate_production_security()

    # Valid production config with RENDER_EXTERNAL_URL & comma-separated CORS_ORIGINS
    prod_ok = Settings(
        APP_ENV="production",
        SECRET_KEY="x" * 40,
        GITHUB_TOKEN_ENCRYPTION_KEY="y" * 40,
        GITHUB_OAUTH_STATE_SECRET="z" * 40,
        FRONTEND_URL="https://problempilot.vercel.app/",
        RENDER_EXTERNAL_URL="https://problempilot-api.onrender.com/",
        CORS_ORIGINS="https://problempilot.vercel.app/, https://custom.example.com/",
        _env_file=None,
    )
    prod_ok.validate_production_security()
    assert prod_ok.DEBUG is False
    assert prod_ok.HOST == "0.0.0.0"
    assert prod_ok.TRUST_PROXY_HEADERS is True
    assert prod_ok.COOKIE_SECURE is True
    assert prod_ok.SERVE_LEGACY_FRONTEND is False
    assert prod_ok.GITHUB_REDIRECT_URI == "https://problempilot-api.onrender.com/api/integrations/github/callback"
    assert "https://problempilot.vercel.app" in prod_ok.effective_cors_origins
    assert "https://custom.example.com" in prod_ok.effective_cors_origins


def test_postgresql_ddl_compiles_for_all_models():
    dialect = postgresql.dialect()
    table_names = set(Base.metadata.tables.keys())
    expected_tables = {
        "users",
        "projects",
        "project_files",
        "editor_plans",
        "research_sessions",
        "research_sources",
        "problem_candidates",
        "research_reports",
        "workflow_states",
        "approvals",
        "audit_logs",
        "deployments",
        "benchmark_runs",
        "evaluation_results",
        "quota_policies",
        "user_usages",
        "token_blacklists",
    }
    assert expected_tables.issubset(table_names)
    for table in Base.metadata.tables.values():
        ddl = str(CreateTable(table).compile(dialect=dialect))
        assert f"CREATE TABLE {table.name}" in ddl


def test_rate_limiter_proxy_ip_extraction():
    from starlette.requests import Request

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/health",
        "headers": [(b"x-forwarded-for", b"203.0.113.9, 10.0.0.1")],
        "client": ("10.0.0.1", 12345),
    }
    req = Request(scope)
    with patch("backend.middleware.rate_limiter.settings.TRUST_PROXY_HEADERS", True):
        assert RateLimiterMiddleware._extract_client_ip(req) == "203.0.113.9"
    with patch("backend.middleware.rate_limiter.settings.TRUST_PROXY_HEADERS", False):
        assert RateLimiterMiddleware._extract_client_ip(req) == "10.0.0.1"


def test_project_process_uptime_property():
    proc = ProjectProcess("p1", "u1", Path("."), 8100, "index.html")
    assert proc.uptime_seconds == 0


def test_alembic_initial_migration_creates_all_tables(tmp_path):
    db_path = tmp_path / "alembic_verify.db"
    cfg = AlembicConfig("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path.as_posix()}")
    alembic_command.upgrade(cfg, "head")

    sync_engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        tables = set(inspect(sync_engine).get_table_names())
        assert "alembic_version" in tables
        assert {"users", "projects", "project_files", "editor_plans", "quota_policies"}.issubset(tables)
    finally:
        sync_engine.dispose()


@pytest.mark.asyncio
async def test_alembic_stamp_detection_for_existing_databases(tmp_path):
    from backend import start as backend_start
    from backend.config import settings

    db_path = tmp_path / "legacy_pre_alembic.db"
    async_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"

    # Create tables directly via Base.metadata without alembic_version
    sync_engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    try:
        Base.metadata.create_all(sync_engine)
    finally:
        sync_engine.dispose()

    orig_url = settings.DATABASE_URL
    try:
        settings.DATABASE_URL = async_url
        assert await backend_start._needs_alembic_stamp() is True

        cfg = AlembicConfig("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", async_url)
        alembic_command.stamp(cfg, "head")

        assert await backend_start._needs_alembic_stamp() is False
    finally:
        settings.DATABASE_URL = orig_url


@pytest.mark.asyncio
async def test_health_ready_quota_seed_and_ephemeral_disk_hydration():
    await init_db()
    from backend.main import app

    # Verify default quota policies were seeded
    async with AsyncSessionLocal() as db:
        tiers = set((await db.execute(select(QuotaPolicy.tier))).scalars().all())
        assert {"free", "pro", "enterprise"}.issubset(tiers)

    uid = f"prod-ready-{uuid.uuid4().hex[:8]}"
    async with AsyncSessionLocal() as db:
        db.add(
            User(
                id=uid,
                email=f"{uid}@example.com",
                username=uid,
                hashed_password=hash_password("Password123!"),
                operating_mode="autonomous",
            )
        )
        await db.commit()

    token = create_access_token({"sub": uid, "email": f"{uid}@example.com"})
    headers = {"Authorization": f"Bearer {token}"}

    transport = ASGITransport(app=app)
    pid = None
    wdir = None
    try:
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            h = await client.get("/api/health")
            assert h.status_code == 200
            assert h.json()["status"] == "healthy"

            r = await client.get("/api/health/ready")
            assert r.status_code == 200
            assert r.json()["status"] == "ready"
            assert r.json()["database"] == "ok"

            cr = await client.post("/api/projects", json={"name": "Render Hydration App"}, headers=headers)
            assert cr.status_code == 200
            pid = cr.json()["project"]["id"]

            b = await client.post(
                f"/api/orchestrator/projects/{pid}/build",
                json={"force_build": True, "use_ai": False},
                headers=headers,
            )
            assert b.status_code == 200

            wdir = WorkspaceBuilder.get_workspace_dir(pid, "Render Hydration App")
            if wdir.exists():
                shutil.rmtree(wdir)
            assert not wdir.exists()

            # 1. Orchestrator file list hydrates automatically from DB after disk wipe
            files_res = await client.get(f"/api/orchestrator/projects/{pid}/files", headers=headers)
            assert files_res.status_code == 200
            assert files_res.json()["total"] > 0

            # 2. Wipe again and verify ZIP download hydrates automatically
            shutil.rmtree(wdir)
            zip_res = await client.get(f"/api/projects/{pid}/download", headers=headers)
            assert zip_res.status_code == 200
            assert zip_res.headers.get("content-type") == "application/zip"

            # 3. Wipe again and verify EditorPlan DB persistence across cleared _pending_plans
            shutil.rmtree(wdir)
            plan_res = await client.post(
                f"/api/editor/projects/{pid}/plan",
                json={"instruction": "Update primary accent styling"},
                headers=headers,
            )
            assert plan_res.status_code == 200
            plan_id = plan_res.json()["plan_id"]

            async with AsyncSessionLocal() as db:
                saved_plan = await db.get(EditorPlan, plan_id)
                assert saved_plan is not None
                assert saved_plan.project_id == pid

            editor_router._pending_plans.clear()
            apply_res = await client.post(
                f"/api/editor/projects/{pid}/apply",
                json={"plan_id": plan_id, "approved": True},
                headers=headers,
            )
            assert apply_res.status_code == 200
            assert apply_res.json()["success"] is True

            # 4. Deleting project cleanly removes child EditorPlan / ProjectFile / WorkflowState (FK-safe on PostgreSQL)
            del_res = await client.delete(f"/api/projects/{pid}", headers=headers)
            assert del_res.status_code == 200
            pid = None
    finally:
        if wdir and wdir.exists():
            shutil.rmtree(wdir, ignore_errors=True)
        async with AsyncSessionLocal() as db:
            if pid:
                await db.execute(delete(Approval).where(Approval.project_id == pid))
                await db.execute(delete(EditorPlan).where(EditorPlan.project_id == pid))
                await db.execute(delete(ProjectFile).where(ProjectFile.project_id == pid))
                await db.execute(delete(Project).where(Project.id == pid))
            await db.execute(delete(WorkflowState).where(WorkflowState.owner_id == uid))
            await db.execute(delete(AuditLog).where(AuditLog.user_id == uid))
            await db.execute(delete(User).where(User.id == uid))
            await db.commit()


def test_neon_pooler_and_migration_url_hardening():
    pooler_url = (
        "postgresql://user:pass@ep-cool-rain-123-pooler.us-east-2.aws.neon.tech/neondb"
        "?sslmode=require&channel_binding=require"
    )
    norm_url, connect_args = normalize_database_url(pooler_url)
    assert norm_url == "postgresql+asyncpg://user:pass@ep-cool-rain-123-pooler.us-east-2.aws.neon.tech/neondb"
    assert connect_args.get("ssl") == "require"
    assert connect_args.get("statement_cache_size") == 0

    direct = get_migration_database_url(pooler_url, allow_env_override=False)
    assert "-pooler." not in direct
    assert "@ep-cool-rain-123.us-east-2.aws.neon.tech/neondb" in direct

    with patch.dict(os.environ, {"DIRECT_DATABASE_URL": "postgresql://direct.host/db"}):
        assert get_migration_database_url(pooler_url, allow_env_override=True) == "postgresql://direct.host/db"
        assert get_migration_database_url("sqlite+aiosqlite:///tmp.db", allow_env_override=False) == "sqlite+aiosqlite:///tmp.db"

    pgb_url, pgb_args = normalize_database_url("postgres://u:p@custom.pgbouncer.internal:6432/db?pgbouncer=true")
    assert pgb_url == "postgresql+asyncpg://u:p@custom.pgbouncer.internal:6432/db"
    assert pgb_args.get("statement_cache_size") == 0


def test_safe_db_str_and_pg_json_serializer():
    assert safe_db_str(None) == ""
    assert safe_db_str(None, default=None) is None
    assert safe_db_str("abc\x00def\x00", 5) == "abcde"
    assert safe_db_str("x" * 400, 300) == "x" * 300

    payload = {
        "score": float("nan"),
        "inf": float("inf"),
        "text": "hello\x00world",
        "nested": [1.0, float("-inf"), "ok\x00"],
    }
    encoded = _pg_json_serializer(payload)
    decoded = json.loads(encoded)
    assert decoded["score"] is None
    assert decoded["inf"] is None
    assert decoded["text"] == "helloworld"
    assert decoded["nested"] == [1.0, None, "ok"]


@pytest.mark.asyncio
async def test_register_integrity_error_returns_409_and_handler_exposes_error_type():
    await init_db()
    from backend.main import app, sqlalchemy_exception_handler

    uid = f"race-{uuid.uuid4().hex[:8]}"
    transport = ASGITransport(app=app)

    with patch(
        "sqlalchemy.ext.asyncio.AsyncSession.commit",
        side_effect=IntegrityError("INSERT INTO users", {}, Exception("duplicate key")),
    ):
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/auth/register",
                json={
                    "email": f"{uid}@example.com",
                    "username": uid,
                    "password": "Password123!",
                    "full_name": "Race Condition User",
                },
            )
            assert resp.status_code == 409
            assert "already registered" in resp.json()["detail"]

    # Verify non-unique IntegrityError (e.g. FK violation) is NOT misreported as 409 duplicate email
    uid2 = f"fk-{uuid.uuid4().hex[:8]}"
    with patch(
        "sqlalchemy.ext.asyncio.AsyncSession.commit",
        side_effect=IntegrityError("INSERT INTO audit_logs", {}, Exception("foreign key constraint violated")),
    ):
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            fk_resp = await client.post(
                "/api/auth/register",
                json={
                    "email": f"{uid2}@example.com",
                    "username": uid2,
                    "password": "Password123!",
                    "full_name": "FK Error User",
                },
            )
            assert fk_resp.status_code == 500
            assert fk_resp.json()["code"] == "DATABASE_ERROR"
            assert fk_resp.json()["error_type"] == "IntegrityError"

    # Verify global SQLAlchemy handler preserves code/detail and adds safe error_type
    from starlette.requests import Request
    fake_req = Request({"type": "http", "method": "POST", "path": "/api/test", "headers": []})
    err_resp = await sqlalchemy_exception_handler(fake_req, OperationalError("SELECT 1", {}, Exception("conn drop")))
    assert err_resp.status_code == 500
    body = json.loads(err_resp.body.decode("utf-8"))
    assert body["code"] == "DATABASE_ERROR"
    assert body["error_type"] == "OperationalError"
    assert body["detail"] == "A database operation failed cleanly and was rolled back. Please retry."


@pytest.mark.asyncio
async def test_register_and_login_with_foreign_keys_enforced(tmp_path):
    """Ensure User is flushed before AuditLog so PostgreSQL/FK-strict DBs succeed on register + login."""
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from backend.database import get_db
    from backend.main import app

    db_file = tmp_path / "fk_enforced.db"
    fk_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(fk_engine.sync_engine, "connect")
    def _enable_sqlite_fks(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with fk_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    FKSessionLocal = async_sessionmaker(fk_engine, class_=AsyncSession, expire_on_commit=False)

    async def _override_get_db():
        async with FKSessionLocal() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise
            finally:
                await session.close()

    app.dependency_overrides[get_db] = _override_get_db
    uid = f"fkuser-{uuid.uuid4().hex[:8]}"
    email = f"{uid}@example.com"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            reg_res = await client.post(
                "/api/auth/register",
                json={
                    "email": email,
                    "username": uid,
                    "password": "Password123!",
                    "full_name": "FK Enforced User",
                },
            )
            assert reg_res.status_code == 201, reg_res.text
            assert reg_res.json()["user"]["email"] == email

            login_res = await client.post(
                "/api/auth/login",
                json={"email": email, "password": "Password123!"},
            )
            assert login_res.status_code == 200, login_res.text
            assert login_res.json()["user"]["email"] == email
    finally:
        app.dependency_overrides.pop(get_db, None)
        await fk_engine.dispose()


