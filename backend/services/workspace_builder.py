"""
ProblemPilot AI — Workspace Builder, Staged Validator & Transactional Persister
Generates complete full-stack source code using resilient multi-stage AI synthesis
and deterministic fallbacks, validates manifests/syntax/imports before saving, and
persists files atomically into isolated project sandboxes + database rows.
"""
from __future__ import annotations

import ast
import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.models.project import Project, ProjectFile
from backend.services.ai_provider import AICallResult, invoke_ai_detailed
from backend.services.code_validator import (
    ValidationReport,
    infer_stack_profile,
    is_safe_workspace_relpath,
    normalize_relative_path,
    parse_ai_files_response,
    validate_workspace_files,
)
from backend.services.iterative_engine import code_modification_engine
from backend.services.website_generator import WebsiteGenerator

logger = logging.getLogger(__name__)


class WorkspaceGenerationError(Exception):
    """Structured exception raised during workspace synthesis or persistence."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 422,
        error_code: str = "WORKSPACE_GENERATION_FAILED",
        stage: str = "generation",
        diagnostics: Optional[Dict[str, Any]] = None,
        recoverable: bool = True,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        self.stage = stage
        self.diagnostics = diagnostics or {}
        self.recoverable = recoverable


LANGUAGE_MAP = {
    "py": "python",
    "js": "javascript",
    "mjs": "javascript",
    "cjs": "javascript",
    "jsx": "jsx",
    "ts": "typescript",
    "tsx": "tsx",
    "html": "html",
    "css": "css",
    "md": "markdown",
    "json": "json",
    "yml": "yaml",
    "yaml": "yaml",
    "sql": "sql",
    "sh": "bash",
    "txt": "text",
}


def _infer_lang(file_path: str) -> str:
    ext = Path(file_path).suffix.lstrip(".").lower()
    return LANGUAGE_MAP.get(ext, "text")


class WorkspaceBuilder:
    """Builds, validates, and atomically persists full-stack project workspaces."""

    @staticmethod
    def get_workspace_dir(project_id: str, project_name: str = "") -> Path:
        """Get or locate the isolated project workspace directory."""
        clean_name = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in (project_name or project_id)).lower()

        legacy_dir = settings.SANDBOX_DIR / clean_name
        if legacy_dir.exists() and any(legacy_dir.iterdir()):
            return legacy_dir.resolve()

        dir_name = f"{clean_name[:40]}_{project_id[:8]}"
        workspace = settings.SANDBOX_DIR / dir_name
        if workspace.exists():
            return workspace.resolve()

        workspace.mkdir(parents=True, exist_ok=True)
        return workspace.resolve()

    @classmethod
    def get_workspace_path(cls, project_name: str, project_id: str) -> Path:
        """Backwards-compatible alias used by projects router cleanup."""
        return cls.get_workspace_dir(project_id=project_id, project_name=project_name)

    @staticmethod
    async def hydrate_workspace_from_db(
        db: AsyncSession,
        project_id: str,
        workspace_dir: Path,
    ) -> int:
        """
        Hydrate persisted ProjectFile rows onto disk when workspace_dir has no active source files
        (e.g., after container restart or on ephemeral PaaS filesystems like Render).
        Returns the number of files written.
        """
        from pathlib import PurePosixPath
        if workspace_dir.exists() and any(code_modification_engine.iter_workspace_files(workspace_dir)):
            return 0

        files_res = await db.execute(select(ProjectFile).where(ProjectFile.project_id == project_id))
        db_files = files_res.scalars().all()
        if not db_files:
            return 0

        workspace_dir.mkdir(parents=True, exist_ok=True)
        resolved_root = workspace_dir.resolve()
        count = 0
        for pf in db_files:
            rel_clean = (pf.path or "").replace("\\", "/").lstrip("./")
            if not rel_clean or ".." in PurePosixPath(rel_clean).parts:
                continue
            dest = (resolved_root / rel_clean).resolve()
            try:
                dest.relative_to(resolved_root)
            except ValueError:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(pf.content or "", encoding="utf-8")
            count += 1
        return count

    @staticmethod
    def generate_project_source_files(
        project_name: str,
        blueprint: Dict[str, Any],
        custom_instructions: Optional[str] = None,
    ) -> Dict[str, str]:
        """Generate complete codebase from deterministic blueprint templates."""
        return WebsiteGenerator.generate_codebase(
            project_name=project_name,
            blueprint=blueprint,
            custom_instructions=custom_instructions,
        )

    @staticmethod
    def _repair_python_string_in_memory(files: Dict[str, str]) -> Dict[str, str]:
        """Attempt targeted deterministic Python syntax repair on server.py if needed."""
        for key in ("server.py", "backend/server.py", "app.py", "main.py"):
            code = files.get(key)
            if not isinstance(code, str) or not code.strip():
                continue
            try:
                ast.parse(code)
                continue
            except SyntaxError:
                pass
            match = re.search(r'(app\s*=\s*FastAPI\([^)]*?description\s*=\s*)"([\s\S]*?)"(\s*,\s*version\s*=)', code)
            if match:
                cleaned_desc = " ".join(line.strip() for line in match.group(2).splitlines() if line.strip())
                candidate = code[:match.start()] + match.group(1) + json.dumps(cleaned_desc) + match.group(3) + code[match.end():]
                try:
                    ast.parse(candidate)
                    files[key] = candidate
                    continue
                except SyntaxError:
                    pass
            normalized = code.replace("\r\n", "\n")
            try:
                ast.parse(normalized)
                files[key] = normalized
            except SyntaxError:
                pass
        return files

    @classmethod
    def _build_stage_prompts(
        cls,
        *,
        clean_title: str,
        desc: str,
        stack_profile: str,
        stack_str: str,
        schema_str: str,
        api_str: str,
        features_str: str,
        custom_instructions: Optional[str],
    ) -> List[Dict[str, str]]:
        """Build 2 complementary prompts (Core/Backend vs Frontend/Tests) tailored to target stack."""
        custom_block = f"\nCustom User Requirements:\n{custom_instructions}\n" if custom_instructions else ""
        context_block = (
            f"Project Name: {clean_title}\n"
            f"Problem Description: {desc}\n"
            f"Target Framework Profile: {stack_profile}\n"
            f"Core Features:\n{features_str}\n\n"
            f"Tech Stack:\n{stack_str}\n\n"
            f"Database Schema:\n{schema_str}\n\n"
            f"API Contracts:\n{api_str}\n"
            f"{custom_block}"
        )

        if stack_profile == "nextjs":
            return [
                {
                    "stage": "manifest_and_backend",
                    "prompt": f"""{context_block}
Generate Stage 1 (Configuration, Dependencies & API Routes) for this Next.js 14 App Router application.
Requirements:
- Every file MUST be 100% complete, valid, and runnable with zero TODOs or truncation markers.
- Include:
  1. "package.json": valid JSON with dependencies ("next", "react", "react-dom"), scripts ("dev": "next dev", "build": "next build", "start": "next start"), and devDependencies ("typescript", "@types/node", "@types/react", "@types/react-dom") if TypeScript is used.
  2. "next.config.mjs": clean Next.js config (`export default {{ reactStrictMode: true }}`).
  3. "tsconfig.json": valid TypeScript config matching `src/` or `app/` directory.
  4. "src/app/api/v1/health/route.ts": GET handler returning JSON `{{ status: "healthy" }}`.
  5. Domain API routes under "src/app/api/v1/.../route.ts" using clean in-memory/file-backed JSON persistence so it runs out of the box without external DB secrets.
  6. "README.md", ".gitignore", ".env.example".

Output ONLY a raw valid JSON object mapping relative file paths to complete file contents as strings.""",
                },
                {
                    "stage": "frontend_and_ui",
                    "prompt": f"""{context_block}
Generate Stage 2 (App Router Layout, Styling & Interactive Frontend Components) for this Next.js application.
Requirements:
- Connect UI components directly to `/api/v1/health` and the API routes defined in Stage 1.
- Include:
  1. "src/app/layout.tsx": valid root React layout importing "./globals.css".
  2. "src/app/globals.css": clean CSS variables & responsive styling.
  3. "src/app/page.tsx": complete interactive client/server dashboard/app implementing every core feature, forms, search/filter, and CRUD state.

Output ONLY a raw valid JSON object mapping relative file paths to complete file contents as strings.""",
                },
            ]

        if stack_profile in ("react_vite", "vue_vite"):
            ext = "vue" if stack_profile == "vue_vite" else "tsx"
            fw_dep = '"vue": "^3.4.0"' if stack_profile == "vue_vite" else '"react": "^18.3.1", "react-dom": "^18.3.1"'
            return [
                {
                    "stage": "manifest_and_config",
                    "prompt": f"""{context_block}
Generate Stage 1 (Vite Manifest & Config) for this {stack_profile} web application.
Requirements:
- Include valid "package.json" (with "dev": "vite", "build": "vite build", "preview": "vite preview", dependencies {{{fw_dep}}}, devDependencies with "vite" and framework plugin), "vite.config.js", "index.html", "tsconfig.json" (if TypeScript), "README.md", ".gitignore".
- Every file must be complete and strictly valid syntax.

Output ONLY a raw valid JSON object mapping relative file paths to complete file contents as strings.""",
                },
                {
                    "stage": "frontend_and_app",
                    "prompt": f"""{context_block}
Generate Stage 2 (Application Entry & Feature Components) for this {stack_profile} application.
Requirements:
- Include "src/main.{ext.replace('vue', 'ts') if ext == 'vue' else ext}", "src/App.{ext}", "src/styles.css" (matching imports in src/main/App), implementing all domain workflows with local/stateful persistence and clean responsive UI.
- Ensure every relative import path resolves to a file you generate.

Output ONLY a raw valid JSON object mapping relative file paths to complete file contents as strings.""",
                },
            ]

        if stack_profile == "node_express":
            return [
                {
                    "stage": "backend_core",
                    "prompt": f"""{context_block}
Generate Stage 1 (Node.js / Express Backend & Manifest) for this application.
Requirements:
- Include:
  1. "package.json": valid JSON with "express", "cors", and `"scripts": {{"start": "node server.js", "dev": "node server.js"}}`.
  2. "server.js": complete Express server reading `process.env.PORT || 8030` and `process.env.HOST || "127.0.0.1"`, exposing `GET /api/v1/health` returning `{{ status: "healthy" }}`, serving static files from `public/`, and implementing domain REST CRUD endpoints backed by local JSON store.
  3. "README.md", ".gitignore", ".env.example".

Output ONLY a raw valid JSON object mapping relative file paths to complete file contents as strings.""",
                },
                {
                    "stage": "frontend_ui",
                    "prompt": f"""{context_block}
Generate Stage 2 (Static Frontend Client) served by `server.js` from `public/`.
Requirements:
- Include "public/index.html", "public/styles.css", "public/app.js" (using relative paths `styles.css`, `app.js`, and API calls to `./api/v1/...` or `/api/v1/...`).
- Ensure every element ID, fetch URL, and event listener matches across HTML and JS.

Output ONLY a raw valid JSON object mapping relative file paths to complete file contents as strings.""",
                },
            ]

        # Default: FastAPI + SQLite + Modern Vanilla JS/HTML/CSS (compatible with existing archetypes & sandbox)
        return [
            {
                "stage": "backend_and_tests",
                "prompt": f"""{context_block}
Generate Stage 1 (Python FastAPI Backend, SQLite Database, Models, Tests & Config).
Requirements:
- Generate COMPLETE, self-contained files with zero TODOs or truncation markers:
  1. "database.py": SQLite persistence using `sqlite3` stored at `Path(__file__).resolve().parent / "app.db"`, initialized at startup with schema matching the blueprint and realistic domain seed rows.
  2. "models.py": Pydantic V2 models (`BaseModel`) matching entities & request/response payloads.
  3. "server.py": Executable FastAPI application exposing `GET /api/v1/health` (returning `{{"status": "healthy"}}`), domain REST endpoints, static file mounting (`StaticFiles(directory=..., html=True)` AFTER all `/api/...` routes), and CORS middleware.
  4. "test_suite.py": Executable pytest tests using `fastapi.testclient.TestClient` testing `/api/v1/health` and the main CRUD/domain endpoints.
  5. "requirements.txt": valid pip requirements listing every third-party import used (minimum: `fastapi>=0.115.0`, `uvicorn>=0.30.0`, `pydantic>=2.7.0`, `httpx>=0.27.0`, `pytest>=8.0.0`).
  6. "Dockerfile", ".env.example", ".gitignore", "README.md".

Output ONLY a raw valid JSON object mapping relative file paths to complete file contents as strings.""",
            },
            {
                "stage": "frontend_ui",
                "prompt": f"""{context_block}
Generate Stage 2 (Frontend HTML/CSS/JS) matching the FastAPI backend API endpoints.
Requirements:
- Generate COMPLETE, polished dark-mode UI files:
  1. "index.html": Semantic HTML5 referencing `href="styles.css"` and `src="app.js"`, dashboard metrics cards, search/filter controls, creation modal/form, and records table/grid.
  2. "styles.css": Complete dark-mode glassmorphic CSS with CSS variables, responsive layout, clean buttons, and form controls.
  3. "app.js": Complete ES6 Vanilla JavaScript fetching `/api/v1/...` endpoints on DOMContentLoaded, handling creation, filtering, deletion, and toast/status feedback without referencing undefined endpoints.

Output ONLY a raw valid JSON object mapping relative file paths to complete file contents as strings.""",
            },
        ]

    @classmethod
    def _ensure_critical_dependencies(cls, files: Dict[str, str], profile: str) -> None:
        """Guarantee declared dependencies match imported third-party modules for runnable builds."""
        if profile in ("fastapi_static", "flask", "django"):
            req_key = "requirements.txt"
            existing = files.get(req_key, "")
            existing_lines = [line.strip() for line in existing.splitlines() if line.strip()]
            existing_names = {re.split(r"[<>=!~;\[\s]", l, 1)[0].lower().replace("_", "-") for l in existing_lines if not l.startswith("#")}
            required_defaults = {
                "fastapi": "fastapi>=0.115.0",
                "uvicorn": "uvicorn>=0.30.0",
                "pydantic": "pydantic>=2.7.0",
                "httpx": "httpx>=0.27.0",
                "pytest": "pytest>=8.0.0",
            }
            if profile == "flask":
                required_defaults = {"flask": "flask>=3.0.0", "pytest": "pytest>=8.0.0"}

            # Scan .py files for third-party imports covered by requirements aliases
            from backend.services.code_validator import PYTHON_STDLIB_MODULES, PY_PACKAGE_IMPORT_ALIASES
            local_mods = {Path(p).stem for p in files if p.endswith(".py")}
            for p, content in files.items():
                if not p.endswith(".py") or not isinstance(content, str):
                    continue
                try:
                    tree = ast.parse(content)
                except SyntaxError:
                    continue
                for node in ast.walk(tree):
                    mods = []
                    if isinstance(node, ast.Import):
                        mods = [a.name.split(".")[0] for a in node.names]
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        mods = [node.module.split(".")[0]]
                    for m in mods:
                        if m in PYTHON_STDLIB_MODULES or m in local_mods:
                            continue
                        pkg = PY_PACKAGE_IMPORT_ALIASES.get(m.lower(), m.lower().replace("_", "-"))
                        if pkg not in existing_names:
                            existing_lines.append(required_defaults.get(pkg, pkg))
                            existing_names.add(pkg)
            if existing_lines:
                files[req_key] = "\n".join(existing_lines) + "\n"

    @classmethod
    async def _attempt_ai_repair_pass(
        cls,
        clean_title: str,
        stack_profile: str,
        files: Dict[str, str],
        validation: ValidationReport,
        blueprint: Dict[str, Any],
    ) -> Dict[str, str]:
        """Targeted AI completion/repair pass for missing, truncated, or syntactically invalid files."""
        issue_lines = [f"- [{e['file']}] {e['type']}: {e['message']}" for e in validation.errors[:12]]
        existing_list = sorted(files.keys())
        prompt = f"""You are a Principal Full-Stack Engineer fixing validation errors in generated project '{clean_title}' (framework: {stack_profile}).

Existing files in workspace: {existing_list}
Errors detected during pre-persist validation:
{chr(10).join(issue_lines)}

For every broken, truncated, or missing file listed above, output the COMPLETE fixed replacement file content so all syntax checks, imports, and required manifest files pass cleanly.
Output ONLY a raw valid JSON object mapping relative file paths to full file content strings."""
        ai_res: AICallResult = await invoke_ai_detailed(
            prompt,
            system_prompt="Return ONLY a valid JSON object mapping relative file paths to complete valid source code strings. No explanations.",
            temperature=0.15,
            max_tokens=10240,
            timeout_seconds=90.0,
            max_retries=1,
            json_mode=True,
        )
        if not ai_res.ok:
            return files
        parsed = parse_ai_files_response(ai_res.content, finish_reason=ai_res.finish_reason)
        if parsed.files:
            for k, v in parsed.files.items():
                safe, norm = is_safe_workspace_relpath(k)
                if safe and isinstance(v, str) and v.strip():
                    files[norm] = v
        return files

    @classmethod
    async def generate_project_source_files_with_ai(
        cls,
        project_name: str,
        blueprint: Dict[str, Any],
        tech_stack: Optional[Dict[str, Any]] = None,
        custom_instructions: Optional[str] = None,
        strict_ai_errors: bool = False,
    ) -> Dict[str, str]:
        """Generate source code via LLM when available, falling back deterministically."""
        files, _ = await cls._generate_project_source_files_with_ai_meta(
            project_name=project_name,
            blueprint=blueprint,
            tech_stack=tech_stack,
            custom_instructions=custom_instructions,
            strict_ai_errors=strict_ai_errors,
        )
        return files

    @classmethod
    async def _generate_project_source_files_with_ai_meta(
        cls,
        project_name: str,
        blueprint: Dict[str, Any],
        tech_stack: Optional[Dict[str, Any]] = None,
        custom_instructions: Optional[str] = None,
        strict_ai_errors: bool = False,
    ) -> tuple[Dict[str, str], bool]:
        """
        Generate complete, validated project source files via multi-stage AI synthesis
        with truncation detection, targeted repair passes, and safe deterministic fallback.
        Returns (files_dict, ai_succeeded).
        """
        bp = blueprint if isinstance(blueprint, dict) else {}
        if isinstance(blueprint, str):
            try:
                bp = json.loads(blueprint)
            except Exception:
                bp = {}

        if not settings.ai_configured:
            logger.info("AI provider not configured; synthesizing codebase via deterministic blueprint engine.")
            return cls.generate_project_source_files(project_name, bp, custom_instructions=custom_instructions), False

        clean_title = (project_name or "Autonomous System").replace("'", "").strip()
        desc = (bp.get("detailed_context") or bp.get("problem_statement") or bp.get("project_description") or clean_title).strip()
        stack = tech_stack or bp.get("tech_stack") or {}
        db_schema = bp.get("database_schema") or []
        api_endpoints = bp.get("api_endpoints") or bp.get("api_contracts") or []
        features = bp.get("mvp_features") or bp.get("core_features") or []

        stack_profile = infer_stack_profile(tech_stack=stack, blueprint=bp, custom_instructions=custom_instructions)
        schema_str = json.dumps(db_schema, indent=2) if db_schema else "Standard entities table with id, title, status, created_at"
        api_str = json.dumps(api_endpoints, indent=2) if api_endpoints else "REST endpoints: GET /api/v1/health and domain CRUD"
        stack_str = json.dumps(stack, indent=2) if stack else "FastAPI + SQLite + Modern Responsive UI"
        features_str = "\n".join(f"- {f}" for f in features) if features else "- Complete domain CRUD workflow\n- Responsive UI"

        system_prompt = (
            "You are a Principal Full-Stack Software Engineer. "
            "You write complete, bug-free, runnable files with zero TODOs, zero placeholders, and zero omitted code sections. "
            "Output ONLY a valid JSON object mapping relative file paths to full file contents."
        )

        prompts = cls._build_stage_prompts(
            clean_title=clean_title,
            desc=desc,
            stack_profile=stack_profile,
            stack_str=stack_str,
            schema_str=schema_str,
            api_str=api_str,
            features_str=features_str,
            custom_instructions=custom_instructions,
        )

        assembled: Dict[str, str] = {}
        stage_errors: List[str] = []

        # Run multi-stage generation (core/backend first, then frontend UI contextually informed by backend endpoints)
        for idx, spec in enumerate(prompts):
            stage_name = spec["stage"]
            stage_prompt = spec["prompt"]
            if idx > 0 and assembled:
                stage_prompt += f"\n\nAlready generated Stage 1 files (do not duplicate or conflict): {sorted(assembled.keys())}"

            ai_res = await invoke_ai_detailed(
                stage_prompt,
                system_prompt=system_prompt,
                temperature=0.2,
                max_tokens=12288,
                timeout_seconds=90.0,
                max_retries=2,
                json_mode=True,
            )

            if not ai_res.ok:
                msg = f"{stage_name}: {ai_res.error or 'Empty AI response'}"
                logger.warning("AI generation stage %s failed: %s", stage_name, msg)
                stage_errors.append(msg)
                continue

            parsed = parse_ai_files_response(ai_res.content, finish_reason=ai_res.finish_reason)
            if parsed.truncated:
                logger.warning("AI response truncated in %s: %s", stage_name, parsed.truncation_reasons)
                stage_errors.extend(parsed.truncation_reasons)

            for raw_k, content in parsed.files.items():
                safe, norm_k = is_safe_workspace_relpath(raw_k)
                if safe and isinstance(content, str) and content.strip():
                    # Do not keep individually truncated/broken entries over valid ones
                    if not (parsed.truncated and any(norm_k in r for r in parsed.truncation_reasons)):
                        assembled[norm_k] = content

        if assembled:
            assembled = cls._repair_python_string_in_memory(assembled)
            cls._ensure_critical_dependencies(assembled, stack_profile)

            validation = validate_workspace_files(assembled, expected_profile=stack_profile)
            if not validation.valid:
                logger.info("Running targeted AI repair pass for %d validation errors.", len(validation.errors))
                assembled = await cls._attempt_ai_repair_pass(clean_title, stack_profile, assembled, validation, bp)
                assembled = cls._repair_python_string_in_memory(assembled)
                cls._ensure_critical_dependencies(assembled, stack_profile)
                validation = validate_workspace_files(assembled, expected_profile=stack_profile)

            # For Python/FastAPI profile, backfill missing standard files from deterministic engine cleanly
            if stack_profile == "fastapi_static" and not validation.valid:
                fallback_files = cls.generate_project_source_files(project_name, bp, custom_instructions=custom_instructions)
                bad_files = {e["file"] for e in validation.errors} | set(validation.missing_files)
                for req_key in list(bad_files) + ["requirements.txt", "test_suite.py", ".gitignore", "server.py", "database.py", "models.py", "index.html", "styles.css", "app.js"]:
                    if req_key in fallback_files and (req_key not in assembled or req_key in bad_files):
                        assembled[req_key] = fallback_files[req_key]
                cls._ensure_critical_dependencies(assembled, stack_profile)
                validation = validate_workspace_files(assembled, expected_profile=stack_profile)

            if validation.valid:
                logger.info(
                    "Multi-stage AI build succeeded (%d files, framework=%s).",
                    len(assembled),
                    validation.detected_framework,
                )
                return assembled, True

            if strict_ai_errors:
                raise WorkspaceGenerationError(
                    "Generated files failed validation after recovery attempts.",
                    status_code=422,
                    error_code="VALIDATION_FAILED",
                    stage="validation",
                    diagnostics={"validation": validation.to_dict(), "stage_errors": stage_errors},
                )

        # Deterministic safe fallback ONLY if stack is supported cleanly by WebsiteGenerator
        if stage_errors and strict_ai_errors and stack_profile != "fastapi_static":
            raise WorkspaceGenerationError(
                f"AI code synthesis failed for stack '{stack_profile}': {stage_errors[0]}",
                status_code=502,
                error_code="AI_SYNTHESIS_FAILED",
                stage="generation",
                diagnostics={"stage_errors": stage_errors, "profile": stack_profile},
            )

        logger.info("Falling back to deterministic blueprint synthesizer (%s).", "; ".join(stage_errors) or "incomplete AI output")
        return cls.generate_project_source_files(project_name, bp, custom_instructions=custom_instructions), False

    async def build_and_persist_workspace(
        self,
        db: AsyncSession,
        project_id: str,
        project_name: str,
        blueprint: Dict[str, Any],
        tech_stack: Optional[Dict[str, Any]] = None,
        custom_instructions: Optional[str] = None,
        use_ai: bool = True,
        preserve_existing_user_files: bool = True,
    ) -> Dict[str, Any]:
        """
        Generate, validate, snapshot existing user work, and atomically persist workspace files to disk + DB.
        Never leaves partial/invalid files on disk or in DB if validation or persistence fails.
        """
        workspace_dir = self.get_workspace_dir(project_id, project_name)
        ai_generated = False

        if use_ai and settings.ai_configured:
            files, ai_generated = await self._generate_project_source_files_with_ai_meta(
                project_name=project_name,
                blueprint=blueprint,
                tech_stack=tech_stack,
                custom_instructions=custom_instructions,
            )
        else:
            files = self.generate_project_source_files(project_name, blueprint, custom_instructions=custom_instructions)

        files = self._repair_python_string_in_memory(dict(files))
        expected_profile = infer_stack_profile(tech_stack=tech_stack, blueprint=blueprint, custom_instructions=custom_instructions, existing_files=files)
        self._ensure_critical_dependencies(files, expected_profile)

        validation = validate_workspace_files(files, expected_profile=expected_profile)
        if not validation.valid:
            raise WorkspaceGenerationError(
                f"Generated workspace failed pre-commit validation: {validation.errors[0]['message']}",
                status_code=422,
                error_code="WORKSPACE_VALIDATION_FAILED",
                stage="validation",
                diagnostics=validation.to_dict(),
            )

        # Normalize safe path map before touching disk or DB
        validated_files: Dict[str, str] = {}
        for raw_path, content in files.items():
            safe, norm_or_err = is_safe_workspace_relpath(raw_path)
            if not safe:
                raise WorkspaceGenerationError(
                    norm_or_err,
                    status_code=400,
                    error_code="UNSAFE_PATH",
                    stage="validation",
                )
            validated_files[norm_or_err] = content

        # Protect existing user files: create versioned snapshot before updating non-empty workspace
        existing_on_disk = (
            any(
                f.is_file() and ".history" not in f.relative_to(workspace_dir).parts
                for f in workspace_dir.rglob("*")
            )
            if workspace_dir.exists()
            else False
        )
        snapshot_version = None
        if existing_on_disk:
            try:
                snap_entry = code_modification_engine.create_snapshot(
                    workspace_dir,
                    "Pre-build snapshot protecting existing workspace files",
                    f"build-{project_id[:8]}",
                )
                snapshot_version = snap_entry.get("version")
            except Exception as snap_exc:
                logger.warning("Pre-build snapshot warning: %s", snap_exc)

        # Staged disk write + rollback backup for modified files
        backup_contents: Dict[str, Optional[str]] = {}
        staged_tmp_dir = Path(tempfile.mkdtemp(prefix="pp_stage_", dir=str(settings.SANDBOX_DIR)))

        try:
            # 1. Materialize all validated files in staging temp directory first
            for rel_path, content in validated_files.items():
                staged_file = staged_tmp_dir / rel_path
                staged_file.parent.mkdir(parents=True, exist_ok=True)
                staged_file.write_text(content, encoding="utf-8")

            # 2. Record originals for rollback and move/write into live workspace_dir
            workspace_dir.mkdir(parents=True, exist_ok=True)
            for rel_path, content in validated_files.items():
                live_target = (workspace_dir / rel_path).resolve()
                if not str(live_target).startswith(str(workspace_dir.resolve())):
                    raise WorkspaceGenerationError(
                        f"Resolved path outside workspace: '{rel_path}'",
                        status_code=400,
                        error_code="PATH_OUTSIDE_WORKSPACE",
                        stage="persistence",
                    )
                if live_target.exists() and live_target.is_file():
                    backup_contents[rel_path] = live_target.read_text(encoding="utf-8", errors="ignore")
                else:
                    backup_contents[rel_path] = None

                live_target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(staged_tmp_dir / rel_path, live_target)

            # 3. Sync ProjectFile DB rows inside transaction
            for rel_path, content in validated_files.items():
                res = await db.execute(
                    select(ProjectFile).where(
                        ProjectFile.project_id == project_id,
                        ProjectFile.path == rel_path,
                    )
                )
                existing_file = res.scalar_one_or_none()
                if existing_file:
                    existing_file.content = content
                    existing_file.language = _infer_lang(rel_path)
                    existing_file.version += 1
                else:
                    db.add(
                        ProjectFile(
                            project_id=project_id,
                            path=rel_path,
                            content=content,
                            language=_infer_lang(rel_path),
                            version=1,
                        )
                    )

            await db.commit()
        except WorkspaceGenerationError:
            await db.rollback()
            self._rollback_disk_writes(workspace_dir, backup_contents)
            raise
        except Exception as exc:
            await db.rollback()
            self._rollback_disk_writes(workspace_dir, backup_contents)
            logger.error("Transactional workspace persistence failed for %s: %s", project_id, exc, exc_info=True)
            raise WorkspaceGenerationError(
                f"Failed to persist workspace atomically: {type(exc).__name__}",
                status_code=500,
                error_code="PERSISTENCE_FAILED",
                stage="persistence",
                diagnostics={"reason": str(exc)[:300]},
            ) from exc
        finally:
            shutil.rmtree(staged_tmp_dir, ignore_errors=True)

        return {
            "workspace_dir": str(workspace_dir),
            "files_written": list(validated_files.keys()),
            "total_files": len(validated_files),
            "ai_generated": ai_generated,
            "detected_framework": validation.detected_framework,
            "validation": validation.to_dict(),
            "snapshot_version": snapshot_version,
            "preserved_existing": preserve_existing_user_files and existing_on_disk,
        }

    @staticmethod
    def _rollback_disk_writes(workspace_dir: Path, backup_contents: Dict[str, Optional[str]]) -> None:
        """Restore modified/created files on disk if staged commit aborted."""
        for rel_path, prev_content in backup_contents.items():
            target = workspace_dir / rel_path
            try:
                if prev_content is None:
                    target.unlink(missing_ok=True)
                else:
                    target.write_text(prev_content, encoding="utf-8")
            except Exception:
                pass

    @staticmethod
    def repair_server_syntax(server_file: Path) -> bool:
        """Self-repair syntax errors or unterminated string literals in server.py."""
        if not server_file.exists():
            return False
        try:
            code = server_file.read_text(encoding="utf-8")
            try:
                ast.parse(code)
                return True
            except SyntaxError:
                pass
            repaired_map = WorkspaceBuilder._repair_python_string_in_memory({server_file.name: code})
            repaired = repaired_map.get(server_file.name, code)
            try:
                ast.parse(repaired)
                server_file.write_text(repaired, encoding="utf-8")
                return True
            except SyntaxError:
                pass
        except Exception as exc:
            logger.warning("Server repair exception: %s", exc)
        return False

    @staticmethod
    async def run_workspace_tests(workspace_dir: Path) -> Dict[str, Any]:
        """Run framework-aware automated verification inside isolated workspace directory."""
        workspace_dir = Path(workspace_dir).resolve()
        if not workspace_dir.exists():
            return {"status": "error", "message": f"Workspace directory not found: {workspace_dir}", "passed": False}

        pkg_file = workspace_dir / "package.json"
        server_file = workspace_dir / "server.py"
        if pkg_file.exists() and not server_file.exists() and not (workspace_dir / "test_suite.py").exists():
            def _exec_js_tests(wdir: Path) -> Dict[str, Any]:
                try:
                    pkg_data = json.loads((wdir / "package.json").read_text(encoding="utf-8"))
                    scripts = pkg_data.get("scripts") or {}
                    npm_cmd = "npm.cmd" if sys.platform == "win32" else "npm"
                    if "test" in scripts and "no test specified" not in str(scripts["test"]).lower():
                        cmd = [npm_cmd, "test", "--", "--watchAll=false"] if "react-scripts" in str(scripts["test"]) else [npm_cmd, "test"]
                        res = subprocess.run(cmd, cwd=str(wdir), capture_output=True, text=True, timeout=60)
                        passed = res.returncode == 0
                        return {
                            "status": "passed" if passed else "failed",
                            "passed": passed,
                            "returncode": res.returncode,
                            "stdout": res.stdout or "",
                            "stderr": res.stderr or "",
                            "executed_at": datetime.now(timezone.utc).isoformat(),
                        }
                    # Otherwise run structural & multi-file syntax validation
                    disk_files = {
                        p.relative_to(wdir).as_posix(): p.read_text(encoding="utf-8", errors="ignore")
                        for p in wdir.rglob("*")
                        if p.is_file() and "node_modules" not in p.parts and ".next" not in p.parts and ".history" not in p.parts
                    }
                    report = validate_workspace_files(disk_files)
                    return {
                        "status": "passed" if report.valid else "failed",
                        "passed": report.valid,
                        "returncode": 0 if report.valid else 1,
                        "stdout": f"Validated {len(disk_files)} workspace files (framework={report.detected_framework}).",
                        "stderr": "; ".join(e["message"] for e in report.errors),
                        "validation": report.to_dict(),
                        "executed_at": datetime.now(timezone.utc).isoformat(),
                    }
                except Exception as exc:
                    return {"status": "error", "passed": False, "message": str(exc)}

            return await asyncio.to_thread(_exec_js_tests, workspace_dir)

        if server_file.exists():
            WorkspaceBuilder.repair_server_syntax(server_file)

        test_file = workspace_dir / "test_suite.py"
        if not test_file.exists():
            server_code = server_file.read_text(encoding="utf-8") if server_file.exists() else ""
            health_path = "/api/v1/health" if "/api/v1/health" in server_code else "/api/health"
            has_discrepancies = "/api/v1/discrepancies" in server_code
            has_process = "/api/process" in server_code

            test_content = [
                "from fastapi.testclient import TestClient",
                "from server import app",
                "",
                "client = TestClient(app)",
                "",
                "def test_health():",
                f'    resp = client.get("{health_path}")',
                "    assert resp.status_code == 200",
                '    assert resp.json().get("status") == "healthy"',
                "",
            ]
            if has_discrepancies:
                test_content.extend([
                    "def test_metrics():",
                    '    resp = client.get("/api/v1/metrics/summary")',
                    "    assert resp.status_code == 200",
                    '    assert "total_events" in resp.json()',
                    "",
                    "def test_discrepancies():",
                    '    resp = client.get("/api/v1/discrepancies")',
                    "    assert resp.status_code == 200",
                    "    assert len(resp.json()) >= 1",
                    "",
                ])
            elif has_process:
                test_content.extend([
                    "def test_process():",
                    '    resp = client.post("/api/process", json={"payload": "automated test execution"})',
                    "    assert resp.status_code == 200",
                    '    assert resp.json().get("status") == "completed"',
                    "",
                ])
            test_file.write_text("\n".join(test_content), encoding="utf-8")

        # Execute pytest synchronously in a background worker thread with sanitized environment (no host secrets)
        def _exec_pytest(wdir: Path) -> Dict[str, Any]:
            from backend.services.execution_engine import ExecutionEngine
            sanitized_env = ExecutionEngine.sanitize_environment(port=0, workspace_dir=wdir)
            try:
                res = subprocess.run(
                    [sys.executable, "-m", "pytest", "test_suite.py", "-v"],
                    cwd=str(wdir),
                    env=sanitized_env,
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
                stdout_str = res.stdout or ""
                stderr_str = res.stderr or ""
                passed = res.returncode == 0
                return {
                    "status": "passed" if passed else "failed",
                    "passed": passed,
                    "returncode": res.returncode,
                    "stdout": stdout_str,
                    "stderr": stderr_str,
                    "executed_at": datetime.now(timezone.utc).isoformat(),
                }
            except subprocess.TimeoutExpired:
                return {"status": "timeout", "passed": False, "message": "Tests timed out after 45 seconds."}
            except Exception as exc:
                return {"status": "error", "passed": False, "message": str(exc)}

        return await asyncio.to_thread(_exec_pytest, workspace_dir)
