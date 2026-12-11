# E2E & UI Testing Rules (`e2e/`)

Always-on invariants for Cucumber BDD and Playwright Test under `e2e/`. Load `.agents/skills/front-end-testing/SKILL.md` (and `references/`) when authoring new `.feature` scenarios, step definitions, Page Objects, or `.spec.ts` files.

## 1. Suite Architecture & Runner Boundary
- **Cucumber + Playwright (`e2e/features/<profile>/*.feature`, `e2e/steps/*.steps.ts`)**: Multi-step business journeys, RBAC role guards, and living docs (`@journey`, `@smoke`, `@feature:<domain>`). Profiles in `e2e/cucumber.js` (`journeys`, `smoke`, `system-admin`, `tenant-admin`, `workflow-designer`, `tenant-user`).
- **Playwright Test (`e2e/specs/*.spec.ts`, `e2e/playwright.config.ts`)**: Focused component/screen validation matrices, edge cases, and error states.
- **Shared Layer**: Both runners share Page Objects (`e2e/pages/`) and helpers (`e2e/support/{world,hooks,profiles,api-helpers}.ts`). Note: `playwright.config.ts` options apply only to `e2e/specs/*.spec.ts`, not Cucumber runs.

## 2. Non-Negotiable Quality Rules
- **Feature coverage**: Every new or modified user-facing frontend feature requires automated UI coverage (happy path + critical negative states: unauth redirect, RBAC block, validation/API error, empty state).
- **Strict isolation**: Fresh `browser.newContext()` per test/scenario; store scenario state and created IDs on `this: GatewayWorld` (never module globals) and clean up in `After` hooks.
- **Locators & assertions**: Prefer `getByRole`, `getByLabel`, `getByPlaceholder`, `getByText`, and intentional `getByTestId` scoped via `.filter(...)`. Use web-first auto-retrying assertions (`await expect(loc).toBeVisible()`, `toHaveURL()`, `expect.poll()`). **Never** use `waitForTimeout`, `waitForLoadState('networkidle')`, manual `isVisible()`, or `force: true`.
- **External flake isolation**: Mock external 3rd-party providers (LLMs, OAuth, webhooks) with `page.route(...)`; run against real local frontend + backend.

## 3. Commands (Match Root Tiered Verification Policy)
- Typecheck: `pnpm --dir e2e typecheck`
- Targeted Cucumber: `pnpm --dir e2e test:cucumber --tags "@feature:<name>"`
- Targeted Journey: `pnpm --dir e2e test:cucumber --tags "@journey and @<domain>"` (`@auth`, `@admin`, `@workflow-builder`, `@knowledge`)
- Targeted Playwright: `pnpm --dir e2e test:pw e2e/specs/<feature>.spec.ts`
- Full Major Journeys (Tier 3): `pnpm --dir e2e test:journeys`
