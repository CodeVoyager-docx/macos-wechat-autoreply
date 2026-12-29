#!/usr/bin/env python3
"""Core event-driven state machine, safety guards, and config/state management.

Pure Python stdlib (no PyObjC, no wechat_mcp imports) so the daemon stays ultra
lean (~10-15 MB physical footprint) and every state-machine invariant can be unit
and mock-E2E tested offline in milliseconds.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import queue
import re
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Protocol

from deepseek_client import (
    DEFAULT_API_URL,
    DEFAULT_MODEL,
    DeepSeekAPIError,
    close_connections,
    generate_reply,
    load_api_key,
)
import macos_sys

HERE = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "config.json"
STATE_FILE = HERE / "state.json"
METRICS_FILE = HERE / "metrics.json"
LOCK_FILE = HERE / "bot.lock"
PAUSE_FILE = HERE / ".paused"
PERSONAS_DIR = HERE / "personas"
LOGS_DIR = HERE / "logs"
LOG_FILE = LOGS_DIR / "bot.log"

STATE_SCHEMA_VERSION = 2
MAX_SEEN_REQS = 500
MAX_IGNORED_SENDERS = 500
MAX_PROCESSED_ENTRIES = 200
SLEEP_WAKE_JUMP_SECONDS = 15.0

# Precompiled regexes (zero per-call compilation overhead)
WS_RE = re.compile(r"\s+")
GROUP_TITLE_COUNT_RE = re.compile(r"[（(]\s*\d+\s*[)）]\s*$")
TRUNC_SUFFIX_RE = re.compile(r"(?:\.{1,3}|…)+$")
HHMM_RE = re.compile(r"\b(\d{1,2}:\d{2})\b")
QUIET_HOURS_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)-([01]?\d|2[0-3]):([0-5]\d)$")
USERNOTED_REQ_RE = re.compile(r'app:"com\.tencent\.xinWeChat"[^>]*\breq:"([^"]+)"')
REQ_TAIL_RE = re.compile(r"_\d+_\d+$")

# Matches standalone placeholders AND bracket-prefixed media/card lines (e.g. "[File] a.pdf")
PLACEHOLDER_RE = re.compile(
    r"^\s*\[(?:image|sticker|emoji|animated\s*emoji|video|file|audio|"
    r"voice(?:\s+\d+[\"”′']?)?|location|link|card|quote|red\s*packet|transfer|"
    r"mini\s*program|channel|chat\s*history|contact\s*card|music|"
    r"voice\s*call|video\s*call|system|"
    r"图片|动画表情|表情|视频|文件|语音[^]]*|位置|链接|卡片|引用|红包|转账|"
    r"小程序|视频号|聊天记录|合并转发的聊天记录|名片|音乐|语音通话|视频通话|拍一拍)\]"
    r"(?:\s*.*)?$",
    re.IGNORECASE,
)

# Common markers emitted by auto-reply bots (ping-pong loop breaker)
AUTO_REPLY_MARKER_RE = re.compile(
    r"(?:本消息为\s*AI\s*自动回复|AI\s*自动回复|\[自动回复\]|【自动回复】|（自动回复）|\(自动回复\)|"
    r"\[auto[- ]?reply\]|自动回复中)",
    re.IGNORECASE,
)

# Outbound quality guard patterns
AI_LEAK_RE = re.compile(
    r"(?:作为一个?\s*(?:AI|人工智能|语言模型)|system\s*prompt|系统提示词|```)",
    re.IGNORECASE,
)
SENSITIVE_CODE_RE = re.compile(r"(?:验证码|校验码|动态码)[^\d]{0,8}\d{4,8}")
SENSITIVE_CARD_RE = re.compile(r"(?<!\d)\d{16,19}(?!\d)")

# Non-personal WeChat system/service sender IDs to drop at zero cost
SYSTEM_SENDER_IDS = frozenset(
    {
        "filehelper",
        "weixin",
        "newsapp",
        "fmessage",
        "floatbottle",
        "mphelper",
        "medianote",
        "qqmail",
        "qmessage",
        "tmessage",
        "weibo",
        "qqsafe",
        "exmail_tool",
        "notifymessage",
        "brandsessionholder",
        "brandservicesessionholder",
        "appbrandcustomerservicemsg",
        "weixinguanhaozhushou",
    }
)

WEEKDAY_CN = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

DEFAULT_CONFIG: dict[str, Any] = {
    "watch_groups": False,
    "whitelist": [],
    "aliases": {},
    "api_base_url": DEFAULT_API_URL,
    "model": DEFAULT_MODEL,
    "temperature": 0.7,
    "poll_seconds": 6,
    "hidden_heartbeat_seconds": 30,
    "active_chat_poll_seconds": 8,
    "debounce_seconds": 4,
    "use_unread_scan": True,
    "hidden_watch_mode": True,
    "auto_reopen_window": False,
    "enable_pixel_gate": True,
    "worker_idle_seconds": 30,
    "ignored_sender_ttl_hours": 168,
    "reply_prefix": "（本消息为AI自动回复）",
    "sidebar_scan_limit": 20,
    "history_limit": 12,
    "transcribe_voice": True,
    "skip_non_text": True,
    "check_composer_draft": True,
    "max_reply_chars": 200,
    "max_replies_per_minute": 6,
    "min_seconds_between_same_chat": 8,
    "max_consecutive_ai_turns": 5,
    "quiet_hours": "",
    "human_handoff_keywords": ["找真人", "转人工", "本人回复"],
    "log_message_content": False,
    "ignore_env_proxy": False,
    "safety_instructions": (
        "你在替用户回复微信私聊。用简短、自然、克制、口语化的中文回复，像平时微信聊天一样。"
        "绝对不要替用户承诺付款、转账、借钱、具体时间、见面或任何实质性决定；"
        "遇到这类问题就自然含糊带过或说等会儿再确认。"
        "只输出最终要发出去的回复正文，不要加引号，不要加“回复：”等前缀。"
    ),
}

LEGACY_IGNORED_CONFIG_KEYS = frozenset({"only_whitelist", "provider", "hidden_poll_seconds"})


class WeChatBackend(Protocol):
    """Minimal protocol implemented by WeChatWorkerClient and offline mocks."""

    def list_recent_chats(
        self, *, limit: int | None = None, unread_only: bool = False
    ) -> dict[str, Any]: ...

    def fetch_messages_by_chat(
        self,
        *,
        chat_name: str | None = None,
        limit: int = 12,
        offset: int = 0,
        expand_forwarded: bool = False,
        transcribe_voice: bool = True,
        expected_kind: str | None = None,
    ) -> dict[str, Any]: ...

    def reply_to_messages_by_chat(
        self,
        *,
        chat_name: str,
        reply_message: str | list[str],
        expected_kind: str | None = None,
        check_draft: bool = True,
    ) -> dict[str, Any]: ...

    def window_fingerprint(self, pid: int | None = None) -> dict[str, Any]: ...

    def close(self) -> None: ...

    def reap_if_idle(self, idle_seconds: float) -> bool: ...


@dataclass(slots=True)
class ScanResult:
    scan_ok: bool
    replied: list[str] = field(default_factory=list)
    unread_whitelist: list[str] = field(default_factory=list)
    active_whitelist: str | None = None
    draft_whitelist: list[str] = field(default_factory=list)
    current_chat: str | None = None


def norm_name(name: str | None) -> str:
    return WS_RE.sub("", (name or "").strip())


def is_safe_contact_name(name: str) -> bool:
    s = (name or "").strip()
    if not s or len(s) > 80:
        return False
    if "/" in s or "\\" in s or ".." in s or "\x00" in s:
        return False
    return True


def match_candidate_name(observed: str | None, candidate: str) -> bool:
    """Match an observed chat name against a canonical/alias candidate.

    Supports:
    1. Exact match after stripping whitespace.
    2. Sidebar truncation prefix match (e.g. '同学 小林...' -> '同学 小林同学'),
       requiring a trailing truncation mark ('.', '..', '...', '…') and at least
       4 non-space prefix characters.
    """
    obs = norm_name(observed)
    cand = norm_name(candidate)
    if not obs or not cand:
        return False
    if obs == cand:
        return True
    if TRUNC_SUFFIX_RE.search(obs):
        prefix = TRUNC_SUFFIX_RE.sub("", obs)
        if len(prefix) >= 4 and cand.startswith(prefix):
            return True
    return False


def match_whitelist_entry_from_cfg(
    config: dict[str, Any],
    chat_name: str | None,
    *,
    only_chat: str = "",
) -> tuple[str, str] | None:
    """Unified whitelist & alias matcher returning (canonical_name, open_target_name)."""
    if not norm_name(chat_name):
        return None
    whitelist = (
        [only_chat.strip()]
        if only_chat.strip()
        else [str(x).strip() for x in (config.get("whitelist") or []) if str(x).strip()]
    )
    aliases_map = config.get("aliases") or {}
    observed_clean = (chat_name or "").strip()
    observed_truncated = bool(TRUNC_SUFFIX_RE.search(observed_clean))

    for target in whitelist:
        aliases = [str(a).strip() for a in (aliases_map.get(target) or []) if str(a).strip()]
        if match_candidate_name(chat_name, target):
            # Prefer exact canonical target (fix alias-inversion bug when remark changed back)
            return target, (target if observed_truncated else observed_clean or target)
        for alias in aliases:
            if match_candidate_name(chat_name, alias):
                return target, alias
    return None


def preferred_open_name_from_cfg(config: dict[str, Any], canonical_name: str) -> str:
    aliases_map = config.get("aliases") or {}
    aliases = [str(a).strip() for a in (aliases_map.get(canonical_name) or []) if str(a).strip()]
    return aliases[0] if aliases else canonical_name


def parse_usernoted_line(line: str) -> tuple[str, str] | None:
    """Extract (sender_id, req_id) from a macOS usernoted NotificationRecord line."""
    m = USERNOTED_REQ_RE.search(line)
    if not m:
        return None
    req_id = m.group(1).strip()
    if not req_id:
        return None
    sender_id = REQ_TAIL_RE.sub("", req_id).strip()
    if not sender_id:
        return None
    return sender_id, req_id


def is_ignored_system_sender(sender_id: str, *, watch_groups: bool = False) -> bool:
    sid = (sender_id or "").strip()
    if not sid:
        return True
    low = sid.lower()
    if not watch_groups and "@chatroom" in low:
        return True
    if low.startswith("gh_") or low in SYSTEM_SENDER_IDS:
        return True
    return False


def strip_reply_prefix(text: str, prefix: str) -> str:
    cleaned = (text or "").strip()
    pref = (prefix or "").strip()
    if pref and cleaned.startswith(pref):
        return cleaned[len(pref) :].lstrip()
    return cleaned


def apply_reply_prefix(reply: str, prefix: str) -> str:
    body = strip_reply_prefix(reply, prefix)
    pref = (prefix or "").strip()
    if not body:
        return ""
    return f"{pref}{body}" if pref else body


def is_placeholder_text(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return True
    return bool(PLACEHOLDER_RE.match(stripped))


def is_automated_reply_text(text: str, own_prefix: str = "") -> bool:
    stripped = (text or "").strip()
    if not stripped:
        return False
    pref = (own_prefix or "").strip()
    if pref and pref in stripped:
        return True
    return bool(AUTO_REPLY_MARKER_RE.search(stripped))


def check_outbound_reply(
    reply_body: str,
    *,
    last_sent_body: str = "",
) -> tuple[bool, str]:
    """Deterministic outbound quality guard preventing obvious AI/sensitive leaks."""
    body = (reply_body or "").strip()
    if not body:
        return False, "empty_reply"
    if AI_LEAK_RE.search(body):
        return False, "ai_leak_pattern"
    if SENSITIVE_CODE_RE.search(body):
        return False, "sensitive_verification_code"
    if SENSITIVE_CARD_RE.search(body):
        return False, "sensitive_card_number"
    if last_sent_body and norm_name(body) == norm_name(last_sent_body) and len(norm_name(body)) >= 6:
        return False, "verbatim_repeat"
    return True, ""


def is_in_quiet_hours(spec: str, now: datetime | None = None) -> bool:
    s = (spec or "").strip()
    if not s:
        return False
    m = QUIET_HOURS_RE.match(s)
    if not m:
        return False
    sh, sm, eh, em = (int(m.group(i)) for i in range(1, 5))
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    cur = now or datetime.now()
    cur_m = cur.hour * 60 + cur.minute
    if start_m < end_m:
        return start_m <= cur_m < end_m
    # Overnight range e.g. 23:30-07:30
    return cur_m >= start_m or cur_m < end_m


def normalize_msg_time(raw_time: str | None) -> str:
    """Keep only HH:MM so midnight rollover ('23:59' -> '昨天 23:59') never drifts fingerprints."""
    m = HHMM_RE.search(str(raw_time or ""))
    return m.group(1) if m else ""


def message_fingerprint(
    batch: list[dict[str, Any]],
    *,
    prev_me_text: str = "",
) -> str:
    """Stable fingerprint for trailing OTHER batch anchored to the preceding ME message."""
    parts: list[str] = []
    if prev_me_text:
        parts.append("PREV_ME|" + WS_RE.sub(" ", prev_me_text.strip())[:80])
    for msg in batch:
        sender = str(msg.get("sender") or "")
        text = WS_RE.sub(" ", str(msg.get("text") or "").strip())
        ts = normalize_msg_time(msg.get("time"))
        parts.append(f"{sender}|{ts}|{text}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:24]


def find_preceding_me_text(messages: list[dict[str, Any]], batch_len: int) -> str:
    """Return the last non-empty ME message occurring before the trailing OTHER batch."""
    non_empty = [m for m in messages if str(m.get("text") or "").strip()]
    cutoff = max(0, len(non_empty) - max(0, batch_len))
    for msg in reversed(non_empty[:cutoff]):
        if str(msg.get("sender") or "") == "ME":
            return str(msg.get("text") or "").strip()
    return ""


def extract_trailing_other_batch(
    messages: list[dict[str, Any]],
    *,
    skip_non_text: bool,
) -> tuple[list[dict[str, Any]], str]:
    """Return (trailing_other_messages, reason_if_empty)."""
    if not messages:
        return [], "empty_history"

    # Filter out empty-text entries consistently across both passes (fixes P0-7)
    non_empty = [m for m in messages if str(m.get("text") or "").strip()]
    if not non_empty:
        return [], "empty_history"

    last_sender = str(non_empty[-1].get("sender") or "")
    if last_sender == "ME":
        return [], "last_is_me"
    if last_sender != "OTHER":
        return [], f"last_sender_{last_sender.lower() or 'unknown'}"

    trailing: list[dict[str, Any]] = []
    for msg in reversed(non_empty):
        if str(msg.get("sender") or "") == "OTHER":
            trailing.append(msg)
        else:
            break
    trailing.reverse()

    if not skip_non_text:
        return trailing, ""

    replyable: list[dict[str, Any]] = []
    for msg in trailing:
        text = str(msg.get("text") or "").strip()
        is_voice = bool(msg.get("is_voice"))
        voice_ok = bool(msg.get("voice_transcribed"))
        if is_voice and not voice_ok:
            continue
        if is_placeholder_text(text):
            continue
        replyable.append(msg)

    if not replyable:
        return [], "non_text_only"
    return replyable, ""


def has_untranscribed_trailing_voice(messages: list[dict[str, Any]]) -> bool:
    non_empty = [m for m in messages if str(m.get("text") or "").strip()]
    if not non_empty or str(non_empty[-1].get("sender") or "") != "OTHER":
        return False
    for msg in reversed(non_empty):
        if str(msg.get("sender") or "") != "OTHER":
            break
        if bool(msg.get("is_voice")) and not bool(msg.get("voice_transcribed")):
            return True
        txt = str(msg.get("text") or "").strip()
        if txt.startswith("[Voice") or txt.startswith("[语音"):
            return True
    return False


def build_llm_messages(
    messages: list[dict[str, Any]],
    *,
    skip_non_text: bool,
    reply_prefix: str = "",
) -> list[dict[str, str]]:
    """Convert WeChat messages (oldest -> newest) into OpenAI/DeepSeek chat turns."""
    turns: list[dict[str, str]] = []
    for msg in messages:
        sender = str(msg.get("sender") or "")
        text = str(msg.get("text") or "").strip()
        if sender not in ("ME", "OTHER") or not text:
            continue
        if skip_non_text:
            if msg.get("is_voice") and not msg.get("voice_transcribed"):
                continue
            if is_placeholder_text(text):
                continue
        if sender == "ME" and reply_prefix:
            text = strip_reply_prefix(text, reply_prefix)
            if not text:
                continue
        role = "assistant" if sender == "ME" else "user"
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"] += "\n" + text
        else:
            turns.append({"role": role, "content": text})

    while turns and turns[-1]["role"] != "user":
        turns.pop()
    return turns


def format_window_error(res: dict[str, Any]) -> str:
    code = str(res.get("error_code") or "")
    if code == "window_on_other_space":
        return (
            "微信主窗口目前在另一个 macOS 桌面空间（暂无法后台抓图）。"
            "请把微信切回当前桌面，或在程序坞右键微信图标 → 选项 → 分配给「所有桌面」。"
        )
    if code == "window_minimized":
        return "微信主窗口已最小化到程序坞，请点开它（放在后台被挡住没关系），恢复后会自动继续监听。"
    if code == "app_hidden":
        return "微信处于隐藏状态（Cmd+H），请取消隐藏，恢复后会自动继续监听。"
    return f"读取微信窗口失败（{code or 'unknown'}）：{res.get('error', '')}"


def validate_config(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """Validate and normalize config.json against strict bounds; raises ValueError on fatal errors."""
    if not isinstance(raw, dict):
        raise ValueError("config.json 根节点必须是 JSON 对象")

    warnings: list[str] = []
    if raw.get("only_whitelist") is False:
        raise ValueError("安全限制：本程序仅支持白名单模式，不允许将 only_whitelist 设为 false")

    cfg = dict(DEFAULT_CONFIG)
    for k in raw:
        if k not in DEFAULT_CONFIG and k not in LEGACY_IGNORED_CONFIG_KEYS:
            warnings.append(f"忽略未知配置项：{k}")

    def _as_bool(key: str) -> bool:
        v = raw.get(key, DEFAULT_CONFIG[key])
        if not isinstance(v, bool):
            raise ValueError(f"配置项 {key} 必须为布尔值")
        return v

    def _as_float(key: str, lo: float, hi: float) -> float:
        v = raw.get(key, DEFAULT_CONFIG[key])
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError(f"配置项 {key} 必须为数字")
        fv = float(v)
        if not (lo <= fv <= hi):
            raise ValueError(f"配置项 {key}={fv} 超出允许范围 [{lo}, {hi}]")
        return fv

    def _as_int(key: str, lo: int, hi: int) -> int:
        v = raw.get(key, DEFAULT_CONFIG[key])
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError(f"配置项 {key} 必须为整数")
        if not (lo <= v <= hi):
            raise ValueError(f"配置项 {key}={v} 超出允许范围 [{lo}, {hi}]")
        return v

    def _as_str(key: str) -> str:
        v = raw.get(key, DEFAULT_CONFIG[key])
        if not isinstance(v, str):
            raise ValueError(f"配置项 {key} 必须为字符串")
        return v

    # Whitelist & aliases validation (including path-traversal protection)
    wl_raw = raw.get("whitelist", DEFAULT_CONFIG["whitelist"])
    if not isinstance(wl_raw, list):
        raise ValueError("配置项 whitelist 必须是字符串列表")
    wl_clean: list[str] = []
    for item in wl_raw:
        if not isinstance(item, str) or not is_safe_contact_name(item):
            raise ValueError(f"whitelist 中存在非法联系人名称：{item!r}")
        wl_clean.append(item.strip())
    cfg["whitelist"] = list(dict.fromkeys(wl_clean))

    aliases_raw = raw.get("aliases", DEFAULT_CONFIG["aliases"])
    if not isinstance(aliases_raw, dict):
        raise ValueError("配置项 aliases 必须是对象")
    aliases_clean: dict[str, list[str]] = {}
    for k, v in aliases_raw.items():
        if not isinstance(k, str) or not isinstance(v, list):
            raise ValueError(f"aliases[{k!r}] 必须是字符串列表")
        aliases_clean[k.strip()] = [str(x).strip() for x in v if isinstance(x, str) and x.strip()]
    cfg["aliases"] = aliases_clean

    # Hand-off keywords
    hk_raw = raw.get("human_handoff_keywords", DEFAULT_CONFIG["human_handoff_keywords"])
    if not isinstance(hk_raw, list) or not all(isinstance(x, str) for x in hk_raw):
        raise ValueError("配置项 human_handoff_keywords 必须是字符串列表")
    cfg["human_handoff_keywords"] = [x.strip() for x in hk_raw if x.strip()]

    for bk in (
        "watch_groups",
        "use_unread_scan",
        "hidden_watch_mode",
        "auto_reopen_window",
        "enable_pixel_gate",
        "transcribe_voice",
        "skip_non_text",
        "check_composer_draft",
        "log_message_content",
        "ignore_env_proxy",
    ):
        cfg[bk] = _as_bool(bk)

    cfg["temperature"] = _as_float("temperature", 0.0, 2.0)
    cfg["poll_seconds"] = _as_float("poll_seconds", 2.0, 120.0)
    cfg["hidden_heartbeat_seconds"] = _as_float("hidden_heartbeat_seconds", 10.0, 300.0)
    cfg["active_chat_poll_seconds"] = _as_float("active_chat_poll_seconds", 4.0, 120.0)
    cfg["debounce_seconds"] = _as_float("debounce_seconds", 0.0, 20.0)
    cfg["worker_idle_seconds"] = _as_float("worker_idle_seconds", 5.0, 300.0)
    cfg["ignored_sender_ttl_hours"] = _as_float("ignored_sender_ttl_hours", 1.0, 720.0)
    cfg["min_seconds_between_same_chat"] = _as_float("min_seconds_between_same_chat", 1.0, 300.0)

    cfg["sidebar_scan_limit"] = _as_int("sidebar_scan_limit", 1, 100)
    cfg["history_limit"] = _as_int("history_limit", 2, 200)
    cfg["max_reply_chars"] = _as_int("max_reply_chars", 20, 1000)
    cfg["max_replies_per_minute"] = _as_int("max_replies_per_minute", 1, 30)
    cfg["max_consecutive_ai_turns"] = _as_int("max_consecutive_ai_turns", 0, 50)

    for sk in ("api_base_url", "model", "reply_prefix", "safety_instructions", "quiet_hours"):
        cfg[sk] = _as_str(sk)

    if cfg["quiet_hours"].strip() and not QUIET_HOURS_RE.match(cfg["quiet_hours"].strip()):
        raise ValueError("配置项 quiet_hours 格式必须为 'HH:MM-HH:MM' 或空字符串")

    return cfg, warnings


def atomic_write_json(path: Path, data: Any, *, mode: int = 0o600) -> None:
    """POSIX atomic JSON write (temp file -> fsync -> os.replace) with restricted perms."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _chmod_quiet(path: Path, mode: int) -> None:
    try:
        if path.exists():
            os.chmod(path, mode)
    except OSError:
        pass


class PersonaCache:
    """mtime-cached persona loader with strict path-traversal containment."""

    __slots__ = ("_base_dir", "_resolved_base", "_cache")

    def __init__(self, base_dir: Path = PERSONAS_DIR) -> None:
        self._base_dir = base_dir
        self._resolved_base = base_dir.resolve()
        self._cache: dict[Path, tuple[float, str]] = {}

    def load(self, filename: str) -> str:
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            return ""
        candidate = (self._base_dir / filename).resolve()
        if candidate.parent != self._resolved_base:
            return ""
        try:
            st = candidate.stat()
        except OSError:
            self._cache.pop(candidate, None)
            return ""
        cached = self._cache.get(candidate)
        if cached is not None and cached[0] == st.st_mtime:
            return cached[1]
        try:
            raw = candidate.read_text(encoding="utf-8-sig")
        except OSError:
            return ""
        lines = [
            ln.rstrip()
            for ln in raw.splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
        text = "\n".join(lines).strip()
        self._cache[candidate] = (st.st_mtime, text)
        return text


class BotLogger:
    """Thread-safe rotating file logger reusing a single file descriptor (0600)."""

    __slots__ = ("path", "quiet_stdout", "_lock", "_dedup", "_logger", "_handler")

    def __init__(self, path: Path, *, quiet_stdout: bool = False) -> None:
        self.path = path
        self.quiet_stdout = quiet_stdout
        self._lock = threading.Lock()
        self._dedup: dict[str, str] = {}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Ensure log file exists with 0600 perms before RotatingFileHandler opens it
        if not self.path.exists():
            fd = os.open(str(self.path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
            os.close(fd)
        else:
            _chmod_quiet(self.path, 0o600)

        logger_name = f"mac_wxbot.file.{id(self)}"
        lg = logging.getLogger(logger_name)
        lg.setLevel(logging.INFO)
        lg.propagate = False
        handler = RotatingFileHandler(
            str(self.path),
            maxBytes=2 * 1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
        lg.addHandler(handler)
        self._logger = lg
        self._handler = handler

    def info(self, msg: str) -> None:
        with self._lock:
            self._logger.info("%s", msg)
            if not self.quiet_stdout:
                stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                try:
                    print(f"[{stamp}] {msg}", flush=True)
                except OSError:
                    pass

    def notice(self, key: str, msg: str) -> None:
        with self._lock:
            if self._dedup.get(key) == msg:
                return
            self._dedup[key] = msg
        self.info(msg)

    def clear_notice(self, key: str, recovery_msg: str | None = None) -> None:
        with self._lock:
            existed = key in self._dedup
            self._dedup.pop(key, None)
        if existed and recovery_msg:
            self.info(recovery_msg)

    def close(self) -> None:
        with self._lock:
            try:
                self._handler.close()
                self._logger.removeHandler(self._handler)
            except Exception:
                pass


class UsernotedWatcher:
    """Real-time macOS usernoted event stream with FIFO dedup, instant wakeup, and sleep recovery."""

    __slots__ = (
        "_queue",
        "_wake_event",
        "_stop_event",
        "_restart_event",
        "_proc",
        "_proc_lock",
        "_seen_reqs",
        "_thread",
        "_watch_groups",
        "_on_error",
        "_last_err_log",
    )

    def __init__(
        self,
        *,
        wake_event: threading.Event | None = None,
        watch_groups: bool = False,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._queue: queue.Queue[tuple[str, str, float]] = queue.Queue()
        self._wake_event = wake_event
        self._stop_event = threading.Event()
        self._restart_event = threading.Event()
        self._proc: subprocess.Popen[str] | None = None
        self._proc_lock = threading.Lock()
        self._seen_reqs: OrderedDict[str, None] = OrderedDict()
        self._thread: threading.Thread | None = None
        self._watch_groups = watch_groups
        self._on_error = on_error
        self._last_err_log = 0.0

    def _predicate(self) -> str:
        base = (
            'process == "usernoted" AND '
            'eventMessage CONTAINS "com.tencent.xinWeChat" AND '
            'eventMessage CONTAINS "scheduled for delivery" AND '
            'NOT eventMessage CONTAINS "req:\\"gh_"'
        )
        if not self._watch_groups:
            base += ' AND NOT eventMessage CONTAINS "@chatroom"'
        return base

    def is_alive(self) -> bool:
        with self._proc_lock:
            return self._proc is not None and self._proc.poll() is None

    def set_watch_groups(self, watch_groups: bool) -> None:
        if self._watch_groups != watch_groups:
            self._watch_groups = watch_groups
            self.restart()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._restart_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="usernoted-watcher",
            daemon=True,
        )
        self._thread.start()

    def restart(self) -> None:
        """Force-recreate `/usr/bin/log stream` (e.g., after macOS sleep/wake)."""
        self._restart_event.set()
        with self._proc_lock:
            proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    def _log_error_throttled(self, msg: str) -> None:
        if self._on_error is None:
            return
        now = time.monotonic()
        if now - self._last_err_log >= 300.0:
            self._last_err_log = now
            try:
                self._on_error(msg)
            except Exception:
                pass

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._restart_event.clear()
            proc: subprocess.Popen[str] | None = None
            try:
                with self._proc_lock:
                    if self._stop_event.is_set():
                        break
                    proc = subprocess.Popen(
                        [
                            "/usr/bin/log",
                            "stream",
                            "--style",
                            "compact",
                            "--predicate",
                            self._predicate(),
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        bufsize=1,
                    )
                    self._proc = proc

                assert proc.stdout is not None
                for line in proc.stdout:
                    if self._stop_event.is_set() or self._restart_event.is_set():
                        break
                    parsed = parse_usernoted_line(line)
                    if parsed is None:
                        continue
                    sender_id, req_id = parsed
                    if is_ignored_system_sender(sender_id, watch_groups=self._watch_groups):
                        continue
                    if req_id in self._seen_reqs:
                        continue
                    self._seen_reqs[req_id] = None
                    while len(self._seen_reqs) > MAX_SEEN_REQS:
                        self._seen_reqs.popitem(last=False)
                    self._queue.put((sender_id, req_id, time.time()))
                    if self._wake_event is not None:
                        self._wake_event.set()
            except Exception as exc:
                self._log_error_throttled(f"usernoted 事件流异常，正在自动重建：{exc}")
            finally:
                with self._proc_lock:
                    if self._proc is proc:
                        self._proc = None
                if proc is not None:
                    try:
                        if proc.stdout is not None:
                            proc.stdout.close()
                    except OSError:
                        pass
                    if proc.poll() is None:
                        try:
                            proc.terminate()
                            proc.wait(timeout=2.0)
                        except Exception:
                            try:
                                proc.kill()
                                proc.wait(timeout=1.0)
                            except Exception:
                                pass
            if not self._stop_event.is_set() and not self._restart_event.is_set():
                self._stop_event.wait(3.0)

    def drain_events(self) -> list[tuple[str, str, float]]:
        items: list[tuple[str, str, float]] = []
        while True:
            try:
                items.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return items

    def stop(self) -> None:
        self._stop_event.set()
        with self._proc_lock:
            proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        with self._proc_lock:
            proc2 = self._proc
            self._proc = None
        if proc2 is not None and proc2.poll() is None:
            try:
                proc2.kill()
                proc2.wait(timeout=1.0)
            except Exception:
                pass


class MacWeChatAutoReplyBot:
    """Event-driven, low-power, safety-hardened WeChat auto-reply engine."""

    def __init__(
        self,
        *,
        backend: WeChatBackend,
        dry_run: bool = False,
        reply_existing_unread: bool = False,
        only_chat: str = "",
        background: bool = False,
        config_file: Path = CONFIG_FILE,
        state_file: Path = STATE_FILE,
        metrics_file: Path = METRICS_FILE,
        pause_file: Path = PAUSE_FILE,
        personas_dir: Path = PERSONAS_DIR,
        log_file: Path = LOG_FILE,
        base_dir: Path = HERE,
        sys_ops: Any = macos_sys,
        llm_generate_fn: Callable[..., str] = generate_reply,
        api_key: str | None = None,
    ) -> None:
        self.backend = backend
        self.dry_run = dry_run
        self.reply_existing_unread = reply_existing_unread
        self.only_chat = only_chat.strip()
        self.background = background
        self.config_file = config_file
        self.state_file = state_file
        self.metrics_file = metrics_file
        self.pause_file = pause_file
        self.base_dir = base_dir
        self.sys = sys_ops
        self._llm_generate_fn = llm_generate_fn

        self.log = BotLogger(log_file, quiet_stdout=background)
        self.personas = PersonaCache(personas_dir)

        self.stop_event = threading.Event()
        self.wake_event = threading.Event()

        self._api_key_mtime: float = -1.0
        self.api_key = api_key if api_key is not None else self._load_api_key_fresh()
        self._config_mtime: float = -1.0
        self.config: dict[str, Any] = dict(DEFAULT_CONFIG)
        self.reload_config(force=True)

        self.state: dict[str, Any] = self._load_state()
        self._state_dirty: bool = False

        # Runtime state
        self.baseline_established: bool = bool(reply_existing_unread)
        self.in_hidden_watch: bool = False
        self.sidebar_seen: dict[str, tuple[Any, ...]] = {}
        self.last_active_check: dict[str, float] = {}
        self.last_reply_at: dict[str, float] = {}
        self.last_sent_body: dict[str, str] = {}
        self.consecutive_ai_turns: dict[str, int] = {}
        self.handoff_paused_chats: set[str] = set()
        self.sent_timestamps: list[float] = []
        self.pending_hidden_senders: dict[str, dict[str, float]] = {}
        self.pending_sender_retries: dict[str, dict[str, float]] = {}
        self.pending_chat_retries: dict[str, dict[str, Any]] = {}
        self.last_reopen_at: float = 0.0
        self._wx_absent_streak: int = 0
        self._pixel_unchanged_streak: int = 0
        self._last_pixel_fp: tuple[str, str] | None = None
        self._last_metrics_flush: float = 0.0

        # Circuit breaker state
        self._api_failures: int = 0
        self._circuit_open_until: float = 0.0
        self._circuit_reason: str = ""

        # Observability metrics
        self.started_at = datetime.now().isoformat(timespec="seconds")
        self.metrics: dict[str, Any] = {
            "started_at": self.started_at,
            "last_heartbeat": self.started_at,
            "mode": "starting",
            "wakes": 0,
            "ocr_scans": 0,
            "ocr_skipped_pixel_gate": 0,
            "llm_calls": 0,
            "llm_errors": 0,
            "llm_total_ms": 0,
            "sent_count": 0,
            "dry_run_count": 0,
            "skipped": {},
        }

        self.watcher = UsernotedWatcher(
            wake_event=self.wake_event,
            watch_groups=bool(self.config.get("watch_groups", False)),
            on_error=lambda m: self.log.info(m),
        )

    def request_stop(self) -> None:
        """Async-signal-safe stop trigger (zero I/O)."""
        self.stop_event.set()
        self.wake_event.set()

    @property
    def running(self) -> bool:
        return not self.stop_event.is_set()

    def _inc_skip(self, reason: str) -> None:
        sk = self.metrics["skipped"]
        sk[reason] = int(sk.get(reason, 0)) + 1

    def _load_api_key_fresh(self) -> str:
        key_file = self.base_dir / ".secrets" / "deepseek.key"
        try:
            self._api_key_mtime = key_file.stat().st_mtime if key_file.exists() else 0.0
        except OSError:
            self._api_key_mtime = 0.0
        return load_api_key(self.base_dir)

    def _maybe_reload_api_key(self) -> None:
        key_file = self.base_dir / ".secrets" / "deepseek.key"
        try:
            mt = key_file.stat().st_mtime if key_file.exists() else 0.0
        except OSError:
            mt = 0.0
        if mt != self._api_key_mtime:
            try:
                self.api_key = load_api_key(self.base_dir)
                self._api_key_mtime = mt
                # Reset permanent auth circuit breaker after key update
                if self._circuit_open_until > 0:
                    self._circuit_open_until = 0.0
                    self._api_failures = 0
                self.log.info("已热重载 DeepSeek API Key。")
            except DeepSeekAPIError:
                pass

    def _load_state(self) -> dict[str, Any]:
        default_state: dict[str, Any] = {
            "schema_version": STATE_SCHEMA_VERSION,
            "processed": {},
            "known_senders": {},
            "ignored_senders": {},
        }
        if not self.state_file.exists():
            return default_state
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("schema_version", STATE_SCHEMA_VERSION)
                if not isinstance(data.get("processed"), dict):
                    data["processed"] = {}
                if not isinstance(data.get("known_senders"), dict):
                    data["known_senders"] = {}
                if not isinstance(data.get("ignored_senders"), dict):
                    data["ignored_senders"] = {}
                return data
        except (OSError, ValueError) as exc:
            # Preserve corrupt file for post-mortem instead of silently swallowing
            try:
                backup = self.state_file.with_name(f"state.json.corrupt.{int(time.time())}")
                os.replace(self.state_file, backup)
                self.log.info(f"检测到 state.json 损坏（{exc}），已备份至 {backup.name} 并重建状态。")
            except OSError:
                self.log.info(f"检测到 state.json 损坏（{exc}），已重建空状态。")
        return default_state

    def _gc_state(self) -> None:
        now = time.time()
        ttl_s = float(self.config.get("ignored_sender_ttl_hours", 168)) * 3600.0
        ignored = self.state.get("ignored_senders") or {}
        expired = [
            sid
            for sid, ts in list(ignored.items())
            if not isinstance(ts, (int, float)) or (now - float(ts)) > ttl_s
        ]
        for sid in expired:
            ignored.pop(sid, None)
            self._state_dirty = True
        if len(ignored) > MAX_IGNORED_SENDERS:
            oldest = sorted(ignored.items(), key=lambda kv: float(kv[1]))[: len(ignored) - MAX_IGNORED_SENDERS]
            for sid, _ in oldest:
                ignored.pop(sid, None)
            self._state_dirty = True

        processed = self.state.get("processed") or {}
        if len(processed) > MAX_PROCESSED_ENTRIES:
            oldest_p = sorted(
                processed.items(),
                key=lambda kv: str((kv[1] or {}).get("updated_at") or ""),
            )[: len(processed) - MAX_PROCESSED_ENTRIES]
            for k, _ in oldest_p:
                processed.pop(k, None)
            self._state_dirty = True

    def _flush_state(self, force: bool = False) -> None:
        self._gc_state()
        if not self._state_dirty and not force:
            return
        try:
            atomic_write_json(self.state_file, self.state, mode=0o600)
            self._state_dirty = False
        except OSError as exc:
            self.log.info(f"写入 state.json 失败：{exc}")

    def _flush_metrics(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_metrics_flush) < 15.0:
            return
        self._last_metrics_flush = now
        self.metrics["last_heartbeat"] = datetime.now().isoformat(timespec="seconds")
        self.metrics["watcher_alive"] = self.watcher.is_alive()
        self.metrics["paused"] = self.pause_file.exists()
        self.metrics["circuit_open"] = time.monotonic() < self._circuit_open_until
        self.metrics["handoff_paused"] = sorted(self.handoff_paused_chats)
        try:
            atomic_write_json(self.metrics_file, self.metrics, mode=0o600)
        except OSError:
            pass

    def reload_config(self, force: bool = False) -> None:
        self._maybe_reload_api_key()
        try:
            mtime = self.config_file.stat().st_mtime if self.config_file.exists() else 0.0
        except OSError:
            mtime = 0.0
        if not force and mtime == self._config_mtime:
            return
        raw: Any = {}
        if self.config_file.exists():
            try:
                raw = json.loads(self.config_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                self.log.info(f"配置文件 JSON 解析失败，沿用上次有效配置：{exc}")
                return
        try:
            cfg, warnings = validate_config(raw)
        except ValueError as exc:
            self.log.info(f"配置文件校验失败，已回滚沿用上次有效配置：{exc}")
            if force:
                raise
            return

        old_whitelist = set(self.config.get("whitelist", [])) if hasattr(self, "config") else set()
        self.config = cfg
        self._config_mtime = mtime
        for w in warnings:
            self.log.info(f"配置提示：{w}")

        if hasattr(self, "watcher"):
            self.watcher.set_watch_groups(bool(cfg.get("watch_groups", False)))

        if not force:
            new_whitelist = set(self.config.get("whitelist", []))
            if new_whitelist != old_whitelist and hasattr(self, "state"):
                self.state["ignored_senders"] = {}
                # Drop known_senders pointing to removed contacts
                known = self.state.get("known_senders") or {}
                for sid in [k for k, v in known.items() if v not in new_whitelist]:
                    known.pop(sid, None)
                self._state_dirty = True
                self._flush_state()
            self.log.info(f"已热加载 config.json，当前白名单：{self.whitelist_names()}")

    def whitelist_names(self) -> list[str]:
        if self.only_chat:
            return [self.only_chat]
        return [str(x).strip() for x in self.config.get("whitelist", []) if str(x).strip()]

    def match_whitelist_entry(self, chat_name: str | None) -> tuple[str, str] | None:
        return match_whitelist_entry_from_cfg(self.config, chat_name, only_chat=self.only_chat)

    def match_whitelist(self, chat_name: str | None) -> str | None:
        matched = self.match_whitelist_entry(chat_name)
        return matched[0] if matched else None

    def preferred_open_name(self, canonical_name: str) -> str:
        return preferred_open_name_from_cfg(self.config, canonical_name)

    def _expected_kind(self) -> str | None:
        return None if bool(self.config.get("watch_groups", False)) else "contact"

    def _scan_sidebar(self) -> dict[str, Any]:
        self.metrics["ocr_scans"] = int(self.metrics.get("ocr_scans", 0)) + 1
        use_unread = bool(self.config.get("use_unread_scan", True))
        if use_unread:
            return self.backend.list_recent_chats(limit=None, unread_only=True)
        limit = int(self.config.get("sidebar_scan_limit", 20))
        return self.backend.list_recent_chats(limit=limit, unread_only=False)

    def _maybe_recover_window(self, res: dict[str, Any]) -> bool:
        code = str(res.get("error_code") or "")
        if code not in ("window_on_other_space", "window_minimized", "app_hidden"):
            return False
        if not bool(self.config.get("auto_reopen_window", False)):
            return False
        now = time.monotonic()
        if now - self.last_reopen_at < 60.0:
            return False
        self.last_reopen_at = now
        self.log.info("检测到微信主窗口未在当前桌面显示，正在后台底层静默映射窗口...")
        return bool(self.sys.reopen_wechat_window_softly(stop_event=self.stop_event))

    def build_system_prompt(self, canonical_name: str) -> str:
        parts: list[str] = []
        safety = str(self.config.get("safety_instructions") or "").strip()
        if safety:
            parts.append(safety)

        specific_persona = self.personas.load(f"{canonical_name}.txt")
        if specific_persona:
            parts.append(
                f"【针对「{canonical_name}」的专属关系与风格（严格按此风格回复，覆盖默认通用风格）】\n"
                + specific_persona
            )
        else:
            default_persona = self.personas.load("default.txt")
            if default_persona:
                parts.append("【默认回复风格】\n" + default_persona)

        now = datetime.now()
        wd = WEEKDAY_CN[now.weekday()]
        parts.append(
            f"当前本地时间：{now.strftime('%Y-%m-%d')}（{wd}）{now.strftime('%H:%M')}。"
            f"当前正在与你私聊的对象是「{canonical_name}」。"
        )
        return "\n\n".join(parts)

    def _sidebar_key(self, item: dict[str, Any]) -> tuple[Any, ...]:
        return (
            bool(item.get("unread")),
            item.get("unread_count"),
            str(item.get("preview") or "").strip(),
            str(item.get("time") or "").strip(),
        )

    def _is_group_chat(self, resolved_name: str, messages: list[dict[str, Any]]) -> bool:
        if GROUP_TITLE_COUNT_RE.search(resolved_name or ""):
            return True
        for msg in messages:
            if msg.get("sender") == "OTHER" and str(msg.get("sender_name") or "").strip():
                return True
        return False

    def _rate_limit_ok(self, canonical_name: str) -> tuple[bool, str]:
        now = time.monotonic()
        max_per_min = int(self.config.get("max_replies_per_minute", 6))
        self.sent_timestamps = [t for t in self.sent_timestamps if now - t < 60.0]
        if len(self.sent_timestamps) >= max_per_min:
            return False, f"全局每分钟限流（上限 {max_per_min} 条）"
        min_gap = float(self.config.get("min_seconds_between_same_chat", 8))
        last_t = self.last_reply_at.get(canonical_name, -1e9)
        if now - last_t < min_gap:
            return False, f"同一联系人冷却中（剩余 {min_gap - (now - last_t):.1f}s）"
        return True, ""

    def _check_circuit_breaker(self) -> tuple[bool, str]:
        now = time.monotonic()
        if now < self._circuit_open_until:
            rem = int(self._circuit_open_until - now)
            return False, f"{self._circuit_reason}（熔断冷却剩余 {rem}s）"
        return True, ""

    def _record_api_failure(self, exc: DeepSeekAPIError) -> None:
        self.metrics["llm_errors"] = int(self.metrics.get("llm_errors", 0)) + 1
        self._api_failures += 1
        if exc.permanent:
            self._circuit_open_until = time.monotonic() + 900.0
            self._circuit_reason = str(exc)
            self.log.info(f"触发永久错误熔断（15 分钟）：{exc}")
            self.sys.send_macos_notification(
                f"api_perm_{exc.status_code}",
                "微信自动回复已暂停（API 异常）",
                str(exc),
            )
        elif self._api_failures >= 3:
            backoff = min(600.0, 60.0 * (2 ** min(3, self._api_failures - 3)))
            self._circuit_open_until = time.monotonic() + backoff
            self._circuit_reason = str(exc)
            self.log.info(f"连续 {self._api_failures} 次 API 失败，触发退避熔断 {int(backoff)}s。")
            self.sys.send_macos_notification(
                "api_transient_cb",
                "微信自动回复熔断降级",
                f"DeepSeek 连续失败 {self._api_failures} 次：{exc}",
            )

    def _record_api_success(self) -> None:
        self._api_failures = 0
        self._circuit_open_until = 0.0
        self._circuit_reason = ""

    def _format_log_preview(self, text: str, fp: str = "") -> str:
        if bool(self.config.get("log_message_content", False)):
            return text[:100]
        return f"<{len(text)}字 fp={fp[:8]}>"

    def _mark_processed(self, canonical_name: str, fp: str, summary: str) -> None:
        safe_summary = (
            summary[:80]
            if bool(self.config.get("log_message_content", False))
            else f"<{len(summary)}字>"
        )
        self.state.setdefault("processed", {})[canonical_name] = {
            "fingerprint": fp,
            "summary": safe_summary,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        self._state_dirty = True

    def _already_processed(self, canonical_name: str, fp: str) -> bool:
        rec = self.state.get("processed", {}).get(canonical_name)
        return isinstance(rec, dict) and rec.get("fingerprint") == fp

    def _is_ignored_sender(self, sender_id: str) -> bool:
        ignored = self.state.get("ignored_senders") or {}
        ts = ignored.get(sender_id)
        if not isinstance(ts, (int, float)):
            return False
        ttl_s = float(self.config.get("ignored_sender_ttl_hours", 168)) * 3600.0
        if time.time() - float(ts) > ttl_s:
            ignored.pop(sender_id, None)
            self._state_dirty = True
            return False
        return True

    def _remember_whitelist_sender(self, sender_id: str, canonical_name: str) -> None:
        self.state.setdefault("known_senders", {})[sender_id] = canonical_name
        self.state.setdefault("ignored_senders", {}).pop(sender_id, None)
        self._state_dirty = True

    def _remember_ignored_sender(self, sender_id: str) -> None:
        if sender_id in (self.state.get("known_senders") or {}):
            return
        self.state.setdefault("ignored_senders", {})[sender_id] = time.time()
        self._state_dirty = True

    def _schedule_sender_retry(self, sender_id: str) -> None:
        rec = self.pending_sender_retries.get(sender_id)
        attempts = int(rec["attempts"]) + 1 if rec else 1
        if attempts > 3:
            self.pending_sender_retries.pop(sender_id, None)
            return
        delay = 10.0 if attempts == 1 else (30.0 if attempts == 2 else 60.0)
        self.pending_sender_retries[sender_id] = {
            "attempts": float(attempts),
            "next_at": time.monotonic() + delay,
        }

    def _schedule_chat_retry(self, canonical_name: str, open_name: str, delay: float = 12.0) -> None:
        rec = self.pending_chat_retries.get(canonical_name)
        attempts = int(rec["attempts"]) + 1 if rec else 1
        if attempts > 3:
            self.pending_chat_retries.pop(canonical_name, None)
            return
        eff_delay = max(delay, 12.0 * attempts)
        self.pending_chat_retries[canonical_name] = {
            "open_name": open_name,
            "attempts": attempts,
            "next_at": time.monotonic() + eff_delay,
        }

    def _check_human_intervention(self, canonical_name: str, prev_me_text: str) -> None:
        """Reset consecutive AI turn counter & handoff pause when human owner replies manually."""
        if not prev_me_text:
            return
        prefix = str(self.config.get("reply_prefix") or "").strip()
        last_ai_body = self.last_sent_body.get(canonical_name, "")
        is_human_msg = False
        if prefix and not prev_me_text.strip().startswith(prefix):
            is_human_msg = True
        elif not prefix and last_ai_body and norm_name(prev_me_text) != norm_name(last_ai_body):
            is_human_msg = True

        if is_human_msg:
            if self.consecutive_ai_turns.get(canonical_name, 0) > 0:
                self.consecutive_ai_turns[canonical_name] = 0
            if canonical_name in self.handoff_paused_chats:
                self.handoff_paused_chats.discard(canonical_name)
                self.log.info(f"[{canonical_name}] 检测到本人已人工介入，恢复该联系人自动回复。")

    def _establish_visible_baseline(self) -> bool:
        """Capture baseline of currently visible unread/active chats without replying."""
        res = self._scan_sidebar()
        if not res.get("ok") and self._maybe_recover_window(res):
            res = self._scan_sidebar()
        if not res.get("ok"):
            self.log.notice("window_err", format_window_error(res))
            return False
        self.log.clear_notice("window_err")

        matched_visible: list[str] = []
        for item in res.get("recent_chats", []):
            entry = self.match_whitelist_entry(item.get("chat_name"))
            if entry is None:
                continue
            cname, _ = entry
            matched_visible.append(cname)
            if not self.reply_existing_unread:
                self.sidebar_seen[cname] = self._sidebar_key(item)

        current_chat = res.get("current_chat")
        current_entry = self.match_whitelist_entry(current_chat)
        if current_entry and not self.reply_existing_unread:
            current_target, _ = current_entry
            page = self.backend.fetch_messages_by_chat(
                chat_name=current_chat,
                limit=int(self.config.get("history_limit", 12)),
                expand_forwarded=False,
                transcribe_voice=False,
                expected_kind=self._expected_kind(),
            )
            if page.get("ok"):
                msgs = page.get("messages", [])
                batch, _ = extract_trailing_other_batch(
                    msgs, skip_non_text=bool(self.config.get("skip_non_text", True))
                )
                if batch:
                    prev_me = find_preceding_me_text(msgs, len(batch))
                    fp = message_fingerprint(batch, prev_me_text=prev_me)
                    self._mark_processed(current_target, fp, str(batch[-1].get("text") or ""))
                self.last_active_check[current_target] = time.monotonic()

        self.baseline_established = True
        self._flush_state()
        visible_str = "、".join(dict.fromkeys(matched_visible)) or "无待处理未读"
        self.log.info(
            f"基线建立完成｜当前打开会话：{current_chat or '无'}｜白名单当前未读：{visible_str}"
        )
        return True

    def prime(self) -> None:
        """Initialize watcher and baseline cleanly without replying to pre-existing messages."""
        if bool(self.config.get("hidden_watch_mode", True)):
            self.watcher.start()

        ws = self.sys.get_wechat_window_state()
        if not ws.running:
            self.log.notice("wechat_closed", "微信尚未运行，请先打开并登录微信。")
            self.metrics["mode"] = "waiting_wechat"
            self._flush_metrics(force=True)
            return

        if not ws.onscreen_main and bool(self.config.get("hidden_watch_mode", True)):
            self.in_hidden_watch = True
            self.watcher.drain_events()
            self.metrics["mode"] = "hidden_watch"
            self.log.info(
                "微信当前为隐藏/关窗状态，已进入事件驱动零红点静默守候模式"
                "（零轮询空转、按需拉起 OCR 并立刻释放内存）。"
            )
            self._flush_metrics(force=True)
            return

        self.metrics["mode"] = "visible_watch"
        self._establish_visible_baseline()
        self._flush_metrics(force=True)

    def handle_chat(
        self,
        canonical_name: str,
        display_name: str,
        *,
        force_test: bool = False,
        skip_debounce: bool = False,
    ) -> tuple[bool, bool]:
        """Process one whitelisted chat. Returns (did_reply, retryable_failure)."""
        if not force_test and is_in_quiet_hours(str(self.config.get("quiet_hours") or "")):
            self._inc_skip("quiet_hours")
            return False, False

        history_limit = int(self.config.get("history_limit", 12))
        want_voice = bool(self.config.get("transcribe_voice", True))
        skip_non_text = bool(self.config.get("skip_non_text", True))
        debounce = 0.0 if (force_test or skip_debounce) else float(self.config.get("debounce_seconds", 4))
        expected_kind = self._expected_kind()

        # Pass 1: zero-click voice=False probe BEFORE confirming whitelist & non-group (fixes P1-2)
        page = self.backend.fetch_messages_by_chat(
            chat_name=display_name,
            limit=history_limit,
            expand_forwarded=False,
            transcribe_voice=False,
            expected_kind=expected_kind,
        )
        if not page.get("ok"):
            self.log.info(
                f"[{canonical_name}] 读取消息失败（{page.get('error_code')}）：{page.get('error')}"
            )
            return False, True

        resolved_name = str(page.get("chat_name") or display_name)
        messages = page.get("messages", [])

        if not force_test and self.match_whitelist(resolved_name) != canonical_name:
            self._inc_skip("title_mismatch")
            self.log.info(
                f"[{canonical_name}] 打开后的会话标题「{resolved_name}」与白名单不一致，已安全跳过。"
            )
            return False, False

        if not bool(self.config.get("watch_groups", False)) and self._is_group_chat(resolved_name, messages):
            self._inc_skip("group_blocked")
            self.log.info(f"[{canonical_name}] 检测到疑似群聊（{resolved_name}），已安全跳过。")
            return False, False

        # Only transcribe voice AFTER verifying it is a legitimate whitelisted private chat
        if want_voice and has_untranscribed_trailing_voice(messages):
            vpage = self.backend.fetch_messages_by_chat(
                chat_name=resolved_name,
                limit=history_limit,
                expand_forwarded=False,
                transcribe_voice=True,
                expected_kind=expected_kind,
            )
            if vpage.get("ok"):
                messages = vpage.get("messages", [])

        batch, reason = extract_trailing_other_batch(messages, skip_non_text=skip_non_text)
        if not batch:
            self._inc_skip(reason or "empty")
            if force_test:
                self.log.info(f"[{canonical_name}] 无法演练：当前尾部消息状态为 {reason}。")
            return False, False

        prev_me = find_preceding_me_text(messages, len(batch))
        self._check_human_intervention(canonical_name, prev_me)

        fp = message_fingerprint(batch, prev_me_text=prev_me)
        if not force_test and self._already_processed(canonical_name, fp):
            return False, False

        # Interruptible debounce (fixes P0-4 & P0-6: checks last_is_me on EVERY round!)
        if debounce > 0:
            if self.stop_event.wait(debounce):
                return False, False
            page2 = self.backend.fetch_messages_by_chat(
                chat_name=resolved_name,
                limit=history_limit,
                expand_forwarded=False,
                transcribe_voice=want_voice,
                expected_kind=expected_kind,
            )
            if page2.get("ok"):
                messages = page2.get("messages", [])
                batch2, reason2 = extract_trailing_other_batch(messages, skip_non_text=skip_non_text)
                if not batch2:
                    self._inc_skip(reason2 or "empty")
                    if reason2 == "last_is_me":
                        self.log.info(f"[{canonical_name}] 检测到本人已抢先回复，本次自动跳过。")
                    return False, False
                prev_me2 = find_preceding_me_text(messages, len(batch2))
                fp2 = message_fingerprint(batch2, prev_me_text=prev_me2)
                if fp2 != fp:
                    if self.stop_event.wait(min(2.5, debounce)):
                        return False, False
                    page3 = self.backend.fetch_messages_by_chat(
                        chat_name=resolved_name,
                        limit=history_limit,
                        expand_forwarded=False,
                        transcribe_voice=want_voice,
                        expected_kind=expected_kind,
                    )
                    if page3.get("ok"):
                        messages = page3.get("messages", [])
                        batch3, reason3 = extract_trailing_other_batch(
                            messages, skip_non_text=skip_non_text
                        )
                        if not batch3:
                            self._inc_skip(reason3 or "empty")
                            if reason3 == "last_is_me":
                                self.log.info(f"[{canonical_name}] 防抖复核检测到本人已抢先回复，本次自动跳过。")
                            return False, False
                        prev_me2 = find_preceding_me_text(messages, len(batch3))
                        batch2 = batch3
                        fp2 = message_fingerprint(batch3, prev_me_text=prev_me2)
                batch = batch2
                prev_me = prev_me2
                fp = fp2
                if self._already_processed(canonical_name, fp):
                    return False, False

        joined_preview = " / ".join(str(m.get("text") or "").strip() for m in batch)
        reply_prefix = str(self.config.get("reply_prefix") or "")

        # Safety Valve 1: Ping-pong AI auto-reply loop breaker
        if not force_test and any(
            is_automated_reply_text(str(m.get("text") or ""), reply_prefix) for m in batch
        ):
            self._inc_skip("ai_pingpong_guard")
            self._mark_processed(canonical_name, fp, joined_preview)
            self.log.info(f"[{canonical_name}] 检测到对方消息含自动回复标记，已熔断跳过防互聊循环。")
            return False, False

        # Safety Valve 2: Explicit human handoff keyword switch
        handoff_kws = self.config.get("human_handoff_keywords") or []
        if not force_test and any(kw and kw in joined_preview for kw in handoff_kws):
            self.handoff_paused_chats.add(canonical_name)
            self._inc_skip("human_handoff")
            self._mark_processed(canonical_name, fp, joined_preview)
            self.log.info(f"[{canonical_name}] 对方触发人工接管关键词，已暂停该会话自动回复。")
            self.sys.send_macos_notification(
                f"handoff_{canonical_name}",
                "微信好友请求真人回复",
                f"「{canonical_name}」发来人工接管关键词，已暂停对其自动回复。",
                cooldown_seconds=600.0,
            )
            return False, False

        if not force_test and canonical_name in self.handoff_paused_chats:
            self._inc_skip("handoff_paused")
            return False, False

        # Safety Valve 3: Consecutive AI turn cap without human intervention
        max_turns = int(self.config.get("max_consecutive_ai_turns", 5))
        if (
            not force_test
            and max_turns > 0
            and self.consecutive_ai_turns.get(canonical_name, 0) >= max_turns
        ):
            self._inc_skip("max_ai_turns")
            self.log.notice(
                f"max_turns_{canonical_name}",
                f"[{canonical_name}] 已连续由 AI 接管 {max_turns} 轮且期间无本人介入，暂停该会话自动回复。",
            )
            return False, False

        # Safety Valve 4: Circuit breaker & rate limit BEFORE spending LLM tokens!
        if not force_test and not self.dry_run:
            cb_ok, cb_reason = self._check_circuit_breaker()
            if not cb_ok:
                self._inc_skip("circuit_open")
                self.log.notice("circuit_open", f"熔断器打开，暂缓回复：{cb_reason}")
                return False, True
            ok_rate, rate_reason = self._rate_limit_ok(canonical_name)
            if not ok_rate:
                self._inc_skip("rate_limit")
                self.log.info(f"[{canonical_name}] 触发限流跳过（未调用模型）：{rate_reason}")
                return False, True

        self.log.info(f"[{canonical_name}] 收到新消息：{self._format_log_preview(joined_preview, fp)}")

        llm_turns = build_llm_messages(
            messages, skip_non_text=skip_non_text, reply_prefix=reply_prefix
        )
        if not llm_turns:
            self._inc_skip("no_text_context")
            self._mark_processed(canonical_name, fp, joined_preview)
            return False, False

        system_prompt = self.build_system_prompt(canonical_name)
        t0 = time.monotonic()
        self.metrics["llm_calls"] = int(self.metrics.get("llm_calls", 0)) + 1
        try:
            raw_reply = self._llm_generate_fn(
                api_key=self.api_key,
                system_prompt=system_prompt,
                conversation_messages=llm_turns,
                model=str(self.config.get("model") or DEFAULT_MODEL),
                api_url=str(self.config.get("api_base_url") or DEFAULT_API_URL),
                temperature=float(self.config.get("temperature", 0.7)),
                max_reply_chars=int(self.config.get("max_reply_chars", 200)),
                ignore_env_proxy=bool(self.config.get("ignore_env_proxy", False)),
                stop_event=self.stop_event,
            )
            self._record_api_success()
        except DeepSeekAPIError as exc:
            self._record_api_failure(exc)
            self.log.info(f"[{canonical_name}] DeepSeek 生成失败：{exc}")
            return False, (not exc.permanent)
        finally:
            self.metrics["llm_total_ms"] = int(self.metrics.get("llm_total_ms", 0)) + int(
                (time.monotonic() - t0) * 1000
            )

        # Safety Valve 5: Outbound quality guard
        guard_ok, guard_reason = check_outbound_reply(
            raw_reply,
            last_sent_body=self.last_sent_body.get(canonical_name, ""),
        )
        if not guard_ok:
            self._inc_skip(f"outbound_{guard_reason}")
            self.log.info(f"[{canonical_name}] 出站守门员拦截异常回复（{guard_reason}），已放弃发送。")
            return False, False

        reply = apply_reply_prefix(raw_reply, reply_prefix)
        if not reply:
            self._inc_skip("empty_reply")
            return False, False

        if self.dry_run or force_test:
            self.metrics["dry_run_count"] = int(self.metrics.get("dry_run_count", 0)) + 1
            self.log.info(f"[{canonical_name}] [演练-未发送] 将回复：{reply}")
            if not force_test:
                self._mark_processed(canonical_name, fp, joined_preview)
            return True, False

        # Safety Valve 6: Pre-send race check if LLM took >1.5s or in visible mode (fixes P0-4)
        llm_elapsed = time.monotonic() - t0
        if llm_elapsed > 1.5 or not self.in_hidden_watch:
            recheck = self.backend.fetch_messages_by_chat(
                chat_name=resolved_name,
                limit=history_limit,
                expand_forwarded=False,
                transcribe_voice=False,
                expected_kind=expected_kind,
            )
            if recheck.get("ok"):
                r_msgs = recheck.get("messages", [])
                r_batch, r_reason = extract_trailing_other_batch(
                    r_msgs, skip_non_text=skip_non_text
                )
                if not r_batch:
                    self._inc_skip(f"presend_{r_reason or 'changed'}")
                    if r_reason == "last_is_me":
                        self.log.info(f"[{canonical_name}] 发送前复核发现本人已抢先回复，取消发送。")
                    return False, False
                r_prev = find_preceding_me_text(r_msgs, len(r_batch))
                if message_fingerprint(r_batch, prev_me_text=r_prev) != fp:
                    self._inc_skip("presend_new_incoming")
                    self.log.info(f"[{canonical_name}] 生成期间对方追加新消息，延后合并重生成。")
                    return False, True

        send_res = self.backend.reply_to_messages_by_chat(
            chat_name=resolved_name,
            reply_message=reply,
            expected_kind=expected_kind,
            check_draft=bool(self.config.get("check_composer_draft", True)),
        )
        # Mark processed whenever `sent` is True even if post-check reported an error (prevents double send)
        if send_res.get("sent"):
            now_m = time.monotonic()
            self.sent_timestamps.append(now_m)
            self.last_reply_at[canonical_name] = now_m
            self.last_sent_body[canonical_name] = raw_reply
            self.consecutive_ai_turns[canonical_name] = (
                self.consecutive_ai_turns.get(canonical_name, 0) + 1
            )
            self.metrics["sent_count"] = int(self.metrics.get("sent_count", 0)) + 1
            self._mark_processed(canonical_name, fp, joined_preview)
            self.pending_chat_retries.pop(canonical_name, None)
            self.log.clear_notice(f"max_turns_{canonical_name}")
            self.log.info(
                f"[{canonical_name}] 已自动回复：{self._format_log_preview(reply, fp)}"
            )
            return True, False

        err_code = str(send_res.get("error_code") or "")
        if err_code == "composer_has_draft":
            self._inc_skip("composer_has_draft")
            self.log.info(f"[{canonical_name}] 检测到输入框存在未发送草稿，已安全放弃避免误发草稿。")
            return False, False

        self.log.info(f"[{canonical_name}] 发送失败（{err_code}）：{send_res.get('error')}")
        return False, True

    def _scan_and_reply(
        self,
        *,
        force_unread_trigger: bool = False,
        skip_debounce: bool = False,
    ) -> ScanResult:
        """Scan sidebar unread chats + active whitelist chat; return structured ScanResult."""
        res = self._scan_sidebar()
        if not res.get("ok") and self._maybe_recover_window(res):
            res = self._scan_sidebar()
        if not res.get("ok"):
            self.log.notice("window_err", format_window_error(res))
            return ScanResult(scan_ok=False)
        self.log.clear_notice("window_err", "微信主窗口已恢复可见，继续监听白名单会话。")

        current_chat = res.get("current_chat")
        triggered: list[tuple[str, str]] = []
        active_unread_names: list[str] = []
        draft_whitelist: list[str] = []

        for item in res.get("recent_chats", []):
            raw_name = str(item.get("chat_name") or "").strip()
            entry = self.match_whitelist_entry(raw_name)
            if entry is None:
                continue
            cname, open_name = entry
            if item.get("has_draft"):
                draft_whitelist.append(cname)
                self._inc_skip("sidebar_has_draft")
                continue
            active_unread_names.append(cname)
            sig = self._sidebar_key(item)
            prev = self.sidebar_seen.get(cname)

            if prev is None:
                self.sidebar_seen[cname] = sig
                if bool(item.get("unread")) or self.reply_existing_unread or force_unread_trigger:
                    triggered.append((cname, open_name))
                continue

            if sig != prev or (force_unread_trigger and bool(item.get("unread"))):
                self.sidebar_seen[cname] = sig
                if bool(item.get("unread")) or sig[2] != prev[2] or sig[3] != prev[3]:
                    triggered.append((cname, open_name))

        unread_set = set(active_unread_names)
        if bool(self.config.get("use_unread_scan", True)):
            for stale in list(self.sidebar_seen):
                if stale not in unread_set:
                    self.sidebar_seen.pop(stale, None)

        current_entry = self.match_whitelist_entry(current_chat)
        active_wl: str | None = current_entry[0] if current_entry else None
        if current_entry and all(t[0] != current_entry[0] for t in triggered):
            current_cname, _ = current_entry
            if current_cname not in draft_whitelist:
                active_interval = float(self.config.get("active_chat_poll_seconds", 8))
                if force_unread_trigger or (
                    time.monotonic() - self.last_active_check.get(current_cname, -1e9)
                    >= active_interval
                ):
                    self.last_active_check[current_cname] = time.monotonic()
                    triggered.append((current_cname, str(current_chat)))

        # Include any due retry chats (fixes P1-2: lost red badge after transient failure)
        now_m = time.monotonic()
        for cname, rec in list(self.pending_chat_retries.items()):
            if now_m >= float(rec["next_at"]) and all(t[0] != cname for t in triggered):
                triggered.append((cname, str(rec["open_name"])))

        replied: list[str] = []
        for cname, open_name in triggered:
            if not self.running:
                break
            did_reply, retryable = self.handle_chat(
                cname, open_name, skip_debounce=skip_debounce
            )
            if did_reply:
                replied.append(cname)
            elif retryable:
                self._schedule_chat_retry(cname, open_name)

        return ScanResult(
            scan_ok=True,
            replied=list(dict.fromkeys(replied)),
            unread_whitelist=list(dict.fromkeys(active_unread_names)),
            active_whitelist=active_wl,
            draft_whitelist=list(dict.fromkeys(draft_whitelist)),
            current_chat=current_chat,
        )

    def _requeue_concurrent_events(
        self,
        *,
        processed_sids: set[str],
        wake_finished_at: float,
    ) -> None:
        """Preserve events arriving during wake/LLM cycle instead of wiping the queue (fixes P0-2)."""
        for sid, _req_id, ts in self.watcher.drain_events():
            if is_ignored_system_sender(sid, watch_groups=bool(self.config.get("watch_groups", False))):
                continue
            if self._is_ignored_sender(sid):
                continue
            # Only drop duplicate notifications for the exact senders already processed before finish
            if sid in processed_sids and ts <= wake_finished_at:
                continue
            rec = self.pending_hidden_senders.get(sid)
            if rec is None:
                self.pending_hidden_senders[sid] = {"first": ts, "last": ts}
            else:
                rec["last"] = ts

    def _handle_hidden_wake(
        self,
        ready_senders: list[str],
        *,
        should_rehide: bool,
    ) -> None:
        self.metrics["wakes"] = int(self.metrics.get("wakes", 0)) + 1
        known_map = self.state.get("known_senders") or {}
        whitelist_set = set(self.whitelist_names())
        known_targets: list[str] = []
        known_sids: set[str] = set()
        unknown_senders: list[str] = []

        for sid in ready_senders:
            mapped = known_map.get(sid)
            if mapped and mapped in whitelist_set:
                known_targets.append(mapped)
                known_sids.add(sid)
            else:
                unknown_senders.append(sid)

        known_targets = list(dict.fromkeys(known_targets))
        label = (
            "、".join(known_targets)
            if known_targets and not unknown_senders
            else f"{len(ready_senders)} 位新私聊"
        )
        self.log.info(f"收到系统新消息事件（{label}），正在后台底层静默处理...")

        if not self.sys.reopen_wechat_window_softly(stop_event=self.stop_event):
            self.log.info("后台底层恢复微信窗口未成功（保持不弹窗打扰），稍后自动重试。")
            for sid in ready_senders:
                self._schedule_sender_retry(sid)
            return

        processed_sids: set[str] = set()
        try:
            if known_targets and not unknown_senders:
                for cname in known_targets:
                    if not self.running:
                        break
                    did_reply, retryable = self.handle_chat(
                        cname,
                        self.preferred_open_name(cname),
                        skip_debounce=True,
                    )
                    for sid in known_sids:
                        if known_map.get(sid) == cname:
                            if retryable and not did_reply:
                                self._schedule_sender_retry(sid)
                            else:
                                processed_sids.add(sid)
                                self.pending_sender_retries.pop(sid, None)
            else:
                scan = self._scan_and_reply(force_unread_trigger=True, skip_debounce=True)
                if not scan.scan_ok:
                    # NEVER learn or ignore when scan failed! (fixes P0-1 Path D)
                    for sid in ready_senders:
                        self._schedule_sender_retry(sid)
                else:
                    processed_sids.update(ready_senders)
                    for sid in ready_senders:
                        self.pending_sender_retries.pop(sid, None)

                    known_target_set = set(known_targets)
                    # Candidates attributable ONLY to unknown_senders (exclude already-known targets!)
                    unexplained_wl = list(
                        dict.fromkeys(
                            c
                            for c in (scan.replied + scan.unread_whitelist)
                            if c not in known_target_set
                        )
                    )
                    # Strict anti-misbinding learning rule (fixes P0-1 Paths A/B/C)
                    if (
                        not known_targets
                        and len(unknown_senders) == 1
                        and len(unexplained_wl) == 1
                        and (unexplained_wl[0] in scan.replied)
                    ):
                        sid = unknown_senders[0]
                        cname = unexplained_wl[0]
                        self._remember_whitelist_sender(sid, cname)
                        self.log.info(f"已自动记住「{cname}」的消息标识，下次收到将免扫描直达回复。")
                    elif (
                        not known_targets
                        and not scan.replied
                        and not scan.unread_whitelist
                        and not scan.draft_whitelist
                        and scan.active_whitelist is None
                    ):
                        ttl_h = int(self.config.get("ignored_sender_ttl_hours", 168))
                        for sid in unknown_senders:
                            self._remember_ignored_sender(sid)
                        self.log.info(
                            f"确认非白名单联系人消息，已静默忽略该发送者（{ttl_h} 小时内不再唤醒微信）。"
                        )
        finally:
            wake_finished_at = time.time()
            # Re-hide ONLY if WeChat was explicitly hidden/closed before wake AND is not frontmost now
            if should_rehide:
                self.sys.hide_wechat_if_inactive()
            # Immediately shut down OCR worker to return 100% of Vision/ANE/IOSurface RAM to macOS!
            self.backend.close()
            self._requeue_concurrent_events(
                processed_sids=processed_sids,
                wake_finished_at=wake_finished_at,
            )
            self._flush_state()
            if should_rehide:
                self.log.info("处理完成，已重新隐藏微信并释放 OCR 内存，回到零耗电静默守候模式。")

    def _collect_watcher_events(self) -> list[str]:
        """Drain watcher queue into pending_hidden_senders and return any ready sender IDs."""
        watch_groups = bool(self.config.get("watch_groups", False))
        for sender_id, _req_id, ts in self.watcher.drain_events():
            if is_ignored_system_sender(sender_id, watch_groups=watch_groups):
                continue
            if self._is_ignored_sender(sender_id):
                continue
            rec = self.pending_hidden_senders.get(sender_id)
            if rec is None:
                self.pending_hidden_senders[sender_id] = {"first": ts, "last": ts}
            else:
                rec["last"] = ts

        now = time.time()
        debounce = float(self.config.get("debounce_seconds", 4))
        max_wait = debounce + 3.5
        ready: list[str] = []
        for sid, rec in list(self.pending_hidden_senders.items()):
            if (now - rec["last"] >= debounce) or (now - rec["first"] >= max_wait):
                ready.append(sid)
                self.pending_hidden_senders.pop(sid, None)

        # Merge due retries
        now_m = time.monotonic()
        for sid, rrec in list(self.pending_sender_retries.items()):
            if now_m >= float(rrec["next_at"]) and sid not in ready:
                ready.append(sid)
        return ready

    def _compute_hidden_wait(self, *, locked: bool, on_battery: bool) -> float:
        now = time.time()
        debounce = float(self.config.get("debounce_seconds", 4))
        max_wait = debounce + 3.5
        next_due: float | None = None

        for rec in self.pending_hidden_senders.values():
            due = min(rec["last"] + debounce, rec["first"] + max_wait)
            rem = max(0.05, due - now)
            next_due = rem if next_due is None else min(next_due, rem)

        now_m = time.monotonic()
        for rrec in self.pending_sender_retries.values():
            rem = max(0.05, float(rrec["next_at"]) - now_m)
            next_due = rem if next_due is None else min(next_due, rem)

        if next_due is not None:
            return next_due

        base_hb = float(self.config.get("hidden_heartbeat_seconds", 30))
        if locked or on_battery:
            base_hb = min(120.0, base_hb * 2.0)
        return base_hb

    def _visible_pixel_changed(self, wx_pid: int | None) -> bool:
        """Zero-OCR low-res pixel gate for visible-window polling."""
        if not bool(self.config.get("enable_pixel_gate", True)):
            return True
        fp_res = self.backend.window_fingerprint(wx_pid)
        if not fp_res.get("ok"):
            self._last_pixel_fp = None
            return True
        cur_fp = (str(fp_res.get("sidebar_fp") or ""), str(fp_res.get("chat_fp") or ""))
        if self._last_pixel_fp == cur_fp:
            self._pixel_unchanged_streak += 1
            self.metrics["ocr_skipped_pixel_gate"] = (
                int(self.metrics.get("ocr_skipped_pixel_gate", 0)) + 1
            )
            return False
        self._last_pixel_fp = cur_fp
        self._pixel_unchanged_streak = 0
        return True

    def tick(self) -> float:
        """Execute one event-driven step and return recommended next sleep duration."""
        self.reload_config(force=False)

        if self.pause_file.exists():
            self.metrics["mode"] = "paused"
            self.log.notice("paused", "检测到暂停开关（.paused），已挂起自动回复；移除后立即恢复。")
            self.backend.reap_if_idle(5.0)
            self._flush_metrics()
            return 10.0
        self.log.clear_notice("paused", "暂停开关已解除，恢复自动回复监听。")

        ws = self.sys.get_wechat_window_state()
        if not ws.running:
            self._wx_absent_streak += 1
            self.metrics["mode"] = "waiting_wechat"
            self.log.notice("wechat_closed", "微信已退出运行，等待重新打开微信...")
            self.backend.close()
            self._flush_metrics()
            # Exponential backoff: 5 -> 15 -> 30 -> 60s
            return min(60.0, 5.0 * (2 ** min(4, self._wx_absent_streak - 1)))

        self._wx_absent_streak = 0
        self.log.clear_notice("wechat_closed", "检测到微信已重新启动。")

        locked = self.sys.is_screen_locked()
        on_battery = self.sys.is_on_battery()

        # Hidden / closed / other-space event-driven watch mode
        if bool(self.config.get("hidden_watch_mode", True)) and not ws.onscreen_main:
            self.watcher.start()
            if not self.in_hidden_watch:
                self.in_hidden_watch = True
                self.pending_hidden_senders.clear()
                self._last_pixel_fp = None
                self.watcher.drain_events()
                self.log.clear_notice("window_err")
                self.backend.close()
                self.log.info(
                    "微信窗口已隐藏/关闭，进入事件驱动静默守候模式"
                    "（已释放 OCR 内存，零轮询空转；来新私聊实时唤醒回复）。"
                )
                self.metrics["mode"] = "hidden_watch"
                self._flush_metrics()
                return self._compute_hidden_wait(locked=locked, on_battery=on_battery)

            self.metrics["mode"] = "hidden_watch"
            ready = self._collect_watcher_events()
            if ready:
                self._handle_hidden_wake(
                    ready,
                    should_rehide=ws.explicitly_hidden_or_closed,
                )
            else:
                self.backend.reap_if_idle(float(self.config.get("worker_idle_seconds", 30)))

            self._flush_state()
            self._flush_metrics()
            return self._compute_hidden_wait(locked=locked, on_battery=on_battery)

        # Visible main window mode
        if self.in_hidden_watch:
            self.in_hidden_watch = False
            self.pending_hidden_senders.clear()
            self._last_pixel_fp = None
            self.log.info("检测到微信主窗口已打开，切回可见低功耗监听模式。")

        self.metrics["mode"] = "visible_watch"

        # Guarantee initial baseline before any visible-mode reply (fixes P0-3!)
        if not self.baseline_established and not self.reply_existing_unread:
            self.watcher.drain_events()
            self._establish_visible_baseline()
            self._flush_metrics()
            return float(self.config.get("poll_seconds", 6))

        # Reuse usernoted events even while visible (no longer discarded!)
        visible_events = [
            ev
            for ev in self.watcher.drain_events()
            if not is_ignored_system_sender(
                ev[0], watch_groups=bool(self.config.get("watch_groups", False))
            )
            and not self._is_ignored_sender(ev[0])
        ]
        has_due_retry = any(
            time.monotonic() >= float(r["next_at"]) for r in self.pending_chat_retries.values()
        )

        # Zero-OCR fast skip when nothing changed visually and no event/retry arrived
        if visible_events or has_due_retry or self._visible_pixel_changed(ws.pid):
            self._scan_and_reply(force_unread_trigger=bool(visible_events))
            # Refresh fingerprint baseline right after scan/reply
            if bool(self.config.get("enable_pixel_gate", True)):
                fp_after = self.backend.window_fingerprint(ws.pid)
                if fp_after.get("ok"):
                    self._last_pixel_fp = (
                        str(fp_after.get("sidebar_fp") or ""),
                        str(fp_after.get("chat_fp") or ""),
                    )
        else:
            self.backend.reap_if_idle(float(self.config.get("worker_idle_seconds", 30)))

        self._flush_state()
        self._flush_metrics()

        base_poll = float(self.config.get("poll_seconds", 6))
        # Adaptive energy-saving backoff when window is static, frontmost (user typing), locked, or on battery
        if ws.frontmost:
            base_poll = max(base_poll * 1.5, 10.0)
        if self._pixel_unchanged_streak >= 3:
            base_poll = min(30.0, base_poll * 2.0)
        if locked or on_battery:
            base_poll = min(45.0, base_poll * 2.0)
        return base_poll

    def run_forever(self) -> None:
        mode_label = "演练模式（只生成草稿，绝不发送）" if self.dry_run else "正式自动回复模式"
        prefix = str(self.config.get("reply_prefix") or "")
        self.log.info("=" * 56)
        self.log.info(f"Mac 微信白名单自动回复已启动｜{mode_label}")
        self.log.info(
            f"白名单（仅私聊）：{', '.join(self.whitelist_names())}｜模型：{self.config.get('model')}"
        )
        if prefix:
            self.log.info(f"固定回复前缀：{prefix}")
        stop_hint = "后台常驻中（使用「停止自动回复.command」退出）。" if self.background else "按 Ctrl+C 停止。"
        self.log.info(f"事件驱动零空转 + 按需释放 OCR 内存；{stop_hint}")
        self.log.info("=" * 56)

        try:
            try:
                self.prime()
            except Exception as exc:
                self.log.info(f"初始化基线异常（将在主循环自动恢复）：{exc}")

            next_wait = (
                float(self.config.get("hidden_heartbeat_seconds", 30))
                if self.in_hidden_watch
                else float(self.config.get("poll_seconds", 6))
            )

            while self.running:
                wall_before = time.time()
                mono_before = time.monotonic()
                # True event-driven sleep: zero 0.4s busy loop, <1ms signal/event wake!
                self.wake_event.wait(timeout=max(0.1, next_wait))
                self.wake_event.clear()
                if not self.running:
                    break

                # macOS sleep/wake watchdog: restart log stream after lid-close/sleep
                wall_delta = time.time() - wall_before
                mono_delta = time.monotonic() - mono_before
                if (wall_delta - mono_delta) > SLEEP_WAKE_JUMP_SECONDS and self.watcher.is_alive():
                    self.log.info("检测到 macOS 休眠唤醒，正在重建系统通知事件流以防僵死...")
                    self.watcher.restart()

                try:
                    next_wait = self.tick()
                except Exception as exc:
                    self.log.info(f"轮询异常（稍后自动重试）：{exc}")
                    next_wait = 5.0
        finally:
            self.watcher.stop()
            self.backend.close()
            close_connections()
            self._flush_state(force=True)
            self.metrics["mode"] = "stopped"
            self._flush_metrics(force=True)
            self.log.info("自动回复已停止。")
            self.log.close()
