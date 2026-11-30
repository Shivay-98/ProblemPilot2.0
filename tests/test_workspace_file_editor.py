"""
Integration tests for the Workspace File Editor API and nested snapshot rollback.

Covers:
1. Listing workspace files and hydrating empty disk workspaces from ProjectFile DB rows.
2. Direct create / upsert / replace saves with syntax validation and path restrictions.
3. Multi-file upload/replace, atomic syntax preflight, binary rejection, and conflict handling.
4. File rename/move across nested directories and deletion syncing both disk and DB.
5. Nested subdirectory snapshot creation and rollback restoration.
6. Cross-user tenant isolation (404 for non-owners).
"""
import asyncio
import shutil
import uuid
from pathlib import Path

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from backend.database import AsyncSessionLocal, engine, init_db
from backend.models.project import Project, ProjectFile
from backend.models.user import User
from backend.security import create_access_token, hash_password
from backend.services.workspace_builder import WorkspaceBuilder


def _import_app():
    from backend.main import app
    return app


async def _create_user_and_project(suffix: str, files: list[tuple[str, str]] | None = None):
    await init_db()
    uid = uuid.uuid4().hex[:8]
    user_id = str(uuid.uuid4())
    project_id = str(uuid.uuid4())
    project_name = f"EditorTest_{suffix}_{uid}"

    async with AsyncSessionLocal() as db:
        user = User(
            id=user_id,
            email=f"editor_{suffix}_{uid}@example.com",
            username=f"editor_{suffix}_{uid}",
            hashed_password=hash_password("StrongPass123!"),
            full_name="Editor Tester",
            is_active=True,
        )
        db.add(user)
        await db.flush()

        project = Project(
            id=project_id,
            owner_id=user_id,
            name=project_name,
            description="Workspace editor test project",
            status="built",
            current_stage="build",
        )
        db.add(project)
        await db.flush()

        for path, content in (files or []):
            db.add(
                ProjectFile(
                    project_id=project_id,
                    path=path,
                    content=content,
                    language="python" if path.endswith(".py") else "text",
                    description="Seeded test file",
                    version=1,
                )
            )
        await db.commit()

    token = create_access_token({"sub": user_id})
    headers = {"Authorization": f"Bearer {token}"}
    workspace_dir = WorkspaceBuilder.get_workspace_dir(project_id, project_name)
    return user_id, project_id, project_name, headers, workspace_dir


async def _cleanup(user_ids: list[str], project_ids: list[str], workspace_dirs: list[Path]):
    for ws in workspace_dirs:
        if ws.exists():
            shutil.rmtree(ws, ignore_errors=True)
    async with AsyncSessionLocal() as db:
        for pid in project_ids:
            proj_res = await db.execute(select(Project).where(Project.id == pid))
            proj = proj_res.scalar_one_or_none()
            if proj:
                await db.delete(proj)
        for uid in user_ids:
            user_res = await db.execute(select(User).where(User.id == uid))
            u = user_res.scalar_one_or_none()
            if u:
                await db.delete(u)
        await db.commit()
    await engine.dispose()


def test_list_and_hydrate_workspace_plus_tenant_isolation():
    async def _run():
        app = _import_app()
        user_id, project_id, _, headers, workspace_dir = await _create_user_and_project(
            "hydrate",
            files=[
                ("src/main.py", "def run():\n    return 'ok'\n"),
                ("README.md", "# Demo Project\n"),
            ],
        )
        other_uid, _, _, other_headers, other_ws = await _create_user_and_project("other")
        try:
            # Ensure workspace disk starts empty so GET exercises DB hydration
            if workspace_dir.exists():
                shutil.rmtree(workspace_dir, ignore_errors=True)

            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                res = await client.get(f"/api/editor/projects/{project_id}/files", headers=headers)
                assert res.status_code == 200, res.text
                body = res.json()
                assert body["project_id"] == project_id
                assert body["total"] == 2
                by_path = {f["path"]: f for f in body["files"]}
                assert "src/main.py" in by_path
                assert by_path["src/main.py"]["language"] == "python"
                assert by_path["src/main.py"]["name"] == "main.py"
                assert (workspace_dir / "src" / "main.py").read_text(encoding="utf-8") == "def run():\n    return 'ok'\n"
                assert (workspace_dir / "README.md").exists()

                # Other user cannot list, save, rename, or delete this project's files
                denied = await client.get(f"/api/editor/projects/{project_id}/files", headers=other_headers)
                assert denied.status_code == 404
                denied_put = await client.put(
                    f"/api/editor/projects/{project_id}/files",
                    headers=other_headers,
                    json={"path": "hack.py", "content": "x = 1\n", "mode": "upsert"},
                )
                assert denied_put.status_code == 404
        finally:
            await _cleanup([user_id, other_uid], [project_id], [workspace_dir, other_ws])

    asyncio.run(_run())


def test_put_create_replace_upsert_and_validation_guards():
    async def _run():
        app = _import_app()
        user_id, project_id, _, headers, workspace_dir = await _create_user_and_project(
            "put",
            files=[("src/app.py", "VERSION = 1\n")],
        )
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # 1. Create a new nested file
                res = await client.put(
                    f"/api/editor/projects/{project_id}/files",
                    headers=headers,
                    json={
                        "path": "src/utils/math_helpers.py",
                        "content": "def add(a: int, b: int) -> int:\n    return a + b\n",
                        "mode": "create",
                        "description": "Add helper module",
                    },
                )
                assert res.status_code == 200, res.text
                data = res.json()
                assert data["success"] is True
                assert data["action"] == "created"
                assert data["file"]["path"] == "src/utils/math_helpers.py"
                assert data["file"]["version"] == 1
                assert (workspace_dir / "src" / "utils" / "math_helpers.py").exists()

                # 2. Duplicate create returns 409
                dup = await client.put(
                    f"/api/editor/projects/{project_id}/files",
                    headers=headers,
                    json={"path": "src/utils/math_helpers.py", "content": "x = 2\n", "mode": "create"},
                )
                assert dup.status_code == 409

                # 3. Replace existing file updates content + bumps version
                rep = await client.put(
                    f"/api/editor/projects/{project_id}/files",
                    headers=headers,
                    json={
                        "path": "src/utils/math_helpers.py",
                        "content": "def add(a: int, b: int) -> int:\n    return a + b + 0\n",
                        "mode": "replace",
                    },
                )
                assert rep.status_code == 200, rep.text
                rep_data = rep.json()
                assert rep_data["action"] == "updated"
                assert rep_data["file"]["version"] == 2

                # 4. Replace missing file returns 404
                missing_rep = await client.put(
                    f"/api/editor/projects/{project_id}/files",
                    headers=headers,
                    json={"path": "src/missing.py", "content": "x = 1\n", "mode": "replace"},
                )
                assert missing_rep.status_code == 404

                # 5. Python syntax error returns 422 and preserves existing disk/DB file
                bad_py = await client.put(
                    f"/api/editor/projects/{project_id}/files",
                    headers=headers,
                    json={
                        "path": "src/utils/math_helpers.py",
                        "content": "def broken(:\n    pass\n",
                        "mode": "upsert",
                    },
                )
                assert bad_py.status_code == 422
                assert "a + b + 0" in (workspace_dir / "src" / "utils" / "math_helpers.py").read_text(encoding="utf-8")

                # 6. Invalid JSON returns 422
                bad_json = await client.put(
                    f"/api/editor/projects/{project_id}/files",
                    headers=headers,
                    json={"path": "config.json", "content": "{invalid_json", "mode": "upsert"},
                )
                assert bad_json.status_code == 422

                # 7. Path traversal & restricted paths return 400/403
                for restricted in ("../secret.py", ".env", ".env.production", ".git/config", ".history/v1/a.py", "cert.pem"):
                    blocked = await client.put(
                        f"/api/editor/projects/{project_id}/files",
                        headers=headers,
                        json={"path": restricted, "content": "SECRET=1", "mode": "upsert"},
                    )
                    assert blocked.status_code in (400, 403), f"Expected blocked for {restricted}, got {blocked.status_code}"

            # Confirm DB version matches 2
            async with AsyncSessionLocal() as db:
                row = (
                    await db.execute(
                        select(ProjectFile).where(
                            ProjectFile.project_id == project_id,
                            ProjectFile.path == "src/utils/math_helpers.py",
                        )
                    )
                ).scalar_one()
                assert row.version == 2
        finally:
            await _cleanup([user_id], [project_id], [workspace_dir])

    asyncio.run(_run())


def test_upload_replace_atomic_preflight_and_binary_rejection():
    async def _run():
        app = _import_app()
        user_id, project_id, _, headers, workspace_dir = await _create_user_and_project(
            "upload",
            files=[("src/components/Button.tsx", "export const Button = () => <button>Old</button>;\n")],
        )
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # 1. Replace Button.tsx + add Card.tsx inside target_dir=src/components
                up1 = await client.post(
                    f"/api/editor/projects/{project_id}/files/upload",
                    headers=headers,
                    data={"target_dir": "src/components", "overwrite": "true"},
                    files=[
                        ("files", ("Button.tsx", b"export const Button = () => <button>New</button>;\n", "text/plain")),
                        ("files", ("Card.tsx", b"export const Card = () => <div />;\n", "text/plain")),
                    ],
                )
                assert up1.status_code == 200, up1.text
                body1 = up1.json()
                assert body1["success"] is True
                assert "src/components/Button.tsx" in body1["files_replaced"]
                assert "src/components/Card.tsx" in body1["files_created"]
                assert body1["total_processed"] == 2
                assert "New" in (workspace_dir / "src" / "components" / "Button.tsx").read_text(encoding="utf-8")
                assert (workspace_dir / "src" / "components" / "Card.tsx").exists()

                # 2. overwrite=false returns 409 on existing file
                up_conflict = await client.post(
                    f"/api/editor/projects/{project_id}/files/upload",
                    headers=headers,
                    data={"target_dir": "src/components", "overwrite": "false"},
                    files=[("files", ("Button.tsx", b"conflict", "text/plain"))],
                )
                assert up_conflict.status_code == 409

                # 3. Binary payload rejected with 400
                up_bin = await client.post(
                    f"/api/editor/projects/{project_id}/files/upload",
                    headers=headers,
                    data={"target_dir": "assets", "overwrite": "true"},
                    files=[("files", ("logo.bin", b"\x89PNG\r\n\x1a\n\x00\x00\x00", "application/octet-stream"))],
                )
                assert up_bin.status_code == 400

                # 4. Atomic preflight: valid first file + broken second .py file -> 422, neither saved
                up_atomic = await client.post(
                    f"/api/editor/projects/{project_id}/files/upload",
                    headers=headers,
                    data={"target_dir": "backend", "overwrite": "true"},
                    files=[
                        ("files", ("good.py", b"GOOD = True\n", "text/plain")),
                        ("files", ("bad.py", b"def oops(:\n", "text/plain")),
                    ],
                )
                assert up_atomic.status_code == 422
                assert not (workspace_dir / "backend" / "good.py").exists()
        finally:
            await _cleanup([user_id], [project_id], [workspace_dir])

    asyncio.run(_run())


def test_rename_delete_and_nested_snapshot_rollback():
    async def _run():
        app = _import_app()
        user_id, project_id, _, headers, workspace_dir = await _create_user_and_project(
            "rename_rollback",
            files=[
                ("src/old_mod.py", "def greet():\n    return 'v1'\n"),
                ("config/settings.json", '{"env": "dev"}\n'),
                ("src/target.py", "TARGET = 'existing'\n"),
            ],
        )
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # Hydrate first
                list_res = await client.get(f"/api/editor/projects/{project_id}/files", headers=headers)
                assert list_res.status_code == 200

                # 1. Rename fails with 409 if destination exists and overwrite=False
                r_conflict = await client.post(
                    f"/api/editor/projects/{project_id}/files/rename",
                    headers=headers,
                    json={"old_path": "src/old_mod.py", "new_path": "src/target.py", "overwrite": False},
                )
                assert r_conflict.status_code == 409

                # 2. Rename to nested folder succeeds
                r_ok = await client.post(
                    f"/api/editor/projects/{project_id}/files/rename",
                    headers=headers,
                    json={"old_path": "src/old_mod.py", "new_path": "pkg/sub/new_mod.py"},
                )
                assert r_ok.status_code == 200, r_ok.text
                assert not (workspace_dir / "src" / "old_mod.py").exists()
                assert (workspace_dir / "pkg" / "sub" / "new_mod.py").exists()

                # 3. Edit nested file with create_snapshot=True (captures v1 before edit)
                edit_res = await client.put(
                    f"/api/editor/projects/{project_id}/files",
                    headers=headers,
                    json={
                        "path": "pkg/sub/new_mod.py",
                        "content": "def greet():\n    return 'v2-edited'\n",
                        "mode": "replace",
                        "create_snapshot": True,
                    },
                )
                assert edit_res.status_code == 200, edit_res.text
                snap_version = edit_res.json()["snapshot_version"]
                assert snap_version is not None
                assert "v2-edited" in (workspace_dir / "pkg" / "sub" / "new_mod.py").read_text(encoding="utf-8")

                # 4. Delete nested config file without crashing, verify gone on disk + DB
                del_res = await client.delete(
                    f"/api/editor/projects/{project_id}/files",
                    headers=headers,
                    params={"path": "config/settings.json", "create_snapshot": "false"},
                )
                assert del_res.status_code == 200, del_res.text
                assert not (workspace_dir / "config" / "settings.json").exists()

                del_again = await client.delete(
                    f"/api/editor/projects/{project_id}/files",
                    headers=headers,
                    params={"path": "config/settings.json"},
                )
                assert del_again.status_code == 404

                # 5. Rollback to snap_version via HTTP endpoint restores BOTH nested file content AND deleted nested config file
                rb_res = await client.post(
                    f"/api/editor/projects/{project_id}/rollback",
                    headers=headers,
                    json={"version": snap_version},
                )
                assert rb_res.status_code == 200, rb_res.text
                rb = rb_res.json()
                assert rb["success"] is True, rb

                assert "return 'v1'" in (workspace_dir / "pkg" / "sub" / "new_mod.py").read_text(encoding="utf-8")
                assert (workspace_dir / "config" / "settings.json").exists()
                assert '"env": "dev"' in (workspace_dir / "config" / "settings.json").read_text(encoding="utf-8")

            async with AsyncSessionLocal() as db:
                db_files = (
                    await db.execute(select(ProjectFile).where(ProjectFile.project_id == project_id))
                ).scalars().all()
                db_map = {f.path: f.content for f in db_files}
                assert "pkg/sub/new_mod.py" in db_map
                assert "return 'v1'" in db_map["pkg/sub/new_mod.py"]
                assert "config/settings.json" in db_map
        finally:
            await _cleanup([user_id], [project_id], [workspace_dir])

    asyncio.run(_run())
