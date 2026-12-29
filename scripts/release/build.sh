#!/bin/zsh
# One release always contains both Mac architectures. Dependencies are local
# unless --fetch is given; cache preparation is a separate, explicit operation.
set -euo pipefail
umask 077
here=${0:A:h}
cd "${here:h:h}"
exec papercheck/.venv/bin/python -IB "$here/package.py" "$@"
