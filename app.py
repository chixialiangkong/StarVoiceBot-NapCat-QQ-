#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Star Voice Bot - single-entry launcher (this is the file that becomes the .exe).

Responsibilities:
  1. Start the Web UI server (background process)
  2. Start the voice listener daemon (background process)
  3. Open the management panel as a standalone app window (Chrome/Edge)
  4. Watch UI liveness (heartbeat + window process) and TEAR DOWN EVERYTHING
     when the UI closes: voice daemon + bot QQ (never the user's own QQ) +
     server + browser window.

Usage:
  app.py                 -> launcher mode (normal, when you double-click)
  app.py --role server   -> internal: run the Web UI server
  app.py --role daemon   -> internal: run the voice daemon

After packaging with PyInstaller, `sys.executable` is this exe, so child
processes are spawned as `app.exe --role server/daemon`.
"""
from __future__ import annotations

import atexit
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

# ---- paths (work both as .py and as a PyInstaller .exe) -------------------
if getattr(sys, "frozen", False):
    BASE = Path(sys.executable).resolve().parent
else:
    BASE = Path(__file__).resolve().parent

LOG_PATH = BASE / "launcher.log"
PID_PATH = BASE / "launcher.pid"

# pythonw has no console: redirect stdout/stderr to a log file.
if sys.stdout is None:
    sys.stdout = open(LOG_PATH, "a", encoding="utf-8", buffering=1)  # type: ignore
if sys.stderr is None:
    sys.stderr = sys.stdout  # type: ignore

WEBUI_PORT = int(os.getenv("WEBUI_PORT", "8899"))
LAUNCH_LOCK_PORT = 46790  # fixed local port used only as a launcher mutex
HEARTBEAT_TIMEOUT = 20   # seconds without UI heartbeat before we consider it closed
GRACE_PERIOD = 30        # seconds after launch before heartbeat timeout is enforced
WATCH_INTERVAL = 2       # seconds between watchdog checks

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008


def log(msg: str) -> None:
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        print(line, flush=True)
    except Exception:
        pass


# ---- child command helpers ------------------------------------------------
def _pythonw() -> str:
    """pythonw.exe next to the current interpreter (source mode only)."""
    exe = Path(sys.executable)
    cand = exe.with_name("pythonw.exe")
    if cand.exists():
        return str(cand)
    return str(exe)


def _find_browser() -> str:
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    for p in candidates:
        if Path(p).exists():
            return p
    return ""


def _apply_window_icon(pid: int, icon_path: Path) -> None:
    """Force the panel window to show our rounded-square icon on the taskbar.

    Chromium --app windows do not reliably use the page favicon for the
    taskbar button, and a downscaled photo favicon is blurry anyway. Setting
    WM_SETICON (SMALL / BIG / SMALL2) on the real HWND is deterministic.
    Re-apply for a few seconds so a late favicon update cannot override it.
    """
    if not icon_path.is_file():
        return
    try:
        import ctypes
        from ctypes import wintypes

        u = ctypes.windll.user32
        IMAGE_ICON, LR_LOADFROMFILE = 1, 0x0010
        WM_SETICON, SMTO_ABORTIFHUNG = 0x0080, 0x0002

        u.LoadImageW.argtypes = [
            wintypes.HINSTANCE, wintypes.LPCWSTR, ctypes.c_uint,
            ctypes.c_int, ctypes.c_int, ctypes.c_uint,
        ]
        u.LoadImageW.restype = wintypes.HICON
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsWindowVisible.restype = wintypes.BOOL
        u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u.GetWindowTextLengthW.restype = ctypes.c_int
        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowTextW.restype = ctypes.c_int
        u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetClassNameW.restype = ctypes.c_int
        u.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
        ]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        u.SendMessageTimeoutW.argtypes = [
            wintypes.HWND, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t,
            ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(wintypes.DWORD),
        ]
        u.SendMessageTimeoutW.restype = ctypes.c_ssize_t

        # ICON_SMALL=0, ICON_BIG=1, ICON_SMALL2=2 (taskbar uses SMALL/SMALL2)
        icons = []
        for kind, cx, cy in ((0, 16, 16), (1, 48, 48), (2, 16, 16)):
            h = u.LoadImageW(None, str(icon_path), IMAGE_ICON, cx, cy, LR_LOADFROMFILE)
            if h:
                icons.append((kind, h))
        if not icons:
            log("window icon: could not load %s" % icon_path.name)
            return

        found: list[tuple[int, str]] = []
        CB = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        u.EnumWindows.argtypes = [CB, wintypes.LPARAM]
        u.EnumWindows.restype = wintypes.BOOL

        def _collect(hwnd: int, _lparam: int) -> bool:
            if not u.IsWindowVisible(hwnd):
                return True
            n = u.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            cls = ctypes.create_unicode_buffer(128)
            u.GetClassNameW(hwnd, cls, 128)
            if cls.value != "Chrome_WidgetWin_1":
                return True
            title = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, title, n + 1)
            wpid = wintypes.DWORD()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
            if wpid.value == pid:
                found.insert(0, (hwnd, title.value))
            elif "Star Voice" in title.value or "星星" in title.value:
                found.append((hwnd, title.value))
            return True

        logged = False
        for attempt in range(24):
            time.sleep(0.5 if attempt < 12 else 1.0)
            found = []
            u.EnumWindows(CB(_collect), 0)
            for hwnd, _title in found[:2]:
                res = wintypes.DWORD()
                for kind, h in icons:
                    u.SendMessageTimeoutW(
                        hwnd, WM_SETICON, kind, h,
                        SMTO_ABORTIFHUNG, 500, ctypes.byref(res),
                    )
            if found and not logged:
                log("window icon: applied to %r" % found[0][1][:60])
                logged = True
        # Icon handles are intentionally kept (never DestroyIcon); the window
        # owns them until the process exits.
    except Exception as exc:
        log("window icon: %s" % exc)


def _role_cmd(role: str) -> list[str]:
    """Command line to launch a role, works in source and packaged mode."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--role", role]
    script = {"server": "webui_server.py", "daemon": "breeze_daemon.py"}[role]
    return [_pythonw(), str(BASE / script)]


def _spawn(cmd: list[str], cwd: str | None = None) -> subprocess.Popen:
    return subprocess.Popen(
        cmd,
        cwd=cwd or str(BASE),
        creationflags=DETACHED_PROCESS | CREATE_NO_WINDOW,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _http_json(path: str, timeout: int = 3) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:%d%s" % (WEBUI_PORT, path), timeout=timeout
        ) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _post_json(path: str, timeout: int = 15) -> dict[str, Any] | None:
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (WEBUI_PORT, path),
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _napcat_online() -> bool:
    """Is the bot QQ / NapCat gateway already up? (avoid re-inject + re-scan)."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:3000/get_status", timeout=0.6) as r:
            data = json.loads(r.read().decode("utf-8")).get("data") or {}
            return bool(data.get("online"))
    except Exception:
        return False


# ---- internal role runner -------------------------------------------------
def run_role(role: str) -> None:
    sys.path.insert(0, str(BASE))
    if role == "server":
        import webui_server
        webui_server.main()
    elif role == "daemon":
        # breeze_daemon reads sys.argv[1] as its mode; keep it friendly.
        sys.argv = [sys.argv[0], "private"]
        import breeze_daemon
        breeze_daemon.main()
    else:
        log("unknown role: %s" % role)
        sys.exit(2)


# ---- launcher -------------------------------------------------------------
class Launcher:
    def __init__(self) -> None:
        self.procs: dict[str, subprocess.Popen] = {}
        self._cleaned = False
        self._lock_sock: socket.socket | None = None

    def acquire_lock(self) -> bool:
        """Prevent two launchers from fighting over the same server/daemon."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
        try:
            sock.bind(("127.0.0.1", LAUNCH_LOCK_PORT))
            sock.listen(1)
            self._lock_sock = sock
            return True
        except OSError as exc:
            log("another launcher is already running (lock port busy): %s" % exc)
            sock.close()
            return False

    def start(self) -> bool:
        if not self.acquire_lock():
            return False
        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
        atexit.register(self.cleanup)
        log("=" * 54)
        log("  Star Voice Bot launcher  (pid=%d)" % os.getpid())
        log("=" * 54)

        # 1) Web UI server
        log("starting Web UI server ...")
        self.procs["server"] = _spawn(_role_cmd("server"))
        if not self._wait_server():
            log("WARNING: server did not become ready in time")

        # 2) Voice daemon
        log("starting voice daemon ...")
        self.procs["daemon"] = _spawn(_role_cmd("daemon"))

        # 3) Bot QQ + NapCat. Opening the shortcut should bring the whole bot up.
        #    Only inject when offline, so an already-logged-in session is not
        #    kicked out and forced to scan the QR code again.
        if os.getenv("STAR_BOT_NO_NAPCAT") == "1":
            log("NapCat auto-start disabled by STAR_BOT_NO_NAPCAT=1")
        elif _napcat_online():
            log("NapCat already online; skipping auto-start")
        else:
            log("NapCat offline; auto-starting bot QQ + NapCat ...")
            res = _post_json("/api/napcat/start", timeout=20)
            if res is None:
                log("WARNING: could not reach /api/napcat/start")
            elif res.get("ok"):
                log("NapCat start command sent (QR code will appear in the panel)")
            else:
                log("NapCat start failed: %s" % (res.get("error") or res.get("message")))

        # 4) Panel window (can be disabled for headless smoke tests)
        browser = "" if os.getenv("STAR_BOT_NO_WINDOW") == "1" else _find_browser()
        if browser:
            log("opening panel window ...")
            profile = BASE / "chrome-app-profile"
            # Chromium caches favicons in this profile DB and reuses them for
            # the taskbar button. Drop it on every launch so an icon change
            # takes effect instead of serving a stale, blurry 16px bitmap.
            try:
                for cache in (profile / "Default").glob("Favicons*"):
                    cache.unlink(missing_ok=True)
                log("  favicon cache cleared")
            except OSError as exc:
                log("  favicon cache cleanup skipped: %s" % exc)
            self.procs["browser"] = _spawn([
                browser,
                "--app=http://127.0.0.1:%d/?v=7" % WEBUI_PORT,
                "--window-size=1180,880",
                "--window-position=100,45",
                "--no-first-run",
                "--user-data-dir=%s" % profile,
            ])
            # Chromium --app windows do not reliably inherit the favicon for
            # the taskbar button; set the window icon explicitly instead.
            threading.Thread(
                target=_apply_window_icon,
                args=(self.procs["browser"].pid, BASE / "star_geometric.ico"),
                daemon=True,
            ).start()
        else:
            log("no Chrome/Edge found; open http://127.0.0.1:%d manually" % WEBUI_PORT)

        log("ready. Watching UI liveness (timeout=%ds, grace=%ds)." %
            (HEARTBEAT_TIMEOUT, GRACE_PERIOD))
        return True

    def _wait_server(self, tries: int = 30) -> bool:
        for _ in range(tries):
            time.sleep(0.3)
            st = _http_json("/api/status")
            if st and st.get("ok"):
                return True
        return False

    def _should_exit(self, started: float) -> tuple[bool, str]:
        # a) Exit button in the UI set APP_EXIT
        st = _http_json("/api/state")
        if st and st.get("app_exit"):
            return True, "exit button pressed in UI"

        # b) Browser window closed?
        browser = self.procs.get("browser")
        if browser is not None and browser.poll() is not None:
            return True, "panel window closed"

        # c) UI heartbeat stopped? (only when a panel window was actually opened)
        if browser is not None and st and time.time() - started > GRACE_PERIOD:
            last = float(st.get("last_heartbeat") or 0)
            if last and time.time() - last > HEARTBEAT_TIMEOUT:
                return True, "UI heartbeat lost (panel closed)"

        # d) Server process died unexpectedly
        server = self.procs.get("server")
        if server is not None and server.poll() is not None:
            return True, "server process exited"
        return False, ""

    def watch(self) -> None:
        started = time.time()
        try:
            while True:
                time.sleep(WATCH_INTERVAL)
                should, reason = self._should_exit(started)
                if should:
                    log("shutdown triggered: %s" % reason)
                    break
        except KeyboardInterrupt:
            log("interrupted by user")
        finally:
            self.cleanup()

    def cleanup(self) -> None:
        """Stop EVERYTHING this launcher owns. Never touches the user's own QQ."""
        if self._cleaned:
            return
        self._cleaned = True
        log("tearing down all processes ...")

        sys.path.insert(0, str(BASE))
        # 1) Voice daemon (via its lock-port PID) + fallback to owned PID
        try:
            import webui_server as W
            ok, msg = W.stop_daemon()
            log("  daemon: %s" % msg)
            daemon = self.procs.get("daemon")
            if daemon is not None and daemon.poll() is None:
                daemon.terminate()
                log("  daemon fallback: terminated (pid %d)" % daemon.pid)
        except Exception as exc:
            log("  daemon stop error: %s" % exc)

        # 2) Bot QQ + NapCat process tree (NOT the user's own QQ)
        try:
            import webui_server as W
            ok, msg = W.kill_qq()
            log("  bot QQ: %s" % msg)
        except Exception as exc:
            log("  bot QQ stop error: %s" % exc)

        # 3) Ask the server to exit gracefully, then force-kill as fallback.
        #    /api/shutdown is POST-only; the previous GET returned 404 and the
        #    graceful shutdown never fired.
        _post_json("/api/shutdown", timeout=1)
        # Let the server run its finally block (which removes webui.pid) before
        # force-killing it; otherwise a stale pid file is left behind.
        server = self.procs.get("server")
        for _ in range(12):
            if server is None or server.poll() is not None:
                break
            time.sleep(0.1)
        for name in ("browser", "server"):
            proc = self.procs.get(name)
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    log("  %s: terminated (pid %d)" % (name, proc.pid))
                except Exception as exc:
                    log("  %s terminate error: %s" % (name, exc))
        try:
            PID_PATH.unlink(missing_ok=True)
        except Exception:
            pass
        if self._lock_sock is not None:
            try:
                self._lock_sock.close()
            except Exception:
                pass
            self._lock_sock = None
        log("all stopped. Goodbye.")


def main() -> None:
    # Internal role mode (used by the launcher itself / packaged exe children)
    if len(sys.argv) >= 3 and sys.argv[1] == "--role":
        run_role(sys.argv[2])
        return
    launcher = Launcher()
    if launcher.start():
        launcher.watch()


if __name__ == "__main__":
    main()
