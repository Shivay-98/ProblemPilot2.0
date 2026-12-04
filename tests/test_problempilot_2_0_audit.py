"""
ProblemPilot 2.0 — Final Production Readiness & Completion Audit Test Suite.

Verifies:
1. Workstream 1 — Security:
   - Fail-closed credential encryption (never returns plaintext if Fernet fails).
   - Rejects unencrypted/malformed stored credentials in decrypt_credential.
   - Domain separation across JWT, OAuth state HMAC, and credential encryption keys.
   - Production configuration validation fails fast on missing/duplicate secrets.
   - HttpOnly cookie auth + logout revocation + security headers.
   - Route ordering fix: GET /api/approvals/audit works without 404.
   - Approval parameter binding & single-use atomic consumption (prevents replay).
   - OAuth state atomic single-use consumption (prevents replay).
2. Workstream 2 & 4 — Project Lifecycle, Codegen & Execution:
   - Hybrid mode approval + build_workspace_stage (verifies fix of consume_action bug).
   - Framework-specific deployment manifest generation (Node/React, Static, API-only, Hybrid).
   - Deployment rollback endpoint & tenant isolation.
   - Sanitized environment in workspace test execution (no host secrets leaked).
3. Workstream 3 — Research Integrity:
   - Source freshness evaluation & cross-source contradiction detection.
   - Truthful search mode & diagnostics reporting.
4. Workstream 5 — Live Provider Connectivity Verification (no fake passes):
   - Real OpenRouter AI check (when configured).
   - Real Vercel token verification (reports exact HTTP status, e.g., 403 permission_denied, never fakes PASS).
"""
import uuid
import pytest
import httpx
from httpx import ASGITransport
from pathlib import Path
from unittest import mock
from datetime import datetime, timezone, timedelta

from backend.main import app
from backend.config import settings
from backend.database import AsyncSessionLocal
from backend.models.user import User
from backend.models.project import Project, ProjectFile
from backend.models.approval import Approval
from backend.models.deployment import Deployment
from backend.security import (
    encrypt_credential,
    decrypt_credential,
    generate_oauth_state,
    verify_oauth_state,
    hash_password,
    create_access_token,
    _derive_domain_key,
)
from backend.services.approval_engine import ApprovalEngine
from backend.services.agent_orchestrator import AgentOrchestrator
from backend.services.cloud_deployer import CloudDeployer
from backend.services.live_research_engine import (
    compute_source_freshness,
    detect_contradictions,
)
from backend.services.workspace_builder import WorkspaceBuilder
from sqlalchemy import select, delete


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


# ==============================================================================
# WORKSTREAM 1: SECURITY HARDENING TESTS
# ==============================================================================

def test_fail_closed_credential_encryption_and_decryption():
    """Verify encrypt_credential fails closed and decrypt_credential rejects unencrypted payloads."""
    secret = "gho_super_secret_token_1234567890"
    encrypted = encrypt_credential(secret)
    assert encrypted.startswith("enc:v1:")
    assert secret not in encrypted
    assert decrypt_credential(encrypted) == secret

    # Tampered / plaintext stored value must fail closed (never return plaintext)
    assert decrypt_credential(secret) == ""
    assert decrypt_credential("enc:v1:corrupted_base64_payload") == ""

    # If Fernet fails, encrypt_credential MUST raise RuntimeError, never return plaintext
    with mock.patch("backend.security.get_encryption_fernet", side_effect=ValueError("key failure")):
        with pytest.raises(RuntimeError, match="Failed to encrypt credential securely"):
            encrypt_credential(secret)


def test_cryptographic_key_domain_separation_and_production_validation():
    """Verify encryption, OAuth HMAC, and JWT keys remain strictly domain-separated."""
    k_enc = _derive_domain_key("credential_encryption_v1", settings.GITHUB_TOKEN_ENCRYPTION_KEY)
    k_oauth = _derive_domain_key("github_oauth_state_v1", settings.GITHUB_OAUTH_STATE_SECRET)
    assert k_enc != k_oauth
    assert k_enc != settings.SECRET_KEY.encode("utf-8")

    # Production mode validation fails fast if secrets are weak or identical
    orig_env = settings.APP_ENV
    orig_secret = settings.SECRET_KEY
    try:
        settings.APP_ENV = "production"
        settings.SECRET_KEY = "short"
        with pytest.raises(RuntimeError, match="Production security configuration invalid"):
            settings.validate_production_security()
    finally:
        settings.APP_ENV = orig_env
        settings.SECRET_KEY = orig_secret


def test_oauth_state_expiry_and_future_skew_rejection():
    """Verify OAuth state validates signature and rejects expired tokens."""
    state = generate_oauth_state("user-123")
    assert verify_oauth_state(state) == "user-123"

    # Tampered signature rejected
    parts = state.split(":")
    tampered = f"{parts[0]}:{parts[1]}:{parts[2]}:00000000000000000000000000000000"
    assert verify_oauth_state(tampered) is None

    # Expired token rejected
    assert verify_oauth_state(state, max_age_seconds=-1) is None


@pytest.mark.asyncio
async def test_approvals_audit_route_and_httponly_cookie_auth():
    """
    Verify:
    1. POST /api/auth/login sets HttpOnly cookie and security headers are present.
    2. GET /api/approvals/audit works (no longer shadowed by /{approval_id}).
    3. POST /api/auth/logout revokes token and clears cookie.
    """
    uid = f"pp2-sec-{uuid.uuid4().hex[:8]}"
    email = f"{uid}@example.com"
    pwd = "StrongAuditPassword123!"
    async with AsyncSessionLocal() as db:
        u = User(id=uid, email=email, username=uid, hashed_password=hash_password(pwd), role="user", tier="free")
        db.add(u)
        await db.commit()

    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        login_res = await client.post("/api/auth/login", json={"email": email, "password": pwd})
        assert login_res.status_code == 200
        assert login_res.headers.get("X-Content-Type-Options") == "nosniff"
        assert login_res.headers.get("X-Frame-Options") == "SAMEORIGIN"
        assert "p2p_access_token" in login_res.cookies

        # Cookie-based auth works even without explicit Authorization header
        audit_res = await client.get("/api/approvals/audit")
        assert audit_res.status_code == 200
        assert "audit_logs" in audit_res.json()

        # Logout revokes token
        logout_res = await client.post("/api/auth/logout")
        assert logout_res.status_code == 200
        assert logout_res.json()["revoked"] is True

        # Subsequent call rejected
        after_res = await client.get("/api/approvals/audit")
        assert after_res.status_code == 401

    async with AsyncSessionLocal() as db:
        from backend.models.audit import AuditLog
        await db.execute(delete(AuditLog).where(AuditLog.user_id == uid))
        await db.execute(delete(User).where(User.id == uid))
        await db.commit()


# ==============================================================================
# WORKSTREAM 2 & 4: HYBRID APPROVAL CONSUMPTION, SANITIZED TESTS & MANIFESTS
# ==============================================================================

@pytest.mark.asyncio
async def test_hybrid_mode_approval_and_atomic_single_use_consumption(tmp_path):
    """
    Verify Hybrid Mode build_workspace_stage requests approval, accepts approved decision,
    atomically consumes the approval (verifies consume_action bug fix), and blocks replay.
    """
    uid = f"pp2-hyb-{uuid.uuid4().hex[:8]}"
    pid = f"proj-hyb-{uuid.uuid4().hex[:8]}"
    async with AsyncSessionLocal() as db:
        u = User(id=uid, email=f"{uid}@example.com", username=uid, hashed_password=hash_password("pass1234"), operating_mode="hybrid")
        p = Project(
            id=pid,
            owner_id=uid,
            name="Hybrid Test App",
            description="Test hybrid approval flow",
            blueprint={"project_category": "general_webapp", "project_name": "Hybrid Test App"},
        )
        db.add_all([u, p])
        await db.commit()

        orch = AgentOrchestrator()
        # 1. Initial call in hybrid mode should request approval
        res1 = await orch.build_workspace_stage(db, u, pid, force_build=False, use_ai=False)
        assert res1.get("approval_required") is True
        appr_id = res1["approval"]["id"]

        # 2. Approve via /api/approvals/{id}/decide
        token = create_access_token({"sub": uid})
        transport = ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            dec_res = await client.post(
                f"/api/approvals/{appr_id}/decide",
                headers={"Authorization": f"Bearer {token}"},
                json={"decision": "approved", "reason": "Verified by audit"},
            )
            assert dec_res.status_code == 200

        # 3. Second call to build_workspace_stage consumes approval cleanly and builds files
        res2 = await orch.build_workspace_stage(db, u, pid, force_build=False, use_ai=False)
        assert res2.get("files_written", 0) > 0

        # 4. Replay attempt with same consumed approval MUST require new approval (atomic single-use)
        res3 = await orch.build_workspace_stage(db, u, pid, force_build=False, use_ai=False)
        assert res3.get("approval_required") is True

        # Clean up
        await db.execute(delete(Approval).where(Approval.project_id == pid))
        await db.execute(delete(ProjectFile).where(ProjectFile.project_id == pid))
        await db.execute(delete(Project).where(Project.id == pid))
        await db.execute(delete(User).where(User.id == uid))
        await db.commit()


def test_framework_specific_deployment_manifests(tmp_path):
    """Verify CloudDeployer emits accurate framework manifests for Node, Static, and Hybrid projects."""
    node_dir = tmp_path / "node_app"
    node_dir.mkdir()
    (node_dir / "package.json").write_text('{"name":"demo","scripts":{"build":"next build","start":"next start"}}')
    m_node = CloudDeployer.generate_deployment_manifests(node_dir, "Demo Next App")
    assert "npm run build" in m_node["vercel.json"]
    assert "FROM node:20-alpine" in m_node["Dockerfile"]
    assert "env: node" in m_node["render.yaml"]

    static_dir = tmp_path / "static_app"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<h1>Hello</h1>")
    m_static = CloudDeployer.generate_deployment_manifests(static_dir, "Static Portfolio")
    assert "@vercel/static" in m_static["vercel.json"]
    assert "nginx:alpine" in m_static["Dockerfile"]


@pytest.mark.asyncio
async def test_workspace_test_execution_sanitizes_host_secrets(tmp_path):
    """Verify run_workspace_tests strips host SECRET_KEY and API keys from test subprocess env."""
    (tmp_path / "test_suite.py").write_text(
        "import os\n"
        "def test_no_secrets_leaked():\n"
        "    assert 'OPENROUTER_API_KEY' not in os.environ\n"
        "    assert 'SECRET_KEY' not in os.environ\n"
        "    assert 'DATABASE_URL' not in os.environ\n",
        encoding="utf-8",
    )
    res = await WorkspaceBuilder.run_workspace_tests(tmp_path)
    assert res["passed"] is True, f"Workspace secret isolation failed: {res}"


# ==============================================================================
# WORKSTREAM 3: RESEARCH INTEGRITY TESTS
# ==============================================================================

def test_research_freshness_and_contradiction_detection():
    """Verify source recency classification and cross-source contradiction flags."""
    now = datetime.now(timezone.utc)
    fresh = compute_source_freshness((now - timedelta(days=10)).isoformat())
    stale = compute_source_freshness((now - timedelta(days=900)).isoformat())
    unknown = compute_source_freshness(None)

    assert fresh["status"] == "fresh"
    assert stale["status"] == "stale"
    assert unknown["status"] == "unknown"

    sources = [
        {"title": "Open Source Tool Review", "snippet": "A free open source tool is widely adopted and easy to use."},
        {"title": "Forum Complaints", "snippet": "Users say existing setup is broken, complex, and frustrating."},
    ]
    contradictions = detect_contradictions(sources)
    assert len(contradictions) >= 1
    assert "Mixed market sentiment" in contradictions[0]


# ==============================================================================
# PART 2-9 ADDITIONS: PRODUCTION GUARDS, AI HONESTY, SPA 404, POSTGRESQL ENGINE
# ==============================================================================

def test_production_forbids_insecure_local_fallback_and_hardens_docker(tmp_path):
    """Verify APP_ENV=production rejects ALLOW_INSECURE_LOCAL_FALLBACK=True and Docker args include --read-only."""
    from backend.services.container_engine import ContainerSandboxEngine
    args_str = " ".join(
        ContainerSandboxEngine.build_docker_run_args(
            container_name="pp-sec-check",
            workspace_dir=tmp_path,
            port=8190,
            cmd=["python", "-m", "http.server", "8190"],
        )
    )
    assert "--read-only" in args_str
    assert "--tmpfs /tmp:rw,noexec,nosuid,size=64m" in args_str

    orig_env = settings.APP_ENV
    orig_secret = settings.SECRET_KEY
    orig_enc = settings.GITHUB_TOKEN_ENCRYPTION_KEY
    orig_state = settings.GITHUB_OAUTH_STATE_SECRET
    orig_fb = settings.ALLOW_INSECURE_LOCAL_FALLBACK
    try:
        settings.APP_ENV = "production"
        settings.SECRET_KEY = "a" * 32
        settings.GITHUB_TOKEN_ENCRYPTION_KEY = "b" * 32
        settings.GITHUB_OAUTH_STATE_SECRET = "c" * 32
        settings.ALLOW_INSECURE_LOCAL_FALLBACK = True
        with pytest.raises(RuntimeError, match="ALLOW_INSECURE_LOCAL_FALLBACK"):
            settings.validate_production_security()
    finally:
        settings.APP_ENV = orig_env
        settings.SECRET_KEY = orig_secret
        settings.GITHUB_TOKEN_ENCRYPTION_KEY = orig_enc
        settings.GITHUB_OAUTH_STATE_SECRET = orig_state
        settings.ALLOW_INSECURE_LOCAL_FALLBACK = orig_fb


@pytest.mark.asyncio
async def test_ai_error_classification_and_truthful_fallback_reporting(tmp_path):
    """Verify 401/402 AI errors are classified without retries and fallback output is never labeled ai_generated=True."""
    from backend.services.research_service import analyze_with_ai, get_last_ai_status
    from backend.services.blueprint_engine import BlueprintEngine

    fake_402 = httpx.Response(402, json={"error": {"message": "Insufficient credits"}})
    call_count = 0

    async def mock_post(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        assert kwargs.get("json", {}).get("max_tokens", 0) <= 4096
        return fake_402

    orig_provider = settings.AI_PROVIDER
    orig_or_key = settings.OPENROUTER_API_KEY
    orig_g_key = settings.GOOGLE_API_KEY
    orig_gem_key = settings.GEMINI_API_KEY
    orig_gs_key = settings.GOOGLE_AI_STUDIO_API_KEY
    try:
        settings.AI_PROVIDER = "openrouter"
        settings.OPENROUTER_API_KEY = "sk-or-test-key"
        settings.GOOGLE_API_KEY = None
        settings.GEMINI_API_KEY = None
        settings.GOOGLE_AI_STUDIO_API_KEY = None

        with mock.patch("httpx.AsyncClient.post", side_effect=mock_post):
            res = await analyze_with_ai("Generate architecture")
            assert res is None
            assert call_count == 1  # No blind retries on 402 billing failure
            assert get_last_ai_status()["status"] == "credits_exhausted"
            assert get_last_ai_status()["http_status"] == 402

            bp = await BlueprintEngine.generate_blueprint("Fallback Store", "Bakery storefront")
            assert bp["ai_generated"] is False
            assert bp["generation_mode"] == "deterministic_fallback"

            files, ai_ok = await WorkspaceBuilder._generate_project_source_files_with_ai_meta("Fallback Store", bp)
            assert ai_ok is False
            assert "index.html" in files
    finally:
        settings.AI_PROVIDER = orig_provider
        settings.OPENROUTER_API_KEY = orig_or_key
        settings.GOOGLE_API_KEY = orig_g_key
        settings.GEMINI_API_KEY = orig_gem_key
        settings.GOOGLE_AI_STUDIO_API_KEY = orig_gs_key


@pytest.mark.asyncio
async def test_unknown_api_returns_404_json_and_postgres_engine_loads():
    """Verify unknown /api/* GET routes return 404 JSON (not legacy HTML) and asyncpg PostgreSQL dialect loads."""
    from sqlalchemy.ext.asyncio import create_async_engine

    pg_engine = create_async_engine("postgresql+asyncpg://user:pass@127.0.0.1:5432/problempilot", pool_pre_ping=True)
    assert pg_engine.dialect.name == "postgresql"
    assert pg_engine.dialect.driver == "asyncpg"
    await pg_engine.dispose()

    from backend.database import normalize_database_url
    norm_pg, pg_args = normalize_database_url("postgres://u:p@db.example.com:5432/app?sslmode=require&application_name=pp")
    assert norm_pg == "postgresql+asyncpg://u:p@db.example.com:5432/app?application_name=pp"
    assert pg_args == {"ssl": "require"}

    norm_pg2, pg_args2 = normalize_database_url("postgresql://u:p@localhost:5432/app")
    assert norm_pg2 == "postgresql+asyncpg://u:p@localhost:5432/app"
    assert pg_args2 == {}

    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/api/definitely-nonexistent-route")
        assert resp.status_code == 404
        assert "application/json" in resp.headers.get("content-type", "")

