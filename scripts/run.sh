#!/usr/bin/env bash
# ctrip-train-grab launcher (Git Bash / WSL)
#   ./run.sh G7209 2026-12-15                 <- dry run
#   ./run.sh G7209 2026-12-15 --confirm       <- real purchase
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python "${DIR}/grab.py" "$@"
