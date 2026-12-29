#!/bin/zsh
# 在本机工作目录运行，历史任务存于独立的试用目录。
set -eu
umask 077
cd -- "${0:A:h}/papercheck"
if [[ ! -x .venv/bin/python ]]; then
  print '请先按 papercheck/README.md 安装本机运行环境。'
  exit 1
fi
print '文档自查工作台  http://127.0.0.1:8765'
print '首次请到「模型设置」验证个人模型，选稿后核对发送范围。退出请在此窗口按 Control + C。'
exec .venv/bin/python -B -m server.app --root data-user --host 127.0.0.1 --port 8765 --open
