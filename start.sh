#!/usr/bin/env bash
# My Factory — clean, install, check and start.
#
#   ./start.sh            install deps, initialise ~/.factory, run checks, show CLI help
#   ./start.sh --no-test  skip the test suite
#   ./start.sh --global   also install the `factory` command system-wide (uv tool; re-run after updates)
#   ./start.sh --serve    finish by starting the server + dashboard on http://127.0.0.1:4600
#   ./start.sh --no-stop  leave a running factory server alone (the factory's install command:
#                         it runs inside that server, after merging a task into main)
#
# Follows ~/templates/start.sh (clean → install → build → start), adapted to this
# uv-managed Python project with a React dashboard (dashboard/, built into the package).
set -euo pipefail

cd "$(dirname "$0")"

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'
ok()   { echo -e "${GREEN}✓${NC} $*"; }
info() { echo -e "${YELLOW}•${NC} $*"; }
fail() { echo -e "${RED}✗${NC} $*" >&2; exit 1; }

RUN_TESTS=1; GLOBAL=0; SERVE=0; STOP=1
for arg in "$@"; do
  case "$arg" in
    --no-test) RUN_TESTS=0 ;;
    --global)  GLOBAL=1 ;;
    --serve)   SERVE=1 ;;
    --no-stop) STOP=0 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) fail "unknown option: $arg" ;;
  esac
done

PORT="${FACTORY_PORT:-4600}"

# 1. Prerequisites
command -v uv >/dev/null || fail "uv not found — install: curl -LsSf https://astral.sh/uv/install.sh | sh"
command -v git >/dev/null || fail "git not found"
if docker info >/dev/null 2>&1; then ok "Docker is running"; else info "Docker is not running (needed from M2: open -a Docker)"; fi

# 2. Clean: free the server port if something we started is still listening
if [ "$STOP" = 0 ]; then
  info "Leaving any factory server on :$PORT running (--no-stop)"
elif PIDS=$(lsof -ti tcp:"$PORT" -sTCP:LISTEN 2>/dev/null) && [ -n "$PIDS" ]; then
  if ps -o command= -p $PIDS | grep -q "factory"; then
    info "Stopping previous factory server on :$PORT"; kill $PIDS || true
  else
    info "Port $PORT is used by another program — leaving it alone"
  fi
fi

# 3. Install
uv sync --quiet
# macOS can mark the editable-install .pth files hidden; Python 3.12.7+ skips hidden .pth files.
# `uv run factory` re-applies the flag (uv quirk), so this script calls .venv/bin/factory directly.
unhide_pth() { find .venv/lib -maxdepth 3 -name '*.pth' -exec chflags nohidden {} + 2>/dev/null || true; }
unhide_pth
FACTORY=bin/factory  # wrapper: independent of the hidden .pth issue
ok "Dependencies installed (.venv)"

# The dashboard (served by `factory serve`); needs Node 20+. Skipped if Node is missing.
if command -v npm >/dev/null; then
  (cd dashboard && { [ -d node_modules ] && [ node_modules -nt package-lock.json ] || npm ci --no-fund --no-audit --silent; } \
    && npm run build --silent >/dev/null)
  ok "Dashboard built (src/factory/server/static)"
else
  info "npm not found: the dashboard is not built (install Node 20+); the API still works"
fi

if [ "$GLOBAL" = 1 ]; then
  # Non-editable on purpose: it needs no .pth file, so the macOS hidden-flag issue can't break it.
  uv tool install . --reinstall --quiet
  ok "Installed global command: $(command -v factory || echo '~/.local/bin/factory')"
fi

# 4. Build / initialise state
"$FACTORY" init
"$FACTORY" config validate

# 5. Checks
if [ "$RUN_TESTS" = 1 ]; then
  uv run ruff check src tests
  uv run mypy
  uv run pytest --cov --cov-report=term:skip-covered
  ok "Lint, types and tests passed"
fi

# 6. Start
echo
unhide_pth
if [ "$SERVE" = 1 ]; then
  exec "$FACTORY" serve --port "$PORT" --open
fi
"$FACTORY" --help
