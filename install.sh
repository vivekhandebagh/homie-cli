#!/usr/bin/env bash
# Homie Compute installer for macOS and Linux.
#
#   curl -fsSL https://raw.githubusercontent.com/vivekhandebagh/homie-cli/shabd-main/install.sh | bash
#   curl -fsSL .../install.sh | bash -s -- --secret YOUR_GROUP_SECRET --name yourname
#
# Installs the `homie` command in its own environment (uv, pipx, or a venv
# under ~/.homie-cli), so it never touches your system Python.
#
# Environment overrides:
#   HOMIE_REF     git branch or tag to install (default: shabd-main)
#   HOMIE_SOURCE  install from this path or URL instead of GitHub

set -euo pipefail

REPO="vivekhandebagh/homie-cli"
REF="${HOMIE_REF:-shabd-main}"
SOURCE="${HOMIE_SOURCE:-https://github.com/${REPO}/archive/refs/heads/${REF}.zip}"
if [ -e "$SOURCE" ]; then
  SOURCE="$(cd "$SOURCE" && pwd)"   # local checkout
  SOURCE_URL="file://$SOURCE"
else
  SOURCE_URL="$SOURCE"
fi
VENV_DIR="$HOME/.homie-cli/venv"
BIN_DIR="$HOME/.local/bin"

SECRET=""
NAME=""
while [ $# -gt 0 ]; do
  case "$1" in
    --secret) SECRET="${2:-}"; shift 2 ;;
    --name)   NAME="${2:-}"; shift 2 ;;
    -h|--help)
      sed -n '2,14p' "$0" 2>/dev/null || true; exit 0 ;;
    *) # bare argument = secret, like the old installer
      SECRET="$1"; shift ;;
  esac
done

if [ -t 1 ]; then
  G=$'\033[0;32m'; Y=$'\033[1;33m'; R=$'\033[0;31m'; D=$'\033[2m'; N=$'\033[0m'
else
  G=""; Y=""; R=""; D=""; N=""
fi
ok()   { echo "${G}✓${N} $*"; }
warn() { echo "${Y}!${N} $*"; }
die()  { echo "${R}✗${N} $*" >&2; exit 1; }

echo
echo "🏠 Homie Compute installer"
echo "${D}source: ${SOURCE}${N}"
echo

# ---------------------------------------------------------------- Python
# A Python 3.10+ that isn't the macOS stub that pops up an Xcode dialog
find_python() {
  for py in python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$py" >/dev/null 2>&1 && "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
      command -v "$py"; return 0
    fi
  done
  return 1
}

# ---------------------------------------------------------------- Install
installed=""
if command -v uv >/dev/null 2>&1; then
  echo "Installing with uv..."
  # uv downloads a suitable Python by itself if this machine doesn't have one
  uv tool install --quiet --force --python ">=3.10" "homie-compute @ ${SOURCE_URL}" >/dev/null
  installed="uv"
elif command -v pipx >/dev/null 2>&1 && PY="$(find_python)"; then
  echo "Installing with pipx..."
  pipx install --force --python "$PY" "$SOURCE" >/dev/null
  installed="pipx"
elif PY="$(find_python)"; then
  echo "Installing into $VENV_DIR ..."
  mkdir -p "$(dirname "$VENV_DIR")" "$BIN_DIR"
  "$PY" -m venv --clear "$VENV_DIR" || die "Couldn't create a virtual environment. On Debian/Ubuntu: sudo apt install python3-venv"
  "$VENV_DIR/bin/python" -m pip install --quiet --disable-pip-version-check --upgrade pip
  "$VENV_DIR/bin/python" -m pip install --quiet --disable-pip-version-check "$SOURCE"
  ln -sf "$VENV_DIR/bin/homie" "$BIN_DIR/homie"
  installed="venv"
else
  # No usable Python (stock macOS has 3.9): uv brings its own
  echo "No Python 3.10+ found; installing uv (it brings its own Python)..."
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1 || true
  UV=""
  for candidate in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv"; do
    [ -x "$candidate" ] && UV="$candidate" && break
  done
  [ -n "$UV" ] || die "Couldn't install uv. Install Python 3.11+ (https://www.python.org/downloads/) and run this again."
  "$UV" tool install --quiet --force --python ">=3.10" "homie-compute @ ${SOURCE_URL}" >/dev/null
  installed="uv"
fi
ok "Installed homie (${installed})"

# Find the command even if its folder isn't on PATH yet
HOMIE="$(command -v homie 2>/dev/null || true)"
if [ -z "$HOMIE" ]; then
  for candidate in "$BIN_DIR/homie" "$HOME/.local/bin/homie"; do
    [ -x "$candidate" ] && HOMIE="$candidate" && break
  done
  [ -n "$HOMIE" ] || die "Installed, but couldn't find the homie command."
  case "${SHELL:-}" in
    */zsh)  RC="$HOME/.zshrc" ;;
    */bash) RC="$HOME/.bashrc"; [ "$(uname)" = "Darwin" ] && RC="$HOME/.bash_profile" ;;
    *)      RC="your shell profile" ;;
  esac
  warn "$(dirname "$HOMIE") isn't on your PATH yet."
  echo "  Add this line to $RC, then open a new terminal:"
  echo "    export PATH=\"$(dirname "$HOMIE"):\$PATH\""
  [ "$installed" = "uv" ] && echo "  (or run: uv tool update-shell)"
fi

# ---------------------------------------------------------------- Docker
if ! command -v docker >/dev/null 2>&1; then
  warn "Docker isn't installed. You can send jobs without it, but sharing this machine needs it:"
  echo "    https://www.docker.com/products/docker-desktop/"
elif ! docker info >/dev/null 2>&1; then
  warn "Docker is installed but not running. Start Docker Desktop before 'homie up'."
else
  ok "Docker running"
fi

# ---------------------------------------------------------------- Setup
echo
args=(setup --yes)
[ -n "$NAME" ] && args+=(--name "$NAME")
[ -n "$SECRET" ] && args+=(--secret "$SECRET")
if [ -n "$SECRET" ] || [ ! -t 0 ]; then
  # Piped from curl (no keyboard) or secret given: don't prompt
  "$HOMIE" "${args[@]}" || true
  if [ -z "$SECRET" ]; then
    echo
    warn "No group secret given. If friends already have one, run: homie setup --secret THEIR_SECRET"
  fi
else
  "$HOMIE" setup || true
fi

echo
echo "${G}Done.${N} Next: ${D}homie up${N} to share this machine, ${D}homie peers${N} to see who's online."
