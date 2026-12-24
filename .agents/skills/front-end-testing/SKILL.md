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

## 1. Runner Selection & Functional Categorization
- **Categorize by functionality:** Organize tests strictly by domain/persona directory and tag every scenario/spec with its functional category:
  - Cucumber: `e2e/features/<profile>/*.feature` + `e2e/steps/*.steps.ts` (tag every scenario with `@feature:<domain>`).
  - Playwright Test: `e2e/specs/<domain>/*.spec.ts` (e.g., `auth/`, `studio/`, `workflow-designer/`, `system-admin/`, `tenant-admin/`).
- **Cucumber**: Cross-page business flows, RBAC persona guards, `@journey` / `@smoke` living specs.
- **Playwright Test**: Full end-to-end persona journeys, focused component/screen validation matrices, form error states, network retry/failure handling.
- Reuse shared Page Objects in `e2e/pages/` and session/API seeders in `e2e/support/`.

## 2. Strict Full-Journey Coverage by Persona (Mandatory for All New Features)
Every new or modified frontend feature **must** ship Playwright E2E coverage for the **entire user journey** across the applicable personas:
- `system_admin`
- `tenant_admin`
- `workflow_designer`
- (and `tenant_user` for access-guard verification where applicable)

Each full-journey suite must cover **both positive and negative paths** from entry to outcome. For example, for **Agent Studio**:
1. Login with **invalid** credentials (error shown, blocked) and **valid** credentials (authenticated).
2. Verify landing page renders expected persona UI and navigation.
3. Create a new agent (valid payload + validation errors for missing/invalid fields).
4. Run an existing agent with **proper input** (expected output rendered) and **improper input** (graceful validation/error handling).

## 3. Major User Journeys Registry (`@journey`)
1. `@journey @auth` — Login (valid & invalid) -> role default redirect -> non-admin route guard -> logout & back-nav block.
2. `@journey @admin` — Tenant/User/Role/API-Key CRUD + tenant filter + reload persistence.
3. `@journey @studio` — Agent Studio login -> landing page -> create agent -> run agent (proper & improper input).
4. `@journey @workflow-builder` — Canvas open -> node property edit -> save/run -> `RunVisualizerModal` status/output check.
5. `@journey @knowledge` — Knowledge Bases navigation -> collection/doc view -> query/search response render.

## 4. Defect Resolution Workflow (Strict Rule)
If any E2E or manual test uncovers an issue/bug, follow this exact sequence before continuing:
1. **Raise a ticket** documenting persona, steps to reproduce, expected vs. actual behavior, and trace/screenshot.
2. **Create a branch** dedicated to the fix (never patch directly on the main branch).
3. **Fix the issue** with minimal, scoped changes.
4. **Test it** — run the failing spec/journey plus impacted regression tests to confirm green.
5. **Merge** only after all required checks pass.

## 5. Tiered Execution Gate (Saves Time Without Losing Safety)
- **Tier 1 (Copy / CSS / isolated UI bugfix)**: `pnpm --dir e2e typecheck` + targeted spec (`pnpm --dir e2e test:pw e2e/specs/<domain>/<spec>.spec.ts` or `test:cucumber --tags "@feature:<name>"`).
- **Tier 2 (Feature flow / state / route change)**: Targeted feature test **+** matching journey tag (`pnpm --dir e2e test:cucumber --tags "@journey and @<domain>"`).
- **Tier 3 (Auth/RBAC / shared layout / cross-cutting API / pre-PR)**: Targeted test **+** full `pnpm --dir e2e test:journeys`.
- Report exact commands run, pass/fail counts, and any missing server prerequisites honestly.
