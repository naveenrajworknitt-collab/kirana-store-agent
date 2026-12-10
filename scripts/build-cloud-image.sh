#!/usr/bin/env bash
# Build locally. This script never uploads an image.
set -euo pipefail
if [[ $# != 1 ]]; then
  echo "Usage: bash scripts/build-cloud-image.sh IMAGE_TAG" >&2; exit 2
fi
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
context=$(mktemp -d)
trap 'rm -rf -- "$context"' EXIT
# A temporary Linux filesystem avoids Docker Desktop's WSL-mount context issues.
tar -C "$root" --exclude-vcs --exclude='__pycache__' --exclude='*.egg-info' \
  --exclude='.env*' --exclude='*.pem' --exclude='*.key' --exclude='*.db' \
  --exclude='*.sqlite*' --exclude='*credentials*.json' --exclude='service-account*.json' --exclude='gcloud-key*.json' \
  -cf "$context/app.tar" Dockerfile .dockerignore pyproject.toml README.md requirements-cloud.txt src/kirana
docker build --platform linux/amd64 --tag "$1" - < "$context/app.tar"
