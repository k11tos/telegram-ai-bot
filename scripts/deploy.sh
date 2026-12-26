#!/usr/bin/env bash
set -euo pipefail
umask 077

# Keep this wrapper and deploy_transaction.py from the same reviewed commit.
export PATH="$HOME/.local/bin:$PATH"
if ! command -v python3.11 >/dev/null; then
  echo "[deploy] Python 3.11 is required" >&2
  exit 1
fi
exec python3.11 -I -B "$(dirname -- "${BASH_SOURCE[0]}")/deploy_transaction.py" "$@"
