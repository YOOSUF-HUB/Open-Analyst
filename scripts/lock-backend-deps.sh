#!/usr/bin/env sh
# Regenerate the backend dependency lock files (decision Q16).
#
# Resolves apps/backend/pyproject.toml with pip-tools inside python:3.12-slim,
# the same interpreter and platform as CI and apps/backend/Dockerfile, and
# writes hashed, fully pinned requirements.lock (runtime) and
# requirements-dev.lock (runtime + dev).  Run it after changing dependencies
# in pyproject.toml, and commit both lock files.  Requires Docker.
set -eu

BACKEND_DIR="$(cd "$(dirname "$0")/../apps/backend" && pwd)"

docker run --rm -v "$BACKEND_DIR":/src -w /src \
  -e CUSTOM_COMPILE_COMMAND="scripts/lock-backend-deps.sh" \
  python:3.12-slim sh -c '
    pip install --quiet --root-user-action=ignore "pip-tools>=7.4,<8" &&
    pip-compile --quiet --strip-extras --generate-hashes --allow-unsafe \
      --output-file=requirements.lock pyproject.toml &&
    pip-compile --quiet --strip-extras --generate-hashes --allow-unsafe \
      --extra=dev --output-file=requirements-dev.lock pyproject.toml
  '
echo "Wrote apps/backend/requirements.lock and apps/backend/requirements-dev.lock"
