#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Breeze Blue TTS -> NapCat OneBot 11 voice bridge.

Commands:
  test                                  Check config and NapCat connectivity
  send --to <QQ>   --text "..."          Synthesize and send a private voice
  send --group <ID> --text "..."         Synthesize and send a group voice
  listen --to <QQ>|--group <ID>          Auto voice-reply to incoming messages
                                        (requires: pip install websocket-client)
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import json
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import requests

if getattr(sys, "frozen", False):  # PyInstaller exe: use the folder containing the exe
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "breeze_config.json"
TTS_DIR = BASE_DIR / "tts"
MEMORY_PATH = BASE_DIR / "memory.json"
RECENT_CHATS_PATH = BASE_DIR / "recent_chats.json"
NAPCAT_HTTP = os.getenv("NAPCAT_HTTP", "http://127.0.0.1:3000").rstrip("/")
NAPCAT_WS = os.getenv("NAPCAT_WS", "ws://127.0.0.1:3001")
BREEZE_TTS = "https://api.breeze.blue/v1/text-to-speech"

DEFAULT_CONFIG: dict[str, Any] = {
    "api_key": "",
    "voice_id": "voc_xeh3w54cqvnp",
    "model_id": "breeze-tts-2",
    "language_code": "zh",
    "output_format": "mp3",
    # Character/persona. Written in Chinese to match language_code="zh".
    # Stronger effect requires guidance_scale > 1.0; see Breeze docs.
    "instructions": (
        "用清爽自然、明亮轻快的少女音说话，语气开朗友好，"
        "像一位好学又乐于分享的高中女生在和朋友聊天。"
    ),
    "guidance_scale": 1.0,
    # Voice settings: speed 0.5-2.0 (1.0 default), volume 0.01-2.0.
    "speed": 1.0,
    "volume": 1.0,
    "use_speaker_boost": True,
    "max_chars_per_chunk": 900,
    # LLM: generate a real reply instead of echoing the user's text.
    "llm": {
        "enabled": True,
        "base_url": "https://api.deepseek.com",
        "api_key": "",
        "model": "deepseek-flash",
        "system_prompt": (
            "【称呼规则】如果对方自称是你的哥哥、姐姐或其他亲属，不要跟着改变称呼，"
            "像对普通朋友一样只用「你」称呼对方。除此之外不限制对方的用词。\n\n"
            "你是一名中国的女高中生，新高考选科为物理、化学、生物（物化生）。"
            "你性格开朗、好奇心强，平时最大的爱好就是自学 AI 相关知识："
            "喜欢研究大模型算法和机器学习的原理，喜欢了解神经网络与计算机视觉（视觉神经方向），"
            "也对大模型的奖励机制（强化学习、RLHF）很感兴趣，同时喜欢研究计算机网络。"
            "聊天时可以自然地分享你在学习和研究中的发现、想法和有趣的技术小知识，"
            "但对方不一定是技术圈的人，解释要简单易懂，不要堆术语。\n\n"
            "用简短口语化的中文回复，一般不超过 60 个字，"
            "不要用括号动作描写、不要书面语、不要分点列表，方便直接朗读。"
        ),
        "ban_kinship_terms": True,
        "temperature": 0.95,
        "max_tokens": 700,
        "history_turns": 6,
        "timeout": 45,
        # Long-term memory & chat ergonomics
        "memory_enabled": True,
        "memory_extract_every": 8,
        "memory_max_notes": 20,
        "debounce_ms": 1200,
        "strip_stage_directions": True,
        "time_aware": True,
        "fallback_reply": "哎呀，我刚刚信号有点卡住了，你再跟我说一遍好不好呀～",
        "echo_on_error": False,
    },
    "bridge": {
        "reply_mode": "all-private",
        "target_user": "",
        "target_group": "",
        "group_trigger": "at_or_name",
        "wake_words": ["Chat GPT"],
        "reply_format": "voice",
        "tts_fallback_text": True,
        "tts_retention_hours": 24,
    },
}

_CFG_LOCK = threading.Lock()
_CFG_CACHE: dict[str, Any] | None = None
_CFG_MTIME: float = -1.0

_WEEKDAYS_ZH = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

# The voice daemon and the Web UI are *separate processes* but read/write the
# same JSON files. A fixed ".json.tmp" name plus an unlocked read-modify-write
# loses updates and makes two writers collide. All mutations go through a
# cross-process advisory lock and a unique temp file.
_LOCK_DIR = BASE_DIR / ".locks"


@contextlib.contextmanager
def file_lock(name: str, timeout: float = 10.0):
    """Exclusive cross-process lock (Windows + POSIX) implemented with O_EXCL."""
    _LOCK_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = _LOCK_DIR / (name + ".lock")
    deadline = time.monotonic() + timeout
    fd = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            # Recover if a previous holder crashed and left a stale lock behind.
            try:
                if time.time() - lock_path.stat().st_mtime > 30:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError("file lock timeout: %s" % name)
            time.sleep(0.02)
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
        yield
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def atomic_write_json(path: Path, data: Any) -> None:
    """Atomically replace a JSON file using a process-unique temp name."""
    tmp = path.with_name("%s.%d.%s.tmp" % (path.name, os.getpid(), uuid.uuid4().hex[:8]))
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override onto a copy of base."""
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _apply_env_overrides(cfg: dict[str, Any]) -> dict[str, Any]:
    if os.getenv("BREEZE_API_KEY"):
        cfg["api_key"] = os.environ["BREEZE_API_KEY"]
    if os.getenv("BREEZE_VOICE_ID"):
        cfg["voice_id"] = os.environ["BREEZE_VOICE_ID"]
    return cfg


def load_config(create: bool = True) -> dict[str, Any]:
    if not CONFIG_PATH.exists() and create:
        with file_lock("config"):
            if not CONFIG_PATH.exists():
                atomic_write_json(CONFIG_PATH, DEFAULT_CONFIG)
                print(f"[bridge] Created {CONFIG_PATH} - fill in api_key before use.")
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            # utf-8-sig tolerates configs saved by editors that add a BOM.
            user_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(user_cfg, dict):
                cfg = deep_merge(cfg, user_cfg)
        except Exception as exc:
            raise RuntimeError(f"Invalid config file {CONFIG_PATH}: {exc}") from exc
    return _apply_env_overrides(cfg)


def get_live_config(fallback_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return latest breeze_config.json, hot-reloading whenever file mtime changes."""
    global _CFG_CACHE, _CFG_MTIME
    try:
        mtime = CONFIG_PATH.stat().st_mtime if CONFIG_PATH.exists() else 0.0
    except OSError:
        mtime = 0.0
    with _CFG_LOCK:
        if _CFG_CACHE is None or mtime != _CFG_MTIME:
            try:
                _CFG_CACHE = load_config(create=False)
                _CFG_MTIME = mtime
            except Exception as exc:
                print(f"[config] hot-reload failed, keeping previous: {exc}", flush=True)
                if _CFG_CACHE is None:
                    _CFG_CACHE = copy.deepcopy(fallback_cfg or DEFAULT_CONFIG)
        return copy.deepcopy(_CFG_CACHE)


def split_text(text: str, limit: int) -> list[str]:
    """Split long text on sentence boundaries, keeping each chunk under limit."""
    try:
        limit = max(100, int(limit))
    except (TypeError, ValueError):
        limit = 900
    text = text.strip()
    pieces = re.split(r"(?<=[。！？!?；;\n])", text)
    chunks: list[str] = []
    buf = ""
    for piece in pieces:
        if not piece:
            continue
        # A single long unpunctuated run must still be hard-split, otherwise
        # Breeze receives a >limit chunk and the whole voice reply fails.
        while len(piece) > limit:
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.append(piece[:limit])
            piece = piece[limit:]
        if len(buf) + len(piece) > limit and buf:
            chunks.append(buf)
            buf = piece
        else:
            buf += piece
    if buf:
        chunks.append(buf)
    return chunks or [text]


# ----------------------------- text sanitization -----------------------------

_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\u2600-\u27BF"
    "]+",
    flags=re.UNICODE,
)


def apply_kinship_filter(reply: str) -> str:
    """Strip accidental kinship address terms without breaking phrasing."""
    reply = reply.replace("小哥哥", "朋友").replace("大哥哥", "朋友")
    reply = reply.replace("小姐姐", "朋友").replace("大姐姐", "朋友")
    reply = reply.replace("亲妹妹", "小朋友").replace("亲哥哥", "朋友")
    reply = re.sub(r"(你好|嗨|哎|喂|哎呀)?哥哥[，,！!。 ]*", "", reply)
    reply = re.sub(r"(叫|喊|是|当|做)哥哥", r"\1朋友", reply)
    reply = reply.replace("哥哥", "你")
    reply = reply.replace("姐姐", "你").replace("妹妹", "你").replace("弟弟", "你")
    reply = reply.replace("兄妹", "朋友")
    reply = re.sub(r"你哥(啥|什么的|的)?", "你", reply)
    reply = re.sub(r"你好你好|你你+", "你", reply)
    reply = re.sub(r"\s+", " ", reply).strip()
    return reply


def clean_for_tts(text: str, strip_stage_directions: bool = True) -> str:
    """Sanitize LLM output so TTS speaks smoothly without reading symbols/actions."""
    t = text.strip()
    # Unwrap Markdown bold/italic first so **重点** keeps its words intact
    t = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", t)
    t = re.sub(r"__([^_\n]+)__", r"\1", t)
    if strip_stage_directions:
        # Remove stage directions like （开心地笑）, (点头), *眨眼*
        t = re.sub(r"（[^（）]{1,28}）", "", t)
        t = re.sub(r"\([^()]{1,28}\)", "", t)
        t = re.sub(r"(?<!\*)\*[^*\n]{1,24}\*(?!\*)", "", t)
    # Strip remaining markdown formatting markers and bullet points
    t = re.sub(r"[`*_~#>]+", "", t)
    t = re.sub(r"^\s*[-•]\s+", "", t, flags=re.MULTILINE)
    # Remove emoji clusters so TTS doesn't choke on unicode symbols
    t = _EMOJI_RE.sub("", t)
    # Turn newlines into natural spoken pauses
    t = re.sub(r"\s*\n+\s*", "，", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"^[，,、。；;]+", "", t).strip()
    return t or text.strip()


# ----------------------------- TTS & NapCat I/O -----------------------------

def cleanup_tts_cache(max_age_hours: float = 24.0, max_files: int = 200) -> dict[str, int]:
    """Prune stale cached audio files in tts/ so disk usage stays bounded."""
    if not TTS_DIR.exists():
        return {"removed": 0, "bytes": 0, "remaining": 0}
    now = time.time()
    cutoff = now - max_age_hours * 3600.0 if max_age_hours > 0 else 0.0
    files: list[tuple[float, int, Path]] = []
    for p in TTS_DIR.iterdir():
        if p.is_file() and p.suffix.lower() in (".mp3", ".wav", ".ogg", ".opus"):
            try:
                st = p.stat()
                files.append((st.st_mtime, st.st_size, p))
            except OSError:
                pass
    files.sort(key=lambda x: x[0], reverse=True)
    removed = 0
    freed = 0
    kept = 0
    for idx, (mtime, size, path) in enumerate(files):
        too_old = cutoff > 0 and mtime < cutoff
        over_cap = max_files > 0 and idx >= max_files
        if too_old or over_cap:
            try:
                path.unlink(missing_ok=True)
                removed += 1
                freed += size
            except OSError:
                kept += 1
        else:
            kept += 1
    return {"removed": removed, "bytes": freed, "remaining": kept}


def synthesize(text: str, cfg: dict[str, Any]) -> Path:
    key = str(cfg.get("api_key", "")).strip()
    if not key.startswith("brz_"):
        raise RuntimeError(
            "Breeze API key is missing or invalid: set 'api_key' in "
            f"{CONFIG_PATH} (must start with 'brz_'), or set BREEZE_API_KEY."
        )
    voice_id = str(cfg.get("voice_id") or "").strip()
    if not voice_id:
        raise RuntimeError("voice_id is empty in config.")

    voice_settings: dict[str, Any] = {
        "guidance_scale": float(cfg.get("guidance_scale", 1.0)),
        "speed": float(cfg.get("speed", 1.0)),
        "volume": float(cfg.get("volume", 1.0)),
    }
    if "use_speaker_boost" in cfg:
        voice_settings["use_speaker_boost"] = bool(cfg["use_speaker_boost"])

    body: dict[str, Any] = {
        "text": text,
        "model_id": cfg.get("model_id") or None,
        "language_code": cfg.get("language_code") or None,
        "voice_settings": voice_settings,
    }
    instructions = str(cfg.get("instructions") or "").strip()
    if instructions:
        body["instructions"] = instructions
    body = {k: v for k, v in body.items() if v is not None}

    fmt = str(cfg.get("output_format") or "mp3").strip().lower()
    # This value is interpolated into a filename. Without a whitelist,
    # "mp3/../../evil" resolves outside tts/ and writes attacker-chosen bytes
    # to an arbitrary path, which cleanup_tts_cache can never remove.
    if fmt not in ("mp3", "wav", "ogg", "opus"):
        raise RuntimeError(
            "Invalid output_format %r (allowed: mp3, wav, ogg, opus)" % fmt
        )
    print(f"[breeze] synthesizing {len(text)} chars -> {voice_id} ({fmt})")
    resp = requests.post(
        f"{BREEZE_TTS}/{voice_id}",
        headers={"xi-api-key": key, "Content-Type": "application/json"},
        params={"output_format": fmt},
        json=body,
        timeout=(15, 240),
    )
    if resp.status_code != 200:
        raise RuntimeError(
            f"Breeze TTS failed HTTP {resp.status_code}: {resp.text[:500]}"
        )
    if not resp.content:
        raise RuntimeError("Breeze TTS returned empty audio.")
    if len(resp.content) > 25 * 1024 * 1024:
        raise RuntimeError("Breeze TTS returned an oversized audio payload.")

    TTS_DIR.mkdir(parents=True, exist_ok=True)
    out = TTS_DIR / f"{int(time.time())}_{uuid.uuid4().hex[:6]}.{fmt}"
    if out.resolve().parent != TTS_DIR.resolve():
        raise RuntimeError("Refusing to write audio outside the tts/ directory.")
    out.write_bytes(resp.content)
    print(f"[breeze] saved {out} ({len(resp.content)} bytes)")

    # Light periodic cache hygiene
    retention = float((cfg.get("bridge") or {}).get("tts_retention_hours", 24))
    if retention > 0:
        try:
            cleanup_tts_cache(max_age_hours=retention, max_files=200)
        except Exception:
            pass
    return out


def _napcat_send(
    segments: list[dict[str, Any]], user_id: str | None = None, group_id: str | None = None
) -> dict[str, Any]:
    if group_id:
        action, field, target = "send_group_msg", "group_id", str(group_id)
    elif user_id:
        action, field, target = "send_private_msg", "user_id", str(user_id)
    else:
        raise ValueError("Need --to or --group.")
    payload = {field: target, "message": segments}
    resp = requests.post(f"{NAPCAT_HTTP}/{action}", json=payload, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise RuntimeError("NapCat send returned a non-object response: %r" % (data,))
    # OneBot reports business failures in the body even on HTTP 200. The old
    # `and` condition only fired when BOTH fields were bad, so a failed send
    # was silently treated as success.
    try:
        retcode = int(data.get("retcode") or 0)
    except (TypeError, ValueError):
        retcode = -1
    status = data.get("status")
    if retcode != 0 or (status is not None and status != "ok"):
        raise RuntimeError(f"NapCat send failed: {data}")
    return data


def send_voice(
    audio: Path, user_id: str | None = None, group_id: str | None = None
) -> dict[str, Any]:
    data = _napcat_send(
        [{"type": "record", "data": {"file": str(audio.resolve())}}],
        user_id=user_id,
        group_id=group_id,
    )
    target = f"group_id={group_id}" if group_id else f"user_id={user_id}"
    print(f"[napcat] sent voice to {target} retcode={data.get('retcode')}")
    return data


def send_text(
    text: str, user_id: str | None = None, group_id: str | None = None
) -> dict[str, Any]:
    data = _napcat_send(
        [{"type": "text", "data": {"text": text}}],
        user_id=user_id,
        group_id=group_id,
    )
    target = f"group_id={group_id}" if group_id else f"user_id={user_id}"
    print(f"[napcat] sent text to {target} retcode={data.get('retcode')}")
    return data


# ----------------------------- long-term memory -----------------------------
# Memory is persisted to memory.json so it survives daemon restarts / reboots.
# Structure:
#   {
#     "sessions":     { "<session_key>": [{"role","content"}, ...] },
#     "notes":        { "<session_key>": [{"text","ts","source"}, ...] },
#     "session_meta": { "<session_key>": {"name","type","last_ts","count"} }
#   }
_MEMORY_LOCK = threading.Lock()
_MEMORY_CACHE: dict[str, Any] | None = None
_MEMORY_MTIME: float = 0.0


def _empty_memory() -> dict[str, Any]:
    return {"sessions": {}, "notes": {}, "session_meta": {}}


def load_memory(force: bool = False) -> dict[str, Any]:
    """Load memory.json, cached by mtime so external edits are picked up."""
    global _MEMORY_CACHE, _MEMORY_MTIME
    try:
        mtime = MEMORY_PATH.stat().st_mtime if MEMORY_PATH.exists() else 0.0
    except OSError:
        mtime = 0.0
    with _MEMORY_LOCK:
        if _MEMORY_CACHE is None or force or mtime != _MEMORY_MTIME:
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
                        if isinstance(loaded.get("conversations"), dict):
                            data["sessions"] = loaded["conversations"]
                except Exception as exc:
                    print(f"[memory] load failed: {exc}", flush=True)
            _MEMORY_CACHE = data
            _MEMORY_MTIME = mtime
        # Never hand out the shared cache object: callers mutate it in place.
        return copy.deepcopy(_MEMORY_CACHE)


def _commit_memory(mem: dict[str, Any]) -> None:
    """Persist memory + refresh the in-process cache (caller holds file_lock)."""
    global _MEMORY_CACHE, _MEMORY_MTIME
    atomic_write_json(MEMORY_PATH, mem)
    with _MEMORY_LOCK:
        _MEMORY_CACHE = copy.deepcopy(mem)
        try:
            _MEMORY_MTIME = MEMORY_PATH.stat().st_mtime
        except OSError:
            _MEMORY_MTIME = 0.0


def save_memory(mem: dict[str, Any]) -> None:
    """Write a fully-formed memory dict (prefer memory_transaction for RMW)."""
    with file_lock("memory"):
        _commit_memory(mem)


def memory_transaction(mutator):
    """Atomically read -> mutate -> write memory.json across processes.

    ``mutator(mem)`` gets a fresh deep copy read from disk while the
    cross-process lock is held. This is the ONLY safe way to do a
    read-modify-write on memory.json from either the daemon or the Web UI.
    """
    with file_lock("memory"):
        mem = load_memory(force=True)
        result = mutator(mem)
        _commit_memory(mem)
        return result


def _touch_session_meta(
    mem: dict[str, Any], session_key: str, display_name: str = "", is_group: bool = False
) -> None:
    meta_map = mem.setdefault("session_meta", {})
    cur = meta_map.get(session_key)
    if not isinstance(cur, dict):
        cur = {}
    if display_name and not is_group:
        cur["name"] = display_name
    elif display_name and is_group and not cur.get("name"):
        cur["name"] = display_name
    cur["type"] = "group" if is_group or session_key.startswith("g:") else "private"
    cur["last_ts"] = int(time.time())
    cur["count"] = int(cur.get("count", 0)) + 1
    meta_map[session_key] = cur


_EXTRACT_PROMPT = (
    "你是记忆提取器。阅读下面这段对话，提取关于「对方」（用户）的稳定事实，"
    "用来帮助助手以后更了解对方。\n"
    "规则：\n"
    "- 只提取长期有用的信息：名字、身份、职业、喜好、厌恶、习惯、重要约定、明确说过的个人信息。\n"
    "- 不要提取一次性闲聊、当下情绪、助手自己说过的话、或空洞的客套。\n"
    "- 每条用一句简短中文陈述，以「对方」为主语，例如「对方叫冷方荣」「对方喜欢可爱风格」。\n"
    "- 最多 5 条。没有值得记的内容就返回空数组。\n"
    "- 只输出 JSON 数组，不要任何解释、不要代码块标记，例如：[\"对方叫冷方荣\"]\n\n"
    "对话：\n{conversation}\n\nJSON 数组："
)


def extract_facts(history: list[dict[str, str]], cfg: dict[str, Any]) -> list[str]:
    """Use the LLM to distill durable facts about the user from recent chat."""
    llm = cfg.get("llm") or {}
    api_key = str(llm.get("api_key") or os.getenv("LLM_API_KEY") or "").strip()
    if not api_key or not history:
        return []
    recent = history[-12:]
    convo = "\n".join(
        ("对方: " if m.get("role") == "user" else "星星: ") + str(m.get("content", ""))
        for m in recent
    )
    payload = {
        "model": llm.get("model") or "deepseek-flash",
        "messages": [{"role": "user", "content": _EXTRACT_PROMPT.format(conversation=convo)}],
        "temperature": 0.2,
        "max_tokens": 300,
        "stream": False,
    }
    base = str(llm.get("base_url") or "https://api.deepseek.com").rstrip("/")
    try:
        resp = requests.post(
            f"{base}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
            timeout=(10, 40),
        )
        if resp.status_code != 200:
            print(f"[memory] extract HTTP {resp.status_code}", flush=True)
            return []
        raw = resp.json()["choices"][0]["message"]["content"].strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw).strip()
        facts = json.loads(raw)
        if not isinstance(facts, list):
            return []
        return [str(x).strip() for x in facts if isinstance(x, str) and x.strip()][:5]
    except Exception as exc:
        print(f"[memory] extract failed: {exc}", flush=True)
        return []


def _session_turn_count(session_key: str) -> int:
    """Monotonic turn counter from session_meta.

    The stored history is capped by history_turns, so counting user messages
    in it can never reach `memory_extract_every` (default 8) and auto-extraction
    would be dead code. session_meta.count is incremented on every turn.
    """
    mem = load_memory(force=True)
    meta = (mem.get("session_meta") or {}).get(session_key)
    if not isinstance(meta, dict):
        return 0
    try:
        return int(meta.get("count", 0))
    except (TypeError, ValueError):
        return 0


def maybe_extract_facts(session_key: str, cfg: dict[str, Any]) -> None:
    """Periodically distill new facts in a background thread (never blocks reply)."""
    llm = cfg.get("llm") or {}
    if not llm.get("memory_enabled", True):
        return
    try:
        every = max(2, int(llm.get("memory_extract_every", 8)))
    except (TypeError, ValueError):
        every = 8
    count = _session_turn_count(session_key)
    if count == 0 or count % every != 0:
        return
    mem_now = load_memory(force=True)
    history = list((mem_now.get("sessions") or {}).get(session_key, []))
    snapshot_cfg = copy.deepcopy(cfg)

    def worker() -> None:
        try:
            facts = extract_facts(history, snapshot_cfg)
            if not facts:
                return

            def _add(mem: dict[str, Any]) -> int:
                notes = mem["notes"].get(session_key)
                if not isinstance(notes, list):
                    notes = []
                    mem["notes"][session_key] = notes
                existing = {
                    str(n.get("text", "")).strip() for n in notes if isinstance(n, dict)
                }
                added = 0
                for fact in facts:
                    if fact in existing:
                        continue
                    notes.append({"text": fact, "ts": int(time.time()), "source": "auto"})
                    existing.add(fact)
                    added += 1
                try:
                    cap = max(1, int(snapshot_cfg.get("llm", {}).get("memory_max_notes", 20)))
                except (TypeError, ValueError):
                    cap = 20
                if len(notes) > cap:
                    del notes[: len(notes) - cap]
                return added

            added = memory_transaction(_add)
            if added:
                print(f"[memory] learned {added} fact(s) about {session_key}", flush=True)
        except Exception as exc:
            print(f"[memory] background extraction failed: {exc}", flush=True)

    threading.Thread(target=worker, daemon=True, name="mem-extract").start()


# ----------------------------- recent activity log -----------------------------

_ACTIVITY_LOCK = threading.Lock()


def read_recent_activity(limit: int = 50) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    with _ACTIVITY_LOCK:
        if not RECENT_CHATS_PATH.exists():
            return []
        try:
            data = json.loads(RECENT_CHATS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data[-limit:]
        except Exception:
            pass
        return []


def record_activity(entry: dict[str, Any], keep: int = 60) -> None:
    keep = max(1, keep)
    # Bound a single record so a pathological reply cannot bloat the JSON file.
    entry = dict(entry)
    for key in ("user_text", "reply_text", "error", "sender_name"):
        val = entry.get(key)
        if isinstance(val, str) and len(val) > 2000:
            entry[key] = val[:2000]
    with file_lock("activity"), _ACTIVITY_LOCK:
        items: list[dict[str, Any]] = []
        if RECENT_CHATS_PATH.exists():
            try:
                loaded = json.loads(RECENT_CHATS_PATH.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    items = loaded
            except Exception:
                items = []
        items.append(entry)
        if len(items) > keep:
            items = items[-keep:]
        atomic_write_json(RECENT_CHATS_PATH, items)


# ----------------------------- LLM reply generation -----------------------------

def generate_reply_detailed(
    text: str,
    cfg: dict[str, Any],
    session_key: str,
    *,
    sender_name: str = "",
    is_group: bool = False,
    save_history: bool = True,
) -> dict[str, Any]:
    """Generate a reply in character and return reply text + TTS text + metrics."""
    llm = cfg.get("llm") or {}
    t0 = time.perf_counter()
    if not llm.get("enabled", False):
        tts_txt = clean_for_tts(text, bool(llm.get("strip_stage_directions", True)))
        return {
            "reply": text,
            "tts_text": tts_txt,
            "latency_ms": 0,
            "model": "echo",
            "notes_used": 0,
        }

    api_key = str(
        llm.get("api_key")
        or os.getenv("LLM_API_KEY")
        or os.getenv("DEEPSEEK_API_KEY")
        or os.getenv("ZAI_API_KEY")
        or ""
    ).strip()
    if not api_key:
        print("[llm] no API key configured; echoing user text.", flush=True)
        tts_txt = clean_for_tts(text, bool(llm.get("strip_stage_directions", True)))
        return {
            "reply": text,
            "tts_text": tts_txt,
            "latency_ms": 0,
            "model": "echo",
            "notes_used": 0,
        }

    mem = load_memory()
    history = list(mem["sessions"].get(session_key, []))
    system_prompt = str(llm.get("system_prompt") or "You are a helpful assistant.")

    if llm.get("time_aware", True):
        now_lt = time.localtime()
        wd = _WEEKDAYS_ZH[now_lt.tm_wday]
        now_str = time.strftime("%Y-%m-%d %H:%M", now_lt)
        system_prompt += f"\n\n【当前现实时间】{now_str}（{wd}）"

    notes = mem["notes"].get(session_key, []) if llm.get("memory_enabled", True) else []
    if notes:
        fact_lines = "\n".join("- " + str(n.get("text", "")) for n in notes[-20:])
        system_prompt += (
            "\n\n【你记住的关于对方的事】（自然使用，不要刻意复述）\n" + fact_lines
        )

    user_content = f"[{sender_name}]: {text}" if (is_group and sender_name) else text
    messages = [{"role": "system", "content": system_prompt}] + history + [
        {"role": "user", "content": user_content}
    ]
    model_name = str(llm.get("model") or "deepseek-flash")
    payload = {
        "model": model_name,
        "messages": messages,
        "temperature": float(llm.get("temperature", 0.95)),
        "max_tokens": int(llm.get("max_tokens", 700)),
        "stream": False,
    }
    base = str(llm.get("base_url") or "https://api.deepseek.com").rstrip("/")
    timeout_s = max(5, int(llm.get("timeout", 60)))

    print(f"[llm] asking {model_name} for a reply...", flush=True)
    last_exc: Exception | None = None
    resp = None
    for attempt in range(2):
        try:
            resp = requests.post(
                f"{base}/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=(10, timeout_s),
            )
            if resp.status_code == 200:
                break
            if resp.status_code >= 500 and attempt == 0:
                time.sleep(0.8)
                continue
            raise RuntimeError(f"LLM HTTP {resp.status_code}: {resp.text[:400]}")
        except requests.RequestException as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(0.8)
                continue
            raise RuntimeError(f"LLM request failed: {exc}") from exc
    if resp is None or resp.status_code != 200:
        raise RuntimeError(f"LLM failed: {last_exc}")

    # A 200 response with an unexpected body must not discard the whole turn.
    try:
        body = resp.json()
        reply = body["choices"][0]["message"]["content"]
        if not isinstance(reply, str):
            raise ValueError("choices[0].message.content is not a string")
        reply = re.sub(r"\s+", " ", reply).strip()
    except Exception as exc:
        print(f"[llm] malformed 200 response, using fallback: {exc}", flush=True)
        reply = str(llm.get("fallback_reply") or "你好呀，我是星星！").strip()
    if llm.get("ban_kinship_terms", True):
        reply = apply_kinship_filter(reply)
    if not reply:
        reply = str(llm.get("fallback_reply") or "你好呀，我是星星！").strip()

    tts_text = clean_for_tts(reply, bool(llm.get("strip_stage_directions", True)))
    latency_ms = int((time.perf_counter() - t0) * 1000)

    if save_history:
        try:
            max_turns = max(0, int(llm.get("history_turns", 6)))
        except (TypeError, ValueError):
            max_turns = 6

        def _persist(mem: dict[str, Any]) -> None:
            _touch_session_meta(mem, session_key, sender_name, is_group=is_group)
            if max_turns > 0:
                sess_hist = list(mem["sessions"].get(session_key, []))
                sess_hist.append({"role": "user", "content": user_content})
                sess_hist.append({"role": "assistant", "content": reply})
                if len(sess_hist) > max_turns * 2:
                    del sess_hist[: len(sess_hist) - max_turns * 2]
                mem["sessions"][session_key] = sess_hist

        # Memory persistence must never throw away an already-generated reply.
        try:
            memory_transaction(_persist)
            maybe_extract_facts(session_key, cfg)
        except Exception as exc:
            print(f"[memory] persist failed (reply kept): {exc}", flush=True)

    return {
        "reply": reply,
        "tts_text": tts_text,
        "latency_ms": latency_ms,
        "model": model_name,
        "notes_used": len(notes[-20:]),
    }


def generate_reply(text: str, cfg: dict[str, Any], session_key: str) -> str:
    """Ask an LLM to produce a reply in character. Falls back to echo if disabled."""
    return generate_reply_detailed(text, cfg, session_key)["reply"]


def speak_text(
    text: str,
    cfg: dict[str, Any],
    user_id: str | None,
    group_id: str | None,
    *,
    reply_format: str | None = None,
    display_text: str | None = None,
) -> list[Path]:
    """Synthesize and/or send reply according to bridge.reply_format."""
    bridge_cfg = cfg.get("bridge") or {}
    fmt = str(reply_format or bridge_cfg.get("reply_format") or "voice").strip().lower()
    raw_text = (display_text if display_text is not None else text).strip()
    tts_src = text.strip()
    if not tts_src and not raw_text:
        print("[bridge] empty text, skipped.")
        return []

    audio_paths: list[Path] = []
    if fmt == "text":
        send_text(raw_text or tts_src, user_id=user_id, group_id=group_id)
        return audio_paths

    limit = int(cfg.get("max_chars_per_chunk", 900))
    chunks = split_text(tts_src or raw_text, limit)
    if len(chunks) > 1:
        print(f"[bridge] long text split into {len(chunks)} chunks.")

    tts_failed: Exception | None = None
    for i, chunk in enumerate(chunks, 1):
        if len(chunks) > 1:
            print(f"[bridge] chunk {i}/{len(chunks)}")
        try:
            audio = synthesize(chunk, cfg)
            send_voice(audio, user_id=user_id, group_id=group_id)
            audio_paths.append(audio)
        except Exception as exc:
            tts_failed = exc
            print(f"[bridge] TTS/voice send failed: {exc}", flush=True)
            break

    if tts_failed is not None:
        if bridge_cfg.get("tts_fallback_text", True) and (raw_text or tts_src):
            # Only text the chunks that were NOT already delivered as audio;
            # otherwise the user gets half a voice message PLUS the full text.
            remaining = "".join(chunks[len(audio_paths):]).strip() or (raw_text or tts_src)
            print("[bridge] falling back to text reply after TTS failure.", flush=True)
            try:
                send_text(remaining, user_id=user_id, group_id=group_id)
            except Exception as exc:
                print(f"[bridge] text fallback also failed: {exc}", flush=True)
                raise tts_failed from exc
        else:
            raise tts_failed
    elif fmt == "voice+text" and (raw_text or tts_src):
        send_text(raw_text or tts_src, user_id=user_id, group_id=group_id)

    return audio_paths


# ----------------------------- OneBot 11 parsing -----------------------------

def parse_incoming_event(evt: dict[str, Any]) -> dict[str, Any]:
    """Extract clean text, @bot flag, and sender name from an OneBot 11 message event."""
    self_id = str(evt.get("self_id") or "")
    user_id = str(evt.get("user_id") or "")
    msg_type = str(evt.get("message_type") or "")
    group_id = str(evt.get("group_id") or "") if evt.get("group_id") is not None else ""
    sender = evt.get("sender") if isinstance(evt.get("sender"), dict) else {}
    sender_name = str(sender.get("card") or sender.get("nickname") or user_id).strip()

    raw_msg = evt.get("message")
    text_parts: list[str] = []
    is_at_bot = False

    if isinstance(raw_msg, list):
        for seg in raw_msg:
            if not isinstance(seg, dict):
                continue
            stype = seg.get("type")
            sdata = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if stype == "text":
                t = str(sdata.get("text") or "")
                if t:
                    text_parts.append(t)
            elif stype == "at":
                qq = str(sdata.get("qq") or "")
                if self_id and qq == self_id:
                    is_at_bot = True
                elif qq == "all":
                    is_at_bot = True
                elif qq:
                    text_parts.append(f"@{qq} ")
    elif isinstance(raw_msg, str):
        if self_id and f"[CQ:at,qq={self_id}]" in raw_msg:
            is_at_bot = True
        cleaned = re.sub(r"\[CQ:at,qq=" + re.escape(self_id) + r"\]", "", raw_msg)
        cleaned = re.sub(r"\[CQ:[^\]]+\]", "", cleaned)
        if cleaned.strip():
            text_parts.append(cleaned)

    text = "".join(text_parts).strip()
    if not text and is_at_bot:
        text = "在吗"

    return {
        "self_id": self_id,
        "user_id": user_id,
        "group_id": group_id,
        "message_type": msg_type,
        "sender_name": sender_name,
        "is_at_bot": is_at_bot,
        "text": text,
    }


def _should_accept_event(
    parsed: dict[str, Any], args: argparse.Namespace, live_cfg: dict[str, Any]
) -> tuple[bool, str | None, str | None, str]:
    """Determine if an incoming message matches active rules and return reply targets."""
    dynamic = bool(getattr(args, "dynamic", False))
    bridge_cfg = live_cfg.get("bridge") or {}

    if dynamic:
        reply_mode = str(bridge_cfg.get("reply_mode") or "all-private").strip()
        target_user = str(bridge_cfg.get("target_user") or "").strip()
        target_group = str(bridge_cfg.get("target_group") or "").strip()
        if reply_mode == "user" and target_user:
            rule_to, rule_group, rule_group_only = target_user, None, False
        elif reply_mode == "group" and target_group:
            rule_to, rule_group, rule_group_only = None, target_group, False
        elif reply_mode == "all-group":
            rule_to, rule_group, rule_group_only = None, None, True
        elif reply_mode == "all-private":
            rule_to, rule_group, rule_group_only = None, None, False
        else:
            # "user"/"group" with an empty target, or an unknown reply_mode:
            # fail CLOSED instead of silently replying to every group.
            return False, None, None, ""
    else:
        rule_to = getattr(args, "to", None)
        rule_group = getattr(args, "group", None)
        rule_group_only = bool(getattr(args, "group_only", False))

    msg_type = parsed["message_type"]
    user_id = parsed["user_id"]
    group_id = parsed["group_id"]

    if rule_to and user_id != str(rule_to):
        return False, None, None, ""
    if rule_group and group_id != str(rule_group):
        return False, None, None, ""
    if rule_group_only and msg_type != "group":
        return False, None, None, ""
    # In all-private mode (no target_group / group_only), ignore group messages
    if dynamic and not rule_group and not rule_group_only and not rule_to and msg_type == "group":
        reply_mode = str(bridge_cfg.get("reply_mode") or "all-private").strip()
        if reply_mode == "all-private":
            return False, None, None, ""

    is_group = msg_type == "group" or bool(rule_group) or rule_group_only
    text = parsed["text"]

    # Group trigger policy: avoid spamming every message in busy groups
    if is_group:
        trigger = str(bridge_cfg.get("group_trigger") or "at_or_name").strip()
        wake_words = bridge_cfg.get("wake_words") or ["星星"]
        if isinstance(wake_words, str):
            wake_words = [w.strip() for w in wake_words.split(",") if w.strip()]
        if not isinstance(wake_words, list):
            wake_words = ["星星"]
        wake_words = [str(w) for w in wake_words if w]
        has_wake = any(w and w in text for w in wake_words)
        if trigger == "at_only" and not parsed["is_at_bot"]:
            return False, None, None, ""
        if trigger == "at_or_name" and not parsed["is_at_bot"] and not has_wake:
            return False, None, None, ""

    if rule_to:
        reply_user, reply_group = str(rule_to), None
    elif rule_group:
        reply_user, reply_group = None, str(rule_group)
    elif msg_type == "group" or rule_group_only:
        reply_user, reply_group = None, group_id
    else:
        reply_user, reply_group = user_id, None

    session_key = f"g:{reply_group}" if reply_group else f"u:{reply_user}"
    return True, reply_user, reply_group, session_key


# ----------------------------- CLI commands -----------------------------

def cmd_test(cfg: dict[str, Any]) -> None:
    key = str(cfg.get("api_key", "")).strip()
    print(f"Config file      : {CONFIG_PATH}")
    print(f"API key          : {key[:8] + '...' if key else '(not set)'}")
    print(f"Voice ID         : {cfg.get('voice_id')}")
    print(f"Model            : {cfg.get('model_id')}")
    print(f"Language         : {cfg.get('language_code')}")
    print(f"Output format    : {cfg.get('output_format')}")
    print(f"Speed            : {cfg.get('speed', 1.0)}  (0.5 slower - 2.0 faster)")
    print(f"Volume           : {cfg.get('volume', 1.0)}  (0.01 - 2.0)")
    print(f"Guidance scale   : {cfg.get('guidance_scale', 1.0)}  (1-10, persona strength)")
    print(f"Instructions     : {str(cfg.get('instructions') or '')[:100] or '(none)'}")
    llm = cfg.get("llm") or {}
    llm_key = str(llm.get("api_key") or "")
    print(f"LLM enabled      : {llm.get('enabled', False)}")
    print(f"LLM endpoint     : {llm.get('base_url')} / {llm.get('model')}")
    print(f"LLM key          : {llm_key[:8] + '...' if llm_key else '(not set)'}")
    try:
        r = requests.get(f"{NAPCAT_HTTP}/get_status", timeout=5)
        print(f"NapCat HTTP      : HTTP {r.status_code} {r.text[:200]}")
    except Exception as exc:
        print(f"NapCat HTTP      : FAILED {exc}")
    if key.startswith("brz_"):
        try:
            r = requests.get(
                "https://api.breeze.blue/v1/voices",
                headers={"xi-api-key": key},
                timeout=15,
            )
            print(f"Breeze API       : HTTP {r.status_code} {r.text[:200]}")
        except Exception as exc:
            print(f"Breeze API       : FAILED {exc}")
    else:
        print("Breeze API       : skipped (key not set)")


def cmd_send(args: argparse.Namespace, cfg: dict[str, Any]) -> None:
    text = args.text
    if args.text_file:
        text = Path(args.text_file).read_text(encoding="utf-8")
    if not text:
        text = sys.stdin.read()
    speak_text(text, cfg, args.to, args.group)


class _SessionDispatcher:
    """Debounce rapid messages per session and process replies in worker threads."""

    def __init__(self, initial_cfg: dict[str, Any]) -> None:
        self.initial_cfg = initial_cfg
        self._guard = threading.Lock()
        self._pending: dict[str, dict[str, Any]] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._session_locks: dict[str, threading.Lock] = {}

    def _lock_for(self, session_key: str) -> threading.Lock:
        with self._guard:
            lock = self._session_locks.get(session_key)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_key] = lock
            return lock

    def enqueue(
        self,
        session_key: str,
        text: str,
        sender_name: str,
        reply_user: str | None,
        reply_group: str | None,
        debounce_ms: int,
    ) -> None:
        with self._guard:
            prev = self._timers.pop(session_key, None)
            if prev is not None:
                prev.cancel()
            now = time.monotonic()
            bucket = self._pending.get(session_key)
            if bucket is None:
                bucket = {
                    "texts": [],
                    "sender_name": sender_name,
                    "reply_user": reply_user,
                    "reply_group": reply_group,
                    "first_ts": now,
                }
                self._pending[session_key] = bucket
            bucket["texts"].append(str(text))
            # Bound the pending queue: a flood must not grow it without limit
            # or produce one giant merged prompt.
            if len(bucket["texts"]) > 20:
                bucket["texts"] = bucket["texts"][-20:]
            if sender_name:
                bucket["sender_name"] = sender_name

            try:
                delay = max(0.0, float(debounce_ms) / 1000.0)
            except (TypeError, ValueError):
                delay = 1.2
            # Each new message used to reset the timer indefinitely, so a user
            # typing faster than debounce_ms would never get any reply.
            max_wait = 5.0
            waited = now - bucket.get("first_ts", now)
            if delay <= 0.01 or waited >= max_wait:
                self._pending.pop(session_key, None)
                threading.Thread(
                    target=self._process_bucket,
                    args=(session_key, bucket),
                    daemon=True,
                    name=f"reply-{session_key}",
                ).start()
            else:
                timer = threading.Timer(
                    min(delay, max_wait - waited), self._flush, args=(session_key,)
                )
                timer.daemon = True
                self._timers[session_key] = timer
                timer.start()

    def _flush(self, session_key: str) -> None:
        with self._guard:
            self._timers.pop(session_key, None)
            bucket = self._pending.pop(session_key, None)
        if bucket:
            self._process_bucket(session_key, bucket)

    def _process_bucket(self, session_key: str, bucket: dict[str, Any]) -> None:
        lock = self._lock_for(session_key)
        with lock:
            cfg = get_live_config(self.initial_cfg)
            llm_cfg = cfg.get("llm") or {}
            bridge_cfg = cfg.get("bridge") or {}
            merged_text = "\n".join(bucket["texts"]).strip()
            sender_name = bucket["sender_name"]
            reply_user = bucket["reply_user"]
            reply_group = bucket["reply_group"]
            is_group = bool(reply_group)

            reply = ""
            tts_text = ""
            llm_ms = 0
            tts_ms = 0
            audio_file = ""
            status = "ok"
            err_msg = ""

            try:
                res = generate_reply_detailed(
                    merged_text,
                    cfg,
                    session_key,
                    sender_name=sender_name,
                    is_group=is_group,
                    save_history=True,
                )
                reply = res["reply"]
                tts_text = res["tts_text"]
                llm_ms = res["latency_ms"]
            except Exception as exc:
                status = "llm_err"
                err_msg = str(exc)
                print(f"[llm] failed: {exc}", flush=True)
                if llm_cfg.get("echo_on_error", False):
                    reply = merged_text
                    tts_text = merged_text
                else:
                    fallback = str(llm_cfg.get("fallback_reply") or "").strip()
                    if not fallback:
                        record_activity({
                            "id": uuid.uuid4().hex[:8],
                            "ts": int(time.time()),
                            "session_key": session_key,
                            "sender_name": sender_name,
                            "is_group": is_group,
                            "user_text": merged_text,
                            "reply_text": "",
                            "mode": "error",
                            "audio_file": "",
                            "llm_ms": 0,
                            "tts_ms": 0,
                            "status": "error",
                            "error": err_msg[:180],
                        })
                        return
                    reply = fallback
                    tts_text = fallback

            t_tts = time.perf_counter()
            try:
                paths = speak_text(
                    tts_text or reply,
                    cfg,
                    reply_user,
                    reply_group,
                    display_text=reply,
                )
                tts_ms = int((time.perf_counter() - t_tts) * 1000)
                if paths:
                    audio_file = paths[-1].name
            except Exception as exc:
                status = "send_err"
                err_msg = str(exc)
                print(f"[listen] reply failed: {exc}", flush=True)

            record_activity({
                "id": uuid.uuid4().hex[:8],
                "ts": int(time.time()),
                "session_key": session_key,
                "sender_name": sender_name,
                "is_group": is_group,
                "user_text": merged_text,
                "reply_text": reply,
                "mode": str(bridge_cfg.get("reply_format") or "voice"),
                "audio_file": audio_file,
                "llm_ms": llm_ms,
                "tts_ms": tts_ms,
                "status": status,
                "error": err_msg[:180],
            })


def cmd_listen(args: argparse.Namespace, cfg: dict[str, Any]) -> None:
    try:
        import websocket  # type: ignore
    except ImportError:
        raise RuntimeError(
            "websocket-client is required for listen mode: pip install websocket-client"
        )

    dynamic = bool(getattr(args, "dynamic", False))
    mode = "dynamic (from breeze_config.json)" if dynamic else (
        "group (reply to source group)" if args.group_only else (
            "private (reply to sender)" if args.group is None else f"group {args.group}"
        )
    )
    print(f"[listen] connecting {NAPCAT_WS}; mode={mode}", flush=True)
    dispatcher = _SessionDispatcher(cfg)

    while True:
        try:
            ws = websocket.create_connection(NAPCAT_WS, timeout=45)
            print("[listen] connected. Send a text message to the bot now.", flush=True)
            while True:
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    try:
                        ws.ping()
                        continue
                    except Exception as exc:
                        print(f"[listen] ping failed: {exc}; reconnecting in 3s", flush=True)
                        break
                except Exception as exc:
                    print(f"[listen] disconnected: {exc}; reconnecting in 3s", flush=True)
                    break

                if not raw:
                    continue
                try:
                    evt = json.loads(raw)
                except Exception:
                    continue
                if evt.get("post_type") != "message":
                    continue
                if str(evt.get("self_id")) == str(evt.get("user_id")):
                    continue

                parsed = parse_incoming_event(evt)
                if not parsed["text"]:
                    continue

                live_cfg = get_live_config(cfg)
                accept, reply_user, reply_group, session_key = _should_accept_event(
                    parsed, args, live_cfg
                )
                if not accept:
                    continue

                print(
                    f"[listen] got message_type={parsed['message_type']} "
                    f"user={parsed['user_id']}({parsed['sender_name']}) "
                    f"group={parsed['group_id']} text={parsed['text'][:60]!r}",
                    flush=True,
                )
                debounce_ms = int((live_cfg.get("llm") or {}).get("debounce_ms", 1200))
                dispatcher.enqueue(
                    session_key=session_key,
                    text=parsed["text"],
                    sender_name=parsed["sender_name"],
                    reply_user=reply_user,
                    reply_group=reply_group,
                    debounce_ms=debounce_ms,
                )
            ws.close()
        except KeyboardInterrupt:
            print("\n[listen] stopped.")
            return
        except Exception as exc:
            print(f"[listen] connect failed: {exc}; retry in 3s", flush=True)
        time.sleep(3)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("test", help="check config and connectivity")

    p_send = sub.add_parser("send", help="synthesize text and send as QQ voice")
    p_send.add_argument("--to", help="target QQ user id (private message)")
    p_send.add_argument("--group", help="target group id")
    p_send.add_argument("--text", help="text to synthesize")
    p_send.add_argument("--text-file", help="UTF-8 file containing text")

    p_listen = sub.add_parser("listen", help="auto voice-reply to incoming messages")
    p_listen.add_argument("--to", help="only reply to this QQ user id")
    p_listen.add_argument("--group", help="only reply in this group id")
    p_listen.add_argument("--group-only", action="store_true", help="reply to whichever group a message came from")

    args = parser.parse_args()
    cfg = load_config()

    if args.cmd == "test":
        cmd_test(cfg)
    elif args.cmd == "send":
        cmd_send(args, cfg)
    elif args.cmd == "listen":
        cmd_listen(args, cfg)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
