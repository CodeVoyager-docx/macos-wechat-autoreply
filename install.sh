#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
APP_DIR="${ROOT_DIR}/mac_autoreply"
VENV_DIR="${APP_DIR}/.venv"

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "❌ 本项目仅支持 macOS（依赖原生 usernoted / CoreGraphics / Apple Vision）。"
  exit 1
fi

echo "=== Mac 微信白名单 AI 自动回复 · 一键安装 ==="

if ! command -v python3 >/dev/null 2>&1; then
  echo "❌ 未检测到 python3，请先安装 Python 3.11+（推荐 brew install python@3.13）。"
  exit 1
fi

PY_OK="$(python3 -c 'import sys; print(1 if sys.version_info >= (3, 11) else 0)')"
if [[ "${PY_OK}" != "1" ]]; then
  echo "❌ 需要 Python 3.11 及以上版本，当前版本：$(python3 --version)"
  exit 1
fi

echo "1/4 创建虚拟环境：${VENV_DIR}"
if command -v uv >/dev/null 2>&1; then
  uv venv --python python3 "${VENV_DIR}"
  echo "2/4 使用 uv 安装依赖（WeChat-MCP）..."
  uv pip install --python "${VENV_DIR}/bin/python" -r "${ROOT_DIR}/requirements.txt"
else
  python3 -m venv "${VENV_DIR}"
  echo "2/4 使用 pip 安装依赖（WeChat-MCP）..."
  "${VENV_DIR}/bin/python" -m pip install --upgrade pip
  "${VENV_DIR}/bin/python" -m pip install -r "${ROOT_DIR}/requirements.txt"
fi

echo "3/4 初始化配置文件与脚本权限..."
if [[ ! -f "${APP_DIR}/config.json" ]]; then
  cp "${APP_DIR}/config.example.json" "${APP_DIR}/config.json"
  echo "   ✅ 已从 config.example.json 生成 mac_autoreply/config.json（请编辑填入你的白名单联系人）。"
else
  echo "   ℹ️ 检测到已有 mac_autoreply/config.json，已完整保留。"
fi

chmod +x "${APP_DIR}"/*.command "${APP_DIR}/mac_wxbot.py" "${ROOT_DIR}/install.sh"

echo "4/4 运行离线单元测试自检..."
(cd "${APP_DIR}" && "${VENV_DIR}/bin/python" -m unittest discover -s tests)

echo ""
echo "✅ 安装完成！接下来只需 3 步即可使用："
echo "   1. 编辑 mac_autoreply/config.json，在 whitelist 中填入允许自动回复的私聊好友名；"
echo "   2. 配置 DeepSeek API Key（推荐存入 macOS 钥匙串）："
echo "      security add-generic-password -U -s mac-wechat-autoreply -a deepseek -w \"你的_API_KEY\""
echo "   3. 在系统设置 → 隐私与安全性中为终端开启「辅助功能」与「录屏与系统录音」，"
echo "      完全重启终端后双击 mac_autoreply/诊断与权限检查.command 与 启动自动回复.command。"
