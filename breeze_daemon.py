#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Breeze voice listener daemon.

Runs breeze_tts_bridge.py's listen mode in the background:
  - auto-restarts the listener if it crashes
  - single-instance lock (fixed local port) to avoid duplicate replies
  - stdout/stderr redirected to daemon.log when launched by pythonw.exe
    (pythonw has no console, so print() would otherwise fail)

Normally launched by Task Scheduler via pythonw.exe:
    pythonw.exe breeze_daemon.py [private|group]
"""
from __future__ import annotations

import os
import socket
import sys
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

if getattr(sys, "frozen", False):  # PyInstaller exe: use the folder containing the exe
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
LOG_PATH = BASE_DIR / "daemon.log"

# pythonw.exe has no console: redirect stdout/stderr into the log file so the
# bridge module's print() calls keep working and we retain a diagnostic trail.
if sys.stdout is None:
    sys.stdout = open(LOG_PATH, "a", encoding="utf-8", buffering=1)  # type: ignore[assignment]
if sys.stderr is None:
    sys.stderr = sys.stdout  # type: ignore[assignment]

_LOCK_PORT = 46789  # fixed port used only as a cross-process mutex
_lock_sock: socket.socket | None = None


def log(msg: str) -> None:
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    # stdout is already redirected to LOG_PATH under pythonw, so print() alone
    # is enough. Avoid also writing the file here or every line appears twice.
    try:
        print(line, flush=True)
    except Exception:
        try:
            with LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass


def acquire_single_instance_lock() -> bool:
    """Bind a fixed local port; failure means another daemon is already running."""
    global _lock_sock
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
    try:
        sock.bind(("127.0.0.1", _LOCK_PORT))
        sock.listen(1)
        _lock_sock = sock
        return True
    except OSError as exc:
        log("another daemon instance already running (lock port busy): %s" % exc)
        sock.close()
        return False


def build_listen_args(mode: str, cfg: dict) -> SimpleNamespace:
    """Build listen args from config['bridge'] (managed by the Web UI).

    reply_mode:
      - all-private : reply to everyone in private chat (default)
      - user        : only reply to a specific QQ (bridge.target_user)
      - group       : only reply inside a specific group (bridge.target_group)
      - all-group   : reply inside whatever group a message came from
    """
    bridge_cfg = cfg.get("bridge") or {}
    reply_mode = str(bridge_cfg.get("reply_mode") or "all-private").strip()
    target_user = str(bridge_cfg.get("target_user") or "").strip()
    target_group = str(bridge_cfg.get("target_group") or "").strip()

    if reply_mode == "user" and target_user:
        log("reply_mode = USER -> only %s (hot-reload enabled)" % target_user)
        return SimpleNamespace(to=target_user, group=None, group_only=False, dynamic=True)
    if reply_mode == "group" and target_group:
        log("reply_mode = GROUP -> only %s (hot-reload enabled)" % target_group)
        return SimpleNamespace(to=None, group=target_group, group_only=False, dynamic=True)
    if reply_mode == "all-group":
        log("reply_mode = ALL-GROUP -> source group (hot-reload enabled)")
        return SimpleNamespace(to=None, group=None, group_only=True, dynamic=True)

    # Fallback: command-line mode, then all-private
    if mode.lower() in ("group", "group-only", "grouponly"):
        log("reply_mode = all-group (from CLI mode)")
        return SimpleNamespace(to=None, group=None, group_only=True, dynamic=False)
    log("reply_mode = all-private (reply to sender, hot-reload enabled)")
    return SimpleNamespace(to=None, group=None, group_only=False, dynamic=True)


def main() -> None:
    if not acquire_single_instance_lock():
        return

    mode = sys.argv[1] if len(sys.argv) > 1 else "private"

    import breeze_tts_bridge as bridge

    cfg = bridge.load_config()
    listen_args = build_listen_args(mode, cfg)

    log("daemon started (pid=%d, mode=%s)" % (os.getpid(), mode))
    restart_delay = 3
    while True:
        try:
            bridge.cmd_listen(listen_args, cfg)
        except KeyboardInterrupt:
            log("daemon stopped by user")
            return
        except Exception as exc:
            log("listener crashed: %s" % exc)
            log(traceback.format_exc())
        log("restarting listener in %ds ..." % restart_delay)
        time.sleep(restart_delay)


if __name__ == "__main__":
    main()
