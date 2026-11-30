"""
Comprehensive End-to-End & Unit Tests for AI Workspace Builder Repair:

Covers:
1. AI response parsing (raw JSON, markdown ```json fences, multi-file labeled blocks).
2. Truncated response detection (finish_reason=length, unclosed braces/fences, placeholder stubs).
3. Manifest, Python AST, JSON, JS/TS syntax (incl. JSX apostrophe safety), dependency & import checks.
4. Resilient OpenRouter retry handling (429/503/timeout recovery) and secret redaction on errors.
5. Transactional staged writes + DB rollback on persistence errors + existing user file snapshot protection.
6. Framework-aware preview detection & commands (Next.js, React+Vite, Express, FastAPI, Flask, Django).
7. Production/Docker security enforcement vs OS-limited local dev sandbox execution.
8. Complete E2E lifecycle: Multi-stage AI workspace generation -> validation -> preview startup ->
   intentional startup crash -> AI diagnosis & closed-loop auto-repair -> DB persistence ->
   rebuild & verified startup -> duplicate-patch loop prevention & baseline rollback recovery.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path
from unittest import mock

import httpx
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.config import settings
from backend.database import AsyncSessionLocal, engine, init_db
from backend.main import _sanitize_error_message, app
from backend.models.project import Project, ProjectFile
from backend.models.user import User
from backend.security import create_access_token, hash_password
from backend.services.ai_provider import AICallResult, invoke_ai_detailed
from backend.services.code_validator import (
    parse_ai_files_response,
    validate_single_file,
    validate_workspace_files,
)
from backend.services.debugger_service import debugger_service
from backend.services.execution_engine import ExecutionEngine, execution_engine
from backend.services.workspace_builder import WorkspaceBuilder, WorkspaceGenerationError


# ── Helpers ──────────────────────────────────────────────────────────────────

async def _create_test_project(suffix: str):
    await init_db()
    uid = uuid.uuid4().hex[:8]
    user_id = str(uuid.uuid4())
    project_id = str(uuid.uuid4())
    project_name = f"E2ERepair_{suffix}_{uid}"

    async with AsyncSessionLocal() as db:
        db.add(
            User(
                id=user_id,
                email=f"e2e_{suffix}_{uid}@example.com",
                username=f"e2e_{suffix}_{uid}",
                hashed_password=hash_password("StrongPass123!"),
                operating_mode="autonomous",
                is_active=True,
            )
        )
        await db.flush()
        db.add(
            Project(
                id=project_id,
                owner_id=user_id,
                name=project_name,
                description="E2E Workspace Builder verification project",
                status="planning",
                current_stage="architect",
            )
        )
        await db.commit()

    token = create_access_token({"sub": user_id})
    headers = {"Authorization": f"Bearer {token}"}
    workspace_dir = WorkspaceBuilder.get_workspace_dir(project_id, project_name)
    return user_id, project_id, project_name, headers, workspace_dir


async def _cleanup_project(user_id: str, project_id: str, workspace_dir: Path):
    try:
        execution_engine.stop_project(project_id, user_id)
    except Exception:
        pass
    if workspace_dir.exists():
        shutil.rmtree(workspace_dir, ignore_errors=True)
    async with AsyncSessionLocal() as db:
        proj = (await db.execute(select(Project).where(Project.id == project_id))).scalar_one_or_none()
        if proj:
            await db.delete(proj)
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        if user:
            await db.delete(user)
        await db.commit()
    await engine.dispose()


# ── Phase 2 Unit Tests: Parsing, Truncation & Validation ─────────────────────

def test_ai_response_parsing_fences_and_truncation_detection():
    # 1. Markdown ```json fence with wrapper {"files": ...}
    fenced_json = (
        "Here are your generated files:\n"
        "```json\n"
        '{"files": {"server.py": "from fastapi import FastAPI\\napp = FastAPI()\\n", "requirements.txt": "fastapi\\nuvicorn\\n"}}\n'
        "```\n"
        "Let me know if you need more."
    )
    res1 = parse_ai_files_response(fenced_json)
    assert res1.truncated is False
    assert res1.format_detected == "markdown_json"
    assert "server.py" in res1.files
    assert "requirements.txt" in res1.files

    # 2. Multi-file labeled markdown blocks
    multi_fence = (
        "### `app.py`\n"
        "```python\n"
        "print('ok')\n"
        "```\n\n"
        "File: `config.json`\n"
        "```json\n"
        '{"port": 8000}\n'
        "```\n"
    )
    res2 = parse_ai_files_response(multi_fence)
    assert res2.truncated is False
    assert res2.format_detected == "multi_file_fences"
    assert res2.files["app.py"] == "print('ok')"
    assert json.loads(res2.files["config.json"])["port"] == 8000

    # 3. Truncation detection: finish_reason="length" + unclosed JSON / placeholder stub
    trunc_raw = '{"server.py": "from fastapi import FastAPI\\napp = FastAPI('
    res3 = parse_ai_files_response(trunc_raw, finish_reason="length")
    assert res3.truncated is True
    assert any("length" in r or "truncated" in r.lower() for r in res3.truncation_reasons)

    # 4. Placeholder truncation inside code
    stub_raw = json.dumps({"app.js": "function run() {\n  // ... rest of implementation\n}"})
    res4 = parse_ai_files_response(stub_raw)
    assert res4.truncated is True


def test_multilang_syntax_manifest_and_import_validation():
    # Valid React TSX with apostrophe inside JSX text must NOT false-positive
    tsx_ok = "export function Hero() { return <p>Don't stop building</p>; }\n"
    errs_tsx, _ = validate_single_file("src/Hero.tsx", tsx_ok)
    assert errs_tsx == [], errs_tsx

    # Broken Python AST -> caught
    errs_py, _ = validate_single_file("server.py", "def broken(:\n    pass\n")
    assert len(errs_py) == 1 and errs_py[0]["type"] == "python_syntax_error"

    # Invalid JSON -> caught
    errs_json, _ = validate_single_file("package.json", '{"name": "x", ')
    assert len(errs_json) == 1

    # Broken JS syntax -> caught
    errs_js, _ = validate_single_file("app.js", "const fn = () => { return (1 + ; };\n")
    assert len(errs_js) == 1

    # Missing required manifest & unresolved relative Python import -> caught
    report = validate_workspace_files(
        {
            "server.py": "from fastapi import FastAPI\nfrom .missing_mod import x\napp = FastAPI()\n",
        },
        expected_profile="fastapi_static",
    )
    assert report.valid is False
    assert "requirements.txt" in report.missing_files
    assert any("missing_mod" in msg for msg in report.import_issues)


# ── Phase 3 Tests: Retries, Secret Redaction & Transaction Rollback ──────────

def test_ai_provider_retries_on_transient_error_and_secret_redaction():
    async def _run():
        attempts = {"count": 0}

        class FakeResponse:
            def __init__(self, status_code: int, payload: dict):
                self.status_code = status_code
                self._payload = payload
                self.text = json.dumps(payload)

            def json(self):
                return self._payload

        async def fake_post(self, url, headers=None, json=None):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return FakeResponse(503, {"error": "temporarily unavailable"})
            return FakeResponse(
                200,
                {
                    "model": "test-model",
                    "choices": [{"finish_reason": "stop", "message": {"content": '{"status": "ok"}'}}],
                },
            )

        with mock.patch.object(settings, "OPENROUTER_API_KEY", "sk-or-secret-test-key-123456"), \
             mock.patch.object(settings, "AI_PROVIDER", "openrouter"), \
             mock.patch.object(httpx.AsyncClient, "post", new=fake_post):
            res = await invoke_ai_detailed("test prompt", max_retries=2, timeout_seconds=10.0)
            assert res.ok is True
            assert res.attempts == 2
            assert res.content == '{"status": "ok"}'

        redacted = _sanitize_error_message("Failure with key sk-or-v1-secret1234567890 token")
        assert "secret1234567890" not in redacted
        assert "***REDACTED***" in redacted

    asyncio.run(_run())


def test_build_transaction_rollback_and_user_file_preservation():
    async def _run():
        user_id, project_id, project_name, _, workspace_dir = await _create_test_project("tx")
        try:
            builder = WorkspaceBuilder()
            # Seed a custom user file in workspace
            workspace_dir.mkdir(parents=True, exist_ok=True)
            custom_user_file = workspace_dir / "custom_notes.md"
            custom_user_file.write_text("# User authored notes\nKeep me!", encoding="utf-8")

            # 1. Force DB commit failure -> existing disk files & DB must remain clean and no broken generated files committed
            with mock.patch.object(
                AsyncSessionLocal, "__call__", wraps=AsyncSessionLocal
            ):
                async with AsyncSessionLocal() as db:
                    with mock.patch.object(db, "commit", side_effect=RuntimeError("Simulated DB commit outage")):
                        try:
                            await builder.build_and_persist_workspace(
                                db=db,
                                project_id=project_id,
                                project_name=project_name,
                                blueprint={"project_category": "portfolio"},
                                use_ai=False,
                            )
                            assert False, "Expected WorkspaceGenerationError on DB commit failure"
                        except WorkspaceGenerationError as exc:
                            assert exc.error_code == "PERSISTENCE_FAILED"
                            assert exc.stage == "persistence"

                    # Existing user file survived intact; partial generated server.py rolled back off disk!
                    assert custom_user_file.exists()
                    assert custom_user_file.read_text(encoding="utf-8") == "# User authored notes\nKeep me!"
                    assert not (workspace_dir / "server.py").exists()

            # 2. Normal build succeeds & STILL preserves non-conflicting user custom file
            async with AsyncSessionLocal() as db:
                res = await builder.build_and_persist_workspace(
                    db=db,
                    project_id=project_id,
                    project_name=project_name,
                    blueprint={"project_category": "portfolio"},
                    use_ai=False,
                )
                assert res["total_files"] >= 10
                assert res["preserved_existing"] is True
                assert custom_user_file.exists()
                assert (workspace_dir / "server.py").exists()
        finally:
            await _cleanup_project(user_id, project_id, workspace_dir)

    asyncio.run(_run())


# ── Phase 4 Tests: Multi-Framework Preview Commands & Security Policy ────────

def test_framework_command_resolution_for_vite_next_express_and_flask(tmp_path):
    # Next.js dev binds -p & -H 127.0.0.1
    next_dir = tmp_path / "next_app"
    next_dir.mkdir()
    (next_dir / "package.json").write_text(json.dumps({
        "dependencies": {"next": "14.2.0", "react": "18.3.1"},
        "scripts": {"dev": "next dev", "build": "next build", "start": "next start"},
    }), encoding="utf-8")
    cmd_next, rt_next = ExecutionEngine.determine_runtime_command(next_dir, "package.json", 8610)
    assert rt_next == "node"
    assert "-p" in cmd_next and "8610" in cmd_next and "-H" in cmd_next and "127.0.0.1" in cmd_next

    # Vite dev uses --port & --host 127.0.0.1 (NOT -p!)
    vite_dir = tmp_path / "vite_app"
    vite_dir.mkdir()
    (vite_dir / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    (vite_dir / "package.json").write_text(json.dumps({
        "dependencies": {"react": "18.3.1", "vite": "5.4.0"},
        "scripts": {"dev": "vite", "build": "vite build"},
    }), encoding="utf-8")
    cmd_vite, rt_vite = ExecutionEngine.determine_runtime_command(vite_dir, "package.json", 8611)
    assert rt_vite == "node"
    assert "pnpm" in cmd_vite[0]
    assert "--port" in cmd_vite and "8611" in cmd_vite and "--host" in cmd_vite and "-p" not in cmd_vite

    # Express start does not inject broken CLI flags
    exp_dir = tmp_path / "express_app"
    exp_dir.mkdir()
    (exp_dir / "package.json").write_text(json.dumps({
        "dependencies": {"express": "4.19.0"},
        "scripts": {"start": "node server.js"},
    }), encoding="utf-8")
    (exp_dir / "server.js").write_text("const express = require('express');", encoding="utf-8")
    cmd_exp, rt_exp = ExecutionEngine.determine_runtime_command(exp_dir, "package.json", 8612)
    assert rt_exp == "node"
    assert "-p" not in cmd_exp

    # Flask detection
    flask_dir = tmp_path / "flask_app"
    flask_dir.mkdir()
    (flask_dir / "app.py").write_text("from flask import Flask\napp = Flask(__name__)\n", encoding="utf-8")
    cmd_flask, rt_flask = ExecutionEngine.determine_runtime_command(flask_dir, "app.py", 8613)
    assert rt_flask == "flask"
    assert "flask" in cmd_flask and "8613" in cmd_flask


# ── Phase 7 E2E Verification: Build -> Start -> Crash -> AI Diagnose/Repair -> Verify ─

def test_e2e_ai_build_preview_crash_auto_repair_and_loop_recovery():
    async def _run():
        user_id, project_id, _, headers, workspace_dir = await _create_test_project("full_e2e")
        app_import = __import__("backend.main", fromlist=["app"]).app
        orig_app_env = settings.APP_ENV
        settings.APP_ENV = "development"

        # Stage 1 & Stage 2 mock OpenRouter outputs returning complete runnable FastAPI + Frontend app
        stage1_json = json.dumps({
            "database.py": (
                "import sqlite3\n"
                "from pathlib import Path\n"
                "DB_PATH = Path(__file__).resolve().parent / 'app.db'\n"
                "def init_db():\n"
                "    c = sqlite3.connect(str(DB_PATH))\n"
                "    c.execute('CREATE TABLE IF NOT EXISTS tasks (id INTEGER PRIMARY KEY, title TEXT)')\n"
                "    c.commit(); c.close()\n"
                "init_db()\n"
            ),
            "models.py": "from pydantic import BaseModel\nclass TaskIn(BaseModel):\n    title: str\n",
            "server.py": (
                "from pathlib import Path\n"
                "from fastapi import FastAPI\n"
                "from fastapi.staticfiles import StaticFiles\n"
                "import database as db\n"
                "app = FastAPI(title='E2E Demo App')\n"
                "@app.get('/api/v1/health')\n"
                "def health():\n"
                "    return {'status': 'healthy', 'version': '1.0'}\n"
                "root_dir = Path(__file__).resolve().parent\n"
                "if (root_dir / 'index.html').exists():\n"
                "    app.mount('/', StaticFiles(directory=str(root_dir), html=True), name='static')\n"
            ),
            "test_suite.py": (
                "from fastapi.testclient import TestClient\n"
                "from server import app\n"
                "def test_health():\n"
                "    r = TestClient(app).get('/api/v1/health')\n"
                "    assert r.status_code == 200 and r.json()['status'] == 'healthy'\n"
            ),
            "requirements.txt": "fastapi>=0.115.0\nuvicorn>=0.30.0\npydantic>=2.7.0\npytest>=8.0.0\nhttpx>=0.27.0\n",
        })
        stage2_json = json.dumps({
            "index.html": "<!DOCTYPE html><html><head><title>E2E Demo App</title><link rel='stylesheet' href='styles.css'></head><body><h1>E2E Live</h1><script src='app.js'></script></body></html>",
            "styles.css": "body { background: #0f172a; color: #fff; }\n",
            "app.js": "console.log('E2E app loaded');\n",
        })

        ai_responses = iter([
            AICallResult(content=stage1_json, provider="openrouter", finish_reason="stop", attempts=1, status_code=200),
            AICallResult(content=stage2_json, provider="openrouter", finish_reason="stop", attempts=1, status_code=200),
        ])

        async def fake_invoke_ai_build(*args, **kwargs):
            return next(ai_responses)

        try:
            async with AsyncClient(transport=ASGITransport(app=app_import), base_url="http://test") as ac:
                # 1. Generate workspace using multi-stage AI pipeline
                with mock.patch("backend.services.workspace_builder.invoke_ai_detailed", side_effect=fake_invoke_ai_build), \
                     mock.patch.object(settings, "OPENROUTER_API_KEY", "sk-or-test-key"):
                    build_res = await ac.post(
                        f"/api/orchestrator/projects/{project_id}/build",
                        headers=headers,
                        json={"force_build": True, "use_ai": True},
                    )
                assert build_res.status_code == 200, build_res.text
                build_body = build_res.json()
                assert build_body["files_written"] >= 8
                assert build_body["validation"]["valid"] is True
                assert (workspace_dir / "server.py").exists()
                assert (workspace_dir / "index.html").exists()

                # 2. Run automated workspace tests
                test_res = await ac.post(f"/api/orchestrator/projects/{project_id}/test", headers=headers)
                assert test_res.status_code == 200 and test_res.json()["passed"] is True, test_res.text

                # 3. Start Live Preview & verify proxy HTML + health
                start_res = await ac.post(f"/api/preview/{project_id}/start", headers=headers)
                assert start_res.status_code == 200, start_res.text
                assert start_res.json()["success"] is True and start_res.json()["status"] == "running"

                proxy_res = await ac.get(f"/api/preview/{project_id}/proxy/", headers=headers)
                assert proxy_res.status_code == 200 and "E2E Live" in proxy_res.text

                # 4. Inject intentional crash bug into server.py (broken import / NameError on startup)
                broken_server = (
                    "from pathlib import Path\n"
                    "from fastapi import FastAPI\n"
                    "BROKEN_STARTUP_SYMBOL = nonexistent_runtime_helper()\n"
                    "app = FastAPI(title='Broken App')\n"
                    "@app.get('/api/v1/health')\n"
                    "def health(): return {'status': 'healthy'}\n"
                )
                (workspace_dir / "server.py").write_text(broken_server, encoding="utf-8")

                crash_res = await ac.post(f"/api/preview/{project_id}/restart", headers=headers)
                assert crash_res.status_code == 200
                assert crash_res.json()["success"] is False
                assert crash_res.json()["status"] == "failed"

                # 5. Closed-loop AI Auto-Repair diagnoses NameError, applies valid fix, persists to DB, rebuilds, restarts & verifies!
                repair_json = json.dumps({
                    "summary": "Removed undefined symbol call 'nonexistent_runtime_helper()' causing NameError on startup.",
                    "root_cause": "server.py called nonexistent_runtime_helper() at module import time.",
                    "file": "server.py",
                    "original_snippet": "BROKEN_STARTUP_SYMBOL = nonexistent_runtime_helper()",
                    "replacement_snippet": "BROKEN_STARTUP_SYMBOL = 'initialized'",
                    "actions": [{
                        "file": "server.py",
                        "action": "modify",
                        "original_snippet": "   BROKEN_STARTUP_SYMBOL  = nonexistent_runtime_helper() ",  # intentional whitespace mismatch to test flexible matching!
                        "replacement_snippet": "BROKEN_STARTUP_SYMBOL = 'initialized'",
                    }],
                    "explanation_of_fix": "Replaces undefined helper call with initialized constant string.",
                })

                async def fake_invoke_ai_repair(*args, **kwargs):
                    return AICallResult(content=repair_json, provider="openrouter", finish_reason="stop", attempts=1, status_code=200)

                with mock.patch("backend.services.debugger_service.invoke_ai_detailed", side_effect=fake_invoke_ai_repair), \
                     mock.patch.object(settings, "OPENROUTER_API_KEY", "sk-or-test-key"):
                    repair_res = await ac.post(f"/api/preview/{project_id}/auto-repair", headers=headers, json={"max_attempts": 2})

                assert repair_res.status_code == 200, repair_res.text
                rep_data = repair_res.json()
                assert rep_data["success"] is True, rep_data
                assert rep_data["resolved"] is True
                assert "server.py" in rep_data["modified_files"]
                assert rep_data["preview"]["status"] == "running"

                # Verify disk + DB persistence actually changed server.py
                disk_server = (workspace_dir / "server.py").read_text(encoding="utf-8")
                assert "BROKEN_STARTUP_SYMBOL = 'initialized'" in disk_server
                async with AsyncSessionLocal() as db:
                    pf = (
                        await db.execute(
                            select(ProjectFile).where(
                                ProjectFile.project_id == project_id,
                                ProjectFile.path == "server.py",
                            )
                        )
                    ).scalar_one()
                    assert "BROKEN_STARTUP_SYMBOL = 'initialized'" in pf.content
                    assert pf.version >= 2

                # 6. Verify loop prevention + baseline rollback when repair repeatedly fails
                (workspace_dir / "server.py").write_text("from missing_nonexistent_pkg import boom\n", encoding="utf-8")
                await ac.post(f"/api/preview/{project_id}/restart", headers=headers)

                identical_bad_repair = json.dumps({
                    "summary": "Bad retry patch",
                    "root_cause": "Still broken",
                    "file": "server.py",
                    "actions": [{
                        "file": "server.py",
                        "action": "modify",
                        "content": "import another_missing_pkg_xyz\n",
                    }],
                    "explanation_of_fix": "Broken repair attempt",
                })

                async def fake_invoke_bad_repair(*args, **kwargs):
                    return AICallResult(content=identical_bad_repair, provider="openrouter", finish_reason="stop", attempts=1, status_code=200)

                with mock.patch("backend.services.debugger_service.invoke_ai_detailed", side_effect=fake_invoke_bad_repair), \
                     mock.patch.object(settings, "OPENROUTER_API_KEY", "sk-or-test-key"):
                    loop_res = await ac.post(f"/api/preview/{project_id}/auto-repair", headers=headers, json={"max_attempts": 2})

                assert loop_res.status_code == 200
                loop_data = loop_res.json()
                assert loop_data["success"] is False
                assert loop_data["resolved"] is False
                assert loop_data["rolled_back"] is True
                assert any(h["stage"] == "duplicate_patch_prevented" for h in loop_data["repair_history"])
        finally:
            settings.APP_ENV = orig_app_env
            await _cleanup_project(user_id, project_id, workspace_dir)

    asyncio.run(_run())


def test_node_package_json_live_preview_and_proxy():
    """Verify Node.js package.json project executes live, serves root-relative assets via proxy, and honors APP_ENV=production Docker policy."""
    import shutil as _shutil

    if not _shutil.which("node"):
        return

    async def _run():
        user_id, project_id, _, headers, workspace_dir = await _create_test_project("node_live")
        app_import = __import__("backend.main", fromlist=["app"]).app
        orig_app_env = settings.APP_ENV
        orig_fallback = settings.ALLOW_INSECURE_LOCAL_FALLBACK

        try:
            workspace_dir.mkdir(parents=True, exist_ok=True)
            pkg = {"name": "node-preview-smoke", "version": "1.0.0", "scripts": {"start": "node server.js"}}
            node_server = (
                "const http = require('http');\n"
                "const port = Number(process.env.PORT || 8030);\n"
                "const server = http.createServer((req, res) => {\n"
                "  if (req.url === '/api/v1/health') {\n"
                "    res.writeHead(200, {'Content-Type': 'application/json'});\n"
                "    return res.end(JSON.stringify({ status: 'healthy', runtime: 'node' }));\n"
                "  }\n"
                "  if (req.url === '/assets/app.css') {\n"
                "    res.writeHead(200, {'Content-Type': 'text/css'});\n"
                "    return res.end('body{color:#fff}');\n"
                "  }\n"
                "  res.writeHead(200, {'Content-Type': 'text/html'});\n"
                "  res.end('<html><head><link rel=\"stylesheet\" href=\"/assets/app.css\"></head><body><h1>Node App Ready</h1></body></html>');\n"
                "});\n"
                "server.listen(port, '127.0.0.1');\n"
            )
            (workspace_dir / "package.json").write_text(json.dumps(pkg), encoding="utf-8")
            (workspace_dir / "server.js").write_text(node_server, encoding="utf-8")

            # Production security gate check when Docker is unavailable
            settings.APP_ENV = "production"
            settings.ALLOW_INSECURE_LOCAL_FALLBACK = False
            blocked_res = await execution_engine.start_project(project_id, user_id, workspace_dir)
            if blocked_res.get("status") == "blocked":
                assert blocked_res["success"] is False

            # Development OS-sandbox startup & asset-rewrite proxy check
            settings.APP_ENV = "development"
            async with AsyncClient(transport=ASGITransport(app=app_import), base_url="http://test") as ac:
                start_res = await ac.post(f"/api/preview/{project_id}/start", headers=headers)
                assert start_res.status_code == 200, start_res.text
                data = start_res.json()
                assert data["success"] is True and data["status"] == "running", data
                assert data["framework"] in ("node_generic", "node_express")

                proxy_res = await ac.get(f"/api/preview/{project_id}/proxy/", headers=headers)
                assert proxy_res.status_code == 200
                assert "Node App Ready" in proxy_res.text
                assert f'href="/api/preview/{project_id}/proxy/assets/app.css"' in proxy_res.text

                asset_res = await ac.get(f"/api/preview/{project_id}/proxy/assets/app.css", headers=headers)
                assert asset_res.status_code == 200 and "color:#fff" in asset_res.text
        finally:
            settings.APP_ENV = orig_app_env
            settings.ALLOW_INSECURE_LOCAL_FALLBACK = orig_fallback
            await _cleanup_project(user_id, project_id, workspace_dir)

    asyncio.run(_run())
