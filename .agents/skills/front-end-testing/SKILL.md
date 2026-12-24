---
name: e2e-cucumber-playwright
description: >-
  Cucumber BDD and Playwright Test authoring runbook for e2e/. Core locator,
  isolation, and command rules auto-load via e2e/AGENTS.md; load this skill when
  creating or updating .feature files, step definitions, Page Objects, or .spec.ts
  UI tests.
---

# Frontend UI & E2E Testing Runbook

Core invariants and commands auto-load in [e2e/AGENTS.md](../../../e2e/AGENTS.md). Open reference guides only when needed:
- Page Objects, `storageState`, `page.route` mocking, tracing: [playwright-best-practices.md](./references/playwright-best-practices.md)
- Declarative Gherkin, `GatewayWorld`, hooks, Cucumber Expressions: [cucumber-best-practices.md](./references/cucumber-best-practices.md)

## 1. Runner Selection & Functional Categorization (Single Owner per Test)
- **Categorize by functionality:** Organize tests by domain/persona and tag with `@feature:<domain>`:
  - **Cucumber** (`e2e/features/<profile>/*.feature` + `e2e/steps/*.steps.ts`): **Only** the 5–8 business-critical cross-page journeys (`@journey`, `@smoke`).
  - **Playwright Test** (`e2e/specs/<domain>/*.spec.ts` under `auth/`, `studio/`, `workflow-designer/`, `system-admin/`, `tenant-admin/`): Focused screen validation matrices, form positive/negative edge cases, RBAC route guards, loading/empty/error states, and mocked provider failures. **Do not duplicate Cucumber full journeys here.**
  - **Backend `httpx` (`backend/tests/`)**: Endpoint contract, AuthN/AuthZ/IDOR, and `--cov-fail-under=80` code coverage.
- Reuse shared Page Objects in `e2e/pages/` and session/API seeders in `e2e/support/`.

## 2. Measurable ≥80% E2E Acceptance-Criteria Gate (`qa/coverage-matrix.yaml`)
Do **not** conflate backend Python line coverage (`--cov-fail-under=80`) with E2E coverage. E2E completeness is measured against atomic acceptance criteria in [qa/coverage-matrix.yaml](../../../qa/coverage-matrix.yaml):
- **100% of `critical`** criteria must map to an automated test ID.
- **≥80% of `critical + important`** criteria must map to automated test IDs.
- Each criterion declares: `domain`, `persona` (`system_admin`, `tenant_admin`, `workflow_designer`, or `tenant_user`), `polarity` (`positive` or `negative`), `runner`, and `test_ids`.
- When adding/modifying a UI feature, update `qa/coverage-matrix.yaml` and run `python3 scripts/check_coverage_matrix.py` (use `--report` while `TODO` entries are backfilled).

Example Agent Studio breakdown (split cleanly by runner):
- **Cucumber (`@journey @studio`)**: Valid login → landing → create agent → run with valid input.
- **Playwright (`e2e/specs/studio/`)**: Invalid login error, missing/invalid create-agent fields, invalid run input, empty/error states, `tenant_user` access denied.

## 3. Major User Journeys Registry (`@journey`)
1. `@journey @auth` — Login (valid & invalid) -> role default redirect -> non-admin route guard -> logout & back-nav block.
2. `@journey @admin` — Tenant/User/Role/API-Key CRUD + tenant filter + reload persistence.
3. `@journey @studio` — Agent Studio login -> landing page -> create agent -> run agent (proper & improper input).
4. `@journey @workflow-builder` — Canvas open -> node property edit -> save/run -> `RunVisualizerModal` status/output check.
5. `@journey @knowledge` — Knowledge Bases navigation -> collection/doc view -> query/search response render.

## 4. Defect Handling & Flake Budget
When a test uncovers a real defect: document persona, repro steps, expected vs. actual behavior, and trace/screenshot in an issue; fix on a dedicated branch; re-run the failing spec plus impacted regression tags before merging. (Enforced via GitHub branch protection / PR review, not markdown alone.)
- **Flake discipline:** Never hide flaky tests with `waitForTimeout`, `force: true`, or blind retries. Quarantine chronic flakes with an issue link and expiry date.

## 5. Exact Verification Selection Matrix (Bindable Rule)

| Change Type | Playwright Test | Cucumber `@journey` | `qa/coverage-matrix.yaml` | Proof Command |
| --- | :---: | :---: | :---: | --- |
| Copy / CSS / token tweak | Targeted spec if UI touched | Skip | Skip | `pnpm --dir e2e typecheck` |
| Component/form/validation/error state | **Required** (`e2e/specs/<domain>/`) | Skip | Update if AC changed | `pnpm --dir e2e test:pw e2e/specs/<domain>/<spec>.spec.ts` |
| Cross-page flow / route / RBAC guard | **Required** | **Required** (`@journey and @<domain>`) | **Required** | `pnpm --dir e2e test:cucumber --tags "@journey and @<domain>"` + `check_coverage_matrix.py` |
| Auth / shared layout / pre-PR | **Required** | **Full** (`test:journeys`) | **Required** | `pnpm --dir e2e test:journeys` + `check_coverage_matrix.py` |

- Report exact commands run, pass/fail counts, and any missing server prerequisites honestly.
