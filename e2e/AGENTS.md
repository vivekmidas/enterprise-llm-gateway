# E2E & UI Testing Rules (`e2e/`)

Always-on invariants for Cucumber BDD and Playwright Test under `e2e/`. Load `.agents/skills/front-end-testing/SKILL.md` (and `references/`) when authoring new `.feature` scenarios, step definitions, Page Objects, or `.spec.ts` files.

## 1. Suite Architecture & Clear Runner Boundary (No Duplicate Journeys)
- **Cucumber + Playwright (`e2e/features/<profile>/*.feature`, `e2e/steps/*.steps.ts`)**: **Only** the top business-critical cross-page journeys (5–8 flows: `@journey`, `@smoke`, `@feature:<domain>`). Profiles in `e2e/cucumber.js` (`journeys`, `smoke`, `system-admin`, `tenant-admin`, `workflow-designer`, `tenant-user`).
- **Playwright Test (`e2e/specs/<domain>/*.spec.ts`, `e2e/playwright.config.ts`)**: Focused component/screen validation matrices, RBAC route guards, form positive/negative edge cases, error/empty states, and mocked network failure handling. Do **not** duplicate full Cucumber journeys here.
- **Pytest `httpx` (`backend/tests/`)**: API route contracts, AuthN/AuthZ/IDOR, and backend code coverage (`--cov-fail-under=80`).
- **Shared Layer**: Both UI runners share Page Objects (`e2e/pages/`) and helpers (`e2e/support/{world,hooks,profiles,api-helpers}.ts`). Note: `playwright.config.ts` options apply only to `e2e/specs/*.spec.ts`, not Cucumber runs.

## 2. Measurable ≥80% E2E Coverage & Quality Rules
- **Measurable E2E bar (`qa/coverage-matrix.yaml`)**: Every feature change adds atomic acceptance criteria tagged `critical` or `important` × persona × polarity (`positive`/`negative`) mapped to test IDs. Policy target: **100% of `critical`** and **≥80% of `critical + important`** criteria mapped. (Distinct from backend `--cov-fail-under=80` Python line coverage.)
- **Role-scoped personas**: Map only personas affected by the feature plus `tenant_user` negative guards where RBAC applies — never blindly run every persona in both runners.
- **Strict isolation**: Fresh `browser.newContext()` per test/scenario; store scenario state and created IDs on `this: GatewayWorld` (never module globals) and clean up in `After` hooks.
- **Locators & assertions**: Prefer `getByRole`, `getByLabel`, `getByPlaceholder`, `getByText`, and intentional `getByTestId` scoped via `.filter(...)`. Use web-first auto-retrying assertions (`await expect(loc).toBeVisible()`, `toHaveURL()`, `expect.poll()`). **Never** use `waitForTimeout`, `waitForLoadState('networkidle')`, manual `isVisible()`, or `force: true`.
- **External flake isolation**: Mock external 3rd-party providers (LLMs, OAuth, webhooks) with `page.route(...)`; run against real local frontend + backend.

## 3. Commands (Match Root Tiered Verification Policy)
- Typecheck: `pnpm --dir e2e typecheck`
- Targeted Cucumber: `pnpm --dir e2e test:cucumber --tags "@feature:<name>"`
- Targeted Journey: `pnpm --dir e2e test:cucumber --tags "@journey and @<domain>"` (`@auth`, `@admin`, `@workflow-builder`, `@knowledge`)
- Targeted Playwright: `pnpm --dir e2e test:pw e2e/specs/<feature>.spec.ts`
- Full Major Journeys (Tier 3): `pnpm --dir e2e test:journeys`
