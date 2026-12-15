#!/usr/bin/env bash
# Build the hardened sandbox Docker image for the autonomous SWE agent.
# Usage: ./docker/build-sandbox.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

docker build \
  -f "$SCRIPT_DIR/sandbox.Dockerfile" \
  -t issueforge-sandbox:latest \
  "$PROJECT_ROOT"

echo "✅ Sandbox image built: issueforge-sandbox:latest"
echo "   Set SANDBOX_IMAGE=issueforge-sandbox:latest in .env"
