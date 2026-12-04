#!/usr/bin/env python3
"""
Single-container process supervisor for Hugging Face Spaces (Docker SDK).
Starts FastAPI (:8000), Next.js (:3000), and Nginx (:7860) in order,
monitors all child processes, and forwards SIGTERM/SIGINT cleanly.
"""
import os
import sys
import time
import signal
import shutil
import urllib.request
import subprocess
from pathlib import Path

ROOT_DIR = Path("/app") if Path("/app").exists() else Path(__file__).resolve().parent.parent
WEB_DIR = ROOT_DIR / "web"
NGINX_CONF = ROOT_DIR / "docker" / "nginx.conf"

processes: list[tuple[str, subprocess.Popen]] = []
shutting_down = False


def ensure_runtime_dirs() -> None:
    """Create writable runtime directories needed by app and Nginx (UID 1000)."""
    for d in (
        ROOT_DIR / "data" / "sandboxes",
        ROOT_DIR / "data" / "deployments",
        Path("/tmp/nginx/client_body"),
        Path("/tmp/nginx/proxy"),
        Path("/tmp/nginx/fastcgi"),
        Path("/tmp/nginx/uwsgi"),
        Path("/tmp/nginx/scgi"),
    ):
        d.mkdir(parents=True, exist_ok=True)


def wait_for_http(name: str, url: str, timeout_s: int, proc: subprocess.Popen) -> None:
    """Poll internal service readiness until HTTP < 500 or fail fast if process dies."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"{name} exited during startup with code {proc.returncode}")
        try:
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                if resp.status < 500:
                    print(f"[entrypoint] {name} ready ({resp.status}) at {url}", flush=True)
                    return
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"{name} timed out waiting for readiness at {url}")


def terminate_all() -> None:
    """Gracefully terminate all managed child processes."""
    global shutting_down
    if shutting_down:
        return
    shutting_down = True
    for name, proc in reversed(processes):
        if proc.poll() is None:
            print(f"[entrypoint] Stopping {name} (PID {proc.pid})...", flush=True)
            try:
                proc.terminate()
            except Exception:
                pass
    deadline = time.monotonic() + 10.0
    for name, proc in reversed(processes):
        remaining = max(0.2, deadline - time.monotonic())
        if proc.poll() is None:
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                print(f"[entrypoint] Force killing {name} (PID {proc.pid})...", flush=True)
                proc.kill()


def handle_signal(signum, _frame) -> None:
    print(f"[entrypoint] Received signal {signum}, shutting down cleanly...", flush=True)
    terminate_all()
    sys.exit(0)


def main() -> int:
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    ensure_runtime_dirs()

    base_env = os.environ.copy()
    base_env.setdefault("BACKEND_URL", "http://127.0.0.1:8000")

    # 1. Start FastAPI Backend on internal port 8000
    backend_cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "backend.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        "8000",
        "--proxy-headers",
        "--forwarded-allow-ips=*",
    ]
    print("[entrypoint] Starting FastAPI backend on 127.0.0.1:8000...", flush=True)
    backend_proc = subprocess.Popen(backend_cmd, cwd=str(ROOT_DIR), env=base_env)
    processes.append(("fastapi", backend_proc))
    wait_for_http("fastapi", "http://127.0.0.1:8000/api/health", timeout_s=45, proc=backend_proc)

    # 2. Start Next.js Production Frontend on internal port 3000
    npm_bin = shutil.which("npm") or "npm"
    nextjs_cmd = [npm_bin, "run", "start", "--", "-H", "127.0.0.1", "-p", "3000"]
    print("[entrypoint] Starting Next.js frontend on 127.0.0.1:3000...", flush=True)
    nextjs_proc = subprocess.Popen(nextjs_cmd, cwd=str(WEB_DIR), env=base_env)
    processes.append(("nextjs", nextjs_proc))
    wait_for_http("nextjs", "http://127.0.0.1:3000/", timeout_s=30, proc=nextjs_proc)

    # 3. Start Nginx Reverse Proxy on port 7860
    nginx_bin = shutil.which("nginx") or "nginx"
    nginx_cmd = [nginx_bin, "-c", str(NGINX_CONF), "-g", "daemon off;"]
    print("[entrypoint] Starting Nginx reverse proxy on 0.0.0.0:7860...", flush=True)
    nginx_proc = subprocess.Popen(nginx_cmd, cwd=str(ROOT_DIR), env=base_env)
    processes.append(("nginx", nginx_proc))

    # Monitor all processes; exit non-zero if any process dies unexpectedly
    while not shutting_down:
        for name, proc in processes:
            code = proc.poll()
            if code is not None:
                print(f"[entrypoint] ERROR: {name} exited unexpectedly with code {code}", flush=True)
                terminate_all()
                return code if code != 0 else 1
        time.sleep(1.0)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"[entrypoint] Startup failure: {exc}", file=sys.stderr, flush=True)
        terminate_all()
        sys.exit(1)
