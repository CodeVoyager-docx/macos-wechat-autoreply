# 贡献指南（Contributing）

欢迎提交 PR、Bug 反馈或功能建议！为保持项目**极致低内存、低功耗、零侵入与防翻车**的工程标准，贡献前请留意以下约定：

## 设计原则
1. **常驻进程零重型依赖**：`mac_wxbot.py`、`bot_core.py`、`macos_sys.py`、`deepseek_client.py` 必须保持纯 Python 标准库（+ `ctypes`），严禁在常驻主进程顶层导入 `AppKit`/`Quartz`/`wechat_mcp` 等重型框架。
2. **禁止空转轮询**：主循环等待必须使用 `threading.Event` 等阻塞原语，禁止短周期 `time.sleep` 忙等。
3. **任何状态机改动必须配回归测试**：修复 Bug 或新增安全护栏时，请同步在 `mac_autoreply/tests/test_bot.py` 中补充离线单元测试。

## 本地开发与验证

```bash
cd mac_autoreply

# 1. 语法编译检查
./.venv/bin/python -m py_compile macos_sys.py wx_worker.py deepseek_client.py bot_core.py mac_wxbot.py tests/test_bot.py

# 2. 运行全部离线单元与回归测试（零外网、零微信依赖）
./.venv/bin/python -m unittest discover -s tests -v

# 3. 轻量内存与空闲 CPU 基准测试
./.venv/bin/python mac_wxbot.py --benchmark 5
```

## 提交规范
- 保持提交聚焦单一改动，提交前请确保 `git status` 不包含任何个人 `config.json`、个人人设、`.secrets/` 或日志文件。
