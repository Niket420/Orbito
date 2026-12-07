#!/bin/bash
# Orbito installer: builds Orbito from source on this Mac and installs it.
#
#   curl -fsSL https://raw.githubusercontent.com/Niket420/inferenceEngine/main/website/install.sh | bash
#
# 1. Checks this Mac (Apple Silicon, macOS 14+, Xcode Command Line Tools, Python 3.11+).
# 2. Fetches the source into ~/.orbito/src (a shallow git checkout).
# 3. Builds Orbito.app and gives its backend a private Python environment.
# 4. Installs it into /Applications (or ~/Applications) and opens it.
#
# Run it again to update. It never uses sudo and touches nothing outside ~/.orbito and
# the installed app. Build output goes to ~/.orbito/install.log.
#
# Options (environment variables):
#   ORBITO_REPO   git URL or local path to build from   (default: the GitHub repo)
#   ORBITO_REF    branch or tag                          (default: main)
#   ORBITO_HOME   where the source and log live          (default: ~/.orbito)
#   ORBITO_DEST   folder to install into                 (default: /Applications)

# Everything runs inside main(), called on the last line, so a download cut off halfway
# through `curl | bash` runs nothing at all.
set -euo pipefail

REPO="${ORBITO_REPO:-https://github.com/Niket420/inferenceEngine.git}"
REF="${ORBITO_REF:-main}"
HOME_DIR="${ORBITO_HOME:-$HOME/.orbito}"
SRC="$HOME_DIR/src"
LOG="$HOME_DIR/install.log"
APP_NAME="Orbito"

bold=$'\033[1m'; dim=$'\033[2m'; orange=$'\033[38;5;208m'; red=$'\033[31m'; reset=$'\033[0m'
step() { printf "%s→%s %s\n" "$orange" "$reset" "$*"; }
note() { printf "%s  %s%s\n" "$dim" "$*" "$reset"; }
fail() { printf "\n%s✗ %s%s\n" "$red" "$*" "$reset" >&2; exit 1; }

# Runs a command with its output in the log; on failure shows the end of the log.
logged() {
  if ! "$@" >>"$LOG" 2>&1; then
    printf "\n%sLast lines of %s:%s\n" "$dim" "$LOG" "$reset" >&2
    tail -n 25 "$LOG" >&2
    fail "Step failed: $*"
  fi
}

find_python() {
  local candidate
  for candidate in python3.13 python3.12 python3.11 /opt/homebrew/bin/python3 /usr/local/bin/python3 python3; do
    if command -v "$candidate" >/dev/null 2>&1 &&
       "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
      command -v "$candidate"
      return 0
    fi
  done
  return 1
}

check_mac() {
  [[ "$(uname -s)" == "Darwin" ]] || fail "Orbito runs on macOS only."
  [[ "$(uname -m)" == "arm64" ]] || fail "Orbito needs a Mac with Apple Silicon (M1 or newer)."
  local major
  major="$(sw_vers -productVersion | cut -d. -f1)"
  (( major >= 14 )) || fail "Orbito needs macOS 14 Sonoma or later (this Mac has $(sw_vers -productVersion))."

  if ! xcode-select -p >/dev/null 2>&1 || ! command -v swift >/dev/null 2>&1; then
    xcode-select --install >/dev/null 2>&1 || true
    fail "Orbito is built with Apple's Command Line Tools. Finish the install window that just opened, then run this again."
  fi
  command -v git >/dev/null 2>&1 || fail "git is missing. Install the Command Line Tools (xcode-select --install)."

  PYTHON="$(find_python)" ||
    fail "Orbito needs Python 3.11 or newer. Install it with 'brew install python@3.12' or from python.org, then run this again."
  note "Python: $("$PYTHON" --version 2>&1), Swift: $(swift --version 2>/dev/null | head -1 | sed -E 's/.*Swift version ([0-9.]+).*/\1/')"
}

fetch_source() {
  if [[ -d "$SRC/.git" ]]; then
    step "Updating the source…"
    logged git -C "$SRC" fetch --depth 1 origin "$REF"
    logged git -C "$SRC" checkout --force FETCH_HEAD
  else
    [[ ! -e "$SRC" ]] || fail "$SRC exists but isn't a git checkout. Move it away and run this again."
    step "Downloading the source…"
    logged git clone --depth 1 --branch "$REF" "$REPO" "$SRC"
  fi
  note "Version $(git -C "$SRC" rev-parse --short HEAD)"
}

build_app() {
  step "Building Orbito (a few minutes the first time)…"
  logged "$SRC/scripts/package.sh"
  BUILT="$SRC/build/$APP_NAME.app"
  [[ -d "$BUILT" ]] || fail "The build finished without producing $APP_NAME.app. See $LOG."

  # The backend runs from inside the app, with its own Python environment there.
  # --copies keeps every file inside the bundle, which code signing requires.
  step "Setting up the speech and planning backend…"
  local backend="$BUILT/Contents/Resources/backend"
  logged "$PYTHON" -m venv --copies "$backend/.venv"
  logged "$backend/.venv/bin/python" -m pip install --upgrade pip
  logged "$backend/.venv/bin/python" -m pip install "$SRC/backend[speech]"

  # The bundle changed, so sign it again (ad hoc: enough for macOS to track permissions).
  logged codesign --force --deep --sign - "$BUILT"
}

install_app() {
  local dest_dir="${ORBITO_DEST:-/Applications}"
  if [[ ! -w "$dest_dir" ]]; then
    dest_dir="$HOME/Applications"
    mkdir -p "$dest_dir"
  fi
  local dest="$dest_dir/$APP_NAME.app"
  [[ "$dest" == */"$APP_NAME.app" ]] || fail "Unexpected install path: $dest"

  if pgrep -xq "$APP_NAME"; then
    step "Quitting the running Orbito…"
    osascript -e "tell application \"$APP_NAME\" to quit" >/dev/null 2>&1 || true
    for _ in 1 2 3 4 5 6 7 8 9 10; do pgrep -xq "$APP_NAME" || break; sleep 0.5; done
  fi

  step "Installing to $dest…"
  rm -rf "$dest"
  ditto "$BUILT" "$dest"
  INSTALLED="$dest"
}

main() {
  printf "\n%sOrbito installer%s\n\n" "$bold" "$reset"
  mkdir -p "$HOME_DIR"
  : >"$LOG"

  check_mac
  fetch_source
  build_app
  install_app

  if [[ -z "${ORBITO_NO_OPEN:-}" ]]; then open "$INSTALLED"; fi
  printf "\n%s✓ Orbito is installed.%s\n\n" "$bold" "$reset"
  printf "  1. Open %sSettings → AI provider%s and paste a key (OpenAI, Anthropic, Gemini, Groq or OpenRouter).\n" "$bold" "$reset"
  printf "  2. Hold %s⌃ Control + ⌥ Option%s, say what you want, and let go.\n" "$bold" "$reset"
  printf "  3. Allow the microphone and Accessibility when macOS asks.\n\n"
  note "Update: run this command again. Uninstall: delete $INSTALLED and $HOME_DIR."
  note "After an update, macOS may ask for Accessibility access again (the app is signed ad hoc)."
  printf "\n"
}

main "$@"
