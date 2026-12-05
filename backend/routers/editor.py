"""
ProblemPilot AI — Workspace & Iterative Editor Router
Endpoints for:
- Direct workspace file editing, creation, replacement, upload, rename, and deletion
- Natural-language AI change planning, user approval, safe code modification
- Snapshot history and rollback
"""
import ast
import json
import uuid
import logging
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Optional, List, Dict, Any, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, Form, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from backend.database import get_db
from backend.routers.auth import get_user_from_token
from backend.models.user import User
from backend.models.project import Project, ProjectFile, EditorPlan
from backend.models.audit import AuditLog
from backend.services.workspace_builder import WorkspaceBuilder
from backend.services.iterative_engine import change_planner, code_modification_engine
from backend.services.execution_engine import execution_engine

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/editor", tags=["editor"])

MAX_FILE_SIZE_BYTES = 2 * 1024 * 1024   # 2 MB per editable text file
MAX_UPLOAD_BATCH_BYTES = 10 * 1024 * 1024  # 10 MB per upload batch

LANGUAGE_MAP = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".scss": "css",
    ".json": "json",
    ".md": "markdown",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".sql": "sql",
    ".sh": "shell",
    ".txt": "text",
    ".toml": "toml",
    ".ini": "ini",
    ".cfg": "ini",
    ".xml": "xml",
    ".svg": "xml",
}


# ── Schemas ──────────────────────────────────────────────────────────────────

class PlanChangeRequest(BaseModel):
    instruction: str = Field(..., min_length=2, max_length=2000)
    conversation_history: Optional[List[Dict[str, str]]] = None
    use_ai: bool = True


class ApplyChangeRequest(BaseModel):
    plan_id: str
    approved: bool = True
    plan: Optional[Dict[str, Any]] = None
    custom_adjustments: Optional[str] = None


class RollbackRequest(BaseModel):
    version: Optional[int] = None


class UpsertWorkspaceFileRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=500)
    content: str = Field(default="")
    mode: str = Field(default="upsert", pattern="^(upsert|create|replace)$")
    description: Optional[str] = ""
    create_snapshot: bool = True


class RenameWorkspaceFileRequest(BaseModel):
    old_path: str = Field(..., min_length=1, max_length=500)
    new_path: str = Field(..., min_length=1, max_length=500)
    overwrite: bool = False


# Cache pending plans in-memory for review
_pending_plans: Dict[str, Dict[str, Any]] = {}


# ── Helpers ──────────────────────────────────────────────────────────────────

async def _get_authorized_project(
    project_id: str,
    user: User,
    db: AsyncSession,
) -> Project:
    """Verify project exists and belongs to the authenticated user."""
    stmt = select(Project).where(Project.id == project_id, Project.owner_id == user.id)
    res = await db.execute(stmt)
    project = res.scalar_one_or_none()
    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found or you do not have permission to access it.",
        )
    return project


def _validate_workspace_path(workspace_dir: Path, raw_path: str) -> Tuple[str, Path]:
    """
    Normalize and strictly validate a relative workspace file path.
    Blocks path traversal, absolute paths, internal directories (.git, .history), and secret files.
    """
    cleaned = (raw_path or "").replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip("/")

    if not cleaned:
        raise HTTPException(status_code=400, detail="File path cannot be empty.")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise HTTPException(status_code=400, detail="Absolute file paths are not allowed.")

    posix = PurePosixPath(cleaned)
    parts = posix.parts
    if not parts or ".." in parts or "." in parts:
        raise HTTPException(status_code=400, detail=f"Invalid file path '{raw_path}'.")

    if any(p in code_modification_engine.EXCLUDED_DIRS for p in parts):
        raise HTTPException(status_code=400, detail=f"Access to restricted directory in '{cleaned}' is blocked.")
    if any(p.startswith(".") for p in parts if p != ".gitignore"):
        raise HTTPException(status_code=400, detail=f"Hidden files or folders ('{cleaned}') cannot be modified directly.")

    filename = parts[-1]
    if filename == "app.db" or filename.startswith(".env") or Path(filename).suffix.lower() in code_modification_engine.EXCLUDED_SUFFIXES:
        raise HTTPException(status_code=400, detail=f"Restricted file type '{filename}' cannot be modified.")

    resolved_root = workspace_dir.resolve()
    target = (resolved_root / cleaned).resolve()
    try:
        target.relative_to(resolved_root)
    except ValueError:
        raise HTTPException(status_code=403, detail="Access denied: path resolves outside workspace.")

    return posix.as_posix(), target


def _infer_language(rel_path: str) -> str:
    ext = Path(rel_path).suffix.lower()
    if ext in LANGUAGE_MAP:
        return LANGUAGE_MAP[ext]
    return ext.lstrip(".") or "text"


def _validate_file_syntax(rel_path: str, content: str) -> None:
    """Validate Python and non-empty JSON syntax before writing to disk or database."""
    if len(content.encode("utf-8")) > MAX_FILE_SIZE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File '{rel_path}' exceeds maximum editable size of {MAX_FILE_SIZE_BYTES // (1024 * 1024)} MB.",
        )
    ext = Path(rel_path).suffix.lower()
    if ext == ".py":
        try:
            ast.parse(content, filename=rel_path)
        except SyntaxError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Python syntax error in '{rel_path}' at line {exc.lineno or 1}: {exc.msg}",
            )
    elif ext == ".json" and content.strip():
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid JSON in '{rel_path}' at line {exc.lineno}: {exc.msg}",
            )


async def _upsert_project_file_record(
    db: AsyncSession,
    project_id: str,
    rel_path: str,
    content: str,
    description: Optional[str] = None,
) -> ProjectFile:
    res = await db.execute(
        select(ProjectFile).where(
            ProjectFile.project_id == project_id,
            ProjectFile.path == rel_path,
        )
    )
    record = res.scalar_one_or_none()
    lang = _infer_language(rel_path)
    if record:
        record.content = content
        record.language = lang
        if description is not None and description != "":
            record.description = description
        record.version = (record.version or 1) + 1
        record.updated_at = datetime.now(timezone.utc)
        return record

    record = ProjectFile(
        project_id=project_id,
        path=rel_path,
        content=content,
        language=lang,
        description=description or "",
        version=1,
    )
    db.add(record)
    return record


async def _hydrate_workspace_if_empty(
    db: AsyncSession,
    project_id: str,
    workspace_dir: Path,
) -> None:
    await WorkspaceBuilder.hydrate_workspace_from_db(db, project_id, workspace_dir)


async def _reload_preview_if_running(
    project_id: str,
    user_id: str,
    workspace_dir: Path,
) -> Tuple[bool, str]:
    proc_obj = execution_engine._processes.get(project_id)
    if proc_obj and proc_obj.is_alive():
        try:
            restart_res = await execution_engine.restart_project(project_id, user_id, workspace_dir)
            return bool(restart_res.get("success", False)), restart_res.get("status", "running")
        except Exception as exc:
            logger.warning("Preview reload after editor save failed for %s: %s", project_id, exc)
            return False, "error"
    return False, "not_started"


def _maybe_create_snapshot(workspace_dir: Path, instruction: str) -> Optional[int]:
    if not code_modification_engine.iter_workspace_files(workspace_dir):
        return None
    snap = code_modification_engine.create_snapshot(
        workspace_dir=workspace_dir,
        instruction=instruction,
        plan_id=f"manual-{uuid.uuid4().hex[:12]}",
    )
    return snap.get("version")


# ── Direct Workspace File Editor Endpoints ───────────────────────────────────

@router.get("/projects/{project_id}/files")
async def list_workspace_files(
    project_id: str,
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """List all editable workspace files with content, language, size, and version."""
    project = await _get_authorized_project(project_id, user, db)
    workspace_dir = WorkspaceBuilder.get_workspace_dir(project.id, project.name)
    await _hydrate_workspace_if_empty(db, project.id, workspace_dir)

    db_res = await db.execute(select(ProjectFile).where(ProjectFile.project_id == project.id))
    db_map = {pf.path: pf for pf in db_res.scalars().all()}

    files = []
    for disk_path in code_modification_engine.iter_workspace_files(workspace_dir):
        rel = disk_path.relative_to(workspace_dir).as_posix()
        content = disk_path.read_text(encoding="utf-8", errors="replace")
        pf = db_map.get(rel)
        files.append({
            "id": pf.id if pf else f"disk-{rel}",
            "path": rel,
            "name": disk_path.name,
            "language": (pf.language if pf and pf.language else _infer_language(rel)),
            "description": pf.description if pf else "",
            "version": pf.version if pf else 1,
            "size_bytes": len(content.encode("utf-8")),
            "content": content,
        })

    return {
        "project_id": project.id,
        "total": len(files),
        "files": files,
    }


@router.put("/projects/{project_id}/files")
async def save_or_create_workspace_file(
    project_id: str,
    body: UpsertWorkspaceFileRequest,
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """
    Create, edit, or replace a file inside the project workspace.
    Validates path safety & syntax, creates a rollback snapshot, syncs DB ProjectFile,
    and reloads any active live preview.
    """
    project = await _get_authorized_project(project_id, user, db)
    workspace_dir = WorkspaceBuilder.get_workspace_dir(project.id, project.name)
    await _hydrate_workspace_if_empty(db, project.id, workspace_dir)

    rel_path, target = _validate_workspace_path(workspace_dir, body.path)
    exists = target.exists() and target.is_file()

    if body.mode == "create" and exists:
        raise HTTPException(
            status_code=409,
            detail=f"File '{rel_path}' already exists. Open it in the editor or use replace mode to overwrite.",
        )
    if body.mode == "replace" and not exists:
        raise HTTPException(
            status_code=404,
            detail=f"Cannot replace '{rel_path}': file does not exist in workspace.",
        )

    _validate_file_syntax(rel_path, body.content)

    action_label = "updated" if exists else "created"
    snapshot_version = (
        _maybe_create_snapshot(workspace_dir, f"Manual {action_label}: {rel_path}")
        if body.create_snapshot
        else None
    )

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body.content, encoding="utf-8")

    pf = await _upsert_project_file_record(
        db=db,
        project_id=project.id,
        rel_path=rel_path,
        content=body.content,
        description=body.description,
    )
    project.updated_at = datetime.now(timezone.utc)
    if project.current_stage in ("discover", "architect"):
        project.current_stage = "build"

    db.add(AuditLog(
        user_id=user.id,
        project_id=project.id,
        action=f"workspace_file_{action_label}",
        category="editor",
        description=f"Manually {action_label} workspace file '{rel_path}' (v{pf.version})",
        details={"path": rel_path, "version": pf.version, "mode": body.mode},
    ))
    await db.commit()
    await db.refresh(pf)

    preview_reloaded, preview_status = await _reload_preview_if_running(project.id, user.id, workspace_dir)

    return {
        "success": True,
        "action": action_label,
        "snapshot_version": snapshot_version,
        "preview_reloaded": preview_reloaded,
        "preview_status": preview_status,
        "file": {
            "id": pf.id,
            "path": rel_path,
            "name": target.name,
            "language": pf.language,
            "description": pf.description,
            "version": pf.version,
            "size_bytes": len(body.content.encode("utf-8")),
            "content": body.content,
        },
        "message": f"File '{rel_path}' {action_label} successfully (v{pf.version}).",
    }


@router.post("/projects/{project_id}/files/upload")
async def upload_or_replace_workspace_files(
    project_id: str,
    files: List[UploadFile] = File(...),
    target_dir: str = Form(default=""),
    overwrite: bool = Form(default=True),
    paths_json: Optional[str] = Form(default=None),
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """
    Upload one or more local files into the project workspace to add new files
    or replace existing files atomically.
    """
    if not files:
        raise HTTPException(status_code=400, detail="At least one file must be provided.")

    project = await _get_authorized_project(project_id, user, db)
    workspace_dir = WorkspaceBuilder.get_workspace_dir(project.id, project.name)
    await _hydrate_workspace_if_empty(db, project.id, workspace_dir)

    custom_paths: List[str] = []
    if paths_json:
        try:
            parsed = json.loads(paths_json)
            if isinstance(parsed, list):
                custom_paths = [str(p) for p in parsed]
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="paths_json must be a valid JSON array of file paths.")

    clean_dir = (target_dir or "").replace("\\", "/").strip().strip("/")
    staged: List[Tuple[str, Path, str, bool]] = []
    total_bytes = 0

    for idx, upload in enumerate(files):
        raw_rel = custom_paths[idx] if idx < len(custom_paths) and custom_paths[idx].strip() else (upload.filename or "")
        if clean_dir and "/" not in raw_rel.replace("\\", "/"):
            raw_rel = f"{clean_dir}/{raw_rel}"

        rel_path, target = _validate_workspace_path(workspace_dir, raw_rel)
        raw_bytes = await upload.read()
        total_bytes += len(raw_bytes)
        if len(raw_bytes) > MAX_FILE_SIZE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded file '{rel_path}' exceeds {MAX_FILE_SIZE_BYTES // (1024 * 1024)} MB limit.",
            )
        if total_bytes > MAX_UPLOAD_BATCH_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Total upload batch exceeds {MAX_UPLOAD_BATCH_BYTES // (1024 * 1024)} MB limit.",
            )
        if b"\x00" in raw_bytes:
            raise HTTPException(
                status_code=400,
                detail=f"File '{rel_path}' appears to be binary; only UTF-8 text source files are supported.",
            )
        try:
            content = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(
                status_code=400,
                detail=f"File '{rel_path}' is not valid UTF-8 text.",
            )

        _validate_file_syntax(rel_path, content)
        exists = target.exists() and target.is_file()
        if exists and not overwrite:
            raise HTTPException(
                status_code=409,
                detail=f"File '{rel_path}' already exists and overwrite=false.",
            )
        staged.append((rel_path, target, content, exists))

    snapshot_version = _maybe_create_snapshot(
        workspace_dir,
        f"Upload/replace {len(staged)} workspace file(s)",
    )

    files_created: List[str] = []
    files_replaced: List[str] = []
    saved_records: List[Dict[str, Any]] = []

    for rel_path, target, content, existed in staged:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        pf = await _upsert_project_file_record(db=db, project_id=project.id, rel_path=rel_path, content=content)
        if existed:
            files_replaced.append(rel_path)
        else:
            files_created.append(rel_path)
        saved_records.append({
            "path": rel_path,
            "name": target.name,
            "language": pf.language,
            "version": pf.version,
            "size_bytes": len(content.encode("utf-8")),
            "action": "replaced" if existed else "created",
        })

    project.updated_at = datetime.now(timezone.utc)
    if project.current_stage in ("discover", "architect"):
        project.current_stage = "build"

    db.add(AuditLog(
        user_id=user.id,
        project_id=project.id,
        action="workspace_files_uploaded",
        category="editor",
        description=f"Uploaded {len(files_created)} new and replaced {len(files_replaced)} workspace file(s)",
        details={"created": files_created, "replaced": files_replaced},
    ))
    await db.commit()

    preview_reloaded, preview_status = await _reload_preview_if_running(project.id, user.id, workspace_dir)

    return {
        "success": True,
        "files_created": files_created,
        "files_replaced": files_replaced,
        "total_processed": len(saved_records),
        "files": saved_records,
        "snapshot_version": snapshot_version,
        "preview_reloaded": preview_reloaded,
        "preview_status": preview_status,
        "message": f"Processed {len(saved_records)} file(s): {len(files_created)} added, {len(files_replaced)} replaced.",
    }


@router.post("/projects/{project_id}/files/rename")
async def rename_workspace_file(
    project_id: str,
    body: RenameWorkspaceFileRequest,
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """Rename or move a file inside the project workspace."""
    project = await _get_authorized_project(project_id, user, db)
    workspace_dir = WorkspaceBuilder.get_workspace_dir(project.id, project.name)
    await _hydrate_workspace_if_empty(db, project.id, workspace_dir)

    old_rel, old_target = _validate_workspace_path(workspace_dir, body.old_path)
    new_rel, new_target = _validate_workspace_path(workspace_dir, body.new_path)

    if not old_target.exists() or not old_target.is_file():
        raise HTTPException(status_code=404, detail=f"Source file '{old_rel}' not found.")
    if old_rel == new_rel:
        raise HTTPException(status_code=400, detail="Source and destination paths are identical.")
    if new_target.exists() and not body.overwrite:
        raise HTTPException(status_code=409, detail=f"Target path '{new_rel}' already exists.")

    content = old_target.read_text(encoding="utf-8")
    _validate_file_syntax(new_rel, content)

    snapshot_version = _maybe_create_snapshot(workspace_dir, f"Rename {old_rel} -> {new_rel}")

    new_target.parent.mkdir(parents=True, exist_ok=True)
    new_target.write_text(content, encoding="utf-8")
    old_target.unlink()

    # Clean up empty parent dirs inside workspace
    resolved_root = workspace_dir.resolve()
    parent = old_target.parent
    while parent != resolved_root and parent.exists():
        try:
            parent.rmdir()
            parent = parent.parent
        except OSError:
            break

    old_res = await db.execute(
        select(ProjectFile).where(ProjectFile.project_id == project.id, ProjectFile.path == old_rel)
    )
    old_rec = old_res.scalar_one_or_none()

    new_res = await db.execute(
        select(ProjectFile).where(ProjectFile.project_id == project.id, ProjectFile.path == new_rel)
    )
    existing_new_rec = new_res.scalar_one_or_none()

    if existing_new_rec:
        existing_new_rec.content = content
        existing_new_rec.language = _infer_language(new_rel)
        existing_new_rec.version = (existing_new_rec.version or 1) + 1
        existing_new_rec.updated_at = datetime.now(timezone.utc)
        if old_rec:
            await db.delete(old_rec)
        final_rec = existing_new_rec
    elif old_rec:
        old_rec.path = new_rel
        old_rec.language = _infer_language(new_rel)
        old_rec.version = (old_rec.version or 1) + 1
        old_rec.updated_at = datetime.now(timezone.utc)
        final_rec = old_rec
    else:
        final_rec = await _upsert_project_file_record(db, project.id, new_rel, content)

    project.updated_at = datetime.now(timezone.utc)
    db.add(AuditLog(
        user_id=user.id,
        project_id=project.id,
        action="workspace_file_renamed",
        category="editor",
        description=f"Renamed workspace file '{old_rel}' -> '{new_rel}'",
        details={"old_path": old_rel, "new_path": new_rel},
    ))
    await db.commit()

    preview_reloaded, preview_status = await _reload_preview_if_running(project.id, user.id, workspace_dir)

    return {
        "success": True,
        "old_path": old_rel,
        "new_path": new_rel,
        "version": final_rec.version,
        "snapshot_version": snapshot_version,
        "preview_reloaded": preview_reloaded,
        "preview_status": preview_status,
        "message": f"Renamed '{old_rel}' to '{new_rel}'.",
    }


@router.delete("/projects/{project_id}/files")
async def delete_workspace_file(
    project_id: str,
    path: str = Query(..., min_length=1),
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """Delete a file from the project workspace (creates snapshot before removal)."""
    project = await _get_authorized_project(project_id, user, db)
    workspace_dir = WorkspaceBuilder.get_workspace_dir(project.id, project.name)
    await _hydrate_workspace_if_empty(db, project.id, workspace_dir)

    rel_path, target = _validate_workspace_path(workspace_dir, path)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"File '{rel_path}' not found in workspace.")

    snapshot_version = _maybe_create_snapshot(workspace_dir, f"Delete file: {rel_path}")
    target.unlink()

    resolved_root = workspace_dir.resolve()
    parent = target.parent
    while parent != resolved_root and parent.exists():
        try:
            parent.rmdir()
            parent = parent.parent
        except OSError:
            break

    res = await db.execute(
        select(ProjectFile).where(ProjectFile.project_id == project.id, ProjectFile.path == rel_path)
    )
    pf = res.scalar_one_or_none()
    if pf:
        await db.delete(pf)

    project.updated_at = datetime.now(timezone.utc)
    db.add(AuditLog(
        user_id=user.id,
        project_id=project.id,
        action="workspace_file_deleted",
        category="editor",
        description=f"Deleted workspace file '{rel_path}'",
        details={"path": rel_path},
    ))
    await db.commit()

    preview_reloaded, preview_status = await _reload_preview_if_running(project.id, user.id, workspace_dir)

    return {
        "success": True,
        "deleted_path": rel_path,
        "snapshot_version": snapshot_version,
        "preview_reloaded": preview_reloaded,
        "preview_status": preview_status,
        "message": f"Deleted '{rel_path}' from workspace.",
    }


# ── AI Iterative Change Plan Endpoints ───────────────────────────────────────

@router.post("/projects/{project_id}/plan")
async def plan_project_change(
    project_id: str,
    payload: PlanChangeRequest,
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """
    Formulate a structured change plan from natural-language instructions.
    Returns proposed patches, affected files, risks, and validation plan for user approval.
    """
    project = await _get_authorized_project(project_id, user, db)
    workspace_dir = WorkspaceBuilder.get_workspace_dir(project.id, project.name)
    await _hydrate_workspace_if_empty(db, project.id, workspace_dir)

    if not workspace_dir.exists():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Project workspace has not been generated yet. Build the project first.",
        )

    plan = await change_planner.plan_changes(
        project_id=project.id,
        instruction=payload.instruction,
        blueprint=project.blueprint or {},
        workspace_dir=workspace_dir,
        history=payload.conversation_history,
        use_ai=payload.use_ai,
    )

    _pending_plans[plan["plan_id"]] = plan
    db.add(EditorPlan(
        id=plan["plan_id"],
        project_id=project.id,
        owner_id=user.id,
        instruction=payload.instruction,
        status="pending_approval",
        plan_data=plan,
    ))
    await db.commit()
    return plan


@router.post("/projects/{project_id}/apply")
async def apply_project_change(
    project_id: str,
    payload: ApplyChangeRequest,
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """
    Apply an approved change plan or reject it.
    If approved is False, zero modifications are applied.
    If approved is True, creates snapshot, executes patches, validates syntax, and reloads preview.
    """
    project = await _get_authorized_project(project_id, user, db)
    workspace_dir = WorkspaceBuilder.get_workspace_dir(project.id, project.name)
    await _hydrate_workspace_if_empty(db, project.id, workspace_dir)

    db_plan_res = await db.execute(
        select(EditorPlan).where(
            EditorPlan.id == payload.plan_id,
            EditorPlan.project_id == project.id,
            EditorPlan.owner_id == user.id,
        )
    )
    db_plan = db_plan_res.scalar_one_or_none()

    # 1. Handle user rejection
    if not payload.approved:
        if payload.plan_id in _pending_plans:
            _pending_plans[payload.plan_id]["status"] = "rejected"
        if db_plan:
            db_plan.status = "rejected"
            await db.commit()
        return {
            "success": True,
            "status": "rejected",
            "message": "Change plan was rejected by the user. No files were modified.",
            "files_modified": [],
            "files_created": [],
        }

    # 2. Retrieve plan from request, cache, or persisted database row
    plan = payload.plan or _pending_plans.get(payload.plan_id) or (db_plan.plan_data if db_plan else None)
    if not plan:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Change plan {payload.plan_id} not found or expired. Please re-plan your request.",
        )

    # 3. Apply changes via CodeModificationEngine
    result = await code_modification_engine.apply_plan(
        project_id=project.id,
        user_id=user.id,
        plan=plan,
        workspace_dir=workspace_dir,
        db=db,
    )

    if not result.get("success"):
        return result

    if payload.plan_id in _pending_plans:
        _pending_plans[payload.plan_id]["status"] = "applied"
    if db_plan:
        db_plan.status = "applied"
        await db.commit()

    return result


@router.get("/projects/{project_id}/history")
async def get_project_change_history(
    project_id: str,
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """
    Retrieve snapshot history and audit trail of previous modifications.
    """
    project = await _get_authorized_project(project_id, user, db)
    workspace_dir = WorkspaceBuilder.get_workspace_dir(project.id, project.name)

    history = code_modification_engine.get_history(workspace_dir)
    return {
        "project_id": project.id,
        "total_versions": len(history),
        "history": history,
    }


@router.post("/projects/{project_id}/rollback")
async def rollback_project_change(
    project_id: str,
    payload: RollbackRequest,
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """
    Roll back workspace files to a specific snapshot version or the immediately preceding snapshot.
    """
    project = await _get_authorized_project(project_id, user, db)
    workspace_dir = WorkspaceBuilder.get_workspace_dir(project.id, project.name)

    return await code_modification_engine.rollback(
        project_id=project.id,
        user_id=user.id,
        workspace_dir=workspace_dir,
        target_version=payload.version,
        db=db,
    )
