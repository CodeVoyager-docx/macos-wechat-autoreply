#!/bin/bash
set -u
cd -- "$(dirname -- "$0")" || exit 1
if [[ ! -x "./.venv/bin/python" ]]; then
  echo "❌ 未找到虚拟环境 ./.venv/bin/python，请确认目录完整。"
  read -n 1 -s -r -p "按任意键结束..."
  echo ""
  exit 1
fi
echo "=== Mac 微信自动回复 · 演练模式（只生成草稿，绝不发送） ==="
echo "按 Ctrl+C 可随时停止。"
echo ""
./.venv/bin/python mac_wxbot.py --dry-run
rc=$?
echo ""
read -n 1 -s -r -p "演练已结束（退出码 $rc），按任意键结束..."
echo ""
exit "$rc"
