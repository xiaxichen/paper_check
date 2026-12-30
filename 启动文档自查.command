#!/bin/zsh
# 与工作区版文档自查.app 共用当前源码及 papercheck/data-user/。
set -eu
umask 077
cd -- "${0:A:h}/papercheck"
if [[ ! -x .venv/bin/python ]]; then
  print '请先按 papercheck/README.md 安装本机运行环境。'
  exit 1
fi
version=$(.venv/bin/python -EsB -c 'from server import __version__; print(__version__)')
print "文档自查工作台  $version  http://127.0.0.1:8765"
print '请先验证并选用模型，选稿后确认送审范围。退出请在此窗口按 Control + C。'
exec .venv/bin/python -EsB -m server.app --root data-user --host 127.0.0.1 --port 8765 --open
