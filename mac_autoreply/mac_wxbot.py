#!/usr/bin/env python3
"""macOS 微信 4.2+ 白名单 AI 自动回复守护程序（极轻零 PyObjC 入口）.

核心架构：
- 主进程纯标准库 + ctypes（零 PyObjC、零 wechat_mcp 常驻），常驻物理内存 ~10–15 MB。
- 所有 OCR 与微信合成输入隔离在按需短命 `wx_worker.py` 子进程，闲置/隐身立刻退出把
  Apple Vision/CoreML/ANE/IOSurface 内存 100% 归还系统。
- 真·事件驱动 `usernoted` 监听 + macOS 休眠唤醒自愈 + 可见态低分像素门控零 OCR 跳过。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import time
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from bot_core import (  # noqa: E402
    CONFIG_FILE,
    DEFAULT_CONFIG,
    LOCK_FILE,
    LOG_FILE,
    LOGS_DIR,
    METRICS_FILE,
    PAUSE_FILE,
    PERSONAS_DIR,
    STATE_FILE,
    MacWeChatAutoReplyBot,
    PersonaCache,
    format_window_error,
    match_whitelist_entry_from_cfg,
    preferred_open_name_from_cfg,
    validate_config,
)
from deepseek_client import (  # noqa: E402
    DEFAULT_API_URL,
    DEFAULT_MODEL,
    DeepSeekAPIError,
    health_check,
    load_api_key,
)
import macos_sys  # noqa: E402
from wx_worker import WeChatWorkerClient  # noqa: E402

STARTUP_ERR_LOG = LOGS_DIR / "startup_error.log"


def _load_validated_config() -> dict[str, Any]:
    if not CONFIG_FILE.exists():
        return dict(DEFAULT_CONFIG)
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        cfg, _ = validate_config(raw)
        return cfg
    except Exception as exc:
        print(f"⚠️ 配置文件存在问题（暂用默认配置展示）：{exc}", file=sys.stderr)
        return dict(DEFAULT_CONFIG)


def _print_missing_permissions(ax_ok: bool, sr_ok: bool) -> None:
    print("❌ 缺少 macOS 系统权限，请在「系统设置 → 隐私与安全性」中为当前终端勾选：")
    if not ax_ok:
        print("   - 辅助功能（macOS 27 中叫「系统与App保护覆盖」）")
    if not sr_ok:
        print("   - 录屏与系统录音（Screen & System Audio Recording）")
    print("勾选后完全退出（Cmd+Q）并重新打开终端再运行即可。")


def _ensure_permissions() -> bool:
    ax_ok, sr_ok = macos_sys.check_permissions()
    if not ax_ok or not sr_ok:
        _print_missing_permissions(ax_ok, sr_ok)
        return False
    return True


def _is_mac_wxbot_pid(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # Zero-fork fast path check that it is a Python executable first
    exe_path = macos_sys.get_pid_path(pid).lower()
    if exe_path and "python" not in exe_path:
        return False
    try:
        cmd = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        ).stdout
        return "mac_wxbot.py" in cmd and "--stop" not in cmd and "--status" not in cmd
    except Exception:
        return False


def read_running_pid() -> int | None:
    """Return PID of an active mac_wxbot.py daemon if locked and alive, else None."""
    if not LOCK_FILE.exists():
        return None
    for attempt in range(3):
        try:
            fh = LOCK_FILE.open("r", encoding="utf-8")
        except OSError:
            return None
        try:
            # Use shared lock check only to detect exclusivity without racing writer flock
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                return None
            except OSError:
                pass
            raw = fh.read().strip()
            if not raw and attempt < 2:
                # Handle microsecond window right as daemon writes its PID
                time.sleep(0.05)
                continue
            pid = int(raw) if raw.isdigit() else 0
            return pid if _is_mac_wxbot_pid(pid) else None
        except Exception:
            return None
        finally:
            fh.close()
    return None


def acquire_lock() -> Any | None:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_RDWR, 0o600)
    fh = os.fdopen(fd, "r+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    payload = f"{os.getpid()}\n"
    fh.seek(0)
    fh.write(payload)
    fh.truncate(len(payload))
    fh.flush()
    os.fsync(fh.fileno())
    return fh


def _tail_lines(path: Path, n: int = 15, max_bytes: int = 16384) -> list[str]:
    """Read last N lines via tail seek without loading entire multi-MB log into RAM."""
    if not path.exists():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            chunk = fh.read()
        lines = chunk.decode("utf-8", errors="replace").splitlines()
        if size > max_bytes and lines:
            lines = lines[1:]  # Drop partial leading line
        return lines[-n:]
    except OSError:
        return []


def _find_stray_daemon_pids() -> list[int]:
    """Safe fallback finder: strictly matches python running mac_wxbot.py --background/daemon loop."""
    try:
        out = subprocess.run(
            ["ps", "-eo", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        ).stdout
    except Exception:
        return []
    my_pid = os.getpid()
    my_ppid = os.getppid()
    found: list[int] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        cmd = parts[1]
        if pid in (my_pid, my_ppid):
            continue
        low = cmd.lower()
        if "python" not in low or "mac_wxbot.py" not in cmd:
            continue
        if any(flag in cmd for flag in ("--stop", "--status", "--doctor", "--pause", "--resume")):
            continue
        found.append(pid)
    return found


def run_doctor(config: dict[str, Any]) -> int:
    print("=== Mac 微信自动回复 · 一键诊断 ===")
    ax_ok, sr_ok = macos_sys.check_permissions()
    print(
        f"1. macOS 权限：辅助功能(Accessibility)={'✅ 已授权' if ax_ok else '❌ 未授权'} ｜ "
        f"屏幕录制(ScreenRecording)={'✅ 已授权' if sr_ok else '❌ 未授权'}"
    )

    ok_llm = False
    try:
        key = load_api_key(HERE)
        ok_llm, msg_llm = health_check(
            key,
            model=str(config.get("model") or DEFAULT_MODEL),
            api_url=str(config.get("api_base_url") or DEFAULT_API_URL),
            ignore_env_proxy=bool(config.get("ignore_env_proxy", False)),
        )
        print(f"2. DeepSeek ({config.get('model')}): {'✅ 正常' if ok_llm else '❌ 失败'}（{msg_llm}）")
    except DeepSeekAPIError as exc:
        print(f"2. DeepSeek 密钥：❌ {exc}")

    whitelist = [str(x).strip() for x in config.get("whitelist", []) if str(x).strip()]
    aliases_map = config.get("aliases") or {}
    personas = PersonaCache(PERSONAS_DIR)
    print(f"3. 白名单设置（仅私聊）：{', '.join(whitelist)}")
    for name in whitelist:
        custom = personas.load(f"{name}.txt")
        tag = "已配专属人设" if custom else "沿用默认自然口吻"
        al = [str(a).strip() for a in (aliases_map.get(name) or []) if str(a).strip()]
        alias_hint = f"（微信备注：{', '.join(al)}）" if al else ""
        print(f"   - {name}{alias_hint}：{tag}")

    print("4. 微信窗口只读扫描（零点击、不标已读；扫完立即释放 OCR 内存）...")
    ws = macos_sys.get_wechat_window_state()
    if not ws.running:
        print("   ⚠️ 微信尚未运行。")
        return 1

    should_rehide = ws.explicitly_hidden_or_closed
    if not ws.onscreen_main:
        print("   ℹ️ 微信主窗口当前隐藏/关闭，正在后台底层零弹窗临时扫描...")
        macos_sys.reopen_wechat_window_softly()

    worker = WeChatWorkerClient()
    try:
        res = worker.list_recent_chats(limit=None, unread_only=True)
    finally:
        worker.close()
        if should_rehide:
            macos_sys.hide_wechat_if_inactive(ws.pid)

    if not res.get("ok"):
        print(f"   ⚠️ {format_window_error(res)}")
        return 1

    current_chat = res.get("current_chat") or "无"
    print(
        f"   ✅ 微信主窗口识别成功！当前打开聊天：{current_chat}｜"
        f"已越过置顶区扫描 {res.get('scanned_count', 0)} 个会话"
    )
    unreads = res.get("recent_chats", [])
    if not unreads:
        print("   当前未发现任何未读消息。")
    else:
        print(f"   发现 {len(unreads)} 个未读会话：")
        for idx, item in enumerate(unreads, 1):
            cname = str(item.get("chat_name") or "")
            matched = match_whitelist_entry_from_cfg(config, cname)
            mark = f"  <== 🎯 命中白名单({matched[0]})" if matched else ""
            draft_tag = " [有草稿]" if item.get("has_draft") else ""
            print(f"   {idx:2d}. {cname}{draft_tag}{mark}")

    # Strict exit code reflecting all checks (fixes run_doctor exit code bug)
    return 0 if (ax_ok and sr_ok and ok_llm) else 1


def show_status(config: dict[str, Any]) -> int:
    pid = read_running_pid()
    print("=== Mac 微信自动回复 · 运行状态 ===")
    if pid is not None:
        ps_out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "etime=,rss=,pcpu="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        ).stdout.strip().split()
        etime = ps_out[0] if len(ps_out) >= 1 else "未知"
        rss_mb = (
            f"{int(ps_out[1]) / 1024:.1f} MB"
            if len(ps_out) >= 2 and ps_out[1].isdigit()
            else "未知"
        )
        pcpu = f"{ps_out[2]}%" if len(ps_out) >= 3 else "未知"
        pause_tag = "｜⏸️ 已暂停(.paused)" if PAUSE_FILE.exists() else ""
        print(f"状态：🟢 后台常驻运行中（PID={pid}｜已运行 {etime}｜内存 {rss_mb}｜CPU {pcpu}{pause_tag}）")
    else:
        print("状态：⚪ 未运行")

    ws = macos_sys.get_wechat_window_state()
    if not ws.running:
        wx_desc = "未运行"
    elif ws.onscreen_main:
        wx_desc = f"主窗口可见（{ws.main_size[0]}x{ws.main_size[1]}，{'前台' if ws.frontmost else '后台'}）"
    elif ws.explicitly_hidden_or_closed:
        wx_desc = "后台隐藏/关窗（事件驱动零红点静默守候）"
    else:
        wx_desc = "位于其他桌面空间（事件驱动静默守候）"
    print(f"微信：{wx_desc}")
    print(f"白名单：{', '.join(config.get('whitelist', []))}｜固定前缀：{config.get('reply_prefix', '')}")

    if METRICS_FILE.exists():
        try:
            m = json.loads(METRICS_FILE.read_text(encoding="utf-8"))
            llm_calls = int(m.get("llm_calls", 0))
            avg_ms = int(m.get("llm_total_ms", 0) / llm_calls) if llm_calls > 0 else 0
            print(
                f"健康：模式={m.get('mode')}｜心跳={m.get('last_heartbeat')}｜"
                f"事件流={'🟢' if m.get('watcher_alive') else '⚪'}｜"
                f"唤醒={m.get('wakes', 0)}｜已发={m.get('sent_count', 0)}｜"
                f"LLM={llm_calls}次(均{avg_ms}ms/错{m.get('llm_errors', 0)})｜"
                f"像素门控跳过OCR={m.get('ocr_skipped_pixel_gate', 0)}"
            )
            if m.get("circuit_open"):
                print("⚠️ 警告：API 熔断器当前处于打开状态，请查看下方日志。")
            if m.get("handoff_paused"):
                print(f"⏸️ 人工接管挂起会话：{', '.join(m['handoff_paused'])}")
        except Exception:
            pass

    if STATE_FILE.exists():
        try:
            st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            known = st.get("known_senders") or {}
            ignored = st.get("ignored_senders") or {}
            if known:
                print(
                    f"已记住白名单标识：{', '.join(str(v) for v in known.values())}（共 {len(known)} 位免扫直达）"
                )
            if ignored:
                print(f"已静默屏蔽非白名单发送者：{len(ignored)} 位（不唤醒微信）")
        except Exception:
            pass

    tail = _tail_lines(LOG_FILE, 15)
    if tail:
        print("\n--- 最近 15 条运行日志 ---")
        for ln in tail:
            print(ln)
    return 0


def _terminate_pid_tree(pid: int, *, wait_seconds: float = 12.0) -> bool:
    """Send SIGTERM to process group (cleaning log stream & worker too), SIGKILL only after timeout."""
    pgid: int | None = None
    try:
        pgid = os.getpgid(pid)
    except OSError:
        pgid = None

    try:
        if pgid is not None and pgid == pid:
            os.killpg(pgid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        return True

    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
            time.sleep(0.15)
        except OSError:
            return True

    try:
        if pgid is not None and pgid == pid:
            os.killpg(pgid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    return False


def stop_daemon() -> int:
    pid = read_running_pid()
    if pid is None:
        pids = _find_stray_daemon_pids()
        if not pids:
            print("当前没有正在运行的自动回复进程。")
            return 0
        for p in pids:
            _terminate_pid_tree(p, wait_seconds=8.0)
        print(f"✅ 已停止自动回复进程：{pids}")
        return 0

    clean = _terminate_pid_tree(pid, wait_seconds=12.0)
    if clean:
        print(f"✅ 已干净停止后台自动回复及全部子进程（PID={pid}）。")
    else:
        print(f"✅ 已强制停止后台自动回复进程组（PID={pid}）。")
    return 0


def launch_daemon(args: argparse.Namespace) -> int:
    existing = read_running_pid()
    if existing is not None:
        print(f"🟢 Mac 微信自动回复已经在后台常驻运行中（PID={existing}），无需重复启动。")
        print("现在可以直接关闭终端窗口；想看状态可双击「查看状态与日志.command」。")
        return 0

    if not _ensure_permissions():
        return 1

    # Validate config & API key upfront so errors are reported clearly before daemonizing
    try:
        if not CONFIG_FILE.exists():
            print("❌ 未找到 config.json，请先复制 config.example.json 为 config.json 并填入白名单联系人。")
            return 1
        cfg, _ = validate_config(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        if not args.only and not cfg.get("whitelist"):
            print("❌ config.json 中的 whitelist 为空，请先添加至少 1 位允许自动回复的私聊联系人。")
            return 1
        load_api_key(HERE)
    except Exception as exc:
        print(f"❌ 启动前校验失败：{exc}")
        return 1

    cmd = [sys.executable, str(Path(__file__).resolve()), "--background"]
    if args.dry_run:
        cmd.append("--dry-run")
    if args.reply_existing_unread:
        cmd.append("--reply-existing-unread")
    if args.only:
        cmd.extend(["--only", args.only])

    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    log_pos = LOG_FILE.stat().st_size if LOG_FILE.exists() else 0

    err_fh = STARTUP_ERR_LOG.open("wb")
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(HERE),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err_fh,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        err_fh.close()

    deadline = time.monotonic() + 8.0
    started_pid: int | None = None
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            print(f"❌ 后台启动失败（退出码 {rc}）。")
            err_text = STARTUP_ERR_LOG.read_text(encoding="utf-8", errors="replace").strip()
            if err_text:
                print("--- 错误详情 ---")
                print(err_text[-1500:])
            else:
                print(f"请查看 {LOG_FILE}")
            return 1
        cur = read_running_pid()
        if cur == proc.pid:
            started_pid = cur
            break
        time.sleep(0.15)

    if started_pid is None:
        print(f"⚠️ 守护进程（PID={proc.pid}）尚未在 8 秒内完成锁确认，请双击「查看状态与日志.command」核查。")
        return 1

    try:
        if STARTUP_ERR_LOG.exists() and STARTUP_ERR_LOG.stat().st_size == 0:
            STARTUP_ERR_LOG.unlink()
    except OSError:
        pass

    print(f"✅ Mac 微信自动回复已在后台常驻启动（PID={started_pid}）！")
    print("👉 现在可以直接按 Cmd+W 关闭此终端窗口（或退出终端），它将在后台极低功耗运行。")
    print("👉 随时可双击「查看状态与日志.command」看指标，或双击「停止自动回复.command」关闭。\n")

    if LOG_FILE.exists():
        try:
            with LOG_FILE.open("r", encoding="utf-8", errors="replace") as fh:
                fh.seek(log_pos)
                snippet = fh.read().strip()
            if snippet:
                print("--- 启动日志 ---")
                print(snippet)
        except OSError:
            pass
    return 0


def run_benchmark(seconds: int = 10) -> int:
    """Measure zero-PyObjC daemon footprint & idle CPU overhead locally."""
    print(f"=== Mac 微信自动回复 · 轻量基线基准测试（{seconds}s） ===")
    rss_start = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)
    cpu_start = time.process_time()
    t0 = time.monotonic()

    # Probe once like an idle heartbeat tick
    ws = macos_sys.get_wechat_window_state()
    _ = macos_sys.is_screen_locked()
    _ = macos_sys.is_on_battery()
    ev = macos_sys.threading.Event()
    ev.wait(timeout=max(1, seconds))

    cpu_used = time.process_time() - cpu_start
    elapsed = time.monotonic() - t0
    rss_end = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)
    ps_rss = subprocess.run(
        ["ps", "-p", str(os.getpid()), "-o", "rss="],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    ).stdout.strip()
    cur_rss_mb = int(ps_rss) / 1024.0 if ps_rss.isdigit() else rss_end
    print(f"主守护进程当前 RSS：{cur_rss_mb:.2f} MB（峰值 {rss_end:.2f} MB，起始 {rss_start:.2f} MB）")
    print(f"空闲等待 {elapsed:.1f}s 累计 CPU：{cpu_used * 1000:.2f} ms（占比 {cpu_used / max(elapsed, 0.01) * 100:.4f}%）")
    print(f"已加载模块数：{len(sys.modules)}｜微信状态：{'运行中' if ws.running else '未运行'}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="macOS 微信 4.2+ 白名单 AI 自动回复")
    parser.add_argument("--daemon", action="store_true", help="以后台常驻守护进程启动（关闭终端不退出）")
    parser.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--status", action="store_true", help="查看后台运行状态、健康指标与最新日志")
    parser.add_argument("--stop", action="store_true", help="干净停止后台自动回复及全部子进程")
    parser.add_argument("--pause", action="store_true", help="热暂停自动回复（无需停止后台进程）")
    parser.add_argument("--resume", action="store_true", help="恢复已暂停的自动回复")
    parser.add_argument("--dry-run", action="store_true", help="演练模式：只生成回复并打印，绝不发送")
    parser.add_argument("--doctor", action="store_true", help="一键只读诊断：检查权限、DeepSeek 与微信窗口")
    parser.add_argument("--test-chat", default="", help="指定一个白名单联系人立即做一次生成演练（绝不发送）")
    parser.add_argument("--only", default="", help="临时只监听某一个联系人")
    parser.add_argument("--benchmark", type=int, nargs="?", const=10, help="运行本机空闲内存与 CPU 基线基准测试（秒）")
    parser.add_argument(
        "--reply-existing-unread",
        action="store_true",
        help="启动时也处理白名单里已经存在的未读消息（默认只回启动后的新消息）",
    )
    args = parser.parse_args()

    if args.benchmark is not None:
        return run_benchmark(max(1, min(60, int(args.benchmark))))
    if args.pause:
        PAUSE_FILE.write_text(f"paused_at={int(time.time())}\n", encoding="utf-8")
        print("⏸️ 已开启热暂停开关（.paused），守护进程将在下一刻挂起自动回复。")
        return 0
    if args.resume:
        try:
            PAUSE_FILE.unlink()
            print("▶️ 已解除暂停开关，自动回复恢复运行。")
        except FileNotFoundError:
            print("当前未处于暂停状态。")
        return 0
    if args.stop:
        return stop_daemon()
    if args.status:
        return show_status(_load_validated_config())
    if args.doctor:
        return run_doctor(_load_validated_config())
    if args.daemon:
        return launch_daemon(args)

    if not _ensure_permissions():
        return 1

    if args.test_chat:
        worker = WeChatWorkerClient()
        try:
            bot = MacWeChatAutoReplyBot(
                backend=worker, dry_run=True, only_chat=args.test_chat
            )
            entry = bot.match_whitelist_entry(args.test_chat)
            canonical = entry[0] if entry else args.test_chat
            open_target = entry[1] if entry else preferred_open_name_from_cfg(bot.config, args.test_chat)
            bot.handle_chat(canonical, open_target, force_test=True)
            bot.log.close()
        finally:
            worker.close()
        return 0

    lock_fh = acquire_lock()
    if lock_fh is None:
        if not args.background:
            print("⚠️ 已经有一个 Mac 微信自动回复实例在运行了（可双击「查看状态与日志.command」或「停止自动回复.command」）。")
        return 1

    if args.background:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    worker = WeChatWorkerClient()
    try:
        bot = MacWeChatAutoReplyBot(
            backend=worker,
            dry_run=args.dry_run,
            reply_existing_unread=args.reply_existing_unread,
            only_chat=args.only,
            background=args.background,
        )
    except Exception as exc:
        worker.close()
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            lock_fh.close()
        except OSError:
            pass
        print(f"❌ 初始化失败：{exc}", file=sys.stderr)
        return 1

    # Strictly async-signal-safe handler (zero I/O inside signal context, fixes P0-6)
    def _handle_stop(_signum: int, _frame: Any) -> None:
        bot.request_stop()

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    try:
        bot.run_forever()
    finally:
        worker.close()
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            lock_fh.close()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
