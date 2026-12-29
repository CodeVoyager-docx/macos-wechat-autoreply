#!/bin/bash
set -u
cd -- "$(dirname -- "$0")" || exit 1
if [[ ! -x "./.venv/bin/python" ]]; then
  echo "❌ 未找到虚拟环境 ./.venv/bin/python，请确认目录完整。"
  read -n 1 -s -r -p "按任意键结束..."
  echo ""
  exit 1
fi
./.venv/bin/python mac_wxbot.py --daemon
rc=$?
echo ""
read -n 1 -s -r -p "按任意键结束（后台自动回复会继续运行）..."
echo ""
exit "$rc"
