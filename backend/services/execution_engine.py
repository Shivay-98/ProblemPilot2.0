"""
Problem2Project AI — Framework-Aware Sandbox Execution Engine.

Responsibilities:
1. Detect framework & entry point across Python (FastAPI, Flask, Django, generic),
   Node.js / JS frameworks (Next.js, React+Vite, Vue+Vite, CRA, Express), and Static HTML.
2. Detect package manager (pip, npm, pnpm, yarn, bun) and install missing dependencies safely.
3. Build frameworks that require build output before serving when needed.
4. Allocate dynamic localhost ports and launch processes in Docker or OS-limited sandboxes.
5. Capture chronological interleaved stdout/stderr logs cleanly.
6. Verify live startup via framework-aware health probes with bounded timeouts.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import venv
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from backend.config import settings
from backend.services.code_validator import infer_stack_profile
from backend.services.container_engine import ContainerSandboxEngine

logger = logging.getLogger(__name__)


def _apply_windows_job_limits(pid: int, memory_mb: int) -> Optional[int]:
    """
    Bind a spawned Windows child process to a Job Object enforcing a hard memory cap
    and automatic kill-on-job-close guarantees. Returns handle integer or None cleanly.
    """
    if sys.platform != "win32" or not pid:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        PROCESS_ALL_ACCESS = 0x1F0FFF
        JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
        JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION_STRUCT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None

        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION_STRUCT()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_PROCESS_MEMORY
        info.ProcessMemoryLimit = max(128, int(memory_mb)) * 1024 * 1024

        ok = kernel32.SetInformationJobObject(
            job,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        h_proc = kernel32.OpenProcess(PROCESS_ALL_ACCESS, False, int(pid))
        if ok and h_proc:
            kernel32.AssignProcessToJobObject(job, h_proc)
            kernel32.CloseHandle(h_proc)
            return int(job)
        if h_proc:
            kernel32.CloseHandle(h_proc)
        kernel32.CloseHandle(job)
    except Exception:
        return None
    return None


def _posix_resource_preexec(memory_mb: int):
    """Apply soft/hard memory and session limits inside POSIX sandboxed child process."""
    def _preexec():
        try:
            os.setsid()
        except Exception:
            pass
        try:
            import resource
            mem_bytes = max(128, int(memory_mb)) * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
        except Exception:
            pass
    return _preexec


class ProjectProcess:
    """Represents a managed, sandboxed project process with chronological logs."""

    def __init__(
        self,
        project_id: str,
        user_id: str,
        workspace_dir: Path,
        port: int,
        entry_point: str,
        framework: str = "unknown",
        package_manager: str = "none",
    ):
        self.project_id = project_id
        self.user_id = user_id
        self.workspace_dir = Path(workspace_dir).resolve()
        self.port = port
        self.entry_point = entry_point
        self.framework = framework
        self.package_manager = package_manager
        self.execution_mode = "local_sandbox"
        self.process: Optional[subprocess.Popen] = None
        self.status = "not_started"
        # Finer stage: not_started | installing_dependencies | building_application | starting | running | failed | blocked | stopped
        self.stage = "not_started"
        self.error_message: Optional[str] = None
        self.started_at: Optional[datetime] = None
        self.stopped_at: Optional[datetime] = None
        self.pid: Optional[int] = None
        self.container_name: Optional[str] = None
        self.is_container: bool = False
        self.job_handle: Optional[int] = None
        self.health_url = f"http://127.0.0.1:{port}/api/v1/health"
        self.root_url = f"http://127.0.0.1:{port}/"

        self.stdout_lines: deque = deque(maxlen=500)
        self.stderr_lines: deque = deque(maxlen=500)
        self._combined_lines: deque = deque(maxlen=1000)
        self._threads: List[threading.Thread] = []

    def append_stdout(self, line: str):
        cleaned = line.rstrip("\r\n")
        if cleaned:
            formatted = f"[{datetime.now().strftime('%H:%M:%S')}] {cleaned}"
            self.stdout_lines.append(formatted)
            self._combined_lines.append(formatted)

    def append_stderr(self, line: str):
        cleaned = line.rstrip("\r\n")
        if cleaned:
            formatted = f"[{datetime.now().strftime('%H:%M:%S')}] [stderr] {cleaned}"
            self.stderr_lines.append(formatted)
            self._combined_lines.append(formatted)

    def append_system(self, line: str):
        cleaned = line.rstrip("\r\n")
        if cleaned:
            formatted = f"[{datetime.now().strftime('%H:%M:%S')}] [sandbox] {cleaned}"
            self.stdout_lines.append(formatted)
            self._combined_lines.append(formatted)

    def get_logs(self, limit: int = 100) -> List[str]:
        """Return chronological stdout, stderr, and sandbox lifecycle logs."""
        if self._combined_lines:
            return list(self._combined_lines)[-limit:]
        combined = list(self.stdout_lines) + list(self.stderr_lines)
        return combined[-limit:]

    def is_alive(self) -> bool:
        if self.process is None:
            return False
        return self.process.poll() is None

    @property
    def uptime_seconds(self) -> int:
        """Elapsed execution time in seconds while process is alive."""
        if not self.started_at or not self.is_alive():
            return 0
        return max(0, int((datetime.now(timezone.utc) - self.started_at).total_seconds()))


class ExecutionEngine:
    """
    Central manager for framework-aware isolated project runtime execution,
    dependency setup, health monitoring, port assignment, and lifecycle cleanup.
    """

    PORT_RANGE_START = 8100
    PORT_RANGE_END = 8900

    def __init__(self):
        self._processes: Dict[str, ProjectProcess] = {}
        self._lock = threading.RLock()

    def find_available_port(self, start: int = PORT_RANGE_START, end: int = PORT_RANGE_END) -> int:
        """Find an unallocated TCP port on localhost, taking into account active projects."""
        with self._lock:
            allocated = {
                p.port for p in self._processes.values()
                if p.status in ("starting", "running") and p.port
            }

        for port in range(start, end):
            if port in allocated:
                continue
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind(("127.0.0.1", port))
                    return port
                except OSError:
                    continue
        raise RuntimeError("No available TCP ports in configured execution range.")

    @staticmethod
    def detect_entry_point(workspace_dir: Path) -> Optional[str]:
        """
        Identify main application entry point across root and nested workspace layouts:
        1. Python web / scripts: server.py, app.py, main.py, api.py, wsgi.py, manage.py (or backend/*)
        2. Node.js / React / Next.js / Vite: package.json (or frontend/package.json)
        3. Static web applications: index.html (or public/index.html)
        """
        workspace_dir = Path(workspace_dir).resolve()
        if not workspace_dir.exists():
            return None

        for candidate in ("server.py", "app.py", "main.py", "api.py", "wsgi.py", "manage.py"):
            if (workspace_dir / candidate).exists():
                return candidate

        for nested in ("backend/server.py", "backend/main.py", "backend/app.py", "app/main.py"):
            if (workspace_dir / nested).exists():
                return nested

        if (workspace_dir / "package.json").exists():
            return "package.json"
        if (workspace_dir / "frontend" / "package.json").exists():
            return "frontend/package.json"

        if (workspace_dir / "index.html").exists():
            return "index.html"
        if (workspace_dir / "public" / "index.html").exists():
            return "public/index.html"

        return None

    @staticmethod
    def detect_package_manager(pkg_dir: Path) -> str:
        """Detect JS package manager from lockfiles cleanly."""
        if (pkg_dir / "pnpm-lock.yaml").exists():
            return "pnpm"
        if (pkg_dir / "yarn.lock").exists():
            return "yarn"
        if (pkg_dir / "bun.lockb").exists() or (pkg_dir / "bun.lock").exists():
            return "bun"
        return "npm"

    @staticmethod
    def _cli_exe(name: str) -> str:
        if sys.platform == "win32" and name in ("npm", "pnpm", "yarn", "npx"):
            return f"{name}.cmd"
        if sys.platform == "win32" and name == "node":
            return "node.exe"
        return name

    @classmethod
    def detect_framework_details(cls, workspace_dir: Path, entry_point: str) -> Dict[str, Any]:
        """Inspect entry point & manifests to identify framework, package manager, and health paths."""
        workspace_dir = Path(workspace_dir).resolve()
        details: Dict[str, Any] = {
            "framework": "unknown",
            "package_manager": "none",
            "entry_point": entry_point,
            "working_dir": workspace_dir,
            "health_paths": ["/api/v1/health", "/api/health", "/health", "/"],
        }

        if entry_point.endswith("index.html"):
            details["framework"] = "static_http"
            details["health_paths"] = ["/"]
            if "/" in entry_point:
                details["working_dir"] = (workspace_dir / Path(entry_point).parent).resolve()
            return details

        if entry_point.endswith("package.json"):
            pkg_file = workspace_dir / entry_point
            pkg_dir = pkg_file.parent.resolve()
            details["working_dir"] = pkg_dir
            pm = cls.detect_package_manager(pkg_dir)
            details["package_manager"] = pm
            try:
                pkg = json.loads(pkg_file.read_text(encoding="utf-8"))
            except Exception:
                details["framework"] = "node_generic"
                return details

            deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
            scripts = pkg.get("scripts") or {}
            if "next" in deps or "next dev" in str(scripts.get("dev", "")):
                details["framework"] = "nextjs"
                details["health_paths"] = ["/api/v1/health", "/api/health", "/"]
            elif "vue" in deps:
                details["framework"] = "vue_vite"
                details["health_paths"] = ["/"]
            elif "vite" in deps or "vite" in str(scripts.get("dev", "")):
                details["framework"] = "react_vite"
                details["health_paths"] = ["/"]
            elif "react-scripts" in deps:
                details["framework"] = "react_cra"
                details["health_paths"] = ["/"]
            elif "express" in deps or "fastify" in deps or "koa" in deps:
                details["framework"] = "node_express"
                details["health_paths"] = ["/api/v1/health", "/api/health", "/health", "/"]
            else:
                details["framework"] = "node_generic"
            return details

        if entry_point.endswith(".py"):
            details["package_manager"] = "pip"
            entry_file = workspace_dir / entry_point
            content = entry_file.read_text(encoding="utf-8", errors="ignore") if entry_file.exists() else ""
            if entry_point.endswith("manage.py"):
                details["framework"] = "django"
            elif "FastAPI(" in content or "Starlette(" in content or re.search(r"\bapp\s*=\s*(?:FastAPI|Starlette)", content):
                details["framework"] = "fastapi"
            elif "Flask(" in content:
                details["framework"] = "flask"
            else:
                details["framework"] = "python_generic"
            return details

        return details

    @classmethod
    def _resolve_python_executable(cls, workspace_dir: Path) -> str:
        """Prefer workspace-local .venv if one was created for isolated dependencies."""
        if sys.platform == "win32":
            ws_py = workspace_dir / ".venv" / "Scripts" / "python.exe"
        else:
            ws_py = workspace_dir / ".venv" / "bin" / "python"
        if ws_py.exists():
            return str(ws_py)
        return sys.executable

    @classmethod
    def determine_runtime_command(
        cls,
        workspace_dir: Path,
        entry_point: str,
        port: int,
        python_executable: Optional[str] = None,
    ) -> Tuple[List[str], str]:
        """
        Determine runtime command and coarse runtime type:
        Returns: (command_args, runtime_type)
        where runtime_type in ("fastapi", "flask", "django", "python_generic", "node", "static_http", "unknown")
        """
        workspace_dir = Path(workspace_dir).resolve()
        python_exec = python_executable or cls._resolve_python_executable(workspace_dir)

        if entry_point.endswith("index.html"):
            return [python_exec, "-m", "http.server", str(port), "--bind", "127.0.0.1"], "static_http"

        if entry_point.endswith("package.json"):
            pkg_file = workspace_dir / entry_point
            pkg_dir = pkg_file.parent.resolve()
            pm = cls._cli_exe(cls.detect_package_manager(pkg_dir))
            pkg_data: Dict[str, Any] = {}
            try:
                pkg_data = json.loads(pkg_file.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning("Failed to parse %s in %s: %s", entry_point, workspace_dir, exc)

            deps = {**(pkg_data.get("dependencies") or {}), **(pkg_data.get("devDependencies") or {})}
            scripts = pkg_data.get("scripts") or {}

            is_next = "next" in deps or "next dev" in str(scripts.get("dev", ""))
            is_vite = "vite" in deps or "vite" in str(scripts.get("dev", ""))
            is_cra = "react-scripts" in deps

            if "dev" in scripts:
                if is_next:
                    cmd = [pm, "run", "dev", "--", "-p", str(port), "-H", "127.0.0.1"] if "npm" in pm or "pnpm" in pm else [pm, "dev", "-p", str(port), "-H", "127.0.0.1"]
                elif is_vite:
                    cmd = [pm, "run", "dev", "--", "--port", str(port), "--host", "127.0.0.1", "--strictPort"]
                elif is_cra:
                    cmd = [pm, "run", "dev"]
                else:
                    # Keep standard `-- -p port` when generic node/custom script uses dev
                    cmd = [pm, "run", "dev", "--", "-p", str(port)]
                return cmd, "node"
            elif "start" in scripts:
                if is_next:
                    return [pm, "start", "--", "-p", str(port), "-H", "127.0.0.1"], "node"
                if "express" in deps or (pkg_dir / "server.js").exists() or is_cra:
                    return [pm, "start"], "node"
                return [pm, "start", "--", "-p", str(port)], "node"
            elif (pkg_dir / "server.js").exists():
                return [cls._cli_exe("node"), "server.js"], "node"
            elif (pkg_dir / "index.js").exists():
                return [cls._cli_exe("node"), "index.js"], "node"
            else:
                return [pm, "start"], "node"

        if entry_point.endswith(".py"):
            entry_file = workspace_dir / entry_point
            content = entry_file.read_text(encoding="utf-8", errors="ignore") if entry_file.exists() else ""

            if entry_point.endswith("manage.py"):
                return [python_exec, entry_point, "runserver", f"127.0.0.1:{port}", "--noreload"], "django"

            module_ref = entry_point[:-3].replace("/", ".").replace("\\", ".")
            has_fastapi = (
                "FastAPI(" in content
                or "Starlette(" in content
                or re.search(r"\bapp\s*=\s*(?:FastAPI|Starlette)", content) is not None
            )
            if has_fastapi:
                app_var_match = re.search(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(?:FastAPI|Starlette)", content)
                app_var = app_var_match.group(1) if app_var_match else "app"
                return [
                    python_exec, "-m", "uvicorn", f"{module_ref}:{app_var}",
                    "--host", "127.0.0.1",
                    "--port", str(port),
                ], "fastapi"

            if "Flask(" in content:
                return [
                    python_exec, "-m", "flask", "--app", entry_point,
                    "run", "--host", "127.0.0.1", "--port", str(port),
                ], "flask"

            if 'if __name__ == "__main__":' in content or "if __name__ == '__main__':" in content:
                return [python_exec, entry_point], "python_generic"

            return [python_exec, entry_point], "python_generic"

        return [python_exec, entry_point], "unknown"

    @staticmethod
    def sanitize_environment(port: int, workspace_dir: Path) -> Dict[str, str]:
        """Build an isolated subprocess environment preventing parent credential leaks."""
        SECRET_KEYS = {
            "SECRET_KEY", "JWT_SECRET", "DATABASE_URL", "GOOGLE_API_KEY",
            "GEMINI_API_KEY", "GOOGLE_AI_STUDIO_API_KEY", "OPENROUTER_API_KEY",
            "GITHUB_CLIENT_SECRET", "GITHUB_PERSONAL_ACCESS_TOKEN",
            "GITHUB_OAUTH_STATE_SECRET", "GITHUB_TOKEN_ENCRYPTION_KEY",
            "SERPER_API_KEY", "BRAVE_SEARCH_API_KEY", "TAVILY_API_KEY",
            "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY",
            "VERCEL_TOKEN", "RENDER_API_KEY", "REDIS_URL",
        }
        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in SECRET_KEYS and not k.startswith("BACKEND_") and not k.endswith("_SECRET")
        }
        clean_env["PORT"] = str(port)
        clean_env["HOST"] = "127.0.0.1"
        clean_env["BROWSER"] = "none"
        clean_env["CI"] = "true"
        clean_env["PYTHONUNBUFFERED"] = "1"
        clean_env["PYTHONDONTWRITEBYTECODE"] = "1"
        clean_env["SANDBOX_WORKSPACE"] = str(workspace_dir)
        clean_env["PATH"] = os.environ.get("PATH", "")
        if sys.platform == "win32":
            clean_env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", "")
            clean_env["COMSPEC"] = os.environ.get("COMSPEC", "")
        return clean_env

    @classmethod
    def _missing_python_packages(cls, req_file: Path) -> List[str]:
        """Inspect requirements.txt and return packages missing from the host Python environment."""
        IMPORT_NAME_OVERRIDES = {
            "beautifulsoup4": "bs4",
            "python-jose": "jose",
            "pyjwt": "jwt",
            "python-dotenv": "dotenv",
            "pyyaml": "yaml",
            "pillow": "PIL",
            "scikit-learn": "sklearn",
            "opencv-python": "cv2",
            "fastapi-cors": "fastapi",
        }
        missing = []
        for raw_line in req_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith("-"):
                continue
            pkg_name = re.split(r"[<>=!~;\[\s]", line, maxsplit=1)[0].strip()
            if not pkg_name:
                continue
            import_name = IMPORT_NAME_OVERRIDES.get(pkg_name.lower(), pkg_name.lower().replace("-", "_"))
            if importlib.util.find_spec(import_name) is None:
                missing.append(line)
        return missing

    @classmethod
    def _prepare_dependencies_and_build(
        cls,
        proc_obj: ProjectProcess,
        workspace_dir: Path,
        working_dir: Path,
        entry_point: str,
        framework: str,
        env: Dict[str, str],
    ) -> Optional[str]:
        """
        Synchronously prepare workspace dependencies and framework build artifacts if needed.
        Returns None on success or an informative error string on failure.
        Runs inside worker thread via asyncio.to_thread.
        """
        # 1. Python dependencies (requirements.txt)
        req_file = workspace_dir / "requirements.txt"
        if entry_point.endswith(".py") and req_file.exists():
            missing_reqs = cls._missing_python_packages(req_file)
            if missing_reqs:
                proc_obj.stage = "installing_dependencies"
                proc_obj.append_system(f"Installing Python dependencies into workspace .venv: {', '.join(missing_reqs[:8])}")
                venv_dir = workspace_dir / ".venv"
                if not venv_dir.exists():
                    try:
                        venv.create(venv_dir, with_pip=True, system_site_packages=True)
                    except Exception as exc:
                        return f"Failed to create workspace Python virtual environment: {exc}"
                ws_py = cls._resolve_python_executable(workspace_dir)
                try:
                    install_res = subprocess.run(
                        [ws_py, "-m", "pip", "install", "--no-input", "--disable-pip-version-check", "-r", str(req_file)],
                        cwd=str(workspace_dir),
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    if install_res.stdout:
                        for ln in install_res.stdout.splitlines()[-10:]:
                            proc_obj.append_stdout(ln)
                    if install_res.returncode != 0:
                        err = (install_res.stderr or install_res.stdout or "pip install failed").strip()
                        proc_obj.append_stderr(err)
                        return f"Dependency installation failed (pip): {err[-400:]}"
                except subprocess.TimeoutExpired:
                    return "Python dependency installation timed out after 120s."
                except Exception as exc:
                    return f"Python dependency installation error: {exc}"

        # 2. Node.js dependencies & optional production build
        if entry_point.endswith("package.json"):
            pkg_file = workspace_dir / entry_point
            pm_name = proc_obj.package_manager or "npm"
            pm_bin = cls._cli_exe(pm_name)
            if not shutil.which(pm_bin) and not shutil.which(pm_name):
                return f"Node.js package manager '{pm_name}' is not installed or not found on host PATH."

            pkg_data: Dict[str, Any] = {}
            try:
                pkg_data = json.loads(pkg_file.read_text(encoding="utf-8"))
            except Exception as exc:
                return f"Invalid package.json in workspace: {exc}"

            deps = {**(pkg_data.get("dependencies") or {}), **(pkg_data.get("devDependencies") or {})}
            scripts = pkg_data.get("scripts") or {}

            if deps and not (working_dir / "node_modules").exists():
                proc_obj.stage = "installing_dependencies"
                proc_obj.append_system(f"Installing Node dependencies with {pm_name} in {working_dir.name}...")
                install_cmd = [pm_bin, "install"]
                if pm_name == "npm":
                    install_cmd.extend(["--no-audit", "--no-fund"])
                try:
                    inst_res = subprocess.run(
                        install_cmd,
                        cwd=str(working_dir),
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=150,
                    )
                    if inst_res.stdout:
                        for ln in inst_res.stdout.splitlines()[-10:]:
                            proc_obj.append_stdout(ln)
                    if inst_res.returncode != 0:
                        err = (inst_res.stderr or inst_res.stdout or f"{pm_name} install failed").strip()
                        proc_obj.append_stderr(err)
                        return f"Dependency installation failed ({pm_name}): {err[-500:]}"
                except subprocess.TimeoutExpired:
                    return f"Node dependency installation ({pm_name} install) timed out after 150s."
                except Exception as exc:
                    return f"Node dependency installation error: {exc}"

            # If Next.js uses start without dev script and .next build dir doesn't exist, build first
            if framework == "nextjs" and "dev" not in scripts and "build" in scripts and not (working_dir / ".next").exists():
                proc_obj.stage = "building_application"
                proc_obj.append_system("Building Next.js application before start...")
                try:
                    bld_res = subprocess.run(
                        [pm_bin, "run", "build"],
                        cwd=str(working_dir),
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=150,
                    )
                    if bld_res.stdout:
                        for ln in bld_res.stdout.splitlines()[-10:]:
                            proc_obj.append_stdout(ln)
                    if bld_res.returncode != 0:
                        err = (bld_res.stderr or bld_res.stdout or "next build failed").strip()
                        proc_obj.append_stderr(err)
                        return f"Application build failed (next build): {err[-500:]}"
                except Exception as exc:
                    return f"Next.js build step failed: {exc}"

        return None

    def _local_execution_permitted(self) -> Tuple[bool, str]:
        """
        Evaluate execution safety policy:
        - Docker available -> prefer Docker container isolation.
        - EXECUTION_MODE == 'docker' or production (without explicit fallback flag) -> block if Docker is unavailable.
        - Development mode (APP_ENV == 'development') with 'auto'/'local_dev' OR ALLOW_INSECURE_LOCAL_FALLBACK=True -> permit resource-limited local sandbox.
        """
        mode = (getattr(settings, "EXECUTION_MODE", "auto") or "auto").lower()
        app_env = (getattr(settings, "APP_ENV", "development") or "development").lower()
        explicit_fallback = bool(getattr(settings, "ALLOW_INSECURE_LOCAL_FALLBACK", False))
        docker_ready = ContainerSandboxEngine.is_docker_available()

        if docker_ready and mode != "local_dev":
            return True, "docker"

        if mode == "docker":
            return False, "blocked_docker_required"

        if explicit_fallback or mode == "local_dev":
            return True, "local_sandbox"

        if app_env == "development" and mode == "auto":
            return True, "local_sandbox"

        return False, "blocked_production_policy"

    async def start_project(
        self,
        project_id: str,
        user_id: str,
        workspace_dir: Path,
        preferred_port: Optional[int] = None,
        timeout_seconds: float = 30.0,
    ) -> Dict[str, Any]:
        """
        Prepare dependencies, build if needed, launch project in Docker or OS-limited local sandbox,
        stream chronological logs, and verify live HTTP health before returning running state.
        """
        workspace_dir = Path(workspace_dir).resolve()
        if not workspace_dir.exists():
            return {
                "success": False,
                "status": "failed",
                "stage": "failed",
                "error": f"Workspace directory does not exist: {workspace_dir}",
            }

        entry_point = self.detect_entry_point(workspace_dir)
        if not entry_point:
            checked_files = [f.name for f in workspace_dir.iterdir() if f.is_file()][:15] if workspace_dir.exists() else []
            if not checked_files:
                return {
                    "success": False,
                    "status": "not_started",
                    "stage": "not_started",
                    "error": "Your application has not been built yet. Complete the Build stage before starting Preview.",
                    "not_built": True,
                }
            diagnostic_msg = (
                f"No runnable entry point found in workspace '{workspace_dir.name}'. "
                "Checked runtimes: FastAPI/ASGI (server.py, app.py, main.py, api.py), "
                "Node.js/React/Next.js (package.json), and Static Web (index.html). "
                f"Files present: {checked_files}."
            )
            return {
                "success": False,
                "status": "failed",
                "stage": "failed",
                "error": diagnostic_msg,
                "diagnostics": {
                    "workspace": str(workspace_dir),
                    "checked_runtimes": ["fastapi", "flask", "django", "node", "static_http"],
                    "files_present": checked_files,
                },
            }

        fw_details = self.detect_framework_details(workspace_dir, entry_point)
        framework = fw_details["framework"]
        pkg_manager = fw_details["package_manager"]
        working_dir: Path = fw_details["working_dir"]

        with self._lock:
            existing = self._processes.get(project_id)
            if existing and existing.is_alive():
                self._stop_process_instance(existing)

            port = preferred_port or self.find_available_port()
            proc_obj = ProjectProcess(
                project_id=project_id,
                user_id=user_id,
                workspace_dir=workspace_dir,
                port=port,
                entry_point=entry_point,
                framework=framework,
                package_manager=pkg_manager,
            )
            self._processes[project_id] = proc_obj

        permitted, exec_policy = self._local_execution_permitted()
        if not permitted:
            proc_obj.status = "blocked"
            proc_obj.stage = "blocked"
            if settings.is_production:
                proc_obj.error_message = (
                    "CONTAINER_EXECUTION_UNAVAILABLE: Docker sandbox isolation is not available on this managed PaaS host. "
                    "In-app Live Preview of arbitrary code is disabled in strict production mode; "
                    "you can still run verification tests, download the ZIP bundle, push to GitHub, or deploy directly to Vercel/Render."
                )
            else:
                proc_obj.error_message = (
                    "CONTAINER_EXECUTION_UNAVAILABLE: Docker daemon is not running or not installed on the host. "
                    "In compliance with production security policy, untrusted public code execution is blocked. "
                    "To enable restricted local execution for internal testing, set ALLOW_INSECURE_LOCAL_FALLBACK=True in .env."
                )
            proc_obj.append_system(proc_obj.error_message)
            logger.error("Blocked preview startup for project %s: %s", project_id, proc_obj.error_message)
            return {
                "success": False,
                "status": "blocked",
                "stage": "blocked",
                "error": proc_obj.error_message,
                "execution_mode": "docker",
                "docker_available": False,
                "framework": framework,
                "port": port,
                "logs": proc_obj.get_logs(30),
            }

        # Start process with sanitized environment
        env = self.sanitize_environment(port, workspace_dir)
        proc_obj.execution_mode = exec_policy

        # Dependency installation & optional build before spawning server (for local sandbox; containers mount installed deps too)
        prep_error = await asyncio.to_thread(
            self._prepare_dependencies_and_build,
            proc_obj,
            workspace_dir,
            working_dir,
            entry_point,
            framework,
            env,
        )
        if prep_error:
            proc_obj.status = "failed"
            proc_obj.stage = "failed"
            proc_obj.error_message = prep_error
            proc_obj.append_stderr(prep_error)
            return {
                "success": False,
                "status": "failed",
                "stage": proc_obj.stage,
                "framework": framework,
                "package_manager": pkg_manager,
                "error": prep_error,
                "port": port,
                "logs": proc_obj.get_logs(50),
            }

        cmd, runtime_type = self.determine_runtime_command(workspace_dir, entry_point, port)
        proc_obj.status = "starting"
        proc_obj.stage = "starting"
        proc_obj.started_at = datetime.now(timezone.utc)
        proc_obj.append_system(
            f"Starting framework='{framework}' entry='{entry_point}' mode='{exec_policy}' port={port}: {' '.join(cmd)}"
        )

        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        preexec_fn = None if (sys.platform == "win32" or exec_policy == "docker") else _posix_resource_preexec(settings.MAX_MEMORY_MB)

        try:
            if exec_policy == "docker":
                container_name = f"p2p-sandbox-{project_id[:12]}-{port}"
                proc_obj.container_name = container_name
                proc_obj.is_container = True
                docker_args = ContainerSandboxEngine.build_docker_run_args(
                    container_name=container_name,
                    workspace_dir=working_dir,
                    port=port,
                    cmd=cmd,
                    runtime_type=runtime_type,
                )
                proc = subprocess.Popen(
                    docker_args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    creationflags=creationflags,
                )
            else:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(working_dir),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    creationflags=creationflags,
                    preexec_fn=preexec_fn,
                )
                if sys.platform == "win32":
                    proc_obj.job_handle = _apply_windows_job_limits(proc.pid, settings.MAX_MEMORY_MB)

            proc_obj.process = proc
            proc_obj.pid = proc.pid

            def _read_stream(stream, is_err: bool):
                try:
                    for line in iter(stream.readline, ""):
                        if not line:
                            break
                        if is_err:
                            proc_obj.append_stderr(line)
                        else:
                            proc_obj.append_stdout(line)
                except Exception:
                    pass
                finally:
                    try:
                        stream.close()
                    except Exception:
                        pass

            t_out = threading.Thread(target=_read_stream, args=(proc.stdout, False), daemon=True)
            t_err = threading.Thread(target=_read_stream, args=(proc.stderr, True), daemon=True)
            t_out.start()
            t_err.start()
            proc_obj._threads.extend([t_out, t_err])

        except Exception as exc:
            proc_obj.status = "failed"
            proc_obj.stage = "failed"
            proc_obj.error_message = f"Failed to spawn application process ({framework}): {exc}"
            proc_obj.append_stderr(proc_obj.error_message)
            return {
                "success": False,
                "status": "failed",
                "stage": "failed",
                "framework": framework,
                "error": proc_obj.error_message,
                "port": port,
                "logs": proc_obj.get_logs(40),
            }

        # Framework-aware health polling budget
        default_wait = 45.0 if runtime_type == "node" else 15.0
        health_poll_timeout = min(max(1.0, float(timeout_seconds)), default_wait) if timeout_seconds < default_wait else default_wait
        poll_interval = 0.4
        max_attempts = max(1, int(health_poll_timeout / poll_interval))
        healthy = False
        probe_urls = [f"http://127.0.0.1:{port}{p}" for p in fw_details["health_paths"]]

        async with httpx.AsyncClient(timeout=2.0) as client:
            for _ in range(max_attempts):
                await asyncio.sleep(poll_interval)
                if proc.poll() is not None:
                    # Wait briefly for stderr reader thread to flush tail lines
                    await asyncio.sleep(0.1)
                    proc_obj.status = "failed"
                    proc_obj.stage = "failed"
                    exit_code = proc.poll()
                    err_logs = "\n".join(list(proc_obj.stderr_lines)[-12:])
                    proc_obj.error_message = (
                        f"Process ({framework}) exited prematurely with code {exit_code}. "
                        f"Details: {err_logs or 'No stderr captured.'}"
                    )
                    return {
                        "success": False,
                        "status": "failed",
                        "stage": "failed",
                        "framework": framework,
                        "package_manager": pkg_manager,
                        "execution_mode": exec_policy,
                        "error": proc_obj.error_message,
                        "port": port,
                        "logs": proc_obj.get_logs(50),
                    }

                for target_url in probe_urls:
                    try:
                        resp = await client.get(target_url)
                        if resp.status_code in (200, 204, 301, 302, 304, 307, 308):
                            proc_obj.health_url = target_url
                            healthy = True
                            break
                    except Exception:
                        pass
                if healthy:
                    break

        if healthy:
            proc_obj.status = "running"
            proc_obj.stage = "running"
            proc_obj.append_system(f"Application healthy at {proc_obj.health_url}")
            return {
                "success": True,
                "status": "running",
                "stage": "running",
                "framework": framework,
                "package_manager": pkg_manager,
                "execution_mode": exec_policy,
                "port": port,
                "pid": proc_obj.pid,
                "preview_url": f"http://localhost:{port}",
                "proxy_path": f"/api/preview/{project_id}/proxy/",
                "health_url": proc_obj.health_url,
                "started_at": proc_obj.started_at.isoformat(),
                "logs": proc_obj.get_logs(40),
            }

        self._stop_process_instance(proc_obj)
        proc_obj.status = "failed"
        proc_obj.stage = "failed"
        proc_obj.error_message = (
            f"Startup timed out after {health_poll_timeout:.1f}s waiting for '{framework}' health check ({probe_urls[0]})."
        )
        proc_obj.append_stderr(proc_obj.error_message)
        return {
            "success": False,
            "status": "failed",
            "stage": "failed",
            "framework": framework,
            "package_manager": pkg_manager,
            "execution_mode": exec_policy,
            "error": proc_obj.error_message,
            "port": port,
            "logs": proc_obj.get_logs(50),
        }

    def _stop_process_instance(self, proc_obj: ProjectProcess):
        """Terminate running process or Docker container cleanly and release OS job handle."""
        if proc_obj.is_container and proc_obj.container_name:
            ContainerSandboxEngine.stop_container(proc_obj.container_name)

        if proc_obj.process and proc_obj.is_alive():
            pid = proc_obj.pid
            try:
                try:
                    proc_obj.process.kill()
                except Exception:
                    pass
                if sys.platform == "win32" and pid:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, timeout=5)
                elif pid:
                    import signal
                    try:
                        os.killpg(os.getpgid(pid), signal.SIGKILL)
                    except Exception:
                        pass
                try:
                    proc_obj.process.wait(timeout=1.5)
                except Exception:
                    pass
                proc_obj.process.poll()
            except Exception as exc:
                logger.warning("Error terminating process PID %s: %s", pid, exc)

        if proc_obj.job_handle and sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.kernel32.CloseHandle(proc_obj.job_handle)
            except Exception:
                pass
            proc_obj.job_handle = None

        proc_obj.status = "stopped"
        proc_obj.stage = "stopped"
        proc_obj.stopped_at = datetime.now(timezone.utc)

    def stop_project(self, project_id: str, user_id: str) -> Dict[str, Any]:
        """Stop running sandbox project process for user."""
        with self._lock:
            proc_obj = self._processes.get(project_id)
            if not proc_obj:
                return {"success": True, "status": "stopped", "stage": "stopped", "message": "No active process found."}

            if proc_obj.user_id != user_id:
                raise PermissionError("Access denied: You do not own this project execution.")

            self._stop_process_instance(proc_obj)
            return {
                "success": True,
                "status": "stopped",
                "stage": "stopped",
                "project_id": project_id,
                "stopped_at": proc_obj.stopped_at.isoformat() if proc_obj.stopped_at else None,
            }

    async def restart_project(
        self,
        project_id: str,
        user_id: str,
        workspace_dir: Path,
    ) -> Dict[str, Any]:
        """Gracefully stop and restart the project sandbox."""
        self.stop_project(project_id, user_id)
        await asyncio.sleep(0.5)
        return await self.start_project(project_id, user_id, workspace_dir)

    async def get_project_status(self, project_id: str, user_id: str) -> Dict[str, Any]:
        """Check live runtime execution state, framework, port, uptime, and health."""
        with self._lock:
            proc_obj = self._processes.get(project_id)

        if not proc_obj:
            return {
                "project_id": project_id,
                "status": "not_started",
                "stage": "not_started",
                "running": False,
                "port": None,
                "pid": None,
                "preview_url": None,
                "proxy_path": None,
            }

        if proc_obj.user_id != user_id:
            raise PermissionError("Access denied: You do not own this project execution.")

        if proc_obj.status == "running" and not proc_obj.is_alive():
            proc_obj.status = "failed"
            proc_obj.stage = "failed"
            exit_code = proc_obj.process.poll() if proc_obj.process else -1
            proc_obj.error_message = f"Process ({proc_obj.framework}) terminated unexpectedly with exit code {exit_code}."
            proc_obj.append_stderr(proc_obj.error_message)

        is_running = proc_obj.status == "running" and proc_obj.is_alive()

        uptime_seconds = 0
        if is_running and proc_obj.started_at:
            uptime_seconds = int((datetime.now(timezone.utc) - proc_obj.started_at).total_seconds())

        return {
            "project_id": project_id,
            "status": proc_obj.status,
            "stage": proc_obj.stage,
            "framework": proc_obj.framework,
            "package_manager": proc_obj.package_manager,
            "execution_mode": proc_obj.execution_mode,
            "running": is_running,
            "port": proc_obj.port if is_running else None,
            "pid": proc_obj.pid if is_running else None,
            "preview_url": f"http://localhost:{proc_obj.port}" if is_running else None,
            "proxy_path": f"/api/preview/{project_id}/proxy/" if is_running else None,
            "health_url": proc_obj.health_url if is_running else None,
            "uptime_seconds": uptime_seconds,
            "error_message": proc_obj.error_message,
            "started_at": proc_obj.started_at.isoformat() if proc_obj.started_at else None,
        }

    def get_project_logs(self, project_id: str, user_id: str, limit: int = 150) -> Dict[str, Any]:
        """Retrieve captured chronological stdout, stderr, and sandbox logs."""
        with self._lock:
            proc_obj = self._processes.get(project_id)

        if not proc_obj:
            return {"project_id": project_id, "logs": [], "total": 0}

        if proc_obj.user_id != user_id:
            raise PermissionError("Access denied: You do not own this project execution.")

        logs = proc_obj.get_logs(limit)
        return {
            "project_id": project_id,
            "status": proc_obj.status,
            "stage": proc_obj.stage,
            "framework": proc_obj.framework,
            "logs": logs,
            "total": len(logs),
        }

    def get_active_processes_for_user(self, user_id: str) -> List[ProjectProcess]:
        with self._lock:
            return [
                p for p in self._processes.values()
                if p.user_id == user_id and p.is_alive() and p.status in ("starting", "running")
            ]

    def get_all_active_processes(self) -> List[ProjectProcess]:
        with self._lock:
            return [
                p for p in self._processes.values()
                if p.is_alive() and p.status in ("starting", "running")
            ]

    def cleanup_all(self):
        with self._lock:
            for _, proc_obj in list(self._processes.items()):
                try:
                    self._stop_process_instance(proc_obj)
                except Exception:
                    pass
            self._processes.clear()


execution_engine = ExecutionEngine()
