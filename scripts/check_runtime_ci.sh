#!/usr/bin/env bash
set -euo pipefail
umask 077

: "${HOST_PYTHON:?set the host CPython 3.11 executable}"
: "${APP_PYTHON:?set the application CPython executable}"
: "${TEST_VERSION:?set the runtime to run the suite under}"
"$HOST_PYTHON" -I -c 'import sys; assert sys.version_info[:2] == (3, 11)'
"$APP_PYTHON" -I -c '
import sys, sysconfig
expected = tuple(map(int, sys.argv[1].split(".")))
assert sys.version_info == (*expected, "final", 0)
assert sys._is_gil_enabled() and not sysconfig.get_config_var("Py_GIL_DISABLED")
' "$(cat .python-version)"
case "$TEST_VERSION" in
  3.11) python="$HOST_PYTHON" ;;
  "$(cat .python-version)") python="$APP_PYTHON" ;;
  *) exit 1 ;;
esac

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
export LOCAL_DATA_DIR="$work/data" PYTHON_DOTENV_DISABLED=1
export TEST_HOST_PYTHON="$HOST_PYTHON" TEST_APP_PYTHON="$APP_PYTHON"
printf 'CI source %s, architecture %s, %s\n' "$(git rev-parse HEAD)" "$(uname -m)" "$(getconf GNU_LIBC_VERSION)"
"$python" -I -c 'import platform, sqlite3, sysconfig; print(platform.python_version(), sysconfig.get_config_var("SOABI"), sqlite3.sqlite_version)'
sha256sum "$(readlink -f "$python")"
for profile in prod dev; do
  requirements=requirements.txt
  if [[ "$profile" == dev ]]; then requirements=requirements-dev.txt; fi
  "$python" -m venv "$work/$profile"
  venv_python="$work/$profile/bin/python"
  /usr/bin/time -f "$profile install peak RSS (KiB): %M" \
    "$venv_python" -m pip install --only-binary=:all: --report "$work/$profile.json" -r "$requirements"
  du -sh "$work/$profile"
  "$venv_python" -m pip check
  "$HOST_PYTHON" -I - "$work/$profile.json" "$profile" <<'PY'
import hashlib
import json
import sys

with open(sys.argv[1]) as report:
    packages = json.load(report)["install"]
inventory = sorted(
    (item["metadata"]["name"], item["metadata"]["version"],
     item["download_info"]["archive_info"]["hashes"]["sha256"])
    for item in packages
)
print(f"{sys.argv[2]} wheel inventory (distribution, version, SHA256):")
for entry in inventory:
    print(*entry)
print("Wheel inventory SHA256:", hashlib.sha256(json.dumps(inventory).encode()).hexdigest())
PY
done

bash -n scripts/deploy.sh
"$venv_python" -m py_compile bot.py scripts/deploy_transaction.py
"$venv_python" -c "import bot; assert callable(bot.main); assert bot.AI_GATEWAY_CHAT_PATH == '/chat'; assert bot.AI_GATEWAY_STREAM_PATH == '/generate_stream'"
"$venv_python" -m pytest -q -ra --basetemp "$work/pytest"
