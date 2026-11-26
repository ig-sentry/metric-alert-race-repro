#!/usr/bin/env bash
# Run the repro test inside a getsentry/sentry checkout.
#
#   SENTRY_DIR=/path/to/sentry ./run.sh pytest [extra pytest args]
#
# SENTRY_DIR must be a getsentry/sentry checkout set up with devenv (.venv
# present) and with its dev services running (`devservices up`). The test file
# is copied in, run, and removed again, so `git status` in SENTRY_DIR stays
# clean. Exit 0 means every test passed. The tests assert today's buggy
# behavior, so "passed" means "the bug is there".
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
test_file="test_repro_late_metric_opening.py"

if [ -z "${SENTRY_DIR:-}" ]; then
  echo "Set SENTRY_DIR to a getsentry/sentry checkout: SENTRY_DIR=~/code/sentry ./run.sh pytest" >&2
  exit 2
fi
sentry_dir="$(cd "$SENTRY_DIR" && pwd)"
dest_dir="$sentry_dir/tests/sentry/workflow_engine"
dest="$dest_dir/$test_file"

if [ ! -d "$sentry_dir/src/sentry" ] || [ ! -d "$dest_dir" ]; then
  echo "$sentry_dir does not look like a getsentry/sentry checkout (src/sentry or tests/sentry/workflow_engine is missing)." >&2
  exit 2
fi
if [ ! -x "$sentry_dir/.venv/bin/pytest" ]; then
  echo "$sentry_dir/.venv/bin/pytest is missing. Set the checkout up first: run 'devenv sync' in it." >&2
  exit 2
fi
if [ -e "$dest" ]; then
  echo "$dest already exists. Remove it first; this script will not overwrite it." >&2
  exit 2
fi

status_before="$(git -C "$sentry_dir" status --porcelain 2>/dev/null || true)"

cleanup() {
  rm -f "$dest"
  rm -f "$dest_dir/__pycache__/${test_file%.py}".*.pyc 2>/dev/null || true
  local status_after
  status_after="$(git -C "$sentry_dir" status --porcelain 2>/dev/null || true)"
  if [ "$status_before" != "$status_after" ]; then
    echo "Warning: git status in $sentry_dir changed during the run:" >&2
    git -C "$sentry_dir" status --short >&2 || true
  fi
}
trap cleanup EXIT

cp "$here/$test_file" "$dest"
cd "$sentry_dir"

set +e
.venv/bin/pytest "tests/sentry/workflow_engine/$test_file" -p no:cacheprovider -v "$@"
code=$?
set -e

echo
if [ "$code" -eq 0 ]; then
  echo "All tests passed: they assert the buggy behavior, so the bug is present in this checkout."
else
  echo "pytest exited with $code. A failed assertion means the behavior changed (the bug may be fixed)."
  echo "Connection errors mean the dev services are not up: run 'devservices up' in $sentry_dir."
fi
exit "$code"
