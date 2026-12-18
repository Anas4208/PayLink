#!/usr/bin/env bash
# Run setup and then bring up the Docker Compose stack.
set -euo pipefail

./scripts/setup.sh
docker compose up --build
