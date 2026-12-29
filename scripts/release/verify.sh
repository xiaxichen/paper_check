#!/bin/zsh
set -euo pipefail
umask 077
here=$0:A:h
exec "$here/../../papercheck/.venv/bin/python" -IBu "$here/verify.py" "$@"
