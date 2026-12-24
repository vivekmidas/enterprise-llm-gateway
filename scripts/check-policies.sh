#!/usr/bin/env bash
# Policy-as-code check for banned anti-patterns defined in AGENTS.md / skills.
# Usage:
#   ./scripts/check-policies.sh          # Fail (exit 1) on any violation
#   ./scripts/check-policies.sh --report # Print baseline findings without failing

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

REPORT_ONLY=0
if [[ "${1:-}" == "--report" ]]; then
  REPORT_ONLY=1
fi

VIOLATIONS=0

check_rule() {
  local label="$1"
  local pattern="$2"
  shift 2
  local matches
  matches="$(grep -rnE "$pattern" "$@" 2>/dev/null || true)"
  if [[ -n "$matches" ]]; then
    local count
    count="$(printf '%s\n' "$matches" | wc -l | tr -d ' ')"
    echo "[VIOLATION] $label ($count match(es))"
    printf '%s\n' "$matches" | head -n 20
    if [[ "$count" -gt 20 ]]; then
      echo "  ... ($((count - 20)) more)"
    fi
    echo ""
    VIOLATIONS=$((VIOLATIONS + count))
  else
    echo "[OK] $label"
  fi
}

# Build existing frontend/client scan targets dynamically
FE_TARGETS=()
for d in frontend/app frontend/lib frontend/components frontend/hooks client/app client/lib; do
  [[ -d "$d" ]] && FE_TARGETS+=("$d")
done

# Backend security, query & reliability rules
check_rule "Backend wildcard CORS regex" 'allow_origin_regex\s*=\s*r?["'\'']https\?://' backend/app --include='*.py'
check_rule "Backend wildcard allow_origins=['*']" 'allow_origins\s*=\s*\[\s*["'\'']\*["'\'']\s*\]' backend/app --include='*.py'
check_rule "Backend raw SELECT *" 'SELECT[[:space:]]+\*[[:space:]]+FROM' backend/app --include='*.py' --include='*.sql'
check_rule "Backend Redis KEYS * scan" '\.keys\(\s*["'\'']\*["'\'']\s*\)' backend/app --include='*.py'
check_rule "Backend blocking requests call" '\brequests\.(get|post|put|patch|delete)\(' backend/app --include='*.py'

# Frontend & client transport rules
if [[ "${#FE_TARGETS[@]}" -gt 0 ]]; then
  # Allow the single canonical BACKEND_URL fallback definition in frontend/lib/api.ts
  FE_MATCHES="$(grep -rnE 'https?://(localhost|127\.0\.0\.1|0\.0\.0\.0):8000' "${FE_TARGETS[@]}" --exclude-dir=node_modules --include='*.ts' --include='*.tsx' 2>/dev/null | grep -vE '^frontend/lib/api\.ts:.*export const BACKEND_URL' || true)"
  if [[ -n "$FE_MATCHES" ]]; then
    count="$(printf '%s\n' "$FE_MATCHES" | wc -l | tr -d ' ')"
    echo "[VIOLATION] Frontend hardcoded backend localhost URL ($count match(es))"
    printf '%s\n' "$FE_MATCHES" | head -n 20
    echo ""
    VIOLATIONS=$((VIOLATIONS + count))
  else
    echo "[OK] Frontend hardcoded backend localhost URL (canonical api.ts only)"
  fi
fi

# E2E flake & anti-pattern rules
check_rule "E2E waitForTimeout" '\.waitForTimeout\(' e2e --exclude-dir=node_modules --include='*.ts'
check_rule "E2E networkidle wait" "waitForLoadState\(['\"]networkidle['\"]\)" e2e --exclude-dir=node_modules --include='*.ts'
check_rule "E2E force: true click" 'force:\s*true' e2e --exclude-dir=node_modules --include='*.ts'
check_rule "E2E manual isVisible() check" '\.isVisible\(' e2e --exclude-dir=node_modules --include='*.ts'

echo "Total policy violations: $VIOLATIONS"
if [[ "$VIOLATIONS" -gt 0 && "$REPORT_ONLY" -eq 0 ]]; then
  exit 1
fi
