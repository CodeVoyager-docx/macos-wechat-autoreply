# macOS WeChat AI Auto-Reply（Mac 微信白名单 AI 自动回复）

[![CI](https://github.com/CodeVoyager-docx/macos-wechat-autoreply/actions/workflows/ci.yml/badge.svg)](https://github.com/CodeVoyager-docx/macos-wechat-autoreply/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Platform: macOS](https://img.shields.io/badge/Platform-macOS%20WeChat%204.2%2B-blue.svg)](#)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](#)

专为 **macOS 微信 4.2+** 打造的**超低功耗、零打扰、防翻车**白名单私聊 AI 自动回复守护程序。  
基于 macOS 原生 `usernoted` 通知事件流 + 纯 `ctypes` 系统探针 + 按需短命 Apple Vision OCR Worker + DeepSeek（兼容任意 OpenAI 协议接口）：**不注入微信进程、不篡改客户端、不抢打字焦点、不挪鼠标、不弹窗**。

> 详细配置手册与 FAQ 见 **[mac_autoreply/使用说明.md](mac_autoreply/使用说明.md)**。

---

## 核心亮点

### 1. 极致低内存与超低电量（macOS 实测数据）

通过将常驻进程剥离 PyObjC 与 OCR 框架、并将重型 Apple Vision 隔离至按需短命子进程，实机 `vmmap` / `top` 对比如下：

| 运行指标（macOS 隐身静默守候态实测） | 传统单进程常驻方案 | 本项目双进程事件驱动架构 | 优化幅度 |
| :--- | :---: | :---: | :---: |
| **物理内存足迹 (`Physical footprint`)** | 130.9 MB | **20.8 MB** | **-84.1%** |
| **峰值物理内存 (`Peak footprint`)** | 234.0 MB | **20.8 MB** | **-91.1%** |
| **内存压缩器脏页 (`CMPRS`)** | 123 MB | **0 B** | **-100%** |
| **常驻线程数 (`#TH`)** | 8 | **3** | **-62.5%** |
| **已加载 Python 模块数** | 793 | **177** | **-77.7%** |
| **空闲无效唤醒 (`IDLEW`)** | 16–20 | **0** | **-100%** |
| **空闲上下文切换 (`CSW`)** | ~7.4 次/秒 | **~0.17 次/秒** | **-97.7%** |

### 2. 双进程架构设计

```text
┌─────────────────────────────────────────────────────────────────────────┐
│ mac_wxbot.py + bot_core.py + macos_sys.py (常驻主守护进程, ~20 MB RAM)   │
│  • 纯标准库 + ctypes (CoreGraphics / ApplicationServices / IOKit)       │
│  • 阻塞等待 /usr/bin/log stream (usernoted 事件流, 谓词层直滤群聊/公众号) │
│  • 休眠唤醒 Watchdog + 9 重安全护栏 + Keep-Alive DeepSeek 客户端         │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ 仅在命中私聊/像素变化时按需拉起 (JSON-Lines)
                                ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ wx_worker.py (短命 OCR / 后台输入 Worker, 隐身处理完或空闲 30s 自动退出) │
│  • 绕过重型 MCP 服务栈，仅直调 WeChat-MCP 3 个最小底层函数               │
│  • 发送前强制检查输入框草稿 + 低分辨率像素指纹门控 (0 OCR 快速跳过)       │
│  • 进程退出瞬间由 macOS 100% 回收 Apple Vision / ANE / IOSurface 内存    │
└─────────────────────────────────────────────────────────────────────────┘
```

### 3. 九重“防翻车”安全护栏

1. **严格白名单私聊锁死**：零点击扫描侧栏；群聊（`@chatroom`）、公众号（`gh_*`）与系统号在事件流层直接丢弃，永不触碰。
2. **绝不回溯启动前旧消息**：无论隐身冷启动还是之后重新打开微信窗口，首次可见强制先建基线，绝不补发历史未读风暴。
3. **输入框草稿保护**：发送纯文本前自动检测微信输入框，若你正在打字留有草稿立即放弃，杜绝把半截草稿拼接发出。
4. **多轮防抖 + 发送前抢跑复查**：合并对方连发短气泡；防抖与模型生成期间只要你本人在手机/电脑抢先回复，立刻中止发送。
5. **双 AI 互聊死循环熔断**：自动识别对方消息中的自动回复标记并跳过，杜绝双方 AI 无限互刷。
6. **连续接管上限 & 关键词急停**：同一联系人连续由 AI 接管 5 轮无本人插话自动暂停；对方发「找真人 / 转人工 / 本人回复」立刻挂起并推送 macOS 通知；你亲自回复一句后自动恢复。
7. **出站质量守门员 & API 熔断器**：发送前拦截明显 AI 穿帮词、Markdown 代码块、复读句与验证码/银行卡号；遇 401/402 或连续故障自动退避熔断并推系统通知；限流校验前置在调用 LLM 之前。
8. **Mac 合盖休眠自愈 Watchdog**：检测墙上时钟与单调时钟跳变（`>15s`），笔记本唤醒后自动重建 `log stream` 防止僵死。
9. **隐私与原子落盘**：优先支持 macOS 钥匙串托管 API Key；`state.json` / `metrics.json` 采用 POSIX `fsync` + `os.replace` 原子写（`0600` 权限）；日志默认脱敏不存私密正文。

---

## 1 分钟快速开始

### 前置要求
- macOS（已安装并登录 **微信 4.2+**）
- Python **3.11+**（推荐 3.13）
- DeepSeek API Key（或任意 OpenAI 兼容接口 Key）

### 第 1 步：克隆并一键安装

```bash
git clone https://github.com/CodeVoyager-docx/macos-wechat-autoreply.git
cd macos-wechat-autoreply
./install.sh
```

`install.sh` 会自动创建 `mac_autoreply/.venv`、安装底层依赖 [BiboyQG/WeChat-MCP](https://github.com/BiboyQG/WeChat-MCP)、从模板生成本地 `mac_autoreply/config.json`，并运行 17 项离线单元测试自检。

### 第 2 步：配置白名单与 API Key

1. 编辑 `mac_autoreply/config.json`，在 `whitelist` 中填入允许自动回复的私聊好友名（如有长备注则在 `aliases` 中映射）。
2. 将 API Key 安全存入 **macOS 钥匙串**（推荐，免明文落盘）：
   ```bash
   security add-generic-password -U -s mac-wechat-autoreply -a deepseek -w "你的_API_KEY"
   ```
   （也支持环境变量 `DEEPSEEK_API_KEY` 或写入 `mac_autoreply/.secrets/deepseek.key`。）
3. 可选：在 `mac_autoreply/personas/` 下复制 `example_friend.txt` 为 `<白名单名>.txt`，定制每位联系人的专属语气与称呼（支持保存即热加载）。

### 第 3 步：授予权限并后台启动

1. 打开 **系统设置 → 隐私与安全性**，为你的终端应用勾选：
   - **辅助功能**（macOS 27 中叫「系统与App保护覆盖」）
   - **录屏与系统录音**
2. **完全退出终端（`Cmd+Q`）并重开**。
3. 在访达进入 `mac_autoreply/`：
   - 双击 **`诊断与权限检查.command`** 确认全部 ✅；
   - 可先双击 **`启动演练模式.command`** 试看回复草稿（绝不发送）；
   - 双击 **`启动自动回复.command`** 启动后台守护进程，随后直接关闭终端窗口即可。

> **静默守候唯一前提**：白名单联系人在微信中**不要开启「消息免打扰」**。横幅、提示音和 Dock 红点均可全部关闭，微信按 `Cmd+W` 关窗或 `Cmd+H` 隐藏后仍可实时零打扰工作。

---

## 常用命令速查

```bash
cd mac_autoreply

./.venv/bin/python mac_wxbot.py --daemon               # 后台常驻启动
./.venv/bin/python mac_wxbot.py --status               # 查看内存、事件流、健康指标与最新日志
./.venv/bin/python mac_wxbot.py --stop                 # 干净停止整个守护进程组（零孤儿进程）
./.venv/bin/python mac_wxbot.py --pause / --resume     # 免重启热暂停 / 恢复
./.venv/bin/python mac_wxbot.py --dry-run              # 前台演练模式（绝不发送）
./.venv/bin/python mac_wxbot.py --test-chat 好友名     # 指定单人立即生成一次测试草稿
./.venv/bin/python mac_wxbot.py --doctor               # 一键只读诊断
./.venv/bin/python mac_wxbot.py --benchmark 10         # 实测本机内存与空闲 CPU 基准
./.venv/bin/python -m unittest discover -s tests -v    # 运行 17 项离线单元测试与回归套件
```

---

## 项目结构

```text
macos-wechat-autoreply/
├── README.md                          # 项目总览、架构与快速上手
├── LICENSE                            # MIT 开源协议
├── install.sh                         # macOS 一键安装与自检脚本
├── requirements.txt / pyproject.toml  # Python 依赖与项目元数据
├── SECURITY.md / CONTRIBUTING.md      # 安全隐私政策与贡献指南
├── .github/
│   ├── workflows/ci.yml               # GitHub Actions 自动化语法、Schema 与单测 CI
│   └── ISSUE_TEMPLATE/                # Bug 反馈与功能建议模板
└── mac_autoreply/
    ├── 使用说明.md                    # 完整配置项说明与 FAQ 手册
    ├── mac_wxbot.py                   # 极轻 CLI 入口与守护进程组管理
    ├── bot_core.py                    # 事件驱动状态机、配置校验、安全阀与休眠自愈
    ├── macos_sys.py                   # 纯 ctypes 零 PyObjC 系统/窗口/电源/锁屏探针
    ├── wx_worker.py                   # 按需短命 OCR/输入 Worker 与低分像素门控
    ├── deepseek_client.py             # Keep-Alive 复用、重试与 Keychain 支持的客户端
    ├── config.example.json            # 脱敏配置模板（本地 config.json 已被 gitignore）
    ├── personas/
    │   ├── default.txt                # 默认自然口语化人设
    │   └── example_friend.txt         # 联系人专属人设模板
    ├── tests/test_bot.py              # 17 项零外网、零微信依赖的离线回归测试
    └── *.command                      # 5 个访达一键双击快捷脚本
```

---

## 致谢与免责声明

- 底层微信只读扫描与后台定向输入能力感谢开源项目 [BiboyQG/WeChat-MCP](https://github.com/BiboyQG/WeChat-MCP)。
- 本项目仅用于个人学习与效率辅助，不注入、不逆向、不修改微信客户端。请合理使用并遵守相关平台服务协议与当地法律法规；AI 回复内容由第三方大模型生成，建议保留 `reply_prefix` 标识并充分使用演练模式验证人设。
