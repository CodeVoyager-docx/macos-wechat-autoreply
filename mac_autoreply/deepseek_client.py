#!/usr/bin/env python3
"""Lightweight, resilient DeepSeek (OpenAI-compatible) HTTP client.

Optimizations & reliability hardening:
- Cached singleton SSLContext preferring macOS system `/etc/ssl/cert.pem` (avoids
  importing `certifi` +2.3 MB RSS and reparsing CA bundle on every request).
- Persistent Keep-Alive `http.client` connection pooling (zero third-party HTTP
  framework overhead, avoids repeated TCP+TLS handshakes).
- Optional proxy awareness (`ignore_env_proxy` avoids stale daemon proxy failures).
- Strict URL scheme validation, 1 MB response cap, `max_tokens` cap, full error
  wrapping, interruptible exponential backoff on 429/5xx/transient disconnects,
  and permanent-failure tagging (401/402/403) for circuit breaking.
- Keychain-first API key lookup (`mac-wechat-autoreply`), with env and `.secrets`
  file fallback.
"""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlparse
import urllib.error
import urllib.request

DEFAULT_API_URL = "https://api.deepseek.com/chat/completions"
DEFAULT_MODEL = "deepseek-flash"
KEYCHAIN_SERVICE = "mac-wechat-autoreply"
KEYCHAIN_ACCOUNT = "deepseek"

_SYSTEM_CA_FILE = "/etc/ssl/cert.pem"
_MAX_RESPONSE_BYTES = 1024 * 1024
_CONN_MAX_IDLE_SECONDS = 50.0
_PERMANENT_STATUS_CODES = frozenset({401, 402, 403, 404})
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

_PREFIX_RE = re.compile(r"^(?:回复|我|ME|AI|助手)\s*[:：]\s*", re.IGNORECASE)
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_SSL_LOCK = threading.Lock()
_CACHED_SSL_CTX: ssl.SSLContext | None = None

_POOL_LOCK = threading.Lock()
_POOL_KEY: tuple[str, str, int] | None = None
_POOL_CONN: http.client.HTTPConnection | None = None
_POOL_LAST_USED: float = 0.0


class DeepSeekAPIError(RuntimeError):
    """User-facing error that never leaks credentials or private messages."""

    def __init__(
        self,
        message: str,
        *,
        permanent: bool = False,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.permanent = permanent
        self.status_code = status_code


def _ssl_context() -> ssl.SSLContext:
    global _CACHED_SSL_CTX
    if _CACHED_SSL_CTX is not None:
        return _CACHED_SSL_CTX
    with _SSL_LOCK:
        if _CACHED_SSL_CTX is not None:
            return _CACHED_SSL_CTX
        if os.path.isfile(_SYSTEM_CA_FILE):
            ctx = ssl.create_default_context(cafile=_SYSTEM_CA_FILE)
        else:
            try:
                import certifi  # lazy fallback only when system CA is absent

                ctx = ssl.create_default_context(cafile=certifi.where())
            except ImportError:
                ctx = ssl.create_default_context()
        _CACHED_SSL_CTX = ctx
        return ctx


def _read_keychain_key() -> str:
    try:
        res = subprocess.run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                KEYCHAIN_ACCOUNT,
                "-w",
            ],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        pass
    return ""


def load_api_key(base_dir: Path) -> str:
    """Resolve API key: env var -> macOS Keychain -> `.secrets/deepseek.key`."""
    env_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if env_key:
        return env_key
    kc_key = _read_keychain_key()
    if kc_key:
        return kc_key
    key_file = base_dir / ".secrets" / "deepseek.key"
    if key_file.exists():
        try:
            key = key_file.read_text(encoding="utf-8").strip()
            if key:
                return key
        except OSError:
            pass
    raise DeepSeekAPIError(
        f"未找到 DeepSeek API Key，请设置 DEEPSEEK_API_KEY、存入钥匙串({KEYCHAIN_SERVICE})或写入 {key_file}",
        permanent=True,
    )


def _clean_reply(text: str, max_chars: int) -> str:
    cleaned = _CONTROL_CHARS_RE.sub("", text or "").strip()
    # Strip a single pair of outer quotes if the model wrapped the whole message
    if len(cleaned) >= 2 and (
        (cleaned[0] == '"' and cleaned[-1] == '"')
        or (cleaned[0] == "“" and cleaned[-1] == "”")
        or (cleaned[0] == "'" and cleaned[-1] == "'")
    ):
        cleaned = cleaned[1:-1].strip()
    cleaned = _PREFIX_RE.sub("", cleaned, count=1).strip()
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", cleaned)
    if max_chars > 0 and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].strip()
    return cleaned


def _validate_api_url(api_url: str) -> tuple[str, str, int, str, str]:
    parsed = urlparse((api_url or "").strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise DeepSeekAPIError("DeepSeek 接口地址无效（仅允许 http/https URL）", permanent=True)
    host = parsed.hostname
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return scheme, host, port, path, host.lower()


def _has_proxy_env(scheme: str) -> bool:
    keys = (
        ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
        if scheme == "https"
        else ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    )
    return any(bool(os.environ.get(k, "").strip()) for k in keys)


def close_connections() -> None:
    global _POOL_CONN, _POOL_KEY
    with _POOL_LOCK:
        if _POOL_CONN is not None:
            try:
                _POOL_CONN.close()
            except Exception:
                pass
            _POOL_CONN = None
            _POOL_KEY = None


def _post_json_keepalive(
    *,
    scheme: str,
    host: str,
    port: int,
    path: str,
    headers: dict[str, str],
    body: bytes,
    timeout: float,
) -> tuple[int, bytes]:
    """Send POST over a cached Keep-Alive connection, reconnecting once on stale socket."""
    global _POOL_CONN, _POOL_KEY, _POOL_LAST_USED
    key = (scheme, host, port)

    with _POOL_LOCK:
        now = time.monotonic()
        reused = False
        if (
            _POOL_CONN is not None
            and _POOL_KEY == key
            and (now - _POOL_LAST_USED) < _CONN_MAX_IDLE_SECONDS
        ):
            conn = _POOL_CONN
            conn.timeout = timeout
            reused = True
        else:
            if _POOL_CONN is not None:
                try:
                    _POOL_CONN.close()
                except Exception:
                    pass
            conn = (
                http.client.HTTPSConnection(host, port, timeout=timeout, context=_ssl_context())
                if scheme == "https"
                else http.client.HTTPConnection(host, port, timeout=timeout)
            )
            _POOL_CONN = conn
            _POOL_KEY = key

        try:
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            raw = resp.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES:
                conn.close()
                _POOL_CONN = None
                raise DeepSeekAPIError("DeepSeek 返回体积过大")
            if resp.will_close:
                conn.close()
                _POOL_CONN = None
            else:
                _POOL_LAST_USED = time.monotonic()
            return status, raw
        except (http.client.HTTPException, OSError, ssl.SSLError):
            try:
                conn.close()
            except Exception:
                pass
            _POOL_CONN = None
            _POOL_KEY = None
            if not reused:
                raise
            # Stale keep-alive socket: transparently reconnect once
            conn2 = (
                http.client.HTTPSConnection(host, port, timeout=timeout, context=_ssl_context())
                if scheme == "https"
                else http.client.HTTPConnection(host, port, timeout=timeout)
            )
            _POOL_CONN = conn2
            _POOL_KEY = key
            try:
                conn2.request("POST", path, body=body, headers=headers)
                resp2 = conn2.getresponse()
                status2 = resp2.status
                raw2 = resp2.read(_MAX_RESPONSE_BYTES + 1)
                if len(raw2) > _MAX_RESPONSE_BYTES:
                    conn2.close()
                    _POOL_CONN = None
                    raise DeepSeekAPIError("DeepSeek 返回体积过大")
                if resp2.will_close:
                    conn2.close()
                    _POOL_CONN = None
                else:
                    _POOL_LAST_USED = time.monotonic()
                return status2, raw2
            except Exception:
                try:
                    conn2.close()
                except Exception:
                    pass
                _POOL_CONN = None
                _POOL_KEY = None
                raise


def _post_json_via_urllib(
    *,
    api_url: str,
    headers: dict[str, str],
    body: bytes,
    timeout: float,
) -> tuple[int, bytes]:
    req = urllib.request.Request(api_url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
            raw = resp.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES:
                raise DeepSeekAPIError("DeepSeek 返回体积过大")
            return int(resp.status), raw
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read(4096)
        except Exception:
            err_body = b""
        return int(exc.code), err_body


def _status_error(status: int, model: str) -> DeepSeekAPIError:
    hints = {
        401: "API Key 无效或已过期",
        402: "DeepSeek 账户余额不足",
        403: "无权限访问该模型",
        404: f"模型 {model!r} 不存在或接口地址错误",
        429: "请求过于频繁，请稍后重试",
    }
    return DeepSeekAPIError(
        f"DeepSeek HTTP {status}：{hints.get(status, '服务异常')}",
        permanent=status in _PERMANENT_STATUS_CODES,
        status_code=status,
    )


def generate_reply(
    *,
    api_key: str,
    system_prompt: str,
    conversation_messages: list[dict[str, str]],
    model: str = DEFAULT_MODEL,
    api_url: str = DEFAULT_API_URL,
    temperature: float = 0.7,
    max_reply_chars: int = 200,
    timeout: int = 35,
    max_retries: int = 2,
    ignore_env_proxy: bool = False,
    stop_event: threading.Event | None = None,
) -> str:
    """Generate a single concise reply from recent conversation turns."""
    if not (api_key or "").strip():
        raise DeepSeekAPIError("DeepSeek API Key 为空。", permanent=True)

    scheme, host, port, path, host_lower = _validate_api_url(api_url)
    eff_model = (model or "").strip() or DEFAULT_MODEL

    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    messages.extend(conversation_messages)

    max_tokens = max(128, min(1024, int(max_reply_chars * 2.5))) if max_reply_chars > 0 else 512
    payload: dict[str, Any] = {
        "model": eff_model,
        "stream": False,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    if host_lower == "api.deepseek.com" or host_lower.endswith(".deepseek.com"):
        payload["thinking"] = {"type": "disabled"}

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key.strip()}",
        "Content-Type": "application/json",
        "User-Agent": "WeChatMacAutoReply/2.0",
        "Connection": "keep-alive",
    }

    use_proxy = (not ignore_env_proxy) and _has_proxy_env(scheme)
    last_exc: DeepSeekAPIError | None = None
    attempts = max(1, int(max_retries) + 1)

    for attempt in range(attempts):
        if stop_event is not None and stop_event.is_set():
            raise DeepSeekAPIError("已收到停止信号，取消 DeepSeek 请求")
        try:
            if use_proxy:
                status, raw = _post_json_via_urllib(
                    api_url=api_url, headers=headers, body=body, timeout=float(timeout)
                )
            else:
                status, raw = _post_json_keepalive(
                    scheme=scheme,
                    host=host,
                    port=port,
                    path=path,
                    headers=headers,
                    body=body,
                    timeout=float(timeout),
                )
        except DeepSeekAPIError:
            raise
        except TimeoutError as exc:
            last_exc = DeepSeekAPIError("DeepSeek 接口响应超时")
            if attempt + 1 < attempts:
                _sleep_retry(attempt, stop_event)
                continue
            raise last_exc from exc
        except (urllib.error.URLError, http.client.HTTPException, ssl.SSLError, OSError) as exc:
            reason = getattr(exc, "reason", None) or str(exc) or exc.__class__.__name__
            last_exc = DeepSeekAPIError(f"无法连接 DeepSeek 接口：{reason}")
            if attempt + 1 < attempts:
                _sleep_retry(attempt, stop_event)
                continue
            raise last_exc from exc

        if status >= 400:
            err = _status_error(status, eff_model)
            if status in _RETRYABLE_STATUS_CODES and attempt + 1 < attempts:
                last_exc = err
                _sleep_retry(attempt, stop_event)
                continue
            raise err

        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise DeepSeekAPIError("DeepSeek 返回的数据无法解析") from exc

        choices = data.get("choices") if isinstance(data, dict) else None
        choice = choices[0] if isinstance(choices, list) and choices else None
        if not isinstance(choice, dict):
            raise DeepSeekAPIError("DeepSeek 未返回有效回复候选")
        content = (choice.get("message") or {}).get("content")
        if not isinstance(content, str):
            raise DeepSeekAPIError("DeepSeek 返回空正文")
        cleaned = _clean_reply(content, max_reply_chars)
        if not cleaned:
            raise DeepSeekAPIError("DeepSeek 返回空正文")
        return cleaned

    raise last_exc or DeepSeekAPIError("DeepSeek 调用失败")


def _sleep_retry(attempt: int, stop_event: threading.Event | None) -> None:
    delay = 1.0 if attempt == 0 else 2.5
    if stop_event is not None:
        stop_event.wait(delay)
    else:
        time.sleep(delay)


def health_check(
    api_key: str,
    model: str = DEFAULT_MODEL,
    api_url: str = DEFAULT_API_URL,
    ignore_env_proxy: bool = False,
) -> tuple[bool, str]:
    """Quick connectivity test with minimal tokens."""
    try:
        reply = generate_reply(
            api_key=api_key,
            system_prompt="你只回复两个字：正常",
            conversation_messages=[{"role": "user", "content": "测试"}],
            model=model,
            api_url=api_url,
            temperature=0.0,
            max_reply_chars=20,
            timeout=20,
            max_retries=1,
            ignore_env_proxy=ignore_env_proxy,
        )
        return True, reply
    except DeepSeekAPIError as exc:
        return False, str(exc)
