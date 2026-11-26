#!/usr/bin/env bash
# Entry point.
#   ./run.sh pytest              run the unit-level repro inside a getsentry/sentry checkout
#   ./run.sh live [--keep]       run the live repro against a sentry.io test org
#   ./run.sh teardown            delete what the live run created, stop tunnel and receiver
set -euo pipefail
cd "$(dirname "$0")"

usage() {
  sed -n '3,5p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

find_python() {
  local candidate
  for candidate in python3.13 python3.12 python3.11 python3 python; do
    if command -v "$candidate" >/dev/null 2>&1 &&
      "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      echo "$candidate"
      return 0
    fi
  done
  echo "Python 3.11 or newer is needed and was not found." >&2
  return 1
}

ensure_venv() {
  local venv=live/.venv stamp=live/.venv/.requirements
  if [ ! -x "$venv/bin/python" ]; then
    local python
    python="$(find_python)"
    echo "Creating $venv with $("$python" --version) ..."
    "$python" -m venv "$venv"
  fi
  if ! cmp -s live/requirements.txt "$stamp"; then
    "$venv/bin/python" -m pip install --quiet --disable-pip-version-check -r live/requirements.txt
    cp live/requirements.txt "$stamp"
  fi
}

case "${1:-}" in
  pytest)
    shift
    exec pytest/run.sh "$@"
    ;;
  live | teardown)
    ensure_venv
    exec live/.venv/bin/python -m live "$@"
    ;;
  -h | --help | help)
    usage 0
    ;;
  *)
    usage 1
    ;;
esac
