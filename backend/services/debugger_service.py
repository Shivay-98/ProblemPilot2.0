"""
ProblemPilot AI — Autonomous Debugger & Closed-Loop Repair Service.

Responsibilities:
1. Parse build, install, and runtime tracebacks/errors across Python, Node/Next/Vite, pip/npm.
2. Locate exact relative workspace files and inspect surrounding multi-file context.
3. Generate validated, structured targeted patches or full replacement files (multi-file aware).
4. Snapshot before repair, apply changes with whitespace-tolerant matching + syntax validation,
   and sync modified/added files to ProjectFile database records.
5. Support closed-loop auto-repair (diagnose -> apply -> persist -> rebuild/install -> verify),
   loop prevention via failed patch hashing, and rollback to last known working version.
"""
from __future__ import annotations

import ast
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.models.project import ProjectFile
from backend.services.ai_provider import invoke_ai_detailed
from backend.services.code_validator import (
    is_safe_workspace_relpath,
    normalize_relative_path,
    validate_single_file,
)
from backend.services.iterative_engine import code_modification_engine
from backend.services.research_service import extract_json_from_llm

logger = logging.getLogger(__name__)


_SKIP_SCAN_DIRS = {".git", ".history", ".venv", "venv", "node_modules", "__pycache__", ".next", ".pytest_cache"}


def _infer_lang(file_path: str) -> str:
    ext = Path(file_path).suffix.lstrip(".").lower()
    return {
        "py": "python",
        "js": "javascript",
        "jsx": "jsx",
        "ts": "typescript",
        "tsx": "tsx",
        "json": "json",
        "html": "html",
        "css": "css",
        "md": "markdown",
    }.get(ext, "text")


def _compute_actions_hash(actions: List[Dict[str, Any]]) -> str:
    canonical = json.dumps(actions, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


def _flexible_snippet_replace(original_content: str, original_snippet: str, replacement_snippet: str) -> Optional[str]:
    """
    Replace original_snippet inside original_content.
    Tries exact match first, then normalized line-by-line whitespace-trimmed matching
    so minor indentation drift from LLMs doesn't abort valid patches.
    """
    if not original_snippet:
        return None
    if original_snippet in original_content:
        return original_content.replace(original_snippet, replacement_snippet, 1)

    orig_norm = original_content.replace("\r\n", "\n")
    snip_norm = original_snippet.replace("\r\n", "\n").strip("\n")
    if snip_norm in orig_norm:
        return orig_norm.replace(snip_norm, replacement_snippet.replace("\r\n", "\n"), 1)

    src_lines = orig_norm.splitlines()
    snip_raw_lines = [ln for ln in snip_norm.splitlines() if ln.strip()]
    if not snip_raw_lines:
        return None

    m = len(snip_raw_lines)
    for normalizer in (lambda s: s.strip(), lambda s: " ".join(s.split())):
        target_lines = [normalizer(ln) for ln in snip_raw_lines]
        for start in range(len(src_lines)):
            matched_indices: List[int] = []
            idx = start
            while idx < len(src_lines) and len(matched_indices) < m:
                if src_lines[idx].strip():
                    matched_indices.append(idx)
                idx += 1
            if len(matched_indices) != m:
                continue
            if [normalizer(src_lines[i]) for i in matched_indices] == target_lines:
                block_start = matched_indices[0]
                block_end = matched_indices[-1] + 1
                leading_indent = re.match(r"^(\s*)", src_lines[block_start]).group(1)
                rep_lines = replacement_snippet.replace("\r\n", "\n").splitlines()
                if rep_lines and leading_indent and not rep_lines[0].startswith((" ", "\t")):
                    rep_lines = [f"{leading_indent}{r}" if r.strip() else "" for r in rep_lines]
                merged = src_lines[:block_start] + rep_lines + src_lines[block_end:]
                return "\n".join(merged) + ("\n" if orig_norm.endswith("\n") else "")
    return None


class DebuggerService:
    """Intelligent multi-runtime diagnostics and closed-loop repair engine."""

    @staticmethod
    def _resolve_workspace_relative_file(raw_path: str, workspace_dir: Path) -> Optional[str]:
        """Resolve an absolute or container-mounted file path back to workspace relative path."""
        if not raw_path:
            return None
        clean = raw_path.strip().replace("\\", "/")
        if clean.startswith("/workspace/"):
            cand = clean[len("/workspace/"):]
            if (workspace_dir / cand).is_file():
                return cand
        ws_posix = workspace_dir.resolve().as_posix()
        if clean.startswith(ws_posix + "/"):
            cand = clean[len(ws_posix) + 1:]
            if (workspace_dir / cand).is_file():
                return cand
        norm = normalize_relative_path(clean)
        if (workspace_dir / norm).is_file():
            return norm
        # Fallback: basename match inside workspace
        base = Path(clean).name
        if (workspace_dir / base).is_file():
            return base
        for p in workspace_dir.rglob(base):
            if p.is_file():
                rel = p.relative_to(workspace_dir)
                if not (set(rel.parts) & _SKIP_SCAN_DIRS):
                    return rel.as_posix()
        return base if "." in base else None

    @classmethod
    def parse_error_trace(cls, logs: List[str], workspace_dir: Optional[Path] = None) -> Dict[str, Any]:
        """
        Extract failing file path, line number, exception type, missing module, and details
        from Python tracebacks, Node/Next/Vite compiler errors, npm/pip errors, or HTTP crashes.
        """
        combined = "\n".join(logs or [])
        failing_file: Optional[str] = None
        line_num: Optional[int] = None
        function_name: Optional[str] = None

        # 1. Python traceback: File "...", line X, in Y
        py_matches = list(re.finditer(r'File\s+"([^"]+)",\s+line\s+(\d+)(?:,\s+in\s+([^\n]+))?', combined))
        if py_matches:
            # Prefer frames inside workspace over stdlib/site-packages
            chosen = py_matches[-1]
            if workspace_dir:
                ws_posix = Path(workspace_dir).resolve().as_posix().lower()
                for m in reversed(py_matches):
                    fp = m.group(1).replace("\\", "/").lower()
                    if ws_posix in fp or fp.startswith("/workspace/") or not ("site-packages" in fp or "\\lib\\" in fp):
                        chosen = m
                        break
            raw_file = chosen.group(1)
            failing_file = (
                cls._resolve_workspace_relative_file(raw_file, Path(workspace_dir))
                if workspace_dir
                else Path(raw_file).name
            )
            line_num = int(chosen.group(2))
            function_name = chosen.group(3)

        # 2. JS/TS/Vite/Next stack/compiler location: e.g. src/App.tsx:12:5 or ./src/page.tsx (12:5)
        if not failing_file:
            js_match = re.search(
                r"(?:Error in |Failed to compile[^\n]*\n\s*\./)?([A-Za-z0-9_.\-/\\]+\.(?:tsx|ts|jsx|js|mjs|json|py))[:\(](\d+)",
                combined,
            )
            if js_match:
                raw_file = js_match.group(1)
                failing_file = (
                    cls._resolve_workspace_relative_file(raw_file, Path(workspace_dir))
                    if workspace_dir
                    else normalize_relative_path(raw_file)
                )
                line_num = int(js_match.group(2))

        # 3. Extract exception signature
        exc_match = re.search(
            r"([A-Za-z0-9_]+Error|[A-Za-z0-9_]+Exception|SyntaxError|ReferenceError|TypeError|Cannot find module)\s*:?\s*([^\n]+)",
            combined,
        )
        exc_type = exc_match.group(1) if exc_match else "RuntimeError"
        exc_detail = exc_match.group(2) if exc_match else (combined.splitlines()[-1] if combined.strip() else "Application process failed unexpectedly")

        # 4. Detect missing package/module name cleanly
        missing_module = None
        mod_match = re.search(r"No module named ['\"]([^'\"]+)['\"]|Cannot find module ['\"]([^'\"]+)['\"]", combined)
        if mod_match:
            missing_module = (mod_match.group(1) or mod_match.group(2) or "").strip()

        return {
            "file": failing_file,
            "line": line_num,
            "function": function_name,
            "exception_type": exc_type,
            "exception_detail": exc_detail.strip(),
            "missing_module": missing_module,
            "has_trace": bool(py_matches or line_num),
        }

    @staticmethod
    def _collect_workspace_context(
        workspace_dir: Path,
        primary_file: str,
        line_num: Optional[int] = None,
    ) -> Tuple[str, Dict[str, str]]:
        """Read bounded source files from workspace for multi-file diagnosis."""
        files_map: Dict[str, str] = {}
        priority_names = {
            primary_file,
            "server.py", "app.py", "main.py", "database.py", "models.py",
            "requirements.txt", "package.json", "index.html", "styles.css", "app.js",
            "src/App.tsx", "src/main.tsx", "src/app/page.tsx",
        }
        all_candidates: List[Path] = []
        if workspace_dir.exists():
            for p in sorted(workspace_dir.rglob("*")):
                if not p.is_file():
                    continue
                rel = p.relative_to(workspace_dir)
                parts = set(rel.parts)
                if parts & _SKIP_SCAN_DIRS or p.name.startswith(".env") or p.suffix in (".db", ".bak", ".pyc", ".png", ".jpg"):
                    continue
                all_candidates.append(p)

        # Sort so primary_file and manifest files appear first
        all_candidates.sort(
            key=lambda p: (
                0 if p.relative_to(workspace_dir).as_posix() == primary_file else (
                    1 if p.relative_to(workspace_dir).as_posix() in priority_names else 2
                ),
                p.relative_to(workspace_dir).as_posix(),
            )
        )

        context_sections: List[str] = []
        total_chars = 0
        for p in all_candidates[:12]:
            rel_str = p.relative_to(workspace_dir).as_posix()
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            files_map[rel_str] = text
            if total_chars > 14000 and rel_str != primary_file:
                continue
            lines = text.splitlines()
            if rel_str == primary_file and line_num and 1 <= line_num <= len(lines):
                start = max(0, line_num - 20)
                end = min(len(lines), line_num + 20)
                numbered = "\n".join(
                    f"{'>>> ' if i + 1 == line_num else '    '}{i + 1}: {lines[i]}"
                    for i in range(start, end)
                )
            else:
                numbered = "\n".join(f"{i + 1}: {line}" for i, line in enumerate(lines[:90]))
            section = f"--- {rel_str} ---\n{numbered}"
            context_sections.append(section)
            total_chars += len(section)

        return "\n\n".join(context_sections), files_map

    async def diagnose_error(
        self,
        project_id: str,
        workspace_dir: Path,
        logs: List[str],
        custom_error: Optional[str] = None,
        failed_attempts: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Analyze logs and full workspace context to explain the error clearly
        and produce validated single/multi-file repair actions.
        """
        workspace_dir = Path(workspace_dir).resolve()
        all_logs = list(logs or [])
        if custom_error and custom_error.strip():
            all_logs.append(custom_error.strip())

        trace_info = self.parse_error_trace(all_logs, workspace_dir=workspace_dir)
        fallback_entry = "server.py" if (workspace_dir / "server.py").exists() else (
            "package.json" if (workspace_dir / "package.json").exists() else "index.html"
        )
        failing_file = trace_info.get("file") or fallback_entry
        line_num = trace_info.get("line")

        multi_file_context, files_map = self._collect_workspace_context(
            workspace_dir,
            primary_file=failing_file,
            line_num=line_num,
        )
        exc_type = trace_info["exception_type"]
        exc_detail = trace_info["exception_detail"]
        combined_logs = "\n".join(all_logs[-45:])

        failed_note = ""
        if failed_attempts:
            failed_note = (
                "\nPrevious repair attempts FAILED — DO NOT repeat these identical patches:\n"
                + "\n".join(
                    f"- Attempt {i + 1} on {a.get('file')}: {a.get('reason', 'Still failing')} (patch_hash={a.get('patch_hash')})"
                    for i, a in enumerate(failed_attempts)
                )
            )

        if settings.ai_configured:
            prompt = f"""You are an Expert Full-Stack Autonomous Debugger repairing project '{project_id}'.

Suspected Failing File: {failing_file} (line {line_num or 'unknown'})
Detected Exception: {exc_type}: {exc_detail}
Workspace Files Present: {sorted(files_map.keys())}

Recent Logs & Errors:
{combined_logs}
{failed_note}

Relevant Workspace Code:
{multi_file_context[:14000]}

Provide a strictly valid JSON repair plan with this exact schema:
{{
  "summary": "One-sentence plain-English diagnosis",
  "root_cause": "Clear technical explanation of why it failed",
  "file": "{failing_file}",
  "original_snippet": "Exact lines from '{failing_file}' to replace (leave empty string if providing full replacement 'content')",
  "replacement_snippet": "Fixed code snippet (or full fixed file content if original_snippet is empty)",
  "content": "Optional complete replacement content for '{failing_file}'",
  "actions": [
    {{
      "file": "relative/path.ext",
      "action": "modify | create",
      "original_snippet": "optional exact lines to replace",
      "replacement_snippet": "replacement lines",
      "content": "complete valid replacement file content (strongly preferred so patch cannot fail whitespace match)"
    }}
  ],
  "explanation_of_fix": "Why these edits resolve the error without breaking existing features"
}}

Output ONLY raw valid JSON."""
            try:
                ai_res = await invoke_ai_detailed(
                    prompt,
                    system_prompt="You are a Principal Debugger. Output ONLY strictly valid JSON matching the requested schema.",
                    temperature=0.1,
                    max_tokens=8192,
                    timeout_seconds=75.0,
                    max_retries=1,
                    json_mode=True,
                )
                if ai_res.ok:
                    diagnosis = extract_json_from_llm(ai_res.content)
                    if isinstance(diagnosis, dict) and "summary" in diagnosis:
                        diagnosis = self._normalize_diagnosis_actions(diagnosis, failing_file, files_map)
                        diagnosis["project_id"] = project_id
                        diagnosis["trace_info"] = trace_info
                        return diagnosis
            except Exception as exc:
                logger.warning("AI diagnosis failed: %s", exc)

        # Deterministic / heuristic fallback diagnosis (with real actionable patches!)
        return self._deterministic_fallback_diagnosis(
            project_id=project_id,
            workspace_dir=workspace_dir,
            failing_file=failing_file,
            line_num=line_num,
            trace_info=trace_info,
            files_map=files_map,
            combined_logs=combined_logs,
        )

    @staticmethod
    def _normalize_diagnosis_actions(
        diagnosis: Dict[str, Any],
        default_file: str,
        files_map: Dict[str, str],
    ) -> Dict[str, Any]:
        """Ensure both single-file fields and multi-file `actions` array are populated cleanly."""
        target_file = normalize_relative_path(str(diagnosis.get("file") or default_file)) or default_file
        diagnosis["file"] = target_file

        actions = diagnosis.get("actions")
        if not isinstance(actions, list) or not actions:
            actions = [{
                "file": target_file,
                "action": "modify" if target_file in files_map else "create",
                "original_snippet": diagnosis.get("original_snippet", "") or "",
                "replacement_snippet": diagnosis.get("replacement_snippet", "") or "",
                "content": diagnosis.get("content") or (
                    diagnosis.get("replacement_snippet", "") if not diagnosis.get("original_snippet") else ""
                ),
            }]
        normalized_actions = []
        for act in actions:
            if not isinstance(act, dict):
                continue
            rel = normalize_relative_path(str(act.get("file") or target_file))
            if not rel:
                continue
            normalized_actions.append({
                "file": rel,
                "action": act.get("action") or ("modify" if rel in files_map else "create"),
                "original_snippet": str(act.get("original_snippet") or ""),
                "replacement_snippet": str(act.get("replacement_snippet") or ""),
                "content": str(act.get("content") or ""),
            })
        diagnosis["actions"] = normalized_actions
        if normalized_actions:
            first = normalized_actions[0]
            diagnosis["file"] = first["file"]
            diagnosis.setdefault("original_snippet", first["original_snippet"])
            diagnosis.setdefault("replacement_snippet", first["replacement_snippet"] or first["content"])
        diagnosis["patch_hash"] = _compute_actions_hash(normalized_actions)
        return diagnosis

    @classmethod
    def _deterministic_fallback_diagnosis(
        cls,
        *,
        project_id: str,
        workspace_dir: Path,
        failing_file: str,
        line_num: Optional[int],
        trace_info: Dict[str, Any],
        files_map: Dict[str, str],
        combined_logs: str,
    ) -> Dict[str, Any]:
        exc_type = trace_info["exception_type"]
        exc_detail = trace_info["exception_detail"]
        missing_mod = trace_info.get("missing_module")

        summary = f"{exc_type}: {exc_detail}"
        root_cause = f"The application encountered an unhandled {exc_type} in {failing_file} (line {line_num or 'N/A'})."
        explanation = "Targeted deterministic repair addressing the detected failure condition."
        actions: List[Dict[str, Any]] = []

        current_code = files_map.get(failing_file, "")

        # Pattern 1: Port Conflict
        if "Address already in use" in combined_logs or "Errno 98" in combined_logs or "Errno 10048" in combined_logs:
            summary = "Port Conflict Detected"
            root_cause = "The server attempted to bind a hardcoded TCP port already in use instead of honoring process PORT."
            if current_code and re.search(r"port\s*=\s*\d+", current_code):
                fixed = re.sub(r"port\s*=\s*\d+", "port=int(os.environ.get('PORT', 8030))", current_code)
                if "import os" not in fixed:
                    fixed = "import os\n" + fixed
                actions.append({"file": failing_file, "action": "modify", "original_snippet": "", "replacement_snippet": fixed, "content": fixed})
        # Pattern 2: Missing Python module -> add to requirements.txt
        elif missing_mod and failing_file.endswith(".py"):
            summary = f"Missing Python dependency '{missing_mod}' referenced in {failing_file}"
            root_cause = f"Python failed to import '{missing_mod}' because it is missing from requirements.txt or environment."
            req_text = files_map.get("requirements.txt", "")
            pkg_line = missing_mod.split(".")[0].replace("_", "-")
            if pkg_line and pkg_line.lower() not in req_text.lower():
                new_req = (req_text.rstrip() + "\n" + pkg_line + "\n").lstrip()
                failing_file = "requirements.txt"
                actions.append({
                    "file": "requirements.txt",
                    "action": "modify" if "requirements.txt" in files_map else "create",
                    "original_snippet": req_text,
                    "replacement_snippet": new_req,
                    "content": new_req,
                })
                explanation = f"Added missing package '{pkg_line}' to requirements.txt so dependencies install cleanly."
        # Pattern 3: FastAPI multiline description SyntaxError
        elif "SyntaxError" in exc_type and failing_file.endswith(".py") and current_code:
            summary = f"Python Syntax Error in {failing_file}"
            root_cause = f"Invalid Python syntax near line {line_num or 'N/A'}: {exc_detail}."
            match = re.search(r'(app\s*=\s*FastAPI\([^)]*?description\s*=\s*)"([\s\S]*?)"(\s*,\s*version\s*=)', current_code)
            if match:
                cleaned_desc = " ".join(l.strip() for l in match.group(2).splitlines() if l.strip())
                fixed = current_code[:match.start()] + match.group(1) + json.dumps(cleaned_desc) + match.group(3) + current_code[match.end():]
                try:
                    ast.parse(fixed)
                    actions.append({"file": failing_file, "action": "modify", "original_snippet": "", "replacement_snippet": fixed, "content": fixed})
                except SyntaxError:
                    pass

        if not actions and current_code:
            # Keep schema valid even when no safe deterministic patch exists
            actions.append({
                "file": failing_file,
                "action": "modify",
                "original_snippet": "",
                "replacement_snippet": "",
                "content": "",
            })

        first_act = actions[0] if actions else {}
        return {
            "project_id": project_id,
            "summary": summary,
            "root_cause": root_cause,
            "file": first_act.get("file", failing_file),
            "original_snippet": first_act.get("original_snippet", ""),
            "replacement_snippet": first_act.get("replacement_snippet") or first_act.get("content", ""),
            "content": first_act.get("content", ""),
            "actions": actions,
            "patch_hash": _compute_actions_hash(actions) if actions else "",
            "explanation_of_fix": explanation,
            "trace_info": trace_info,
        }

    @staticmethod
    def apply_fix(
        workspace_dir: Path,
        file_path: str,
        original_snippet: str = "",
        replacement_snippet: str = "",
        content: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Apply a validated targeted fix (snippet, flexible whitespace match, or full file content)
        to workspace file with automatic `.bak` backup.
        """
        workspace_dir = Path(workspace_dir).resolve()
        safe, norm_or_err = is_safe_workspace_relpath(file_path)
        if not safe:
            raise ValueError(f"Security Alert: {norm_or_err}")

        norm_path = norm_or_err
        target_file = (workspace_dir / norm_path).resolve()
        if not str(target_file).startswith(str(workspace_dir)):
            raise ValueError(f"Security Alert: Resolved path {target_file} is outside workspace {workspace_dir}")

        existed = target_file.exists() and target_file.is_file()
        original_content = target_file.read_text(encoding="utf-8") if existed else ""

        new_content: Optional[str] = None
        if content is not None and content != "":
            new_content = content
        elif original_snippet:
            new_content = _flexible_snippet_replace(original_content, original_snippet, replacement_snippet)
            if new_content is None:
                return {
                    "success": False,
                    "message": f"Original snippet not found in {norm_path} and no full replacement content was provided.",
                    "backup_created": False,
                }
        elif replacement_snippet:
            new_content = replacement_snippet
        else:
            return {
                "success": False,
                "message": f"Fix payload for {norm_path} contains neither replacement snippet nor full content.",
                "backup_created": False,
            }

        # Pre-write validation across Python, JSON, JS/TS
        errors, _ = validate_single_file(norm_path, new_content)
        if errors:
            return {
                "success": False,
                "message": f"Fix rejected for {norm_path}: {errors[0]['message']}",
                "backup_created": False,
                "validation_errors": errors,
            }

        target_file.parent.mkdir(parents=True, exist_ok=True)
        backup_file = target_file.with_suffix(f"{target_file.suffix}.bak")
        if existed:
            backup_file.write_text(original_content, encoding="utf-8")

        target_file.write_text(new_content, encoding="utf-8")
        logger.info("Applied targeted fix to %s (backup=%s)", target_file, backup_file.name if existed else "none")
        return {
            "success": True,
            "file": norm_path,
            "backup_file": backup_file.name if existed else None,
            "content": new_content,
            "created": not existed,
            "message": f"Fix successfully applied to {norm_path}.",
        }

    @staticmethod
    async def _sync_files_to_db(db: AsyncSession, project_id: str, written_files: Dict[str, str]) -> None:
        """Persist fixed/created files into ProjectFile rows cleanly."""
        for rel_path, new_content in written_files.items():
            res = await db.execute(
                select(ProjectFile).where(
                    ProjectFile.project_id == project_id,
                    ProjectFile.path == rel_path,
                )
            )
            existing = res.scalar_one_or_none()
            if existing:
                existing.content = new_content
                existing.language = _infer_lang(rel_path)
                existing.version += 1
            else:
                db.add(
                    ProjectFile(
                        project_id=project_id,
                        path=rel_path,
                        content=new_content,
                        language=_infer_lang(rel_path),
                        description="Updated by AI repair engine",
                        version=1,
                    )
                )
        await db.commit()

    @classmethod
    async def apply_fix_and_persist(
        cls,
        db: AsyncSession,
        project_id: str,
        workspace_dir: Path,
        actions: List[Dict[str, Any]],
        description: str = "AI diagnostic repair",
    ) -> Dict[str, Any]:
        """
        Snapshot current workspace, validate & apply 1+ file fixes atomically,
        and persist updates into ProjectFile database rows.
        """
        workspace_dir = Path(workspace_dir).resolve()
        if not actions:
            return {"success": False, "message": "No repair actions supplied.", "modified_files": []}

        # Snapshot pre-repair state cleanly
        snapshot_version = None
        try:
            snap_entry = code_modification_engine.create_snapshot(
                workspace_dir,
                description,
                f"fix-{project_id[:8]}",
            )
            snapshot_version = snap_entry.get("version")
        except Exception as exc:
            logger.warning("Pre-repair snapshot warning: %s", exc)

        # Stage all edits in memory + validate every file BEFORE writing any to disk
        staged_writes: Dict[str, str] = {}
        staged_backups: Dict[str, Optional[str]] = {}
        for act in actions:
            rel = str(act.get("file") or "").strip()
            safe, norm_or_err = is_safe_workspace_relpath(rel)
            if not safe:
                return {"success": False, "message": f"Invalid target file path '{rel}': {norm_or_err}", "modified_files": []}

            norm = norm_or_err
            target_file = (workspace_dir / norm).resolve()
            if not str(target_file).startswith(str(workspace_dir)):
                return {"success": False, "message": f"Path outside workspace: '{norm}'", "modified_files": []}

            existed = target_file.exists() and target_file.is_file()
            base_text = staged_writes[norm] if norm in staged_writes else (target_file.read_text(encoding="utf-8") if existed else "")

            content_override = str(act.get("content") or "")
            orig_snip = str(act.get("original_snippet") or "")
            rep_snip = str(act.get("replacement_snippet") or "")

            if content_override.strip():
                next_text = content_override
            elif orig_snip:
                next_text = _flexible_snippet_replace(base_text, orig_snip, rep_snip)
                if next_text is None:
                    return {
                        "success": False,
                        "message": f"Could not locate target snippet in '{norm}' to patch cleanly.",
                        "modified_files": [],
                    }
            elif rep_snip.strip():
                next_text = rep_snip
            else:
                return {
                    "success": False,
                    "message": f"No replacement code provided for '{norm}'.",
                    "modified_files": [],
                }

            val_errors, _ = validate_single_file(norm, next_text)
            if val_errors:
                return {
                    "success": False,
                    "message": f"Validation failed for '{norm}': {val_errors[0]['message']}",
                    "validation_errors": val_errors,
                    "modified_files": [],
                }

            staged_backups[norm] = base_text if existed else None
            staged_writes[norm] = next_text

        # Atomic disk write + .bak creation + DB transaction sync
        try:
            for norm, new_text in staged_writes.items():
                target = workspace_dir / norm
                target.parent.mkdir(parents=True, exist_ok=True)
                if staged_backups[norm] is not None:
                    bak = target.with_suffix(f"{target.suffix}.bak")
                    bak.write_text(staged_backups[norm], encoding="utf-8")
                target.write_text(new_text, encoding="utf-8")

            await cls._sync_files_to_db(db, project_id, staged_writes)
        except Exception as exc:
            await db.rollback()
            for norm, old_text in staged_backups.items():
                t = workspace_dir / norm
                if old_text is None:
                    t.unlink(missing_ok=True)
                else:
                    t.write_text(old_text, encoding="utf-8")
            return {
                "success": False,
                "message": f"Failed to persist repaired files: {exc}",
                "modified_files": [],
            }

        modified_list = sorted(staged_writes.keys())
        return {
            "success": True,
            "file": modified_list[0],
            "modified_files": modified_list,
            "snapshot_version": snapshot_version,
            "message": f"Applied and persisted fixes to {len(modified_list)} file(s): {', '.join(modified_list)}.",
        }

    async def diagnose_and_repair(
        self,
        db: AsyncSession,
        project_id: str,
        user_id: str,
        workspace_dir: Path,
        initial_logs: Optional[List[str]] = None,
        initial_error: Optional[str] = None,
        max_attempts: int = 2,
    ) -> Dict[str, Any]:
        """
        Execute closed-loop automatic repair pipeline:
        Diagnose -> Validate -> Apply & Sync DB -> Rebuild/Restart -> Health Verify.
        Prevents duplicate patch loops and rolls back to pre-repair baseline if unrecoverable.
        """
        from backend.services.execution_engine import execution_engine

        workspace_dir = Path(workspace_dir).resolve()
        baseline_snapshot = None
        try:
            baseline_entry = code_modification_engine.create_snapshot(
                workspace_dir,
                "Pre-auto-repair baseline snapshot",
                f"repair-{project_id[:8]}",
            )
            baseline_snapshot = baseline_entry.get("version")
        except Exception:
            pass

        seen_patch_hashes: set[str] = set()
        failed_attempts: List[Dict[str, Any]] = []
        repair_history: List[Dict[str, Any]] = []
        current_logs = list(initial_logs or execution_engine.get_project_logs(project_id, user_id, limit=80).get("logs", []))
        current_error = initial_error

        for attempt_idx in range(1, max(1, min(max_attempts, 3)) + 1):
            diagnosis = await self.diagnose_error(
                project_id=project_id,
                workspace_dir=workspace_dir,
                logs=current_logs,
                custom_error=current_error,
                failed_attempts=failed_attempts,
            )
            actions = [
                a for a in (diagnosis.get("actions") or [])
                if a.get("content") or a.get("replacement_snippet")
            ]
            patch_hash = diagnosis.get("patch_hash") or _compute_actions_hash(actions)

            if not actions:
                repair_history.append({
                    "attempt": attempt_idx,
                    "stage": "diagnosis_failed",
                    "summary": diagnosis.get("summary"),
                    "error": "No actionable code patch could be formulated.",
                })
                break

            if patch_hash in seen_patch_hashes:
                repair_history.append({
                    "attempt": attempt_idx,
                    "stage": "duplicate_patch_prevented",
                    "summary": diagnosis.get("summary"),
                    "patch_hash": patch_hash,
                    "error": "Stopped before repeating an identical failed repair patch.",
                })
                break
            seen_patch_hashes.add(patch_hash)

            apply_res = await self.apply_fix_and_persist(
                db=db,
                project_id=project_id,
                workspace_dir=workspace_dir,
                actions=actions,
                description=f"Auto-repair attempt #{attempt_idx}: {diagnosis.get('summary', '')[:120]}",
            )
            if not apply_res.get("success"):
                reason = apply_res.get("message", "Patch application rejected")
                failed_attempts.append({"file": diagnosis.get("file"), "patch_hash": patch_hash, "reason": reason})
                repair_history.append({
                    "attempt": attempt_idx,
                    "stage": "apply_failed",
                    "summary": diagnosis.get("summary"),
                    "error": reason,
                })
                current_error = f"Previous patch rejected: {reason}"
                continue

            # Rebuild / install deps / restart live preview & health-verify
            restart_res = await execution_engine.restart_project(project_id, user_id, workspace_dir)
            if restart_res.get("success") and restart_res.get("status") == "running":
                repair_history.append({
                    "attempt": attempt_idx,
                    "stage": "repair_successful",
                    "summary": diagnosis.get("summary"),
                    "modified_files": apply_res["modified_files"],
                    "patch_hash": patch_hash,
                    "preview_port": restart_res.get("port"),
                })
                return {
                    "success": True,
                    "resolved": True,
                    "stage": "repair_successful",
                    "attempts": attempt_idx,
                    "diagnosis": diagnosis,
                    "modified_files": apply_res["modified_files"],
                    "snapshot_version": apply_res.get("snapshot_version"),
                    "baseline_snapshot": baseline_snapshot,
                    "preview": restart_res,
                    "repair_history": repair_history,
                    "message": f"Repair succeeded on attempt {attempt_idx}: modified {', '.join(apply_res['modified_files'])} and verified application startup.",
                }

            # Capture new failure details for iterative recovery or clean rollback
            new_err = restart_res.get("error") or "Application failed health check after applying fix."
            new_logs = restart_res.get("logs") or execution_engine.get_project_logs(project_id, user_id, limit=80).get("logs", [])
            failed_attempts.append({
                "file": ", ".join(apply_res["modified_files"]),
                "patch_hash": patch_hash,
                "reason": new_err[:260],
            })
            repair_history.append({
                "attempt": attempt_idx,
                "stage": "rebuild_failed",
                "summary": diagnosis.get("summary"),
                "modified_files": apply_res["modified_files"],
                "patch_hash": patch_hash,
                "error": new_err,
            })
            current_logs = new_logs
            current_error = new_err

        # Preserve last known working version via rollback if unrecoverable
        rolled_back = False
        if baseline_snapshot is not None:
            try:
                rb = await code_modification_engine.rollback(
                    project_id=project_id,
                    user_id=user_id,
                    workspace_dir=workspace_dir,
                    target_version=baseline_snapshot,
                    db=db,
                )
                rolled_back = bool(rb.get("success"))
            except Exception as rb_exc:
                logger.warning("Rollback after failed auto-repair warning: %s", rb_exc)

        return {
            "success": False,
            "resolved": False,
            "stage": "repair_failed",
            "attempts": len(repair_history),
            "rolled_back": rolled_back,
            "baseline_snapshot": baseline_snapshot,
            "repair_history": repair_history,
            "latest_error": current_error or (failed_attempts[-1]["reason"] if failed_attempts else "Unable to automatically resolve startup error."),
            "logs": current_logs[-50:],
            "message": "Automatic repair exhausted recovery attempts" + (" and rolled back to baseline." if rolled_back else "."),
        }

    @staticmethod
    def rollback_fix(workspace_dir: Path, file_path: str) -> Dict[str, Any]:
        """Restore file from its `.bak` backup version."""
        workspace_dir = Path(workspace_dir).resolve()
        safe, norm_or_err = is_safe_workspace_relpath(file_path)
        if not safe:
            return {"success": False, "message": norm_or_err}
        target_file = (workspace_dir / norm_or_err).resolve()
        backup_file = target_file.with_suffix(f"{target_file.suffix}.bak")

        if not backup_file.exists():
            return {
                "success": False,
                "message": f"No backup file ({backup_file.name}) found to rollback.",
            }

        backup_content = backup_file.read_text(encoding="utf-8")
        target_file.write_text(backup_content, encoding="utf-8")
        backup_file.unlink(missing_ok=True)

        logger.info("Rolled back %s from backup.", target_file)
        return {
            "success": True,
            "file": norm_or_err,
            "content": backup_content,
            "message": f"Successfully rolled back {norm_or_err} to previous version.",
        }


debugger_service = DebuggerService()
