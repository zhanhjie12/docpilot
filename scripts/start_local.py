"""Run the local FastAPI and Vite services in the launcher's console."""

import argparse
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
from urllib.request import ProxyHandler, build_opener
import webbrowser


ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
BACKEND_PORT = 8000
FRONTEND_PORT = 5173
BACKEND_URL = f"http://{HOST}:{BACKEND_PORT}"
FRONTEND_URL = f"http://{HOST}:{FRONTEND_PORT}"


def check_port(port: int) -> None:
    """Refuse to start if another service already owns this address."""
    with socket.socket() as listener:
        try:
            listener.bind((HOST, port))
        except OSError as error:
            raise RuntimeError(f"Cannot bind {HOST}:{port}. Check whether another service is using it.") from error


def check_running(name: str, process: subprocess.Popen) -> None:
    code = process.poll()
    if code is not None:
        raise RuntimeError(f"{name} exited with code {code}. See its output above.")


def wait_ready(name: str, process: subprocess.Popen, url: str) -> None:
    """Wait for HTTP readiness before opening the workbench."""
    opener = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        check_running(name, process)
        try:
            with opener.open(url, timeout=1) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"{name} did not become ready at {url} within 45 seconds.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true", help="Print the URL without opening a browser.")
    args = parser.parse_args()

    frontend_dir = ROOT / "frontend"
    vite = frontend_dir / "node_modules" / "vite" / "bin" / "vite.js"
    services: dict[str, subprocess.Popen] = {}
    interrupted = False
    try:
        node = shutil.which("node")
        if node is None:
            raise RuntimeError("Node.js is missing from PATH. Install Node.js before starting DocPilot.")
        if not vite.is_file():
            raise RuntimeError("Frontend dependencies are missing. Run 'npm.cmd ci' in frontend.")
        check_port(BACKEND_PORT)
        check_port(FRONTEND_PORT)

        # Uvicorn resolves the existing relative database and upload paths from backend/.
        backend = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", HOST, "--port", str(BACKEND_PORT)],
            cwd=ROOT / "backend",
        )
        services["FastAPI"] = backend
        wait_ready("FastAPI", backend, f"{BACKEND_URL}/ready")

        frontend = subprocess.Popen(
            [
                node, str(vite), "--host", HOST, "--port", str(FRONTEND_PORT),
                "--strictPort", "--configLoader", "native",
            ],
            cwd=frontend_dir,
            env={**os.environ, "VITE_API_BASE": f"{BACKEND_URL}/api/v1"},
        )
        services["Vite"] = frontend
        wait_ready("Vite", frontend, FRONTEND_URL)
        check_running("FastAPI", backend)

        print(f"\nDocPilot is ready at {FRONTEND_URL}\nAPI docs: {BACKEND_URL}/docs\nPress Ctrl+C to stop both services.", flush=True)
        if not args.no_browser:
            webbrowser.open(FRONTEND_URL)
        while True:
            for name, process in services.items():
                check_running(name, process)
            time.sleep(0.5)
    except KeyboardInterrupt:
        interrupted = True
        return 0
    except (OSError, RuntimeError) as error:
        print(f"DocPilot: {error}", file=sys.stderr)
        return 1
    finally:
        for process in reversed(services.values()):
            if interrupted:
                # Ctrl+C also reaches child processes attached to this console.
                try:
                    process.wait(timeout=5)
                    continue
                except subprocess.TimeoutExpired:
                    pass
            if process.poll() is None:
                process.terminate()
                process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
