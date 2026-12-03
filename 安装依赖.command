#!/bin/zsh
set -euo pipefail
cd "${0:A:h}"
monitor_python="${LM_MONITOR_PYTHON:-python3}"
"$monitor_python" -c 'import sys; assert sys.version_info >= (3,11), "需要 Python 3.11+，可用 LM_MONITOR_PYTHON 指定解释器"'
monitor_venv='.venv'
if [[ "${1:-}" == '--app-runtime' ]]; then
  monitor_venv="${LM_MONITOR_DATA_DIR:-$HOME/.local/share/lm-monitor}/runtime"
elif [[ -n "${1:-}" ]]; then
  print -u2 '用法：安装依赖.command [--app-runtime]'
  exit 1
else
  node -e 'const [a,b]=process.versions.node.split(".").map(Number);if(a<22||(a===22&&b<12))throw Error("需要 Node.js 22.12+")'
fi
"$monitor_python" -m venv "$monitor_venv"
"$monitor_venv/bin/python" -m pip install --require-hashes -r requirements.lock
if [[ "$monitor_venv" == '.venv' ]]; then
  npm ci --no-audit --no-fund
  print '源码依赖已就绪，可以双击“启动监测台.command”。'
else
  print 'App 独立运行环境已就绪，可以打开模型监测台。'
fi
