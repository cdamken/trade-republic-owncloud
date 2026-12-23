#!/usr/bin/env bash
# =============================================================================
# deploy.sh — sync Trade-Republic-owncloud to cloud.damken.com (s6)
#
# Python runtime (since the move to one shared Trade Republic session):
#   - This app does NOT install the tr-trade-api library. It runs on the runtime
#     shared by the Trade Republic apps, /var/www/owncloud/apps/tr_common/python
#     (.venv + .pw-browsers), which ONLY the tr_trade deploy writes
#     (`deploy.sh --lib` in trade-republic-trade-owncloud).
#   - Before the app is touched, python/check_runtime.py runs against that
#     runtime on the server. If the library there lacks anything
#     fetch_wrapper.py uses, the deploy stops: update the shared runtime first.
#   - An own venv (python/.venv, built by python/bootstrap.sh) is only a way
#     back; TrService::pickRuntimeDir() prefers tr_common.
#
# Moving parts:
#
#   1. RUNTIME CHECK → tr_common has a library this app can use (read-only).
#
#   2. THE APP   →  /var/www/owncloud/apps/trade_republic/
#                   (PHP controllers, JS, CSS, templates, python/ wrapper)
#                   The server rsync is INTENTIONALLY without --delete.
#
#   3. CACHE     →  ownCloud appends ?v=<hash> to asset URLs, derived from
#                   <version> in appinfo/info.xml. Bump + occ app:enable to
#                   drop stale cached JS/CSS. The .htaccess forces no-cache too.
#
# Pre-deploy gates (verify_dom_ids.py + verify_wiring.py + unittest) are
# mandatory; bypass only to debug the verifier itself (--skip-verify).
#
# Usage:
#   ./scripts/deploy.sh                       # runtime check + app, no version bump
#   ./scripts/deploy.sh --bump patch          # also bump 0.1.x → 0.1.(x+1)
#   ./scripts/deploy.sh --skip-verify         # skip pre-deploy gates (DON'T)
# =============================================================================

set -euo pipefail

# ---------- paths / hosts (edit if the deploy topology moves) ----------
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_ID="trade_republic"
LOCAL_OC_APPS="${LOCAL_OC_APPS:-${HOME}/damkencloud/oc_Apps/${APP_ID}}"

# s6 = cloud.damken.com:2222 (the live server since 2026-11-13). snoopy5 is
# FROZEN — never deploy there. See Trade-Republic-owncloud/CLAUDE.md.
SERVER_HOST="${SERVER_HOST:-carlos@cloud.damken.com}"
SERVER_PORT="${SERVER_PORT:-2222}"
SERVER_KEY="${SERVER_KEY:-${HOME}/.ssh/id_ed25519}"

SERVER_APP_DIR="/var/www/owncloud/apps/${APP_ID}"
# The runtime shared by the Trade Republic apps (written by the tr_trade deploy).
SERVER_RUNTIME_PY="${SERVER_RUNTIME_PY:-/var/www/owncloud/apps/tr_common/python/.venv/bin/python}"
SERVER_OCC="/var/www/owncloud/occ"

SSH_OPTS=(-A -i "${SERVER_KEY}" -p "${SERVER_PORT}")
RSYNC_SSH="ssh -A -i ${SERVER_KEY} -p ${SERVER_PORT}"

# ---------- flags ----------
DO_APP=1
DO_BUMP=""
SKIP_VERIFY=0

usage() {
  cat <<EOF
Usage: ${0##*/} [options]

Sync Trade-Republic-owncloud to cloud.damken.com (s6). The Python library
(tr-trade-api) is NOT installed from here: the app uses the shared runtime
apps/tr_common/python, written by the tr_trade deploy.

Options:
  --app / --no-app         Deploy the app (default: yes)
  --bump LEVEL             Bump <version> in appinfo/info.xml (patch|minor|major)
  --skip-verify            Skip the pre-deploy gates (debugging only)
  -h, --help               Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --app)         DO_APP=1; shift ;;
    --no-app)      DO_APP=0; shift ;;
    --lib)         echo "--lib is gone: the library lives in apps/tr_common and is installed by the tr_trade deploy (deploy.sh --lib there)." >&2; exit 2 ;;
    --no-lib)      shift ;;  # accepted for old habits; this script never installs the library
    --bump)        DO_BUMP="${2:-}"; shift 2 ;;
    --skip-verify) SKIP_VERIFY=1; shift ;;
    -h|--help)     usage; exit 0 ;;
    *)             echo "Unknown flag: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# ---------- pretty output ----------
say() { printf '\033[1;36m▸ %s\033[0m\n' "$*"; }
ok()  { printf '\033[1;32m✓ %s\033[0m\n' "$*"; }
warn(){ printf '\033[1;33m! %s\033[0m\n' "$*"; }
die() { printf '\033[1;31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

# ---------- pre-flight ----------
[[ -d "$REPO_ROOT/.git" ]] || die "REPO_ROOT does not look like a git repo: $REPO_ROOT"
[[ -f "$REPO_ROOT/appinfo/info.xml" ]] || die "appinfo/info.xml not found"
[[ -f "$SERVER_KEY" ]] || die "SSH key not found at $SERVER_KEY"
# ---------- step 0: pre-deploy gates ----------
if [[ $DO_APP -eq 1 ]] && [[ $SKIP_VERIFY -eq 0 ]]; then
  say "Pre-deploy: verify DOM-ID sync (scripts/verify_dom_ids.py)"
  python3 "${REPO_ROOT}/scripts/verify_dom_ids.py" || die "DOM-ID check failed."
  say "Pre-deploy: verify JS wiring (scripts/verify_wiring.py)"
  python3 "${REPO_ROOT}/scripts/verify_wiring.py" || die "JS wiring check failed."
  if [[ -d "${REPO_ROOT}/tests" ]]; then
    say "Pre-deploy: unit tests (python3 -m unittest)"
    (cd "${REPO_ROOT}" && python3 -m unittest discover -s tests >/dev/null 2>&1) \
      || die "Tests failed. Run 'python3 -m unittest discover -s tests -v'."
    if command -v php >/dev/null 2>&1; then
      say "Pre-deploy: PHP tests (tests/*_test.php)"
      for t in "${REPO_ROOT}"/tests/*_test.php; do
        php "$t" >/dev/null 2>&1 || die "PHP test failed: php ${t#"${REPO_ROOT}/"}"
      done
    fi
  fi
  ok "All pre-deploy checks green"
fi

# ---------- step 0b: the shared runtime must be usable by THIS code ----------
# Read-only: pipes python/check_runtime.py into the shared runtime's Python on
# the server. Runs BEFORE the version bump and the sync, so a runtime that is
# too old leaves the server and the repo untouched.
if [[ $DO_APP -eq 1 ]]; then
  say "Checking the shared runtime on the server (${SERVER_RUNTIME_PY})"
  ssh "${SSH_OPTS[@]}" "$SERVER_HOST" "sudo -u www-data ${SERVER_RUNTIME_PY} -" \
      < "${REPO_ROOT}/python/check_runtime.py" \
    || die "The shared runtime is missing or its tr-trade-api is too old for this app. Update it with the tr_trade deploy (deploy.sh --lib), then retry."
  ok "Shared runtime has everything fetch_wrapper.py uses"
fi

# ---------- step 1: optional version bump ----------
if [[ -n "$DO_BUMP" ]]; then
  case "$DO_BUMP" in patch|minor|major) ;; *)
    die "--bump must be one of: patch, minor, major (got: $DO_BUMP)" ;;
  esac
  say "Bumping app version ($DO_BUMP) in appinfo/info.xml"
  cur=$(grep -oE '<version>[^<]+</version>' "$REPO_ROOT/appinfo/info.xml" | head -1 | sed 's/<[^>]*>//g')
  [[ -n "$cur" ]] || die "Could not read current version from appinfo/info.xml"
  IFS=. read -r maj min pat <<< "$cur"
  case "$DO_BUMP" in
    patch) pat=$((pat + 1)) ;;
    minor) min=$((min + 1)); pat=0 ;;
    major) maj=$((maj + 1)); min=0; pat=0 ;;
  esac
  new="${maj}.${min}.${pat}"
  tmp=$(mktemp)
  sed "s|<version>${cur}</version>|<version>${new}</version>|" "$REPO_ROOT/appinfo/info.xml" > "$tmp"
  mv "$tmp" "$REPO_ROOT/appinfo/info.xml"
  ok "Version: $cur → $new"
  warn "Don't forget to commit this version bump in git."
fi

# ---------- step 2: sync app → local oc_Apps + server ----------
# The server rsync has NO --delete and EXCLUDES python/.venv + python/.playwright
# + python/lib-src, so it never touches an own runtime that may still be there.
if [[ $DO_APP -eq 1 ]]; then
  say "Syncing app source → local oc_Apps copy ($LOCAL_OC_APPS)"
  mkdir -p "$LOCAL_OC_APPS"
  rsync -a --delete \
        --exclude='.git/' --exclude='.gitignore' --exclude='.DS_Store' \
        --exclude='__pycache__/' --exclude='*.pyc' \
        --exclude='node_modules/' --exclude='/vendor/' \
        --exclude='.scrapped/' \
        --exclude='python/.venv/' --exclude='python/.playwright/' --exclude='python/lib-src/' \
        "$REPO_ROOT/" "$LOCAL_OC_APPS/"
  ok "Local copy in sync"

  say "Syncing app → server (${SERVER_APP_DIR}) [no --delete]"
  # openrsync (macOS) supports neither --chown nor GNU-style --chmod (D/F
  # prefixes), so on that sender we pass no perm flags and let sudo rsync write
  # as root; the server-side chown -R below fixes ownership before occ upgrade.
  CHOWN_FLAGS=()
  if ! rsync --version 2>&1 | grep -qi 'openrsync'; then
    CHOWN_FLAGS=(--chown=www-data:www-data --chmod=D750,F640)
  fi
  rsync -a -e "$RSYNC_SSH" --rsync-path="sudo rsync" \
        ${CHOWN_FLAGS[@]+"${CHOWN_FLAGS[@]}"} \
        --exclude='.git/' --exclude='__pycache__/' --exclude='*.pyc' \
        --exclude='python/.venv/' --exclude='python/.playwright/' --exclude='python/lib-src/' \
        "$LOCAL_OC_APPS/" "${SERVER_HOST}:${SERVER_APP_DIR}/"
  ok "Server app in sync"

  say "Fix owner + occ upgrade + maintenance:mode --off (together; bumping <version> locks the server)"
  # chown first (idempotent when --chown already ran; essential on the openrsync
  # path where sudo rsync wrote files as root). Then upgrade. chown -R changes
  # ownership only, never mode bits, so Playwright's node +x survives it.
  ssh "${SSH_OPTS[@]}" "$SERVER_HOST" "
    sudo chown -R www-data:www-data ${SERVER_APP_DIR}
    sudo -u www-data php ${SERVER_OCC} upgrade 2>&1 | tail -3 || true
    sudo -u www-data php ${SERVER_OCC} maintenance:mode --off 2>&1 | tail -1 || true
  "
  ok "ownCloud upgrade done"
fi

# ---------- step 3: cache invalidation ----------
if [[ $DO_APP -eq 1 ]] || [[ -n "$DO_BUMP" ]]; then
  say "Invalidating ownCloud asset cache (occ app:enable ${APP_ID})"
  ssh "${SSH_OPTS[@]}" "$SERVER_HOST" \
    "sudo -u www-data php ${SERVER_OCC} app:enable ${APP_ID}" | tail -3
  ok "App re-enabled"

  say "Reading version reported by occ"
  srv_ver=$(ssh "${SSH_OPTS[@]}" "$SERVER_HOST" "
    sudo -u www-data php ${SERVER_OCC} app:list 2>/dev/null \
      | awk '/^  - ${APP_ID}:/{found=1} found && /Version:/{print \$NF; exit}'
  ")
  ok "App version on server: ${srv_ver}"
fi

echo
ok "Deploy complete."
echo "   Open: https://cloud.damken.com/index.php/apps/${APP_ID}/"
