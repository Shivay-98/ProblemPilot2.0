"""
ProblemPilot AI — Code Generation Parser, Manifest Validator & Multi-Language Verifier.

Responsibilities:
1. Parse AI model file outputs safely from JSON, fenced Markdown JSON, or labeled multi-file code fences.
2. Detect truncated/incomplete AI responses (unclosed fences/JSON, finish_reason=="length", placeholder stubs).
3. Infer target framework stack profile (fastapi_static, nextjs, react_vite, vue_vite, node_express, flask, django, static_html).
4. Validate required project manifest files, entrypoints, dependencies, and relative local imports.
5. Validate syntax per file type:
   - Python via ast.parse()
   - JSON via json.loads() + package.json structural check
   - JavaScript / JSX / TypeScript / TSX via Node `--check` (for JS) / structural lexer & brace/string balance + truncation detector
   - HTML basic tag sanity & CSS balanced brace check
"""
from __future__ import annotations

import ast
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Matches both ```python:path/to/file.py and headings before code fences:
# ### `src/App.tsx`  or  File: `server.py`  or  **`server.py`**
_HEADER_PATH_RE = re.compile(
    r"^(?:(?:#{1,6}\s*)|(?:\*{1,2})|(?:File\s*:\s*))?`?([A-Za-z0-9_.\-/\\]+\.[A-Za-z0-9]{1,10})`?\s*\*{0,2}:?\s*$"
)
_INLINE_FENCE_PATH_RE = re.compile(
    r"^```(?:[A-Za-z0-9_+-]+)?\s*(?:[:=]|\s+)?([A-Za-z0-9_.\-/\\]+\.[A-Za-z0-9]{1,10})?\s*$"
)

_TRUNCATION_MARKERS = (
    "// ... rest of",
    "# ... rest of",
    "/* ... rest of",
    "// rest of code",
    "# rest of the code",
    "// TODO: implement rest",
    "# TODO: complete the rest",
    "... (truncated)",
    "[truncated]",
)

_RESTRICTED_PATHS = {".env", ".env.local", ".env.production", "app.db", "problem2project.db"}
_RESTRICTED_PREFIXES = (".git/", ".history/", "__pycache__/", "node_modules/", ".venv/")

PYTHON_STDLIB_MODULES = {
    "abc", "argparse", "ast", "asyncio", "base64", "collections", "contextlib",
    "copy", "csv", "dataclasses", "datetime", "decimal", "enum", "functools",
    "glob", "hashlib", "hmac", "http", "importlib", "inspect", "io", "itertools",
    "json", "logging", "math", "mimetypes", "os", "pathlib", "random", "re",
    "secrets", "shutil", "signal", "socket", "sqlite3", "ssl", "statistics",
    "string", "subprocess", "sys", "tempfile", "threading", "time", "traceback",
    "typing", "unittest", "urllib", "uuid", "warnings", "weakref", "zipfile",
}

PY_PACKAGE_IMPORT_ALIASES = {
    "fastapi": "fastapi",
    "uvicorn": "uvicorn",
    "pydantic": "pydantic",
    "sqlalchemy": "sqlalchemy",
    "httpx": "httpx",
    "pytest": "pytest",
    "flask": "flask",
    "django": "django",
    "starlette": "fastapi",
    "bs4": "beautifulsoup4",
    "jose": "python-jose",
    "jwt": "pyjwt",
    "dotenv": "python-dotenv",
    "yaml": "pyyaml",
    "pil": "pillow",
    "cv2": "opencv-python",
    "sklearn": "scikit-learn",
}


@dataclass
class ParseFilesResult:
    files: Dict[str, str] = field(default_factory=dict)
    truncated: bool = False
    truncation_reasons: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    format_detected: str = "none"


@dataclass
class ValidationReport:
    valid: bool = True
    detected_framework: str = "unknown"
    errors: List[Dict[str, str]] = field(default_factory=list)
    warnings: List[Dict[str, str]] = field(default_factory=list)
    missing_files: List[str] = field(default_factory=list)
    truncated_files: List[str] = field(default_factory=list)
    dependency_issues: List[str] = field(default_factory=list)
    import_issues: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "valid": self.valid,
            "detected_framework": self.detected_framework,
            "errors": self.errors,
            "warnings": self.warnings,
            "missing_files": self.missing_files,
            "truncated_files": self.truncated_files,
            "dependency_issues": self.dependency_issues,
            "import_issues": self.import_issues,
        }


def normalize_relative_path(raw_path: str) -> str:
    """Normalize slash formatting and strip leading ./ cleanly."""
    clean = (raw_path or "").strip().replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


def is_safe_workspace_relpath(raw_path: str) -> Tuple[bool, str]:
    """Validate path has no traversal, absolute anchor, null bytes, or sensitive system paths."""
    if not raw_path or not isinstance(raw_path, str):
        return False, "Empty or non-string file path"
    if "\x00" in raw_path:
        return False, "Null byte in file path"
    norm = normalize_relative_path(raw_path)
    if not norm or norm.endswith("/"):
        return False, f"Invalid file path '{raw_path}'"
    p = Path(raw_path.strip())
    if p.is_absolute() or (len(norm) >= 2 and norm[1] == ":"):
        return False, f"Absolute path not permitted: '{raw_path}'"
    parts = [part for part in norm.split("/") if part]
    if ".." in parts or "." in parts:
        return False, f"Path traversal segment '..' not permitted: '{raw_path}'"
    lower = norm.lower()
    if lower in _RESTRICTED_PATHS or any(lower.startswith(pref) for pref in _RESTRICTED_PREFIXES):
        return False, f"Restricted workspace path '{norm}' cannot be written by generator"
    if lower.endswith((".pem", ".key", ".pyc")):
        return False, f"Restricted binary/secret extension in '{norm}'"
    return True, norm


def _has_balanced_json_delimiters(text: str) -> bool:
    """Check whether JSON text ends cleanly with closed strings/braces/brackets."""
    stripped = text.strip()
    if not stripped:
        return False
    depth = 0
    in_str = False
    escape = False
    started = False
    for ch in stripped:
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
            started = True
        elif ch in "}]":
            depth -= 1
            if depth < 0:
                return False
    return started and depth == 0 and not in_str


def _extract_balanced_json_slice(text: str) -> Optional[str]:
    """Find outermost balanced {...} JSON object ignoring braces inside string literals."""
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_str = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]
    return None


def _coerce_file_map(raw_obj: Any) -> Dict[str, str]:
    """Convert raw parsed dict (including {'files': ...} or list of {path, content}) into {path: str}."""
    out: Dict[str, str] = {}
    if not isinstance(raw_obj, dict):
        return out

    # Support wrapper schema {"files": {...}} or {"files": [{"path": ..., "content": ...}]}
    candidate = raw_obj
    if "files" in raw_obj and len(raw_obj) <= 5:
        inner = raw_obj["files"]
        if isinstance(inner, dict):
            candidate = inner
        elif isinstance(inner, list):
            for entry in inner:
                if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                    val = entry.get("content", "")
                    if isinstance(val, (dict, list)):
                        val = json.dumps(val, indent=2)
                    elif val is not None:
                        out[entry["path"]] = str(val)
            return out

    for key, val in candidate.items():
        if not isinstance(key, str):
            continue
        # Skip non-file metadata keys when wrapper leaked top-level fields
        if key in {"status", "notes", "summary", "detected_framework", "message"} and not isinstance(val, str):
            continue
        if isinstance(val, (dict, list)):
            # package.json or config accidentally emitted as object rather than JSON string
            if key.endswith(".json"):
                out[key] = json.dumps(val, indent=2)
            elif key == "files":
                nested = _coerce_file_map(val)
                out.update(nested)
            else:
                out[key] = json.dumps(val, indent=2)
        elif val is None:
            continue
        else:
            out[key] = str(val)
    return out


def _extract_labeled_fences(text: str) -> Tuple[Dict[str, str], bool]:
    """
    Parse multi-file markdown fences like:
    ### `server.py`
    ```python
    ...
    ```
    or ```python:server.py
    Returns (files_dict, has_unclosed_fence).
    """
    lines = text.splitlines()
    files: Dict[str, str] = {}
    current_path: Optional[str] = None
    candidate_header_path: Optional[str] = None
    in_fence = False
    buf: List[str] = []

    for line in lines:
        stripped = line.strip()
        if not in_fence:
            if stripped.startswith("```"):
                m = _INLINE_FENCE_PATH_RE.match(stripped)
                inline_path = m.group(1) if m else None
                chosen = inline_path or candidate_header_path
                in_fence = True
                current_path = chosen
                buf = []
                candidate_header_path = None
            else:
                hm = _HEADER_PATH_RE.match(stripped)
                if hm:
                    candidate_header_path = hm.group(1)
                elif stripped:
                    # Keep candidate only if immediately preceding or file indicator
                    if len(stripped) > 120:
                        candidate_header_path = None
        else:
            if stripped == "```":
                in_fence = False
                if current_path:
                    files[current_path] = "\n".join(buf)
                current_path = None
                buf = []
            else:
                buf.append(line)

    unclosed = in_fence
    return files, unclosed


def _detect_file_truncation(path: str, content: str) -> Optional[str]:
    """Heuristically detect incomplete/truncated source file content."""
    if not content or not content.strip():
        return f"File '{path}' is empty"

    lower = content.lower()
    for marker in _TRUNCATION_MARKERS:
        if marker in lower:
            return f"File '{path}' contains truncation placeholder ('{marker}')"

    ext = Path(path).suffix.lower()
    stripped = content.rstrip()
    if ext == ".json":
        try:
            json.loads(stripped)
        except json.JSONDecodeError as e:
            return f"JSON file '{path}' appears incomplete/invalid: {e.msg}"
    elif ext in (".html", ".htm"):
        if "<html" in lower and "</html>" not in lower:
            return f"HTML file '{path}' is truncated before </html>"
    elif ext in (".js", ".jsx", ".ts", ".tsx", ".mjs"):
        if not _check_code_delimiters_balanced(content, is_jsx=ext in (".jsx", ".tsx")):
            return f"JS/TS file '{path}' has unclosed braces/brackets/quotes (likely truncated)"
    return None


def _looks_like_file_map(coerced: Dict[str, str]) -> bool:
    """Ensure parsed JSON dict actually maps file paths rather than a config object like package.json."""
    if not coerced:
        return False
    special_files = {"dockerfile", "makefile", "procfile", "rakefile"}
    return any(
        "." in k or "/" in k or k.lower() in special_files
        for k in coerced
    )


def parse_ai_files_response(
    raw_text: Optional[str],
    finish_reason: Optional[str] = None,
) -> ParseFilesResult:
    """
    Parse an AI model response containing generated workspace files.
    Detects JSON, JSON fences, labeled markdown code blocks, and truncation conditions.
    """
    result = ParseFilesResult()
    if finish_reason and finish_reason.lower() in ("length", "max_tokens", "max_output_tokens"):
        result.truncated = True
        result.truncation_reasons.append(f"AI completion ended with finish_reason='{finish_reason}'")

    if not raw_text or not isinstance(raw_text, str) or not raw_text.strip():
        result.errors.append("AI returned an empty response.")
        return result

    cleaned = raw_text.strip()

    # Check unclosed markdown fences globally
    fence_count = cleaned.count("```")
    if fence_count % 2 == 1:
        result.truncated = True
        result.truncation_reasons.append("Response contains an unclosed markdown code fence (```)")

    # 1. Direct JSON object parse
    try:
        parsed = json.loads(cleaned)
        coerced = _coerce_file_map(parsed)
        if _looks_like_file_map(coerced):
            result.files = coerced
            result.format_detected = "json"
            return _annotate_file_truncation(result)
    except json.JSONDecodeError:
        pass

    # 2. Check multi-file labeled markdown code blocks BEFORE single ```json``` blocks
    # so responses like ### `app.py` + ### `config.json` are not misclassified as markdown_json.
    fenced_files, unclosed = _extract_labeled_fences(cleaned)
    if len(fenced_files) >= 2:
        if unclosed:
            result.truncated = True
            result.truncation_reasons.append("Unclosed file block while parsing multi-file markdown output")
        result.files = fenced_files
        result.format_detected = "multi_file_fences"
        return _annotate_file_truncation(result)

    # 3. Extract JSON from ```json ... ``` fenced blocks
    json_blocks = re.findall(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned, re.IGNORECASE)
    for block in json_blocks:
        try:
            parsed = json.loads(block.strip())
            coerced = _coerce_file_map(parsed)
            if _looks_like_file_map(coerced):
                result.files = coerced
                result.format_detected = "markdown_json"
                return _annotate_file_truncation(result)
        except json.JSONDecodeError:
            pass

    # 4. Extract outermost balanced JSON {...} block ignoring leading/trailing text
    balanced_slice = _extract_balanced_json_slice(cleaned)
    if balanced_slice:
        try:
            parsed = json.loads(balanced_slice)
            coerced = _coerce_file_map(parsed)
            if _looks_like_file_map(coerced):
                result.files = coerced
                result.format_detected = "extracted_json"
                return _annotate_file_truncation(result)
        except json.JSONDecodeError:
            pass

    # 5. Single labeled markdown code block fallback
    if fenced_files:
        if unclosed:
            result.truncated = True
            result.truncation_reasons.append("Unclosed file block while parsing multi-file markdown output")
        result.files = fenced_files
        result.format_detected = "multi_file_fences"
        return _annotate_file_truncation(result)

    # 6. If raw text began JSON `{` but failed balanced extraction -> truncated JSON!
    if "{" in cleaned and not _has_balanced_json_delimiters(cleaned[cleaned.find("{") :]):
        result.truncated = True
        result.truncation_reasons.append("JSON output truncated before closing brace")

    result.errors.append("Unable to parse structured file map from AI response.")
    return result


def _annotate_file_truncation(result: ParseFilesResult) -> ParseFilesResult:
    for path, content in result.files.items():
        reason = _detect_file_truncation(path, content)
        if reason:
            result.truncated = True
            result.truncation_reasons.append(reason)
    return result


def _check_code_delimiters_balanced(code: str, *, is_jsx: bool = False) -> bool:
    """
    Fast lexical checker for JS/TS/CSS ensuring (), [], {} are balanced.
    For JSX/TSX, apostrophes/quotes inside JSX element text (>Don't crash<) are tolerated.
    """
    stack: List[str] = []
    pairs = {"(": ")", "[": "]", "{": "}"}
    closing = {")", "]", "}"}
    i = 0
    n = len(code)
    state = "code"  # code | sq | dq | bq | line_cmt | block_cmt

    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ""

        if state == "line_cmt":
            if ch == "\n":
                state = "code"
            i += 1
            continue
        if state == "block_cmt":
            if ch == "*" and nxt == "/":
                state = "code"
                i += 2
            else:
                i += 1
            continue
        if state in ("sq", "dq"):
            if ch == "\\":
                i += 2
                continue
            if (state == "sq" and ch == "'") or (state == "dq" and ch == '"'):
                state = "code"
            elif ch == "\n":
                if is_jsx:
                    # Unclosed quote inside JSX text node (e.g. Don't); reset safely
                    state = "code"
                else:
                    return False
            i += 1
            continue
        if state == "bq":
            if ch == "\\":
                i += 2
                continue
            if ch == "`":
                state = "code"
            i += 1
            continue

        # In normal code
        if ch == "/" and nxt == "/":
            state = "line_cmt"
            i += 2
            continue
        if ch == "/" and nxt == "*":
            state = "block_cmt"
            i += 2
            continue
        if ch == "'":
            prev_ch = code[i - 1] if i > 0 else ""
            if is_jsx and prev_ch.isalnum() and nxt.isalnum():
                # Contraction inside JSX text (e.g., it's, don't)
                i += 1
                continue
            state = "sq"
            i += 1
            continue
        if ch == '"':
            state = "dq"
            i += 1
            continue
        if ch == "`":
            state = "bq"
            i += 1
            continue
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in closing:
            if not stack or stack[-1] != ch:
                return False
            stack.pop()
        i += 1

    return state in ("code", "line_cmt") and len(stack) == 0


def infer_stack_profile(
    tech_stack: Optional[Dict[str, Any]] = None,
    blueprint: Optional[Dict[str, Any]] = None,
    custom_instructions: Optional[str] = None,
    existing_files: Optional[Dict[str, str]] = None,
) -> str:
    """
    Determine canonical project runtime profile:
    nextjs | react_vite | vue_vite | node_express | flask | django | fastapi_static | static_html
    """
    # 1. Inspect existing files first when workspace already exists
    if existing_files:
        paths = {normalize_relative_path(p).lower(): c for p, c in existing_files.items()}
        pkg_raw = paths.get("package.json") or paths.get("frontend/package.json")
        has_server_py = any(p in paths for p in ("server.py", "backend/server.py", "backend/main.py", "app.py", "main.py"))
        if pkg_raw:
            try:
                pkg = json.loads(pkg_raw)
                deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
                if "next" in deps:
                    return "nextjs"
                if "vue" in deps:
                    return "vue_vite"
                if "vite" in deps or "react" in deps:
                    return "react_vite"
                if "express" in deps or "fastify" in deps or "koa" in deps:
                    return "node_express"
            except Exception:
                pass
        if has_server_py:
            for py_candidate in ("server.py", "app.py", "main.py", "backend/main.py", "backend/server.py"):
                code = paths.get(py_candidate, "")
                if "Flask(" in code:
                    return "flask"
                if "FastAPI(" in code or "Starlette(" in code:
                    return "fastapi_static"
            if "manage.py" in paths:
                return "django"
            return "fastapi_static"
        if "index.html" in paths:
            return "static_html"

    # 2. Inspect declared tech stack + blueprint metadata
    bp = blueprint if isinstance(blueprint, dict) else {}
    raw_stack = tech_stack or bp.get("tech_stack") or {}
    parts = [json.dumps(raw_stack, default=str)]
    if custom_instructions:
        parts.append(custom_instructions)
    combined = " ".join(parts).lower()

    has_fastapi_hint = any(k in combined for k in ("fastapi", "uvicorn", "python 3.", "django", "flask"))
    if "next.js" in combined or "nextjs" in combined:
        return "nextjs" if not has_fastapi_hint else "fastapi_static"
    if "express" in combined or "node.js" in combined:
        return "node_express"
    if "django" in combined:
        return "django"
    if "flask" in combined:
        return "flask"
    if "vue" in combined and "vite" in combined and not has_fastapi_hint:
        return "vue_vite"
    if ("react" in combined or "vite" in combined) and not has_fastapi_hint:
        return "react_vite"
    return "fastapi_static"


def _find_typescript_module() -> Optional[str]:
    """Locate an installed TypeScript compiler package without inventing external dependencies."""
    from backend.config import settings
    candidates = [
        settings.BASE_DIR.parent / "web" / "node_modules" / "typescript",
        settings.BASE_DIR / "web" / "node_modules" / "typescript",
    ]
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return None


def _check_ts_syntax_with_node(file_path: str, content: str) -> Optional[str]:
    """Parse .ts/.tsx/.jsx via Node TypeScript compiler API if available on host."""
    node_bin = shutil.which("node")
    ts_mod = _find_typescript_module()
    if not node_bin or not ts_mod:
        return None
    ext = Path(file_path).suffix.lower()
    if ext not in (".ts", ".tsx", ".jsx"):
        return None

    script = (
        "const fs = require('fs');"
        "const ts = require(process.argv[1]);"
        "const fileName = process.argv[2];"
        "const code = fs.readFileSync(0, 'utf8');"
        "const kind = fileName.endsWith('.tsx') ? ts.ScriptKind.TSX : fileName.endsWith('.jsx') ? ts.ScriptKind.JSX : ts.ScriptKind.TS;"
        "const res = ts.transpileModule(code, { fileName, reportDiagnostics: true, compilerOptions: { jsx: ts.JsxEmit.Preserve, target: ts.ScriptTarget.ESNext } });"
        "const sf = ts.createSourceFile(fileName, code, ts.ScriptTarget.Latest, true, kind);"
        "const diags = [...(sf.parseDiagnostics || []), ...(res.diagnostics || [])].filter(d => d.category === ts.DiagnosticCategory.Error);"
        "if (diags.length > 0) {"
        "  const d = diags[0];"
        "  const pos = d.start !== undefined ? sf.getLineAndCharacterOfPosition(d.start) : { line: 0, character: 0 };"
        "  const msg = ts.flattenDiagnosticMessageText(d.messageText, ' ');"
        "  console.error(`Line ${pos.line + 1}: ${msg}`);"
        "  process.exit(1);"
        "}"
    )
    try:
        proc = subprocess.run(
            [node_bin, "-e", script, ts_mod, file_path],
            input=content,
            capture_output=True,
            text=True,
            timeout=8,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "TypeScript parse error").strip()
            return err[:300]
    except Exception:
        return None
    return None


def _check_node_js_syntax(file_path: str, content: str) -> Optional[str]:
    """Use `node --check` on plain .js/.mjs/.cjs files when node is present on PATH."""
    node_bin = shutil.which("node")
    if not node_bin:
        return None
    ext = Path(file_path).suffix.lower()
    if ext not in (".js", ".mjs", ".cjs"):
        return None
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=ext, delete=False, encoding="utf-8") as tmp:
            tmp.write(content)
            tmp_path = tmp.name
        proc = subprocess.run(
            [node_bin, "--check", tmp_path],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "Syntax check failed").strip()
            err = err.replace(tmp_path, file_path)
            return err[:300]
    except Exception:
        return None
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return None


def validate_single_file(file_path: str, content: Any) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """Validate path safety, content type, syntax, and obvious truncation in one file."""
    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []

    safe, reason_or_norm = is_safe_workspace_relpath(file_path)
    if not safe:
        errors.append({"file": str(file_path), "type": "path_security", "message": reason_or_norm})
        return errors, warnings

    norm_path = reason_or_norm
    if not isinstance(content, str):
        errors.append({"file": norm_path, "type": "invalid_content", "message": f"Content must be string, got {type(content).__name__}"})
        return errors, warnings

    if "\x00" in content:
        errors.append({"file": norm_path, "type": "binary_content", "message": "Binary null bytes are not valid source code"})
        return errors, warnings

    if not content.strip():
        errors.append({"file": norm_path, "type": "empty_file", "message": "File content is empty"})
        return errors, warnings

    ext = Path(norm_path).suffix.lower()
    if ext == ".py":
        try:
            ast.parse(content, filename=norm_path)
        except SyntaxError as exc:
            errors.append({
                "file": norm_path,
                "type": "python_syntax_error",
                "message": f"Line {exc.lineno}: {exc.msg}",
            })
    elif ext == ".json":
        try:
            parsed_json = json.loads(content)
            if norm_path.endswith("package.json"):
                if not isinstance(parsed_json, dict) or not isinstance(parsed_json.get("scripts", {}), dict):
                    errors.append({
                        "file": norm_path,
                        "type": "manifest_error",
                        "message": "package.json must be a JSON object with a scripts dictionary",
                    })
        except json.JSONDecodeError as exc:
            errors.append({
                "file": norm_path,
                "type": "json_syntax_error",
                "message": f"Line {exc.lineno} col {exc.colno}: {exc.msg}",
            })
    elif ext in (".js", ".mjs", ".cjs"):
        node_err = _check_node_js_syntax(norm_path, content)
        if node_err:
            errors.append({"file": norm_path, "type": "js_syntax_error", "message": node_err})
        elif not shutil.which("node") and not _check_code_delimiters_balanced(content, is_jsx=False):
            errors.append({
                "file": norm_path,
                "type": "js_ts_syntax_error",
                "message": "Unbalanced brackets, braces, parentheses, or unclosed string literal",
            })
    elif ext in (".ts", ".tsx", ".jsx"):
        ts_err = _check_ts_syntax_with_node(norm_path, content)
        if ts_err:
            errors.append({"file": norm_path, "type": "ts_syntax_error", "message": ts_err})
        elif not _find_typescript_module() and not _check_code_delimiters_balanced(content, is_jsx=ext in (".tsx", ".jsx")):
            errors.append({
                "file": norm_path,
                "type": "js_ts_syntax_error",
                "message": "Unbalanced brackets, braces, parentheses, or unclosed string literal",
            })
    elif ext == ".css":
        if not _check_code_delimiters_balanced(content, is_jsx=False):
            warnings.append({"file": norm_path, "type": "css_warning", "message": "CSS delimiters appear unbalanced"})
    elif norm_path == "requirements.txt":
        for idx, line in enumerate(content.splitlines(), 1):
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("-r "):
                continue
            if "{" in s or "}" in s or "```" in s or "def " in s:
                errors.append({
                    "file": norm_path,
                    "type": "requirements_syntax_error",
                    "message": f"Line {idx} does not look like a valid pip requirement: '{s[:60]}'",
                })

    trunc_issue = _detect_file_truncation(norm_path, content)
    if trunc_issue and not any(e["file"] == norm_path for e in errors):
        errors.append({"file": norm_path, "type": "truncated_file", "message": trunc_issue})

    return errors, warnings


def _parse_requirements_names(req_text: str) -> set[str]:
    names: set[str] = set()
    for line in req_text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("-"):
            continue
        pkg = re.split(r"[<>=!~;\[\s]", s, maxsplit=1)[0].strip().lower()
        if pkg:
            names.add(pkg.replace("_", "-"))
    return names


def _resolve_relative_js_import(importer_path: str, spec: str, all_paths: set[str]) -> bool:
    if not spec.startswith("."):
        return True
    base = (Path(importer_path).parent / spec)
    norm_base = os.path.normpath(base.as_posix()).replace("\\", "/")
    if norm_base.startswith("../"):
        return False
    candidates = [
        norm_base,
        f"{norm_base}.ts",
        f"{norm_base}.tsx",
        f"{norm_base}.js",
        f"{norm_base}.jsx",
        f"{norm_base}.mjs",
        f"{norm_base}.json",
        f"{norm_base}.css",
        f"{norm_base}/index.ts",
        f"{norm_base}/index.tsx",
        f"{norm_base}/index.js",
        f"{norm_base}/index.jsx",
    ]
    return any(c in all_paths for c in candidates)


def validate_workspace_files(
    files: Dict[str, Any],
    *,
    expected_profile: Optional[str] = None,
    require_runnable_manifest: bool = True,
) -> ValidationReport:
    """
    Validate an entire generated workspace dictionary before committing to disk/DB.
    Checks path safety, syntax (Python/JSON/JS/TS), required runnable manifest files,
    imports, and declared dependencies.
    """
    report = ValidationReport()
    if not files or not isinstance(files, dict):
        report.valid = False
        report.errors.append({"file": "<workspace>", "type": "empty_workspace", "message": "No workspace files were generated."})
        return report

    normalized_files: Dict[str, str] = {}
    for raw_path, content in files.items():
        file_errors, file_warnings = validate_single_file(raw_path, content)
        report.errors.extend(file_errors)
        report.warnings.extend(file_warnings)
        if any(e["type"] == "truncated_file" for e in file_errors):
            report.truncated_files.append(normalize_relative_path(raw_path))
        if isinstance(content, str):
            norm = normalize_relative_path(raw_path)
            if norm:
                normalized_files[norm] = content

    all_paths = set(normalized_files.keys())
    lower_paths = {p.lower(): p for p in all_paths}

    framework = infer_stack_profile(existing_files=normalized_files)
    if expected_profile and framework == "unknown":
        framework = expected_profile
    report.detected_framework = framework

    # 1. Runnable manifest checks
    if require_runnable_manifest:
        if framework in ("nextjs", "react_vite", "vue_vite", "node_express"):
            if "package.json" not in lower_paths and "frontend/package.json" not in lower_paths:
                report.missing_files.append("package.json")
            pkg_content = normalized_files.get(lower_paths.get("package.json", ""), "")
            if pkg_content:
                try:
                    pkg_data = json.loads(pkg_content)
                    scripts = pkg_data.get("scripts") or {}
                    if not ("dev" in scripts or "start" in scripts) and "server.js" not in lower_paths:
                        report.errors.append({
                            "file": "package.json",
                            "type": "missing_script",
                            "message": "package.json must define a 'dev' or 'start' script",
                        })
                except Exception:
                    pass
        elif framework == "fastapi_static":
            has_entry = any(p in lower_paths for p in ("server.py", "app.py", "main.py", "api.py", "backend/main.py", "backend/server.py"))
            if not has_entry:
                report.missing_files.append("server.py")
            if "requirements.txt" not in lower_paths and "pyproject.toml" not in lower_paths:
                report.missing_files.append("requirements.txt")
        elif framework == "flask":
            if not any(p in lower_paths for p in ("app.py", "server.py", "main.py")):
                report.missing_files.append("app.py")
            if "requirements.txt" not in lower_paths:
                report.missing_files.append("requirements.txt")
        elif framework == "static_html":
            if "index.html" not in lower_paths:
                report.missing_files.append("index.html")

        for missing in report.missing_files:
            report.errors.append({
                "file": missing,
                "type": "missing_required_file",
                "message": f"Required runnable manifest file '{missing}' is missing for framework '{framework}'",
            })

    # 2. Python imports & requirements consistency
    req_names = _parse_requirements_names(normalized_files.get(lower_paths.get("requirements.txt", ""), ""))
    local_py_modules = {Path(p).stem for p in all_paths if p.endswith(".py")} | {
        p.split("/")[0] for p in all_paths if "/" in p and p.endswith(".py")
    }

    for path, content in normalized_files.items():
        if path.endswith(".py"):
            try:
                tree = ast.parse(content, filename=path)
                for node in ast.walk(tree):
                    top_mod: Optional[str] = None
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            top_mod = alias.name.split(".")[0]
                            _check_py_import(path, top_mod, 0, local_py_modules, req_names, report)
                    elif isinstance(node, ast.ImportFrom):
                        if node.level == 0 and node.module:
                            top_mod = node.module.split(".")[0]
                            _check_py_import(path, top_mod, 0, local_py_modules, req_names, report)
                        elif node.level > 0 and node.module:
                            # Relative import inside Python package
                            parent = Path(path).parent
                            for _ in range(node.level - 1):
                                parent = parent.parent
                            rel_mod = node.module.replace(".", "/")
                            mod_py = normalize_relative_path((parent / f"{rel_mod}.py").as_posix())
                            mod_pkg = normalize_relative_path((parent / rel_mod / "__init__.py").as_posix())
                            if mod_py not in all_paths and mod_pkg not in all_paths:
                                msg = f"Unresolved relative Python import '{node.module}' in '{path}'"
                                report.import_issues.append(msg)
                                report.errors.append({"file": path, "type": "unresolved_import", "message": msg})
            except SyntaxError:
                pass  # Already captured by syntax check

        # 3. JS / TS relative import resolution
        if path.endswith((".js", ".jsx", ".ts", ".tsx", ".mjs")):
            for match in re.finditer(r"""(?:import|export)\s+[^'"]*?from\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)""", content):
                spec = match.group(1) or match.group(2)
                if spec and spec.startswith("."):
                    if not _resolve_relative_js_import(path, spec, all_paths):
                        msg = f"Unresolved relative JS/TS import '{spec}' in '{path}'"
                        report.import_issues.append(msg)
                        report.warnings.append({"file": path, "type": "unresolved_import", "message": msg})

    report.valid = len(report.errors) == 0
    return report


def _check_py_import(
    path: str,
    top_mod: str,
    level: int,
    local_py_modules: set[str],
    req_names: set[str],
    report: ValidationReport,
) -> None:
    if level > 0 or not top_mod:
        return
    if top_mod in PYTHON_STDLIB_MODULES or top_mod in local_py_modules:
        return
    norm_mod = top_mod.lower().replace("_", "-")
    expected_pkg = PY_PACKAGE_IMPORT_ALIASES.get(top_mod.lower(), norm_mod)
    if req_names and expected_pkg not in req_names and norm_mod not in req_names:
        msg = f"Python module '{top_mod}' imported in '{path}' is not listed in requirements.txt (expected '{expected_pkg}')"
        report.dependency_issues.append(msg)
        report.warnings.append({"file": path, "type": "missing_dependency", "message": msg})
