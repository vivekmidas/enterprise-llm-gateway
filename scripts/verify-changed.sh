#!/usr/bin/env bash
# Fast diff-aware verification runner matching AGENTS.md Tiered Verification Policy.
# Usage:
#   ./scripts/verify-changed.sh             # Tier 1: fast static/targeted checks for git-modified areas
#   ./scripts/verify-changed.sh --full      # Tier 3: adds full @journey E2E regression (requires servers up)
#   ./scripts/verify-changed.sh --dry-run   # Print detected scope and commands without executing

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

FULL_MODE=0
DRY_RUN=0
for arg in "$@"; do
  case "$arg" in
    --full) FULL_MODE=1 ;;
    --dry-run) DRY_RUN=1 ;;
    *)
      echo "Unknown flag: $arg (supported: --full, --dry-run)" >&2
      exit 2
      ;;
  esac
done

run_cmd() {
  echo "+ $*"
  if [[ "$DRY_RUN" -eq 0 ]]; then
    "$@"
  fi
}

# Collect staged, unstaged, and untracked files relative to repo root
CHANGED_FILES="$(
  {
    git diff --name-only HEAD 2>/dev/null || true
    git ls-files --others --exclude-standard 2>/dev/null || true
  } | sort -u
)"

if [[ -z "$CHANGED_FILES" && "$FULL_MODE" -eq 0 ]]; then
  echo "No modified files detected. Nothing to verify."
  exit 0
fi

BACKEND_CHANGED=0
FRONTEND_CHANGED=0
E2E_CHANGED=0

while IFS= read -r file; do
  [[ -z "$file" ]] && continue
  case "$file" in
    backend/*) BACKEND_CHANGED=1 ;;
    frontend/*|client/*) FRONTEND_CHANGED=1 ;;
    e2e/*) E2E_CHANGED=1 ;;
  esac
done <<< "$CHANGED_FILES"

if [[ "$FULL_MODE" -eq 1 ]]; then
  BACKEND_CHANGED=1
  FRONTEND_CHANGED=1
  E2E_CHANGED=1
fi

PYTEST_BIN="pytest"
PYTHON_BIN="python3"
if [[ -x "$ROOT_DIR/.venv/bin/pytest" ]]; then
  PYTEST_BIN="$ROOT_DIR/.venv/bin/pytest"
fi
if [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
  PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
fi

# 1. Backend checks
if [[ "$BACKEND_CHANGED" -eq 1 ]]; then
  echo "=== [backend] Verification ==="
  CHANGED_PY=()
  CHANGED_TESTS=()
  while IFS= read -r file; do
    [[ -f "$file" ]] || continue
    case "$file" in
      backend/tests/test_*.py)
        CHANGED_PY+=("$file")
        CHANGED_TESTS+=("$file")
        ;;
      backend/app/nodes/*/manifest.json|backend/app/nodes/*/*/manifest.json|backend/app/nodes/*/*/*/manifest.json)
        CHANGED_TESTS+=("backend/tests/test_node_manifest_sources.py")
        ;;
      backend/*.py)
        CHANGED_PY+=("$file")
        case "$file" in
          backend/app/api/*/router.py|backend/app/main.py)
            CHANGED_TESTS+=("backend/tests/test_node_manifest_sources.py")
            ;;
        esac
        base="$(basename "$file" .py)"
        for candidate in "backend/tests/test_${base}.py" backend/tests/test_"${base}"_*.py; do
          [[ -f "$candidate" ]] && CHANGED_TESTS+=("$candidate")
        done
        ;;
    esac
  done <<< "$CHANGED_FILES"

  if [[ "${#CHANGED_PY[@]}" -gt 0 ]]; then
    run_cmd "$PYTHON_BIN" -m py_compile "${CHANGED_PY[@]}"
  fi

  if [[ "${#CHANGED_TESTS[@]}" -gt 0 ]]; then
    # Deduplicate matched test files
    UNIQUE_TESTS=()
    while IFS= read -r t; do
      [[ -n "$t" ]] && UNIQUE_TESTS+=("$t")
    done < <(printf '%s\n' "${CHANGED_TESTS[@]}" | sort -u)
    run_cmd "$PYTEST_BIN" "${UNIQUE_TESTS[@]}"
  else
    echo "No specific backend test files matched diff (pass targeted pytest file explicitly if needed)."
  fi
fi

# 2. Frontend checks
if [[ "$FRONTEND_CHANGED" -eq 1 ]]; then
  echo "=== [frontend] TypeScript check ==="
  run_cmd pnpm --dir frontend exec tsc --noEmit
fi

# 3. E2E checks
if [[ "$E2E_CHANGED" -eq 1 || "$FULL_MODE" -eq 1 ]]; then
  echo "=== [e2e] TypeScript & Cucumber step dry-run ==="
  run_cmd pnpm --dir e2e typecheck
  run_cmd pnpm --dir e2e test:dry
fi

if [[ "$FULL_MODE" -eq 1 ]]; then
  echo "=== [e2e] Tier 3 Major User Journeys ==="
  run_cmd pnpm --dir e2e test:journeys
fi

echo "Verification complete."
