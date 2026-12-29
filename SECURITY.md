# 安全与隐私说明（Security & Privacy Policy）

本项目运行在个人 macOS 设备上并直接操作个人微信私聊，安全与隐私是一等公民：

## 1. 本地隐私保护机制
- **凭据隔离**：优先支持通过 macOS 钥匙串（`security find-generic-password`）读取 API Key；本地密钥目录 `.secrets/` 权限为 `0700`，`state.json`、`metrics.json`、`bot.log` 与 `bot.lock` 均以 `0600` 权限落盘。
- **日志默认脱敏**：`log_message_content` 默认为 `false`，日志与状态摘要仅记录消息字数与指纹哈希，不保存私密聊天正文。
- **白名单与私聊锁死**：默认禁止群聊、在系统通知流层面过滤群聊（`@chatroom`）与公众号（`gh_*`），并强制检查人设路径防路径穿越。
- **开源仓库防泄露**：`.gitignore` 默认屏蔽 `config.json`、个人专属人设、`.secrets/`、`state.json` 与全部日志。

## 2. 漏洞报告
如果你发现潜在的安全漏洞（例如路径穿越、命令注入、误发非白名单会话、草稿泄露等），请**不要**直接在公开 Issue 中暴露敏感复现细节，请通过 GitHub Security Advisories 或联系仓库维护者私下反馈，我们会在第一时间核实并修复。

## 3. 提交 Issue 时的注意事项
请务必在截图和日志中抹除：
- 任何 API Key（如 `sk-...`）；
- 真实联系人姓名、备注名、`wxid_*` 标识及私密对话内容。
