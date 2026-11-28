#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Local Web UI server for the NapCat Breeze voice bot.

Manages:
  - Breeze / LLM API settings + persona  (breeze_config.json)
  - reply target & group triggers (bridge section in breeze_config.json)
  - daemon start / stop / restart
  - NapCat status, QR login & launcher log
  - in-browser TTS audition, live chat playground, and QQ message sender
  - long-term memory studio & recent conversation feed
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

if getattr(sys, "frozen", False):  # PyInstaller exe: use the folder containing the exe
    BASE = Path(sys.executable).resolve().parent
else:
    BASE = Path(__file__).resolve().parent

# pythonw.exe / frozen exe have no console: keep a diagnostic trail on disk.
if sys.stdout is None:
    sys.stdout = open(BASE / "webui.log", "a", encoding="utf-8", buffering=1)  # type: ignore
if sys.stderr is None:
    sys.stderr = sys.stdout  # type: ignore

if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import breeze_tts_bridge as bridge  # noqa: E402

CONFIG_PATH = BASE / "breeze_config.json"
LOG_PATH = BASE / "daemon.log"
DAEMON_PATH = BASE / "breeze_daemon.py"
BRIDGE_PATH = BASE / "breeze_tts_bridge.py"
MEMORY_PATH = BASE / "memory.json"
TTS_DIR = BASE / "tts"
# In the packaged exe the static assets are bundled read-only into _MEIPASS
# (dist/StarVoiceBot/_internal/webui_static); user data lives next to the exe.
if getattr(sys, "frozen", False):
    STATIC_DIR = Path(getattr(sys, "_MEIPASS", BASE)) / "webui_static"
else:
    STATIC_DIR = BASE / "webui_static"

PY_EXE = sys.executable
PYW_EXE = str(Path(PY_EXE).with_name("pythonw.exe"))
if not Path(PYW_EXE).exists():
    PYW_EXE = PY_EXE

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def daemon_cmd() -> list[str]:
    """Launch the daemon from source or from the future packaged exe."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--role", "daemon"]
    return [PYW_EXE, str(DAEMON_PATH), "private"]


LOCK_PORT = 46789
NAPCAT_HTTP = "http://127.0.0.1:3000"
SERVER_PORT = int(os.getenv("WEBUI_PORT", "8899"))
PID_PATH = BASE / "webui.pid"

# --- NapCat launcher / QR login ---
NAPCAT_DIR = BASE / "NapCat.Shell"
NAPCAT_LAUNCH_LOG = BASE / "napcat_launcher.log"
QRCODE_PATH = NAPCAT_DIR / "cache" / "qrcode.png"
LAUNCHER_BAT = BASE / "napcat-launch-internal.bat"

CORS = "http://127.0.0.1:%d" % SERVER_PORT
ALLOWED_ORIGINS = {
    CORS,
    "http://localhost:%d" % SERVER_PORT,
}
MAX_BODY_BYTES = 1024 * 1024
_HTTPD: ThreadingHTTPServer | None = None

# UI liveness: the browser panel posts a heartbeat every few seconds.
LAST_HEARTBEAT: float = time.time()
APP_EXIT: bool = False  # set by /api/shutdown so the launcher can tear down

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SAFE_AUDIO_RE = re.compile(r"^[a-zA-Z0-9_.-]+\.(mp3|wav|ogg|opus)$")


# ----------------------------- helpers -----------------------------

_ALLOWED_FORMATS = {"mp3", "wav", "ogg", "opus"}
_BLOCKED_LLM_HOSTS = {
    "169.254.169.254", "169.254.169.253", "169.254.170.2",
    "metadata", "metadata.google.internal",
}


def _safe_int(value: Any, default: int, lo: int | None = None, hi: int | None = None) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def _safe_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _within(path: Path, root: Path) -> bool:
    """True only when path is really inside root (not a string-prefix sibling)."""
    try:
        return path.is_relative_to(root)
    except AttributeError:  # Python < 3.9
        return os.path.commonpath([str(path), str(root)]) == str(root)


def validate_config(cfg: dict[str, Any]) -> list[str]:
    """Reject values that would enable SSRF / arbitrary file writes.

    Applied both when saving config and when a request supplies a temporary
    config override (tts preview / playground), so it cannot be bypassed.
    """
    errs: list[str] = []
    fmt = str(cfg.get("output_format") or "mp3").strip().lower()
    if fmt not in _ALLOWED_FORMATS:
        errs.append("output_format 只能是 mp3 / wav / ogg / opus")
    llm = cfg.get("llm") or {}
    if isinstance(llm, dict):
        base = str(llm.get("base_url") or "").strip()
        if base:
            if "://" not in base:
                errs.append("llm.base_url 必须以 http:// 或 https:// 开头")
            else:
                u = urlparse(base)
                host = (u.hostname or "").lower()
                if u.scheme not in ("http", "https"):
                    errs.append("llm.base_url 协议只能是 http/https")
                elif not host or u.username or u.password:
                    errs.append("llm.base_url 含有非法的主机名或用户信息")
                elif host in _BLOCKED_LLM_HOSTS:
                    errs.append("llm.base_url 不允许指向云元数据服务")
    return errs


def read_config() -> dict[str, Any]:
    return bridge.load_config(create=True)


def write_config(cfg: dict[str, Any]) -> None:
    # The daemon hot-reloads this file from another process; hold the shared
    # lock and use a unique temp name so a concurrent reader never sees a
    # partial file and two writers never collide.
    with bridge.file_lock("config"):
        bridge.atomic_write_json(CONFIG_PATH, cfg)


def daemon_pid() -> int | None:
    """Find daemon PID via the single-instance lock port (Windows netstat)."""
    try:
        out = subprocess.run(
            ["netstat", "-ano"], capture_output=True, text=True,
            encoding="utf-8", errors="ignore", timeout=10,
            creationflags=CREATE_NO_WINDOW,
        ).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[0].upper() == "TCP" \
                    and parts[1].endswith(":%d" % LOCK_PORT) \
                    and parts[3].upper() == "LISTENING":
                return int(parts[4])
    except Exception:
        pass
    return None


def napcat_status() -> dict[str, Any]:
    result: dict[str, Any] = {"online": False, "user_id": "", "nickname": "", "error": ""}
    try:
        r = requests.get(NAPCAT_HTTP + "/get_status", timeout=0.6).json()
        data = r.get("data") or {}
        result["online"] = bool(data.get("online"))
    except Exception as exc:
        result["error"] = "HTTP 不可用: %s" % exc
        return result
    try:
        r = requests.get(NAPCAT_HTTP + "/get_login_info", timeout=1.0).json()
        data = r.get("data") or {}
        result["user_id"] = str(data.get("user_id") or "")
        result["nickname"] = str(data.get("nickname") or "")
    except Exception as exc:
        result["error"] = (result["error"] + " / 账号查询失败: %s" % exc).strip(" /")
    return result


def read_log(lines: int = 120) -> str:
    try:
        content = LOG_PATH.read_text(encoding="utf-8", errors="ignore")
        return "\n".join(content.splitlines()[-lines:])
    except FileNotFoundError:
        return "(暂无日志，进程启动后会生成 daemon.log)"


def clear_log() -> tuple[bool, str]:
    try:
        LOG_PATH.write_text("", encoding="utf-8")
        return True, "进程日志已清空"
    except Exception as exc:
        return False, "清空日志失败: %s" % exc


def start_daemon() -> tuple[bool, str]:
    if daemon_pid() is not None:
        return False, "进程已经在运行"
    try:
        subprocess.Popen(
            daemon_cmd(),
            cwd=str(BASE),
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        return False, "启动失败: %s" % exc
    for _ in range(20):
        time.sleep(0.3)
        pid = daemon_pid()
        if pid is not None:
            return True, "进程已启动 (PID %d)" % pid
    return True, "已发出启动命令，正在等待进程就绪（请刷新状态）"


def stop_daemon() -> tuple[bool, str]:
    pid = daemon_pid()
    if pid is None:
        return False, "进程当前未运行"
    try:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True,
                       timeout=10, creationflags=CREATE_NO_WINDOW)
    except Exception as exc:
        return False, "停止失败: %s" % exc
    return True, "进程已停止 (PID %d)" % pid


def send_test_voice(to: str, text: str) -> tuple[bool, str]:
    return send_qq_message("private", to, text, "voice")


def send_qq_message(
    target_type: str, target_id: str, text: str, fmt: str = "voice"
) -> tuple[bool, str]:
    target_id = str(target_id or "").strip()
    text = str(text or "").strip()
    target_type = "group" if target_type == "group" else "private"
    fmt = fmt if fmt in ("voice", "voice+text", "text") else "voice"
    if not target_id:
        return False, "请填写接收的 %s" % ("群号" if target_type == "group" else "QQ 号")
    if not text:
        text = "你好呀，我是星星，测试语音成功啦！"
    try:
        cfg = read_config()
        uid = None if target_type == "group" else target_id
        gid = target_id if target_type == "group" else None
        buf = io.StringIO()
        t0 = time.perf_counter()
        with contextlib.redirect_stdout(buf):
            paths = bridge.speak_text(text, cfg, uid, gid, reply_format=fmt, display_text=text)
        ms = int((time.perf_counter() - t0) * 1000)
        bridge.record_activity({
            "id": uuid.uuid4().hex[:8],
            "ts": int(time.time()),
            "session_key": f"g:{gid}" if gid else f"u:{uid}",
            "sender_name": "主动发送",
            "is_group": bool(gid),
            "user_text": "(管理面板主动发送)",
            "reply_text": text,
            "mode": fmt,
            "audio_file": paths[-1].name if paths else "",
            "llm_ms": 0,
            "tts_ms": ms,
            "status": "ok",
            "error": "",
        })
        out = buf.getvalue().strip()
        return True, out or "消息已发送"
    except Exception as exc:
        return False, "发送失败: %s" % exc


def list_voices(api_key: str) -> tuple[bool, Any]:
    if not api_key or not str(api_key).strip():
        return False, "请先填写 Breeze API Key"
    try:
        r = requests.get(
            "https://api.breeze.blue/v1/voices",
            headers={"xi-api-key": str(api_key).strip()}, timeout=20,
        )
        if r.status_code != 200:
            return False, "Breeze 返回 HTTP %d: %s" % (r.status_code, r.text[:200])
        data = r.json()
        voices = data.get("voices", data if isinstance(data, list) else [])
        simple = [
            {
                "voice_id": v.get("voice_id"),
                "name": v.get("name"),
                "language_code": v.get("language_code", ""),
                "origin": v.get("origin", ""),
                "description": v.get("description", ""),
                "preview_url": v.get("preview_url", ""),
            }
            for v in voices
        ]
        return True, simple
    except Exception as exc:
        return False, "查询失败: %s" % exc


def preview_tts(text: str, config_override: dict[str, Any] | None = None) -> dict[str, Any]:
    """Synthesize text for in-browser playback using current or overridden settings."""
    cfg = read_config()
    if isinstance(config_override, dict) and config_override:
        cfg = bridge.deep_merge(cfg, config_override)
    errs = validate_config(cfg)
    if errs:
        return {"ok": False, "error": "配置校验失败：" + "；".join(errs)}
    raw = str(text or "").strip() or "你好呀，我是星星，很高兴认识你！"
    llm_cfg = cfg.get("llm") or {}
    clean = bridge.clean_for_tts(raw, bool(llm_cfg.get("strip_stage_directions", True)))
    t0 = time.perf_counter()
    audio_path = bridge.synthesize(clean or raw, cfg)
    ms = int((time.perf_counter() - t0) * 1000)
    size = audio_path.stat().st_size if audio_path.exists() else 0
    return {
        "ok": True,
        "filename": audio_path.name,
        "audio_url": "/api/tts/file/" + audio_path.name,
        "size": size,
        "latency_ms": ms,
        "spoken_text": clean or raw,
    }


def playground_chat(
    message: str,
    session: str = "web:playground",
    speak: bool = True,
    save_history: bool = True,
    config_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run an interactive test chat turn with 星星 right in the Web UI."""
    msg = str(message or "").strip()
    if not msg:
        return {"ok": False, "error": "请输入聊天内容"}
    session = str(session or "web:playground").strip() or "web:playground"
    cfg = read_config()
    if isinstance(config_override, dict) and config_override:
        cfg = bridge.deep_merge(cfg, config_override)
    errs = validate_config(cfg)
    if errs:
        return {"ok": False, "error": "配置校验失败：" + "；".join(errs)}

    try:
        res = bridge.generate_reply_detailed(
            msg,
            cfg,
            session,
            sender_name="试聊用户",
            is_group=False,
            save_history=save_history,
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    out: dict[str, Any] = {
        "ok": True,
        "reply": res["reply"],
        "tts_text": res["tts_text"],
        "llm_ms": res["latency_ms"],
        "model": res["model"],
        "notes_used": res["notes_used"],
        "audio_url": "",
        "tts_ms": 0,
        "tts_error": "",
    }
    if speak and str(cfg.get("api_key") or "").strip().startswith("brz_"):
        t0 = time.perf_counter()
        try:
            audio_path = bridge.synthesize(res["tts_text"] or res["reply"], cfg)
            out["tts_ms"] = int((time.perf_counter() - t0) * 1000)
            out["audio_url"] = "/api/tts/file/" + audio_path.name
            out["audio_file"] = audio_path.name
        except Exception as exc:
            out["tts_error"] = str(exc)
    return out


def tts_cache_stats() -> dict[str, Any]:
    count = 0
    total_bytes = 0
    if TTS_DIR.exists():
        for p in TTS_DIR.iterdir():
            if p.is_file() and p.suffix.lower() in (".mp3", ".wav", ".ogg", ".opus"):
                try:
                    total_bytes += p.stat().st_size
                    count += 1
                except OSError:
                    pass
    return {"files": count, "bytes": total_bytes}


def activity_summary() -> dict[str, Any]:
    items = bridge.read_recent_activity(60)
    today_prefix = time.strftime("%Y-%m-%d")
    today_count = 0
    latencies: list[int] = []
    for item in items:
        ts = item.get("ts")
        if ts and time.strftime("%Y-%m-%d", time.localtime(ts)) == today_prefix:
            today_count += 1
        total_ms = int(item.get("llm_ms") or 0) + int(item.get("tts_ms") or 0)
        if total_ms > 0:
            latencies.append(total_ms)
    avg_ms = int(sum(latencies) / len(latencies)) if latencies else 0
    return {
        "ok": True,
        "items": list(reversed(items)),
        "today_count": today_count,
        "total_recent": len(items),
        "avg_latency_ms": avg_ms,
        "tts_cache": tts_cache_stats(),
    }


# ----------------------------- memory management -----------------------------

MEM_LOCK = threading.Lock()


def _empty_memory() -> dict[str, Any]:
    return {"sessions": {}, "notes": {}, "session_meta": {}}


def memory_read() -> dict[str, Any]:
    """Read memory.json fresh (WebUI is a separate process from the daemon)."""
    with MEM_LOCK:
        data: dict[str, Any] = _empty_memory()
        if MEMORY_PATH.exists():
            try:
                loaded = json.loads(MEMORY_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    if isinstance(loaded.get("sessions"), dict):
                        data["sessions"] = loaded["sessions"]
                    if isinstance(loaded.get("notes"), dict):
                        data["notes"] = loaded["notes"]
                    if isinstance(loaded.get("session_meta"), dict):
                        data["session_meta"] = loaded["session_meta"]
            except Exception:
                pass
        return data


def memory_write(data: dict[str, Any]) -> None:
    """Prefer memory_transaction() for read-modify-write; kept for compatibility."""
    with bridge.file_lock("memory"):
        bridge.atomic_write_json(MEMORY_PATH, data)


def memory_summary() -> dict[str, Any]:
    mem = memory_read()
    sessions = mem["sessions"]
    notes = mem["notes"]
    meta_map = mem.get("session_meta") or {}
    rows: list[dict[str, Any]] = []
    all_keys = set(sessions) | set(notes) | set(meta_map)
    for key in all_keys:
        msgs = sessions.get(key, [])
        ns = notes.get(key, [])
        meta = meta_map.get(key) if isinstance(meta_map.get(key), dict) else {}
        last = ""
        if msgs and isinstance(msgs[-1], dict):
            last = str(msgs[-1].get("content", ""))[:50]
        last_ts = int(meta.get("last_ts") or 0)
        if not last_ts and ns:
            last_ts = max((int(n.get("ts") or 0) for n in ns if isinstance(n, dict)), default=0)
        rows.append({
            "key": key,
            "name": str(meta.get("name") or ""),
            "type": str(meta.get("type") or ("group" if key.startswith("g:") else "private")),
            "last_ts": last_ts,
            "messages": len(msgs) if isinstance(msgs, list) else 0,
            "notes": len(ns) if isinstance(ns, list) else 0,
            "last": last,
        })
    rows.sort(key=lambda r: (r["last_ts"], r["messages"], r["notes"]), reverse=True)
    return {
        "ok": True,
        "sessions": rows,
        "total_sessions": len(rows),
        "total_messages": sum(r["messages"] for r in rows),
        "total_notes": sum(r["notes"] for r in rows),
        "notes": notes,
        "conversations": sessions,
        "session_meta": meta_map,
    }


def memory_add_note(session: str, text: str) -> tuple[bool, str]:
    text = str(text).strip()
    if not session or not text:
        return False, "会话和记忆内容都不能为空"

    def _mutate(mem: dict[str, Any]) -> tuple[bool, str]:
        notes = mem["notes"].get(session)
        if not isinstance(notes, list):
            notes = []
            mem["notes"][session] = notes
        if any(str(n.get("text", "")).strip() == text for n in notes if isinstance(n, dict)):
            return False, "这条记忆已经存在"
        notes.append({"text": text, "ts": int(time.time()), "source": "manual"})
        return True, "记忆已添加"

    return bridge.memory_transaction(_mutate)


def memory_update_note(session: str, index: Any, text: str) -> tuple[bool, str]:
    text = str(text).strip()
    if not text:
        return False, "记忆内容不能为空"
    idx = _safe_int(index, -1)

    def _mutate(mem: dict[str, Any]) -> tuple[bool, str]:
        notes = mem["notes"].get(session, [])
        if not isinstance(notes, list) or idx < 0 or idx >= len(notes) \
                or not isinstance(notes[idx], dict):
            return False, "记忆序号无效"
        notes[idx]["text"] = text
        notes[idx]["source"] = "manual"
        return True, "记忆已更新"

    return bridge.memory_transaction(_mutate)


def memory_delete_note(session: str, index: Any) -> tuple[bool, str]:
    idx = _safe_int(index, -1)

    def _mutate(mem: dict[str, Any]) -> tuple[bool, str]:
        notes = mem["notes"].get(session, [])
        if not isinstance(notes, list) or idx < 0 or idx >= len(notes):
            return False, "记忆序号无效"
        removed = notes.pop(idx)
        label = removed.get("text", "") if isinstance(removed, dict) else removed
        return True, "已删除: %s" % str(label)[:40]

    return bridge.memory_transaction(_mutate)


def memory_clear_session(session: str, scope: str = "messages") -> tuple[bool, str]:
    session = str(session or "").strip()
    scope = str(scope or "messages")
    if not session:
        return False, "未指定会话"

    def _mutate(mem: dict[str, Any]) -> tuple[bool, str]:
        if scope == "messages":
            mem["sessions"].pop(session, None)
            return True, "已清空该会话的对话历史（保留长期记忆）"
        if scope == "notes":
            mem["notes"].pop(session, None)
            return True, "已清空该会话的长期记忆"
        mem["sessions"].pop(session, None)
        mem["notes"].pop(session, None)
        mem.setdefault("session_meta", {}).pop(session, None)
        return True, "已删除该会话的全部记忆与对话"

    return bridge.memory_transaction(_mutate)


def memory_clear(scope: str) -> tuple[bool, str]:
    scope = str(scope or "all")

    def _mutate(mem: dict[str, Any]) -> tuple[bool, str]:
        if scope == "notes":
            mem["notes"] = {}
            return True, "已清空全部长期记忆"
        if scope == "sessions":
            mem["sessions"] = {}
            return True, "已清空全部对话历史"
        mem.update(_empty_memory())
        return True, "已清空全部记忆与对话历史"

    return bridge.memory_transaction(_mutate)


def memory_extract(session: str) -> tuple[bool, str]:
    """Manually trigger fact extraction for one session (synchronous)."""
    session = str(session or "").strip()
    if not session:
        return False, "请选择一个会话"
    mem = memory_read()
    history = (mem.get("sessions") or {}).get(session, [])
    if not history:
        return False, "该会话暂无对话记录"
    try:
        cfg = read_config()
        llm = cfg.get("llm") or {}
        llm.setdefault("memory_max_notes", 20)
        cfg["llm"] = llm
        facts = bridge.extract_facts(history, cfg)
        if not facts:
            return True, "没有提取到值得记住的新事实（对话内容较少或模型判断无需记忆）"
        cap = max(1, _safe_int(llm.get("memory_max_notes", 20), 20))

        def _mutate(mem: dict[str, Any]) -> tuple[bool, str]:
            notes = mem["notes"].get(session)
            if not isinstance(notes, list):
                notes = []
                mem["notes"][session] = notes
            existing = {str(n.get("text", "")).strip() for n in notes if isinstance(n, dict)}
            added = 0
            for fact in facts:
                if fact in existing:
                    continue
                notes.append({"text": fact, "ts": int(time.time()), "source": "auto"})
                existing.add(fact)
                added += 1
            if len(notes) > cap:
                del notes[: len(notes) - cap]
            return True, ("提炼完成，新增 %d 条：" % added) + chr(10) + chr(10).join("- " + f for f in facts)

        return bridge.memory_transaction(_mutate)
    except Exception as exc:
        return False, "提炼失败: %s" % exc


# ----------------------------- NapCat launcher -----------------------------

LAUNCH_LOG_LOCK = threading.Lock()


def _launcher_alive() -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq NapCatWinBootMain.exe"],
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=10,
            creationflags=CREATE_NO_WINDOW,
        ).stdout
        return "NapCatWinBootMain.exe" in out
    except Exception:
        return False


def read_launcher_log(lines: int = 200) -> str:
    try:
        raw = NAPCAT_LAUNCH_LOG.read_bytes()
        for enc in ("utf-8", "gbk"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = raw.decode("utf-8", errors="replace")
        text = _ANSI_RE.sub("", text)
        return "\n".join(text.splitlines()[-lines:])
    except FileNotFoundError:
        return "(暂无启动日志。点击「启动 NapCat」后，后台输出会实时显示在这里)"


def qrcode_info() -> dict[str, Any]:
    info: dict[str, Any] = {"exists": False, "mtime": 0, "size": 0}
    try:
        if QRCODE_PATH.exists():
            st = QRCODE_PATH.stat()
            info.update(exists=True, mtime=int(st.st_mtime), size=st.st_size)
    except Exception:
        pass
    return info


def _boot_pids() -> list[str]:
    pids: list[str] = []
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq NapCatWinBootMain.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=10,
            creationflags=CREATE_NO_WINDOW,
        ).stdout
        for line in out.splitlines():
            if "NapCatWinBootMain.exe" not in line:
                continue
            parts = line.strip().strip('"').split('","')
            if len(parts) >= 2 and parts[1].isdigit():
                pids.append(parts[1])
    except Exception:
        pass
    return pids


def kill_qq() -> tuple[bool, str]:
    """Only kill the NapCat-injected QQ process TREE; never touch the user's own QQ."""
    boot_pids = _boot_pids()
    killed: list[str] = []
    for pid in boot_pids:
        try:
            r = subprocess.run(
                ["taskkill", "/F", "/PID", pid, "/T"], capture_output=True, text=True,
                encoding="utf-8", errors="ignore", timeout=20,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode == 0:
                killed.append("注入进程树(PID %s)" % pid)
        except Exception:
            pass
    if killed:
        return True, "已关闭机器人：" + ", ".join(killed) + "（未影响你自己的 QQ）"
    if _launcher_alive():
        return True, "NapCat 进程仍在退出中，请稍候"
    return True, "机器人 NapCat 未运行（未关闭任何 QQ，避免误关你自己的 QQ）"


def start_napcat() -> tuple[bool, str]:
    if not LAUNCHER_BAT.exists():
        return False, "找不到启动脚本: %s" % LAUNCHER_BAT
    notes: list[str] = []
    killed, kill_msg = kill_qq()
    notes.append(kill_msg)
    time.sleep(2.0)
    try:
        with LAUNCH_LOG_LOCK:
            with NAPCAT_LAUNCH_LOG.open("w", encoding="utf-8") as fh:
                fh.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), kill_msg))
                fh.write("[%s] 启动 NapCat（后台输出实时写入本文件）\n" %
                         time.strftime("%Y-%m-%d %H:%M:%S"))
        log_fh = NAPCAT_LAUNCH_LOG.open("a", encoding="utf-8", errors="ignore")
        try:
            subprocess.Popen(
                ["cmd.exe", "/c", str(LAUNCHER_BAT)],
                cwd=str(BASE),
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT,
            )
        finally:
            log_fh.close()
        notes.append("NapCat 启动命令已发出，请稍候查看后台输出与二维码")
        return True, "；".join(notes)
    except Exception as exc:
        return False, "启动失败: %s" % exc


def stop_napcat() -> tuple[bool, str]:
    return kill_qq()


def diagnose() -> dict[str, Any]:
    """Run parallel connectivity checks for external dependencies & local services."""
    cfg = read_config()
    llm = cfg.get("llm") or {}

    def check_breeze() -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            r = requests.get(
                "https://api.breeze.blue/v1/voices",
                headers={"xi-api-key": str(cfg.get("api_key") or "")}, timeout=12,
            )
            ms = int((time.perf_counter() - t0) * 1000)
            if r.status_code == 200:
                n = len((r.json() if isinstance(r.json(), dict) else {}).get("voices", []))
                return {"name": "Breeze 语音", "status": "ok", "latency_ms": ms, "detail": "密钥有效，可用音色 %d 个" % n}
            return {"name": "Breeze 语音", "status": "err", "latency_ms": ms, "detail": "HTTP %d" % r.status_code}
        except Exception as exc:
            return {"name": "Breeze 语音", "status": "err", "latency_ms": int((time.perf_counter() - t0) * 1000), "detail": str(exc)[:80]}

    def check_llm() -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            base = str(llm.get("base_url") or "").rstrip("/")
            key = str(llm.get("api_key") or "")
            r = requests.post(
                base + "/chat/completions",
                headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                json={"model": llm.get("model") or "", "messages": [{"role": "user", "content": "ping"}],
                      "max_tokens": 5, "stream": False},
                timeout=(8, 15),
            )
            ms = int((time.perf_counter() - t0) * 1000)
            if r.status_code == 200:
                return {"name": "大模型 API", "status": "ok", "latency_ms": ms, "detail": "连通，模型 %s" % llm.get("model")}
            return {"name": "大模型 API", "status": "err", "latency_ms": ms, "detail": "HTTP %d: %s" % (r.status_code, r.text[:60])}
        except Exception as exc:
            return {"name": "大模型 API", "status": "err", "latency_ms": int((time.perf_counter() - t0) * 1000), "detail": str(exc)[:80]}

    def check_napcat() -> dict[str, Any]:
        t0 = time.perf_counter()
        st = napcat_status()
        ms = int((time.perf_counter() - t0) * 1000)
        if st.get("online"):
            return {"name": "NapCat 网关", "status": "ok", "latency_ms": ms, "detail": "在线，账号 %s (%s)" % (st.get("nickname") or "-", st.get("user_id"))}
        return {"name": "NapCat 网关", "status": "err", "latency_ms": ms, "detail": "离线 / 未扫码登录"}

    def check_daemon() -> dict[str, Any]:
        t0 = time.perf_counter()
        pid = daemon_pid()
        ms = int((time.perf_counter() - t0) * 1000)
        return {
            "name": "语音进程",
            "status": "ok" if pid else "err",
            "latency_ms": ms,
            "detail": ("运行中 PID %d（支持配置热更新）" % pid) if pid else "未运行",
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(fn) for fn in (check_breeze, check_llm, check_napcat, check_daemon)]
        results = [f.result() for f in futs]

    return {"ok": True, "results": results}


# ----------------------------- HTTP handler -----------------------------

_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml; charset=utf-8",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write("[webui] %s - %s\n" % (self.address_string(), fmt % args))

    def _send(
        self, code: int, body: bytes, ctype: str, extra_headers: dict[str, str] | None = None
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", CORS)
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        if extra_headers:
            for hk, hv in extra_headers.items():
                self.send_header(hk, hv)
        self.end_headers()
        self.wfile.write(body)

    def _json(
        self, obj: Any, code: int = 200, extra_headers: dict[str, str] | None = None
    ) -> None:
        self._send(
            code,
            json.dumps(obj, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
            extra_headers=extra_headers,
        )

    def _guard(self) -> bool:
        """Reject cross-site requests (CSRF / DNS rebinding).

        The panel is same-origin. The launcher and local scripts send no
        Origin/Referer and are allowed through.
        """
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if origin:
            return origin in ALLOWED_ORIGINS
        ref = self.headers.get("Referer") or ""
        if ref:
            p = urlparse(ref)
            if p.scheme and p.netloc:
                return ("%s://%s" % (p.scheme, p.netloc)) in ALLOWED_ORIGINS
        return True

    def _body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not length or length > MAX_BODY_BYTES:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def do_OPTIONS(self) -> None:
        if not self._guard():
            self._json({"ok": False, "error": "forbidden origin"}, 403)
            return
        self._send(204, b"", "text/plain")

    def do_HEAD(self) -> None:
        if not self._guard():
            self._json({"ok": False, "error": "forbidden origin"}, 403)
            return
        path = url_path(self.path)
        if path == "/api/qrcode" and QRCODE_PATH.exists():
            try:
                size = QRCODE_PATH.stat().st_size
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.end_headers()
                return
            except Exception:
                pass
        self._send(200, b"", "text/plain")

    def do_GET(self) -> None:
        if not self._guard():
            self._json({"ok": False, "error": "forbidden origin"}, 403)
            return
        try:
            self._get(url_path(self.path))
        except Exception as exc:
            self._json({"ok": False, "error": "internal error: %s" % exc}, 500)

    def _get(self, path: str) -> None:
        if path in ("/", "/index.html"):
            index = STATIC_DIR / "index.html"
            if index.exists():
                self._send(
                    200,
                    index.read_bytes(),
                    "text/html; charset=utf-8",
                    extra_headers={"Cache-Control": "no-cache"},
                )
            else:
                self._send(200, b"<h1>webui_static/index.html missing</h1>", "text/html; charset=utf-8")
            return

        if path == "/favicon.ico":
            fav = STATIC_DIR / "favicon.ico"
            if fav.is_file():
                self._send(200, fav.read_bytes(), "image/x-icon")
            else:
                self._json({"ok": False, "error": "not found"}, 404)
            return

        if path.startswith("/static/"):
            name = path[len("/static/"):]
            root = STATIC_DIR.resolve()
            target = (STATIC_DIR / name).resolve()
            # avatar.jpg holds the user's own picture and is git-ignored;
            # fall back to the committed placeholder so clones don't 404.
            if not target.is_file() and name == "avatar.jpg":
                target = (STATIC_DIR / "avatar_default.jpg").resolve()
            # A plain string startswith() also matches sibling dirs such as
            # "webui_static_evil", which allows reading files outside the root.
            if target.is_file() and _within(target, root):
                ctype = _MIME_TYPES.get(target.suffix.lower(), "application/octet-stream")
                extra = {"Cache-Control": "no-cache"} if target.suffix.lower() in (".css", ".js", ".html") else None
                self._send(200, target.read_bytes(), ctype, extra_headers=extra)
            else:
                self._json({"ok": False, "error": "not found"}, 404)
            return

        if path.startswith("/api/tts/file/"):
            fname = path[len("/api/tts/file/"):]
            if not _SAFE_AUDIO_RE.match(fname):
                self._json({"ok": False, "error": "invalid filename"}, 400)
                return
            target = (TTS_DIR / fname).resolve()
            if target.is_file() and _within(target, TTS_DIR.resolve()):
                ctype = _MIME_TYPES.get(target.suffix.lower(), "audio/mpeg")
                self._send(200, target.read_bytes(), ctype, extra_headers={"Cache-Control": "no-store"})
            else:
                self._json({"ok": False, "error": "audio not found"}, 404)
            return

        if path == "/api/config":
            try:
                self._json({"ok": True, "config": read_config()})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/status":
            pid = daemon_pid()
            self._json({
                "ok": True,
                "daemon": {"running": pid is not None, "pid": pid},
                "napcat": napcat_status(),
            })
            return

        if path == "/api/voices":
            key = query_param(self.path, "key") or str(read_config().get("api_key") or "")
            ok, data = list_voices(key)
            self._json({"ok": ok, "voices": data} if ok else {"ok": False, "error": data})
            return

        if path == "/api/log":
            lines = _safe_int(query_param(self.path, "lines") or "160", 160, 20, 1000)
            self._json({"ok": True, "log": read_log(lines)})
            return

        if path == "/api/qrcode":
            try:
                if not QRCODE_PATH.exists():
                    self._send(404, b"no qrcode yet", "text/plain; charset=utf-8")
                    return
                body = QRCODE_PATH.read_bytes()
                self._send(
                    200,
                    body,
                    "image/png",
                    extra_headers={
                        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                        "Pragma": "no-cache",
                    },
                )
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/qrcode/status":
            self._json({"ok": True, **qrcode_info()})
            return

        if path == "/api/napcat-log":
            lines = _safe_int(query_param(self.path, "lines") or "300", 300, 20, 1000)
            self._json({"ok": True, "log": read_launcher_log(lines)})
            return

        if path == "/api/diagnose":
            try:
                self._json(diagnose())
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/activity":
            try:
                self._json(activity_summary())
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/heartbeat":
            global LAST_HEARTBEAT
            LAST_HEARTBEAT = time.time()
            self._json({"ok": True, "t": LAST_HEARTBEAT})
            return

        if path == "/api/state":
            self._json({
                "ok": True,
                "last_heartbeat": LAST_HEARTBEAT,
                "app_exit": APP_EXIT,
                "pid": os.getpid(),
            })
            return

        if path == "/api/memory":
            try:
                self._json(memory_summary())
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/memory/export":
            try:
                data = json.dumps(memory_read(), ensure_ascii=False, indent=2).encode("utf-8")
                self._send(
                    200,
                    data,
                    "application/json; charset=utf-8",
                    extra_headers={
                        "Content-Disposition": 'attachment; filename="star_memory_backup.json"'
                    },
                )
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        self._json({"ok": False, "error": "unknown path"}, 404)

    def do_POST(self) -> None:
        if not self._guard():
            self._json({"ok": False, "error": "forbidden origin"}, 403)
            return
        # Requiring application/json forces a CORS preflight for any cross-site
        # POST; combined with _guard() on OPTIONS this blocks text/plain CSRF.
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._json({"ok": False, "error": "Content-Type must be application/json"}, 415)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            length = 0
        if length > MAX_BODY_BYTES:
            # Drain (bounded) so the client does not get a connection reset
            # while it is still uploading the oversized body.
            try:
                remaining = min(length, 8 * 1024 * 1024)
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except Exception:
                pass
            self.close_connection = True
            self._json({"ok": False, "error": "request body too large"}, 413)
            return
        try:
            body = self._body()
            if not isinstance(body, dict):
                self._json({"ok": False, "error": "invalid JSON body"}, 400)
                return
            self._post(url_path(self.path), body)
        except Exception as exc:
            self._json({"ok": False, "error": "internal error: %s" % exc}, 500)

    def _post(self, path: str, body: dict[str, Any]) -> None:
        if path == "/api/config":
            try:
                current = read_config()
                incoming = body.get("config") or body
                if not isinstance(incoming, dict):
                    self._json({"ok": False, "error": "invalid config payload"}, 400)
                    return
                merged = bridge.deep_merge(current, incoming)
                errs = validate_config(merged)
                if errs:
                    self._json({"ok": False, "error": "配置校验失败：" + "；".join(errs)}, 400)
                    return
                write_config(merged)
                self._json({"ok": True, "message": "配置已保存（进程将自动热更新）", "config": merged})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/daemon/start":
            ok, msg = start_daemon()
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/daemon/stop":
            ok, msg = stop_daemon()
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/daemon/restart":
            ok1, msg1 = stop_daemon()
            time.sleep(1.0)
            ok2, msg2 = start_daemon()
            self._json({"ok": ok2, "message": (msg1 + "；" + msg2).strip("；")})
            return

        if path == "/api/test-voice":
            ok, msg = send_test_voice(str(body.get("to") or ""), str(body.get("text") or ""))
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/send-message":
            ok, msg = send_qq_message(
                str(body.get("target_type") or "private"),
                str(body.get("target_id") or ""),
                str(body.get("text") or ""),
                str(body.get("format") or "voice"),
            )
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/tts/preview":
            try:
                res = preview_tts(str(body.get("text") or ""), body.get("config"))
                self._json(res)
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
            return

        if path == "/api/tts/cleanup":
            try:
                age = _safe_float(body.get("max_age_hours", 0), 0.0)
                # max_files=0 used to disable BOTH pruning rules, so the UI
                # "clean cache" button always reported "removed 0".
                res = bridge.cleanup_tts_cache(max_age_hours=age, max_files=50)
                self._json({"ok": True, "message": "已清理 %d 个语音缓存文件" % res["removed"], **res})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/playground/chat":
            try:
                res = playground_chat(
                    str(body.get("message") or ""),
                    session=str(body.get("session") or "web:playground"),
                    speak=bool(body.get("speak", True)),
                    save_history=bool(body.get("save_history", True)),
                    config_override=body.get("config"),
                )
                self._json(res, 200 if res.get("ok") else 400)
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/activity/clear":
            try:
                with bridge.file_lock("activity"):
                    bridge.RECENT_CHATS_PATH.unlink(missing_ok=True)
                self._json({"ok": True, "message": "已清空最近互动记录"})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return

        if path == "/api/log/clear":
            ok, msg = clear_log()
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/napcat/start":
            ok, msg = start_napcat()
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/napcat/stop":
            ok, msg = stop_napcat()
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/memory/note/add":
            ok, msg = memory_add_note(str(body.get("session") or ""), str(body.get("text") or ""))
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/memory/note/update":
            ok, msg = memory_update_note(
                str(body.get("session") or ""), body.get("index"), str(body.get("text") or "")
            )
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/memory/note/delete":
            ok, msg = memory_delete_note(str(body.get("session") or ""), body.get("index"))
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/memory/session/clear":
            ok, msg = memory_clear_session(str(body.get("session") or ""), str(body.get("scope") or "messages"))
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/memory/clear":
            ok, msg = memory_clear(str(body.get("scope") or "all"))
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/memory/extract":
            ok, msg = memory_extract(str(body.get("session") or ""))
            self._json({"ok": ok, "message": msg})
            return

        if path == "/api/shutdown":
            global APP_EXIT
            APP_EXIT = True
            self._json({"ok": True, "message": "正在退出全部程序…"})
            threading.Thread(target=_shutdown_server, daemon=True).start()
            return

        self._json({"ok": False, "error": "unknown path"}, 404)


def url_path(full: str) -> str:
    return full.split("?", 1)[0].rstrip("/") or "/"


def query_param(full: str, name: str) -> str:
    qs = parse_qs(urlparse(full).query)
    vals = qs.get(name)
    return vals[0] if vals else ""


def _shutdown_server() -> None:
    """Stop the HTTP server shortly after replying, so the response is flushed."""
    time.sleep(0.6)
    if _HTTPD is not None:
        _HTTPD.shutdown()


def main() -> None:
    global _HTTPD
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    try:
        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass

    srv = ThreadingHTTPServer(("127.0.0.1", SERVER_PORT), Handler)
    _HTTPD = srv
    print("=" * 56)
    print("  NapCat Breeze Voice Bot - Web UI")
    print("=" * 56)
    print("  Open: http://127.0.0.1:%d" % SERVER_PORT)
    print("  Config: %s" % CONFIG_PATH)
    print("  Stop: close the panel window (everything stops automatically)")
    print("=" * 56)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[webui] stopped.")
    finally:
        srv.shutdown()
        try:
            PID_PATH.unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    main()
