"""Install a verified desktop release after the running window has exited."""

import ctypes
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import sys
import time
import urllib.request
import zipfile

MAX_ARCHIVE = 64 * 1024 * 1024
MAX_EXTRACTED = 192 * 1024 * 1024
RESULT_FILE = ".gateway-update-result.json"
STAGE_PREFIX = ".gateway-update-"
session = None


def cleanup_stale_stages(root: Path, *, max_age_seconds: float = 60.0) -> int:
    """Remove leftover `.gateway-update-*` staging directories after a healthy start.

    Skips non-directories (such as `.gateway-update-result.json`), symlinks, and
    recently modified staging directories so an active updater worker is never
    disturbed. Per-directory I/O errors are ignored so startup is never blocked.
    """
    root = Path(root)
    if not root.is_dir():
        return 0
    now = time.time()
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith(STAGE_PREFIX):
            continue
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            if max_age_seconds > 0 and (now - entry.stat().st_mtime) < max_age_seconds:
                continue
            shutil.rmtree(entry)
            removed += 1
        except OSError:
            continue
    return removed


class DesktopSession:
    def __init__(self, window, port):
        self.window = window
        self.port = port
        self.updating = False

    def handoff(self, stage, install, destination, files, version):
        worker = stage / "worker.py"
        shutil.copyfile(__file__, worker)
        plan = {"install": str(install), "destination": str(destination), "files": files,
                "version": version, "pid": os.getpid(), "port": self.port}
        (stage / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        subprocess.Popen([sys.executable, str(worker)], cwd=stage,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)


def program_path(relative):
    if not relative.parts:
        return False
    if len(relative.parts) == 1:
        return relative.suffix in {".py", ".pyd"} or relative.name in {
            "antigravity_defaults.json", "requirements.lock", "requirements.txt",
            "launch-desktop.cmd", "launch-web.cmd", "run.ps1", "NOTICE.md",
        }
    return relative.parts[0] in {"web", ".vendor", "scripts", "vendor"}


def safe_path(root, relative):
    if (relative.is_absolute() or not relative.parts or any(
        part in {".", ".."} or part.endswith((" ", ".")) or
        any(char in part for char in '\\:*?"<>|') for part in relative.parts
    )):
        raise ValueError("Unsafe release path")
    path = root.joinpath(*relative.parts)
    if path.resolve() != path:
        raise ValueError("Release target contains a link")
    return path


def stage_install(stage, archive_name, install, version):
    """Extract only application files, with no runtime data in the install plan."""
    stage, install = stage.resolve(), install.resolve()
    payload = stage / "payload"
    payload.mkdir()
    packaged = False
    if install.name == "gateway":
        try:
            parent_manifest = json.loads((install.parent / "package.json").read_text(encoding="utf-8"))
            packaged = isinstance(parent_manifest, dict) and parent_manifest.get("name") == "turn-model-free"
        except (OSError, ValueError):
            pass
    destination = install.parent if packaged else install
    folder = f"turn-model-free-desktop-v{version}"
    seen = set()
    files = []
    with zipfile.ZipFile(stage / archive_name) as archive:
        prefix = folder + "/"
        manifest = archive.getinfo(prefix + "package.json")
        if manifest.file_size > 64 * 1024:
            raise ValueError("Release manifest too large")
        data = json.loads(archive.read(manifest))
        if not isinstance(data, dict) or data.get("name") != "turn-model-free" or data.get("version") != version:
            raise ValueError("Release manifest mismatch")
        if sum(entry.file_size for entry in archive.infolist()) > MAX_EXTRACTED:
            raise ValueError("Release expands past size limit")
        for entry in archive.infolist():
            if entry.is_dir() or not entry.filename.startswith(prefix):
                continue
            name = entry.filename[len(prefix):]
            relative = PurePosixPath(name)
            if relative.parts and relative.parts[0] == "gateway":
                program = PurePosixPath(*relative.parts[1:])
                if not program_path(program):
                    continue
                target = relative if packaged else program
            elif name == "TurnModelFree.exe" or packaged and name in {"package.json", "package-lock.json"}:
                target = relative
            else:
                continue
            if stat.S_ISLNK(entry.external_attr >> 16):
                raise ValueError("Release contains a symbolic link")
            path = safe_path(payload, target)
            safe_path(destination, target)
            key = target.as_posix().casefold()
            if key in seen:
                raise ValueError("Duplicate release path")
            seen.add(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as source, path.open("xb") as output:
                shutil.copyfileobj(source, output)
            files.append(target.as_posix())
    program_dir = "gateway/" if packaged else ""
    if not {program_dir + name for name in ("launch_desktop.py", "main.py", "web/console.html")} <= set(files):
        raise ValueError("Desktop release is incomplete")
    marker = program_dir + "VERSION"
    (payload / marker).write_text(version + "\n", encoding="ascii")
    return destination, files + [marker]


def wait_for_exit(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() == 87  # Already exited.
    try:
        return kernel.WaitForSingleObject(handle, 45_000) == 0
    finally:
        kernel.CloseHandle(handle)


def restart(install, port):
    return subprocess.Popen([sys.executable, str(install / "launch_desktop.py"), "--port", str(port)],
                            cwd=install, creationflags=subprocess.CREATE_NO_WINDOW)


def healthy(process, port):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    until = time.monotonic() + 35
    while process.poll() is None and time.monotonic() < until:
        try:
            with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=1) as response:
                if json.load(response).get("status") == "ok":
                    return True
        except (OSError, ValueError):
            pass
        time.sleep(0.25)
    return False


def replace(source, target):
    # The small outer Windows launcher can take a moment to exit after its child.
    for attempt in range(20):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.25)


def apply_install(stage, destination, files, verify):
    changed = []
    backup = stage / "backup"
    try:
        for name in files:
            relative = PurePosixPath(name)
            target = safe_path(destination, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            previous = None
            if target.exists():
                previous = safe_path(backup, relative)
                previous.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, previous)
            replace(safe_path(stage / "payload", relative), target)
            changed.append((target, previous))
        verify()
    except Exception:
        try:
            for target, previous in reversed(changed):
                if previous is None:
                    target.unlink()
                else:
                    replace(previous, target)
        except OSError as exc:
            raise RollbackError("Could not restore program files") from exc
        raise


class RollbackError(Exception):
    pass


def run_worker(stage):
    plan = json.loads((stage / "plan.json").read_text(encoding="utf-8"))
    install = Path(plan["install"]).resolve()
    destination = Path(plan["destination"]).resolve()
    port = plan["port"]
    state = {"version": plan["version"], "status": "failed"}
    try:
        if not wait_for_exit(plan["pid"]):
            return

        def verify():
            child = restart(install, port)
            if not healthy(child, port):
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=8)
                raise OSError("Updated process did not start")

        apply_install(stage, destination, plan["files"], verify)
        state["status"] = "success"
    except RollbackError:
        state["status"] = "repair_required"
    except (OSError, ValueError, subprocess.SubprocessError):
        restart(install, port)
        state["status"] = "rolled_back"
    finally:
        result = stage / "result.json"
        result.write_text(json.dumps(state), encoding="utf-8")
        replace(result, install / RESULT_FILE)


if __name__ == "__main__":
    run_worker(Path(__file__).resolve().parent)
