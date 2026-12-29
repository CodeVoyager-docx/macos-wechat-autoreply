#!/usr/bin/env python3
"""Offline unit & mock-E2E regression suite for mac_autoreply (zero network, zero WeChat)."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import stat
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bot_core as bc
import deepseek_client as dc
from macos_sys import WeChatWindowState


class FakeSysOps:
    def __init__(self, state: WeChatWindowState | None = None) -> None:
        self.state = state or WeChatWindowState(
            pid=1234,
            running=True,
            frontmost=False,
            hidden=True,
            onscreen_main=False,
            any_ax_window=False,
            main_size=None,
        )
        self.reopen_ok = True
        self.hide_calls = 0
        self.notifications: list[tuple[str, str, str]] = []
        self.locked = False
        self.battery = False

    def get_wechat_window_state(self, **_kw) -> WeChatWindowState:
        return self.state

    def reopen_wechat_window_softly(self, **_kw) -> bool:
        return self.reopen_ok

    def hide_wechat_if_inactive(self, *_a, **_kw) -> bool:
        self.hide_calls += 1
        return True

    def is_screen_locked(self) -> bool:
        return self.locked

    def is_on_battery(self) -> bool:
        return self.battery

    def send_macos_notification(self, key: str, title: str, message: str, **_kw) -> bool:
        self.notifications.append((key, title, message))
        return True


class FakeBackend:
    def __init__(self) -> None:
        self.sidebar_responses: list[dict] = []
        self.fetch_responses: list[dict] = []
        self.send_responses: list[dict] = []
        self.fp_responses: list[dict] = []
        self.sent_calls: list[dict] = []
        self.fetch_calls: list[dict] = []
        self.sidebar_calls = 0
        self.close_calls = 0
        self.on_fetch = None

    def list_recent_chats(self, *, limit=None, unread_only=False) -> dict:
        self.sidebar_calls += 1
        if self.sidebar_responses:
            return self.sidebar_responses.pop(0)
        return {"ok": True, "current_chat": None, "recent_chats": []}

    def fetch_messages_by_chat(self, **kw) -> dict:
        self.fetch_calls.append(kw)
        if self.on_fetch is not None:
            self.on_fetch(kw)
        if self.fetch_responses:
            return self.fetch_responses.pop(0)
        return {"ok": True, "chat_name": kw.get("chat_name"), "messages": []}

    def reply_to_messages_by_chat(self, **kw) -> dict:
        self.sent_calls.append(kw)
        if self.send_responses:
            return self.send_responses.pop(0)
        return {"ok": True, "sent": True, "sent_count": 1, "sent_messages": [kw["reply_message"]]}

    def window_fingerprint(self, pid=None) -> dict:
        if self.fp_responses:
            return self.fp_responses.pop(0)
        return {"ok": True, "sidebar_fp": "aaa", "chat_fp": "bbb", "size": [880, 640]}

    def close(self) -> None:
        self.close_calls += 1

    def reap_if_idle(self, idle_seconds: float) -> bool:
        return False


def _make_bot(
    tmp: Path,
    *,
    backend: FakeBackend,
    sys_ops: FakeSysOps,
    llm_fn=None,
    cfg_overrides: dict | None = None,
    dry_run: bool = False,
) -> bc.MacWeChatAutoReplyBot:
    cfg = dict(bc.DEFAULT_CONFIG)
    cfg["whitelist"] = ["Alice", "Bob"]
    cfg["aliases"] = {"Bob": ["部门 同事 Bob"]}
    cfg["debounce_seconds"] = 0.0
    cfg["min_seconds_between_same_chat"] = 1.0
    if cfg_overrides:
        cfg.update(cfg_overrides)
    cfg_path = tmp / "config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    personas_dir = tmp / "personas"
    personas_dir.mkdir(exist_ok=True)
    (personas_dir / "default.txt").write_text("自然口语化回复", encoding="utf-8")
    return bc.MacWeChatAutoReplyBot(
        backend=backend,
        dry_run=dry_run,
        config_file=cfg_path,
        state_file=tmp / "state.json",
        metrics_file=tmp / "metrics.json",
        pause_file=tmp / ".paused",
        personas_dir=personas_dir,
        log_file=tmp / "logs" / "bot.log",
        base_dir=tmp,
        sys_ops=sys_ops,
        llm_generate_fn=llm_fn or (lambda **_kw: "收到啦，一会找你"),
        api_key="test-key-not-real",
    )


class PureHelpersTest(unittest.TestCase):
    def test_name_matching_and_alias_priority(self) -> None:
        self.assertTrue(bc.match_candidate_name("研发 同学 小...", "研发 同学 小明"))
        self.assertTrue(bc.match_candidate_name("研发同学...", "研发 同学 小明"))
        self.assertFalse(bc.match_candidate_name("研发...", "研发 同学 小明"))

        cfg = {
            "whitelist": ["Bob"],
            "aliases": {"Bob": ["研发 同学 Bob"]},
        }
        # Exact canonical name should NOT be inverted to old alias
        self.assertEqual(bc.match_whitelist_entry_from_cfg(cfg, "Bob"), ("Bob", "Bob"))
        self.assertEqual(
            bc.match_whitelist_entry_from_cfg(cfg, "研发 同学 B..."),
            ("Bob", "研发 同学 Bob"),
        )

    def test_persona_cache_and_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "personas"
            pdir.mkdir()
            (Path(td) / "secret.txt").write_text("TOP SECRET", encoding="utf-8")
            (pdir / "Alice.txt").write_text("# comment\n温和自然回复\n", encoding="utf-8")
            cache = bc.PersonaCache(pdir)
            self.assertEqual(cache.load("Alice.txt"), "温和自然回复")
            self.assertEqual(cache.load("../secret.txt"), "")
            self.assertEqual(cache.load("/etc/passwd"), "")

    def test_usernoted_parsing_and_system_filters(self) -> None:
        line = 'app:"com.tencent.xinWeChat" req:"sample_sender_1700000000_1" scheduled for delivery'
        self.assertEqual(
            bc.parse_usernoted_line(line), ("sample_sender", "sample_sender_1700000000_1")
        )
        self.assertTrue(bc.is_ignored_system_sender("12345@chatroom", watch_groups=False))
        self.assertFalse(bc.is_ignored_system_sender("12345@chatroom", watch_groups=True))
        self.assertTrue(bc.is_ignored_system_sender("gh_1234567890"))
        self.assertTrue(bc.is_ignored_system_sender("filehelper"))
        self.assertTrue(bc.is_ignored_system_sender("weixin"))
        self.assertFalse(bc.is_ignored_system_sender("sample_sender"))

    def test_placeholders_and_trailing_batch_consistency(self) -> None:
        for ph in (
            "[File] report.pdf",
            "[Link] 新闻标题",
            "[Quote]",
            "[语音通话]",
            "[拍一拍]",
            "[Image]",
        ):
            self.assertTrue(bc.is_placeholder_text(ph), msg=ph)
        self.assertFalse(bc.is_placeholder_text("晚上一起吃饭吗"))

        msgs = [
            {"sender": "ME", "text": "在干嘛"},
            {"sender": "OTHER", "text": "刚忙完"},
            {"sender": "UNKNOWN", "text": "   "},  # empty text should not break batch
            {"sender": "OTHER", "text": "你呢"},
        ]
        batch, reason = bc.extract_trailing_other_batch(msgs, skip_non_text=True)
        self.assertEqual(reason, "")
        self.assertEqual([m["text"] for m in batch], ["刚忙完", "你呢"])

    def test_fingerprint_repeat_phrase_and_midnight_rollover(self) -> None:
        # Repeat same short phrase after ME replied must produce a DIFFERENT fingerprint
        batch = [{"sender": "OTHER", "text": "在吗", "time": ""}]
        fp1 = bc.message_fingerprint(batch, prev_me_text="早安")
        fp2 = bc.message_fingerprint(batch, prev_me_text="刚开完会")
        self.assertNotEqual(fp1, fp2)

        # Midnight rollover ("23:59" -> "昨天 23:59") must keep fingerprint STABLE
        b_today = [{"sender": "OTHER", "text": "晚安", "time": "23:59"}]
        b_yest = [{"sender": "OTHER", "text": "晚安", "time": "昨天 23:59"}]
        self.assertEqual(bc.message_fingerprint(b_today), bc.message_fingerprint(b_yest))

    def test_safety_guards(self) -> None:
        self.assertTrue(
            bc.is_automated_reply_text("（本消息为AI自动回复）好的", "（本消息为AI自动回复）")
        )
        self.assertTrue(bc.is_automated_reply_text("[自动回复] 我在开会"))
        self.assertFalse(bc.is_automated_reply_text("好呀一会儿见"))

        ok, r = bc.check_outbound_reply("作为一个AI语言模型，我不能...")
        self.assertFalse(ok)
        self.assertEqual(r, "ai_leak_pattern")

        ok2, r2 = bc.check_outbound_reply("你的验证码是 849201 别告诉别人")
        self.assertFalse(ok2)
        self.assertEqual(r2, "sensitive_verification_code")

        ok3, r3 = bc.check_outbound_reply("好的没问题晚点见", last_sent_body="好的没问题晚点见")
        self.assertFalse(ok3)
        self.assertEqual(r3, "verbatim_repeat")

        self.assertTrue(bc.is_in_quiet_hours("23:00-07:30", datetime(2026, 12, 30, 1, 30)))
        self.assertFalse(bc.is_in_quiet_hours("23:00-07:30", datetime(2026, 12, 30, 10, 0)))

    def test_config_validation_and_atomic_write(self) -> None:
        cfg, warnings = bc.validate_config({"whitelist": ["Alice"], "unknown_x": 1})
        self.assertEqual(cfg["whitelist"], ["Alice"])
        self.assertTrue(any("unknown_x" in w for w in warnings))

        with self.assertRaises(ValueError):
            bc.validate_config({"only_whitelist": False})
        with self.assertRaises(ValueError):
            bc.validate_config({"whitelist": ["../evil"]})
        with self.assertRaises(ValueError):
            bc.validate_config({"poll_seconds": "4s"})

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.json"
            bc.atomic_write_json(p, {"a": 1}, mode=0o600)
            self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {"a": 1})
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)

    def test_deepseek_client_hardening(self) -> None:
        with self.assertRaises(dc.DeepSeekAPIError) as ctx:
            dc.generate_reply(
                api_key="k",
                system_prompt="s",
                conversation_messages=[{"role": "user", "content": "hi"}],
                api_url="file:///etc/passwd",
            )
        self.assertTrue(ctx.exception.permanent)
        self.assertEqual(dc._clean_reply("回复：  ", 200), "")
        self.assertEqual(dc._clean_reply("“好的\x00呀”", 200), "好的呀")


class StateMachineRegressionTest(unittest.TestCase):
    def test_p0_1_mixed_sender_never_misbinds_stranger(self) -> None:
        """Known whitelist + unknown stranger in same wake MUST NOT bind stranger -> whitelist."""
        with tempfile.TemporaryDirectory() as td:
            backend = FakeBackend()
            backend.sidebar_responses = [
                {
                    "ok": True,
                    "current_chat": "Alice",
                    "recent_chats": [
                        {"chat_name": "Alice", "unread": True, "preview": "在吗", "time": "01:30"}
                    ],
                }
            ]
            backend.fetch_responses = [
                {"ok": True, "chat_name": "Alice", "messages": [{"sender": "OTHER", "text": "在吗"}]},
            ]
            bot = _make_bot(Path(td), backend=backend, sys_ops=FakeSysOps())
            bot.in_hidden_watch = True
            bot.state["known_senders"]["sender_alice"] = "Alice"

            bot._handle_hidden_wake(["sender_alice", "sender_stranger"], should_rehide=True)

            self.assertNotIn("sender_stranger", bot.state["known_senders"])
            self.assertEqual(len(backend.sent_calls), 1)
            self.assertEqual(backend.close_calls, 1)  # Worker closed immediately after hidden wake
            bot.log.close()

    def test_p0_4_presend_recheck_aborts_when_owner_replied_during_llm(self) -> None:
        """Visible mode pre-send recheck MUST cancel send if owner replied while LLM was thinking."""
        with tempfile.TemporaryDirectory() as td:
            backend = FakeBackend()
            backend.fetch_responses = [
                {"ok": True, "chat_name": "Alice", "messages": [{"sender": "OTHER", "text": "在干嘛"}]},
                {
                    "ok": True,
                    "chat_name": "Alice",
                    "messages": [
                        {"sender": "OTHER", "text": "在干嘛"},
                        {"sender": "ME", "text": "刚忙完"},
                    ],
                },
            ]
            bot = _make_bot(Path(td), backend=backend, sys_ops=FakeSysOps())
            bot.in_hidden_watch = False
            replied, retryable = bot.handle_chat("Alice", "Alice")
            self.assertFalse(replied)
            self.assertFalse(retryable)
            self.assertEqual(len(backend.sent_calls), 0)
            self.assertEqual(bot.metrics["skipped"].get("presend_last_is_me"), 1)
            bot.log.close()

    def test_p0_1_scan_failure_never_ignores_sender(self) -> None:
        """When sidebar OCR fails, unknown sender MUST NOT be added to ignored_senders."""
        with tempfile.TemporaryDirectory() as td:
            backend = FakeBackend()
            backend.sidebar_responses = [
                {"ok": False, "error_code": "unexpected_error", "error": "fail"}
            ]
            bot = _make_bot(Path(td), backend=backend, sys_ops=FakeSysOps())

            bot._handle_hidden_wake(["sender_unknown_wl"], should_rehide=True)

            self.assertNotIn("sender_unknown_wl", bot.state["ignored_senders"])
            self.assertIn("sender_unknown_wl", bot.pending_sender_retries)
            bot.log.close()

    def test_p0_2_concurrent_event_preserved_after_wake(self) -> None:
        """New notification arriving during wake cycle must NOT be wiped in finally."""
        with tempfile.TemporaryDirectory() as td:
            backend = FakeBackend()
            backend.fetch_responses = [
                {"ok": True, "chat_name": "Alice", "messages": [{"sender": "OTHER", "text": "hi"}]},
            ]
            bot = _make_bot(Path(td), backend=backend, sys_ops=FakeSysOps())
            bot.in_hidden_watch = True
            bot.state["known_senders"]["sender_alice"] = "Alice"

            def inject_concurrent_event(_kw):
                bot.watcher._queue.put(("sender_bob", "req_99", time.time()))

            backend.on_fetch = inject_concurrent_event
            bot._handle_hidden_wake(["sender_alice"], should_rehide=True)

            self.assertIn("sender_bob", bot.pending_hidden_senders)
            bot.log.close()

    def test_p0_3_hidden_start_then_visible_establishes_baseline_first(self) -> None:
        """Starting hidden then opening WeChat MUST baseline old unread instead of auto-replying."""
        with tempfile.TemporaryDirectory() as td:
            sys_ops = FakeSysOps(
                WeChatWindowState(1234, True, False, True, False, False, None)
            )
            backend = FakeBackend()
            llm_calls = 0

            def spy_llm(**_kw):
                nonlocal llm_calls
                llm_calls += 1
                return "should not happen"

            bot = _make_bot(Path(td), backend=backend, sys_ops=sys_ops, llm_fn=spy_llm)
            bot.in_hidden_watch = True
            self.assertFalse(bot.baseline_established)

            # User opens WeChat window with pre-existing unread from Alice
            sys_ops.state = WeChatWindowState(1234, True, True, False, True, True, (880, 640))
            backend.sidebar_responses = [
                {
                    "ok": True,
                    "current_chat": None,
                    "recent_chats": [
                        {"chat_name": "Alice", "unread": True, "preview": "旧未读消息", "time": "00:10"}
                    ],
                }
            ]

            bot.tick()

            self.assertTrue(bot.baseline_established)
            self.assertEqual(llm_calls, 0)
            self.assertEqual(len(backend.sent_calls), 0)
            bot.log.close()

    def test_p0_4_debounce_round3_aborts_on_owner_reply(self) -> None:
        """If owner replies during debounce round 3, bot MUST abort instead of reusing round 2."""
        with tempfile.TemporaryDirectory() as td:
            backend = FakeBackend()
            backend.fetch_responses = [
                {"ok": True, "chat_name": "Alice", "messages": [{"sender": "OTHER", "text": "在吗"}]},
                {
                    "ok": True,
                    "chat_name": "Alice",
                    "messages": [
                        {"sender": "OTHER", "text": "在吗"},
                        {"sender": "OTHER", "text": "快回我"},
                    ],
                },
                {
                    "ok": True,
                    "chat_name": "Alice",
                    "messages": [
                        {"sender": "OTHER", "text": "在吗"},
                        {"sender": "OTHER", "text": "快回我"},
                        {"sender": "ME", "text": "在的"},
                    ],
                },
            ]
            bot = _make_bot(
                Path(td),
                backend=backend,
                sys_ops=FakeSysOps(),
                cfg_overrides={"debounce_seconds": 0.01},
            )
            replied, retryable = bot.handle_chat("Alice", "Alice")
            self.assertFalse(replied)
            self.assertFalse(retryable)
            self.assertEqual(len(backend.sent_calls), 0)
            bot.log.close()

    def test_draft_guard_rate_limit_before_llm_and_safety_valves(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backend = FakeBackend()
            llm_calls = 0

            def spy_llm(**_kw):
                nonlocal llm_calls
                llm_calls += 1
                return "好呀没问题"

            bot = _make_bot(
                Path(td),
                backend=backend,
                sys_ops=FakeSysOps(),
                llm_fn=spy_llm,
                cfg_overrides={"min_seconds_between_same_chat": 60.0, "max_consecutive_ai_turns": 2},
            )

            # 1. Ping-pong AI marker blocked before LLM
            backend.fetch_responses = [
                {
                    "ok": True,
                    "chat_name": "Alice",
                    "messages": [{"sender": "OTHER", "text": "（本消息为AI自动回复）你好"}],
                }
            ]
            bot.handle_chat("Alice", "Alice")
            self.assertEqual(llm_calls, 0)

            # 2. Composer draft skips cleanly
            backend.fetch_responses = [
                {"ok": True, "chat_name": "Alice", "messages": [{"sender": "OTHER", "text": "吃了吗"}]}
            ]
            backend.send_responses = [
                {"ok": False, "sent": False, "error_code": "composer_has_draft", "error": "draft"}
            ]
            bot.in_hidden_watch = True
            bot.handle_chat("Alice", "Alice")
            self.assertEqual(llm_calls, 1)
            self.assertEqual(bot.metrics["skipped"].get("composer_has_draft"), 1)

            # 3. Rate limit checked BEFORE calling LLM (must not increment llm_calls)
            bot.last_reply_at["Alice"] = time.monotonic()
            backend.fetch_responses = [
                {"ok": True, "chat_name": "Alice", "messages": [{"sender": "OTHER", "text": "还有事吗"}]}
            ]
            bot.handle_chat("Alice", "Alice")
            self.assertEqual(llm_calls, 1)
            self.assertEqual(bot.metrics["skipped"].get("rate_limit"), 1)

            # 4. Human handoff keyword pauses contact and sends macOS notification
            bot.last_reply_at.clear()
            backend.fetch_responses = [
                {"ok": True, "chat_name": "Alice", "messages": [{"sender": "OTHER", "text": "找真人说件事"}]}
            ]
            bot.handle_chat("Alice", "Alice")
            self.assertIn("Alice", bot.handoff_paused_chats)
            self.assertEqual(llm_calls, 1)
            bot.log.close()

    def test_circuit_breaker_on_permanent_402_and_pixel_gate_skips_ocr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sys_ops = FakeSysOps(
                WeChatWindowState(1234, True, False, False, True, True, (880, 640))
            )
            backend = FakeBackend()
            backend.fp_responses = [
                {"ok": True, "sidebar_fp": "same1", "chat_fp": "same2"},
                {"ok": True, "sidebar_fp": "same1", "chat_fp": "same2"},
                {"ok": True, "sidebar_fp": "same1", "chat_fp": "same2"},
            ]

            def fail_402(**_kw):
                raise dc.DeepSeekAPIError("余额不足", permanent=True, status_code=402)

            bot = _make_bot(Path(td), backend=backend, sys_ops=sys_ops, llm_fn=fail_402)
            bot.baseline_established = True
            # First visible tick establishes fp baseline and scans once
            bot.tick()
            first_scans = backend.sidebar_calls
            # Second visible tick sees identical fingerprint -> 0 OCR!
            bot.tick()
            self.assertEqual(backend.sidebar_calls, first_scans)
            self.assertEqual(bot.metrics["ocr_skipped_pixel_gate"], 1)

            # Trigger 402 permanent failure -> opens circuit immediately & notifies user
            backend.fetch_responses = [
                {"ok": True, "chat_name": "Alice", "messages": [{"sender": "OTHER", "text": "在么"}]}
            ]
            bot.handle_chat("Alice", "Alice")
            self.assertGreater(bot._circuit_open_until, time.monotonic())
            self.assertTrue(any(n[0] == "api_perm_402" for n in sys_ops.notifications))
            bot.log.close()

    def test_corrupt_state_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "state.json").write_text("{corrupt json", encoding="utf-8")
            bot = _make_bot(p, backend=FakeBackend(), sys_ops=FakeSysOps())
            self.assertEqual(bot.state["processed"], {})
            backups = list(p.glob("state.json.corrupt.*"))
            self.assertEqual(len(backups), 1)
            bot.log.close()


if __name__ == "__main__":
    unittest.main()
