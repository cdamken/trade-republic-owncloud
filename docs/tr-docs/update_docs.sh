#!/bin/bash
# =============================================================================
# Trade Republic Docs — Smart Incremental Updater
# =============================================================================
# pytr soporta descarga incremental nativa via `pytr_history`:
#   ANTES de descargar cada PDF, pytr verifica si la URL ya está en el
#   manifest. Si está → skip. Si no está → descarga + agrega al manifest.
#
# Este script lleva además su propio archivo `last_update.date` con la
# fecha de la última corrida exitosa, y le pasa a pytr el número exacto
# de días a escanear (con un buffer de 7 días por seguridad).
#
# USO:
#   ./update_docs.sh           Smart update (default): escanea desde la última fecha
#   ./update_docs.sh full      Re-scan completo (todo el historial)
#   ./update_docs.sh status    Inventario y conteos
# =============================================================================

set -e

PROJECT_DIR="/Users/carlos/damkencloud/Claude/Trade-Republic-Docs"
DATA_DIR="$PROJECT_DIR/DATA"
PYTR_PATH="/Users/carlos/.local/bin/pytr"
HISTORY_FILE="$DATA_DIR/pytr_history"
LAST_UPDATE_FILE="$DATA_DIR/last_update.date"
LOG_FILE="$DATA_DIR/last_update.log"

mkdir -p "$DATA_DIR"
cd "$PROJECT_DIR"

COMMON_FLAGS=(
    --lang en
    --workers 8
    --no-scan-for-duplicates
    --no-dump-raw-data
)

mfa_banner() {
    cat <<'BANNER'

┌──────────────────────────────────────────────────────────────────────┐
│  🔐  TRADE REPUBLIC SECURITY CODE                                    │
│                                                                      │
│  If you see "Code:" below, your session expired. TR needs to verify  │
│  it's you with a 4-digit security code.                              │
│                                                                      │
│  📱 Open the Trade Republic app — push notification with the code.   │
│  💬 No push? Press Enter at the prompt for SMS fallback.             │
│  ⏱  ~60 seconds before the code expires.                             │
└──────────────────────────────────────────────────────────────────────┘

BANNER
}

run_pytr() {
    local last_days=$1
    mfa_banner
    set -o pipefail
    if ! $PYTR_PATH dl_docs "${COMMON_FLAGS[@]}" --last_days "$last_days" "$DATA_DIR" 2>&1 | tee "$LOG_FILE"; then
        echo ""
        echo "❌ pytr dl_docs failed. Common causes:"
        echo "   • Wrong/expired MFA code → re-run; new code will be requested"
        echo "   • Session unauthorized   → ~/.local/bin/pytr login --store_credentials"
        echo "   • Network issue          → check connection and retry"
        echo "   • Full log:              $LOG_FILE"
        exit 1
    fi
    set +o pipefail
    # On success, record today's date as the last successful update
    date +%Y-%m-%d > "$LAST_UPDATE_FILE"
}

smart_update() {
    local buffer=7

    # First run? No last_update.date file → fall back to full re-scan automatically.
    if [ ! -f "$LAST_UPDATE_FILE" ]; then
        echo "🆕 First run detected (no last_update.date)."
        echo "    Falling back to FULL re-scan of the entire timeline."
        full_internal
        return
    fi

    local last_date last_epoch today_epoch days_since days_to_scan
    last_date=$(cat "$LAST_UPDATE_FILE")
    last_epoch=$(date -j -f "%Y-%m-%d" "$last_date" +%s 2>/dev/null) || last_epoch=0
    today_epoch=$(date +%s)
    days_since=$(( (today_epoch - last_epoch) / 86400 ))
    days_to_scan=$(( days_since + buffer ))

    # More than a year since last update? Fall back to full automatically.
    if [ "$days_to_scan" -gt 365 ]; then
        echo "⚠️  More than a year since last update ($days_since days)."
        echo "    Falling back to FULL re-scan to guarantee completeness."
        full_internal
        return
    fi

    echo "🚀 Smart update — last successful run: $last_date ($days_since days ago)"
    echo "    Scanning timeline of the last $days_to_scan days (with $buffer-day buffer)."
    echo "    pytr_history has $(wc -l < "$HISTORY_FILE" 2>/dev/null || echo 0) URLs."
    run_pytr "$days_to_scan"
    summarize
}

# Internal full run (used by both smart_update fallbacks and explicit `full` command)
full_internal() {
    run_pytr 0
    summarize
}

full() {
    echo "⚠️  FULL re-scan — checking entire timeline (slow but verifies completeness)."
    echo "    Use this if pytr_history was lost or you suspect missing documents."
    read -p "Continue? [y/N] " ans
    [[ "$ans" =~ ^[Yy]$ ]] || { echo "Aborted."; exit 0; }
    full_internal
}

status() {
    echo "📊 TRADE REPUBLIC DOCS — STATUS"
    echo "================================"
    echo "Project:     $PROJECT_DIR"
    echo "Data:        $DATA_DIR"
    echo "Total PDFs:  $(find "$DATA_DIR" -type f -name '*.pdf' | wc -l | tr -d ' ')"
    echo "History URLs: $(wc -l < "$HISTORY_FILE" 2>/dev/null | tr -d ' ' || echo 0)"
    echo "Total size:  $(du -sh "$DATA_DIR" 2>/dev/null | cut -f1)"
    echo ""
    if [ -f "$LAST_UPDATE_FILE" ]; then
        echo "Last update: $(cat "$LAST_UPDATE_FILE")"
    else
        echo "Last update: never (run ./update_docs.sh to start)"
    fi
    echo ""
    echo "Docs by category:"
    for d in "$DATA_DIR"/*/; do
        cat=$(basename "$d")
        count=$(find "$d" -type f -name '*.pdf' | wc -l | tr -d ' ')
        printf "  %-45s %5d\n" "$cat" "$count"
    done
}

cleanup() {
    # Runs only after a successful update (so failure leftovers stay for debugging).
    # Removes Finder metadata + interrupted pytr downloads, but never touches
    # PDFs, the pytr_history, the last_update.date, or last_update.log.
    local removed
    removed=$(find "$DATA_DIR" \( -name '.DS_Store' -o -name '*.tmp' -o -name '*.partial' \) -type f -print -delete 2>/dev/null | wc -l | tr -d ' ')
    if [ "$removed" -gt 0 ]; then
        echo "🧹 Cleaned $removed leftover files (.DS_Store / *.tmp / *.partial)."
    fi
}

summarize() {
    cleanup
    echo ""
    echo "✅ Update complete."
    echo "    PDFs:  $(find "$DATA_DIR" -type f -name '*.pdf' | wc -l | tr -d ' ')"
    echo "    Size:  $(du -sh "$DATA_DIR" 2>/dev/null | cut -f1)"
    echo "    Saved: $LAST_UPDATE_FILE → $(cat "$LAST_UPDATE_FILE")"
    echo "    Log:   $LOG_FILE"
}

case "${1:-}" in
    "")     smart_update ;;
    full)   full ;;
    status) status ;;
    *)
        echo "Usage: $0 [full|status]"
        echo ""
        echo "  (no args)  Smart update — scans from last successful date (with 7-day buffer)"
        echo "  full       Re-scan entire timeline (slow; use only if pytr_history is lost)"
        echo "  status     Show counts, last update date, and category breakdown"
        exit 1
        ;;
esac
