#!/usr/bin/env python3
"""On-demand short-lived WeChat OCR/input worker & client.

Architectural rationale:
- Importing `wechat_mcp.mcp_server` loads FastMCP/uvicorn/starlette/pydantic and
  all 28 tools (~793 modules, +59 MB), and running Apple Vision OCR leaves
  70-150 MB of ANE/CoreML/IOSurface allocations permanently resident in the
  process.
- By isolating the 3 required low-level `wechat_mcp` operations inside a
  short-lived worker subprocess (bypassing `mcp_server` entirely) and shutting
  it down when hidden/idle, the OS reclaims 100% of Vision/ANE/PyObjC memory
  immediately, keeping the daemon around ~10-15 MB physical footprint.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time
from typing import Any

HERE = Path(__file__).resolve().parent


def _silence_wechat_mcp_logging() -> None:
    """Prevent `wechat_mcp.logging_config.setup_logging()` from creating log files."""
    for name in ("wechat_mcp", "mcp"):
        lg = logging.getLogger(name)
        lg.propagate = False
        lg.setLevel(logging.CRITICAL)
        if not lg.handlers:
            lg.addHandler(logging.NullHandler())


def _error_payload(code: str, message: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": False, "error_code": code, "error": message}
    payload.update(extra)
    return payload


def _worker_main() -> int:
    """JSON-Lines worker loop running inside the short-lived subprocess."""
    _silence_wechat_mcp_logging()

    from wechat_mcp.chat_title_utils import matches_emoji_ocr_chat_title
    from wechat_mcp.fetch_messages_by_chat_utils import (
        fetch_messages_page,
        invalidate_pagination_cache,
    )
    from wechat_mcp.reply_to_messages_by_chat_utils import (
        FileSendError,
        ensure_composer_ready_for_files,
        send_messages,
    )
    from wechat_mcp.wechat_accessibility import (
        activate_wechat,
        can_reuse_open_chat,
        format_non_chat_folder_error,
        get_current_chat_name,
        inspect_recent_chats,
        is_sidebar_aggregator_name,
        open_chat_for_contact,
    )
    from wechat_mcp.wechat_errors import find_wechat_operation_error
    from wechat_mcp.wechat_vision import capture_window, find_main_wechat_window

    def _exception_payload(exc: BaseException, **default_extra: Any) -> dict[str, Any]:
        op_err = find_wechat_operation_error(exc)
        if op_err is not None:
            merged = {**default_extra, **op_err.to_error_fields()}
            return _error_payload(op_err.error_code, op_err.message, **merged)
        return _error_payload("unexpected_error", str(exc), **default_extra)

    def _resolve_or_open(
        target_name: str,
        *,
        expected_kind: str | None = None,
    ) -> tuple[str | None, dict[str, Any] | None]:
        cleaned = (target_name or "").strip()
        if not cleaned:
            return None, _error_payload(
                "invalid_argument",
                "chat_name must be a non-empty string",
                chat_name=target_name,
            )
        if is_sidebar_aggregator_name(cleaned):
            err_code, err_msg = format_non_chat_folder_error(cleaned)
            return None, _error_payload(err_code, err_msg, chat_name=cleaned)

        same_chat, current_chat = can_reuse_open_chat(
            cleaned, get_current_fn=get_current_chat_name
        )
        if same_chat and current_chat is not None:
            if (
                current_chat.casefold() != cleaned.casefold()
                and matches_emoji_ocr_chat_title(current_chat, cleaned)
            ):
                return cleaned, None
            return current_chat, None

        open_result = open_chat_for_contact(
            cleaned,
            expected_kind=expected_kind,  # type: ignore[arg-type]
        )
        if isinstance(open_result, dict) and open_result.get("error"):
            err_code = str(open_result.get("error_code") or "chat_not_found")
            err_msg = str(open_result.get("error"))
            return None, _error_payload(err_code, err_msg, chat_name=cleaned)
        if isinstance(open_result, dict) and open_result.get("chat_name"):
            return str(open_result["chat_name"]), None
        if isinstance(open_result, str) and open_result.strip():
            return open_result.strip(), None
        return get_current_chat_name() or cleaned, None

    def _dispatch(req: dict[str, Any]) -> dict[str, Any]:
        action = str(req.get("action") or "")
        params = req.get("params") or {}
        if action == "ping":
            return {"ok": True, "pid": os.getpid()}

        if action == "window_fingerprint":
            try:
                pid = int(params.get("pid") or 0) or activate_wechat()
                win = find_main_wechat_window(pid)
                snap = capture_window(win)
                img = snap.image_1x.convert("L").resize((128, 96))
                # Quantize minor sub-pixel noise (4-level shift) to avoid false diffs
                quant = bytes(p >> 2 for p in img.tobytes())
                # Split into sidebar (~35% width -> 45 cols) and chat pane (remaining cols)
                sidebar_bytes = bytearray()
                chat_bytes = bytearray()
                for row in range(96):
                    off = row * 128
                    sidebar_bytes.extend(quant[off : off + 45])
                    chat_bytes.extend(quant[off + 45 : off + 128])
                return {
                    "ok": True,
                    "sidebar_fp": hashlib.sha256(sidebar_bytes).hexdigest()[:24],
                    "chat_fp": hashlib.sha256(chat_bytes).hexdigest()[:24],
                    "size": [int(snap.bounds.width), int(snap.bounds.height)],
                }
            except Exception as exc:
                return _exception_payload(exc)

        if action == "list_recent_chats":
            try:
                limit = params.get("limit")
                unread_only = bool(params.get("unread_only", False))
                if limit is not None:
                    limit = max(1, min(100, int(limit)))
                info = inspect_recent_chats(limit=limit, unread_only=unread_only)
                return {"ok": True, **info}
            except Exception as exc:
                return _exception_payload(exc)

        if action == "fetch_messages_by_chat":
            chat_name = params.get("chat_name")
            try:
                limit = max(1, min(200, int(params.get("limit", 12))))
                offset = max(0, int(params.get("offset", 0)))
                expand_forwarded = bool(params.get("expand_forwarded", False))
                transcribe_voice = bool(params.get("transcribe_voice", True))
                expected_kind = params.get("expected_kind")

                if chat_name is None:
                    resolved_chat = get_current_chat_name()
                    if resolved_chat is None:
                        return _error_payload("no_active_chat", "No chat is currently open")
                    if is_sidebar_aggregator_name(resolved_chat):
                        ec, em = format_non_chat_folder_error(resolved_chat)
                        return _error_payload(ec, em, chat_name=resolved_chat)
                else:
                    resolved_chat, err = _resolve_or_open(
                        str(chat_name), expected_kind=expected_kind
                    )
                    if err is not None or resolved_chat is None:
                        return err or _error_payload(
                            "chat_not_found", f"Could not open chat {chat_name!r}", chat_name=chat_name
                        )

                page = fetch_messages_page(
                    limit=limit,
                    offset=offset,
                    expand_forwarded=expand_forwarded,
                    transcribe_voice=transcribe_voice,
                )
                return {"ok": True, "chat_name": resolved_chat, **page}
            except Exception as exc:
                return _exception_payload(exc, chat_name=chat_name)

        if action == "reply_to_messages_by_chat":
            chat_name = str(params.get("chat_name") or "")
            raw_reply = params.get("reply_message")
            expected_kind = params.get("expected_kind")
            check_draft = bool(params.get("check_draft", True))
            bubbles = (
                [str(x) for x in raw_reply if str(x).strip()]
                if isinstance(raw_reply, list)
                else ([str(raw_reply)] if str(raw_reply or "").strip() else [])
            )
            if not bubbles:
                return _error_payload("invalid_argument", "reply_message is empty", chat_name=chat_name)

            sent_messages: list[str] = []
            effective_chat = chat_name
            try:
                resolved_chat, err = _resolve_or_open(chat_name, expected_kind=expected_kind)
                if err is not None or resolved_chat is None:
                    return err or _error_payload(
                        "chat_not_found", f"Could not open chat {chat_name!r}", chat_name=chat_name
                    )
                effective_chat = resolved_chat
                if check_draft:
                    ensure_composer_ready_for_files(preserve_quote_chip_for_quote_reply=False)
                sent_messages = send_messages(bubbles)
                if sent_messages:
                    invalidate_pagination_cache()
                return {
                    "ok": True,
                    "chat_name": resolved_chat,
                    "sent": bool(sent_messages),
                    "sent_count": len(sent_messages),
                    "sent_messages": sent_messages,
                }
            except FileSendError as f_exc:
                op_err = find_wechat_operation_error(f_exc)
                return _error_payload(
                    op_err.error_code if op_err is not None else f_exc.error_code,
                    op_err.message if op_err is not None else f_exc.message,
                    chat_name=effective_chat,
                    sent=bool(sent_messages),
                    sent_messages=sent_messages,
                )
            except Exception as exc:
                payload = _exception_payload(exc, chat_name=effective_chat)
                payload["sent"] = bool(sent_messages)
                payload["sent_messages"] = sent_messages
                return payload

        return _error_payload("unknown_action", f"Unsupported worker action: {action}")

    # Dedicated protocol channel on original stdout; redirect accidental print/C stdout to devnull.
    proto_out = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8", buffering=1)
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull_fd, 1)
    os.close(devnull_fd)

    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except ValueError as exc:
                proto_out.write(json.dumps(_error_payload("bad_json", str(exc)), ensure_ascii=False) + "\n")
                proto_out.flush()
                continue
            if req.get("action") == "shutdown":
                proto_out.write('{"ok": true}\n')
                proto_out.flush()
                break
            resp = _dispatch(req)
            proto_out.write(json.dumps(resp, ensure_ascii=False) + "\n")
            proto_out.flush()
    finally:
        try:
            proto_out.close()
        except OSError:
            pass
    return 0


class WeChatWorkerClient:
    """Lazy-spawning, idle-reaping client for the short-lived WeChat worker."""

    def __init__(
        self,
        *,
        python_executable: str | None = None,
        worker_script: Path | None = None,
        call_timeout: float = 45.0,
    ) -> None:
        self._python = python_executable or sys.executable
        self._script = worker_script or Path(__file__).resolve()
        self._call_timeout = call_timeout
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._last_used: float = 0.0

    def is_alive(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def worker_pid(self) -> int | None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc.pid
            return None

    def _ensure_started_locked(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._kill_locked()
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        self._proc = subprocess.Popen(
            [self._python, str(self._script), "--worker"],
            cwd=str(HERE),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        return self._proc

    def _kill_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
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
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass

    def close(self) -> None:
        """Immediately terminate worker so macOS reclaims 100% of Vision/ANE memory."""
        with self._lock:
            proc = self._proc
            if proc is not None and proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write('{"action":"shutdown"}\n')
                    proc.stdin.flush()
                    proc.wait(timeout=1.5)
                except Exception:
                    pass
            self._kill_locked()

    def reap_if_idle(self, idle_seconds: float) -> bool:
        """Shut down worker when idle longer than `idle_seconds`. Returns True if reaped."""
        if idle_seconds <= 0:
            return False
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._proc = None
                return False
            if time.monotonic() - self._last_used < idle_seconds:
                return False
        self.close()
        return True

    def _call(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        req_line = json.dumps({"action": action, "params": params or {}}, ensure_ascii=False) + "\n"
        eff_timeout = self._call_timeout if timeout is None else timeout
        with self._lock:
            for attempt in range(2):
                proc = self._ensure_started_locked()
                try:
                    assert proc.stdin is not None and proc.stdout is not None
                    proc.stdin.write(req_line)
                    proc.stdin.flush()
                    ready, _, _ = select.select([proc.stdout], [], [], eff_timeout)
                    if not ready:
                        self._kill_locked()
                        return _error_payload("worker_timeout", f"Worker timed out on {action}")
                    raw = proc.stdout.readline()
                    if not raw:
                        self._kill_locked()
                        if attempt == 0:
                            continue
                        return _error_payload("worker_crashed", f"Worker exited unexpectedly during {action}")
                    self._last_used = time.monotonic()
                    parsed = json.loads(raw)
                    return parsed if isinstance(parsed, dict) else _error_payload("worker_bad_reply", "Non-dict reply")
                except (OSError, ValueError) as exc:
                    self._kill_locked()
                    if attempt == 0:
                        continue
                    return _error_payload("worker_error", f"Worker communication failed: {exc}")
        return _error_payload("worker_error", "Worker call failed")

    def list_recent_chats(
        self,
        *,
        limit: int | None = None,
        unread_only: bool = False,
    ) -> dict[str, Any]:
        return self._call(
            "list_recent_chats",
            {"limit": limit, "unread_only": unread_only},
        )

    def fetch_messages_by_chat(
        self,
        *,
        chat_name: str | None = None,
        limit: int = 12,
        offset: int = 0,
        expand_forwarded: bool = False,
        transcribe_voice: bool = True,
        expected_kind: str | None = None,
    ) -> dict[str, Any]:
        return self._call(
            "fetch_messages_by_chat",
            {
                "chat_name": chat_name,
                "limit": limit,
                "offset": offset,
                "expand_forwarded": expand_forwarded,
                "transcribe_voice": transcribe_voice,
                "expected_kind": expected_kind,
            },
        )

    def reply_to_messages_by_chat(
        self,
        *,
        chat_name: str,
        reply_message: str | list[str],
        expected_kind: str | None = None,
        check_draft: bool = True,
    ) -> dict[str, Any]:
        return self._call(
            "reply_to_messages_by_chat",
            {
                "chat_name": chat_name,
                "reply_message": reply_message,
                "expected_kind": expected_kind,
                "check_draft": check_draft,
            },
        )

    def window_fingerprint(self, pid: int | None = None) -> dict[str, Any]:
        return self._call("window_fingerprint", {"pid": pid}, timeout=15.0)


if __name__ == "__main__":
    if "--worker" in sys.argv:
        raise SystemExit(_worker_main())
