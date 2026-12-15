#!/usr/bin/env bash
# Run the test suite inside the worker image (Linux, Python 3.12), the same
# environment the agent runs in. Works from Windows (Git Bash), macOS and Linux.
#   bash scripts/test-in-docker.sh            # whole suite
#   bash scripts/test-in-docker.sh tests/test_budget_caps.py -x
set -euo pipefail
cd "$(dirname "$0")/.."
IMAGE="${IMAGE:-issueforge-worker:dev}"
if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
  docker build -f docker/worker.Dockerfile -t "$IMAGE" .
fi
# Copy the checkout into a container-local directory so the tests see real
# Linux file permissions instead of a Windows bind mount. The local .env is
# left out: it holds real keys, and its settings (MAX_USD, allowlists) would
# leak into tests that read the environment.
MSYS_NO_PATHCONV=1 docker run --rm -v "$(pwd):/src:ro" -w /tmp \
  -e PYTHONDONTWRITEBYTECODE=1 "$IMAGE" \
  sh -c 'cp -r /src /tmp/repo && rm -f /tmp/repo/.env && cd /tmp/repo && python -m pytest -q -p no:cacheprovider "$@"' _ "$@"
