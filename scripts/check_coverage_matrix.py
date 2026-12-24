#!/usr/bin/env python3
"""Validate qa/coverage-matrix.yaml schema, real test references, and thresholds.

Usage:
  python3 scripts/check_coverage_matrix.py          # Exit non-zero on schema errors or unmet thresholds
  python3 scripts/check_coverage_matrix.py --report # Print summary without failing on thresholds
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    print("PyYAML not installed. Run with .venv/bin/python or install pyyaml.", file=sys.stderr)
    sys.exit(2)

REPO_ROOT = Path(__file__).resolve().parent.parent
MATRIX_PATH = REPO_ROOT / "qa" / "coverage-matrix.yaml"
FEATURES_DIR = REPO_ROOT / "e2e" / "features"

REQUIRED_FIELDS = {"id", "domain", "persona", "criticality", "polarity", "summary", "runner", "test_ids"}
VALID_CRITICALITIES = {"critical", "important", "nice-to-have"}
VALID_POLARITIES = {"positive", "negative"}
VALID_RUNNERS = {"cucumber", "playwright"}
VALID_PERSONAS = {"system_admin", "tenant_admin", "workflow_designer", "tenant_user", "all"}


def is_todo(tid: str) -> bool:
    return not tid.strip() or tid.strip().upper() == "TODO"


def collect_cucumber_tags() -> set[str]:
    tags: set[str] = set()
    if not FEATURES_DIR.exists():
        return tags
    for feat in FEATURES_DIR.rglob("*.feature"):
        for line in feat.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if stripped.startswith("@"):
                for tok in stripped.split():
                    if tok.startswith("@"):
                        tags.add(tok)
    return tags


def validate_test_ref(runner: str, tid: str, known_tags: set[str]) -> str | None:
    if runner == "cucumber":
        needed = [tok for tok in tid.split() if tok.startswith("@")]
        if not needed:
            return f"cucumber test_id '{tid}' must contain @tag(s)"
        missing = [t for t in needed if t not in known_tags]
        if missing:
            return f"cucumber tag(s) not found in e2e/features: {', '.join(missing)}"
    elif runner == "playwright":
        if not (REPO_ROOT / tid).exists():
            return f"playwright spec not found: '{tid}'"
    return None


def main() -> int:
    report_only = "--report" in sys.argv[1:]
    data = yaml.safe_load(MATRIX_PATH.read_text(encoding="utf-8")) or {}
    thresholds = data.get("thresholds") or {}
    crit_min = float(thresholds.get("critical_min_pct", 100))
    ci_min = float(thresholds.get("critical_plus_important_min_pct", 80))

    criteria = data.get("criteria") or []
    known_tags = collect_cucumber_tags()
    seen_ids: set[str] = set()
    schema_errors: list[str] = []
    ref_errors: list[str] = []

    critical: list[dict] = []
    crit_imp: list[dict] = []
    crit_mapped = 0
    ci_mapped = 0
    missing_ids: list[str] = []

    for idx, c in enumerate(criteria):
        if not isinstance(c, dict):
            schema_errors.append(f"criteria[{idx}] must be a mapping")
            continue
        missing_fields = REQUIRED_FIELDS - set(c.keys())
        cid = str(c.get("id", f"<idx:{idx}>"))
        if missing_fields:
            schema_errors.append(f"{cid}: missing field(s): {', '.join(sorted(missing_fields))}")
            continue
        if cid in seen_ids:
            schema_errors.append(f"{cid}: duplicate criterion id")
        seen_ids.add(cid)

        if c["criticality"] not in VALID_CRITICALITIES:
            schema_errors.append(f"{cid}: invalid criticality '{c['criticality']}'")
        if c["polarity"] not in VALID_POLARITIES:
            schema_errors.append(f"{cid}: invalid polarity '{c['polarity']}'")
        if c["runner"] not in VALID_RUNNERS:
            schema_errors.append(f"{cid}: invalid runner '{c['runner']}'")
        if c["persona"] not in VALID_PERSONAS:
            schema_errors.append(f"{cid}: invalid persona '{c['persona']}'")

        test_ids = [str(t) for t in (c.get("test_ids") or [])]
        concrete = [t for t in test_ids if not is_todo(t)]
        mapped = False
        if concrete:
            item_ref_errs = [
                err for tid in concrete if (err := validate_test_ref(c["runner"], tid, known_tags)) is not None
            ]
            if item_ref_errs:
                ref_errors.extend(f"{cid}: {e}" for e in item_ref_errs)
            else:
                mapped = True

        if c["criticality"] == "critical":
            critical.append(c)
            if mapped:
                crit_mapped += 1
        if c["criticality"] in {"critical", "important"}:
            crit_imp.append(c)
            if mapped:
                ci_mapped += 1
            else:
                missing_ids.append(cid)

    crit_pct = (crit_mapped / len(critical) * 100.0) if critical else 100.0
    ci_pct = (ci_mapped / len(crit_imp) * 100.0) if crit_imp else 100.0

    print(f"Matrix: {MATRIX_PATH}")
    print(f"  critical:             {crit_mapped}/{len(critical)} ({crit_pct:.1f}%) [min {crit_min:.0f}%]")
    print(f"  critical + important: {ci_mapped}/{len(crit_imp)} ({ci_pct:.1f}%) [min {ci_min:.0f}%]")
    if missing_ids:
        print(f"  unmapped/invalid:     {', '.join(missing_ids)}")
    for e in schema_errors:
        print(f"  [SCHEMA ERROR] {e}")
    for e in ref_errors:
        print(f"  [REF WARNING]  {e}")

    failed = bool(schema_errors or ref_errors or crit_pct < crit_min or ci_pct < ci_min)
    if failed and not report_only:
        print("FAIL: E2E coverage matrix validation failed.", file=sys.stderr)
        return 1
    print("OK" if not failed else "REPORT-ONLY (issues/thresholds pending)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
