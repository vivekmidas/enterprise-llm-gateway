---
name: e2e-cucumber-playwright
description: >-
  Frontend UI and E2E testing standards using Playwright and Cucumber under e2e/
  and frontend/. Use when writing, updating, reviewing, or running frontend UI tests,
  Cucumber .feature files, step definitions, Page Objects, GatewayWorld/hooks,
  Playwright .spec.ts files, scenario tags, locators, assertions, or post-change
  major user journey regression runs. Mandatory for every new frontend feature or
  modification. Do not use for backend Pytest API tests (use backend-api-development)
  or pure data-fetching hooks without UI tests (use frontend-data-fetching).
---

# Frontend UI & E2E Testing (Cucumber + Playwright)

Single source of truth for frontend UI and end-to-end testing in `enterprise-llm-gateway` (`frontend/` and `client/`). Grounded in official [Playwright Best Practices](https://playwright.dev/docs/best-practices) and [Cucumber Better Gherkin / BDD](https://cucumber.io/docs/bdd/better-gherkin).

Load the bundled reference guides when working on specific details:
- Locators, auto-waiting assertions, isolation, auth state, Page Objects, network mocking, tracing: [Playwright Best Practices](./references/playwright-best-practices.md)
- Declarative Gherkin, `Rule`/`Background`/`Scenario Outline`, Cucumber Expressions, `GatewayWorld`, hooks, tag design: [Cucumber Best Practices](./references/cucumber-best-practices.md)

---

## 1. Mandatory Testing Policy (Non-Negotiable Gates)

1. **Every feature must have a UI test:** Every user-facing feature in `frontend/` (and `client/`) must have an existing Playwright UI test (`e2e/specs/<feature>.spec.ts`) or Cucumber BDD scenario (`e2e/features/<feature>.feature`). When adding a new feature or modifying an existing one, create or update its UI test in the same change.
2. **Execute major user journeys after every feature addition or modification:** After any feature addition or modification, run **both**:
   - The targeted feature UI test(s) (`@feature:<name>` or `e2e/specs/<feature>.spec.ts`), **and**
   - The **Major User Journeys** regression suite (`@journey` / `@smoke`) to prove core flows did not regress.
3. **Positive + key negative UI coverage:** Cover happy-path user flows plus critical negative states (unauthenticated redirect, RBAC forbidden/hidden controls, validation errors, API failure feedback, empty states).

---

## 2. Choosing Between Cucumber and Playwright Test

Both runners live under `e2e/` and share Page Objects (`e2e/pages/`) and auth/API helpers (`e2e/support/`):

| Test Type | Tool & Location | Best For |
| --- | --- | --- |
| **Major User Journeys & BDD Specs** | Cucumber + Playwright (`e2e/features/*.feature`, `e2e/steps/*.steps.ts`) | Multi-step business journeys, RBAC role behaviors, cross-page flows, stakeholder-readable living docs (`@journey`, `@smoke`) |
| **Feature UI & Edge-Case Specs** | Playwright Test (`e2e/specs/*.spec.ts`) | Focused screen/component flows, form validation matrices, network error/retry states, fast parallel feature checks |

**Important runner boundary:**
- In Cucumber suites, `@cucumber/cucumber` owns scenario execution, hooks, tags, retries, and reporting; Playwright provides `browser`, `context`, `page`, `locator`, `expect`, `request`, and `context.tracing`. Playwright Test config options (`playwright.config.ts` projects, `trace: 'on-first-retry'`, test fixtures) apply **only** to `e2e/specs/*.spec.ts`, not to Cucumber runs.

---

## 3. Recommended `e2e/` Suite Layout

```text
e2e/
├── features/                  # Declarative Gherkin journeys organized by USER PROFILE folder
│   ├── system-admin/          # System admin login, role switch, tenant/user/API-key/workflow journeys
│   ├── tenant-admin/          # Tenant admin scoped management journeys
│   ├── workflow-designer/     # Workflow builder & admin-access guard journeys
│   └── tenant-user/           # Standard user RBAC guard & login validation journeys
├── steps/                     # Simple, reusable domain-organized Cucumber step definitions
│   ├── auth.steps.ts
│   ├── navigation.steps.ts
│   └── admin-users.steps.ts
├── specs/                     # Feature-focused Playwright Test specs (*.spec.ts), grouped by profile/domain
├── pages/                     # Shared Page Object Models (used by both Cucumber & Playwright Test)
├── support/
│   ├── profiles.ts            # Central user profile directory (env-overridable credentials)
│   ├── world.ts               # Scenario-scoped GatewayWorld (browser context, page, cleanup tasks)
│   ├── hooks.ts               # BeforeAll/Before/After/AfterAll (context isolation, traces/screenshots on failure, cleanup)
│   └── api-helpers.ts         # Fast API auth session seeding, auto-provisioning, teardown
├── cucumber.js                # Cucumber profiles (default, journeys, smoke, system-admin, tenant-admin, workflow-designer, tenant-user)
└── playwright.config.ts       # Playwright Test config (projects, trace on-first-retry)
```

---

## 4. Major User Journeys Registry (`@journey` / `@smoke`)

Every feature addition or modification must keep these core product journeys green:

1. **Auth & RBAC Session (`@journey @auth`)**: Login with valid credentials -> redirected to role default route -> unauthorized admin route blocked for non-admin -> logout clears session and prevents back-navigation access.
2. **Admin Core Management (`@journey @admin`)**: Tenant/User/Role/API Key lifecycle -> filter by tenant, create/edit/delete record -> verify UI updates and persisted state after reload.
3. **Workflow Builder & Run Visualizer (`@journey @workflow-builder`)**: Open workflow canvas -> inspect/update node properties -> save/run workflow -> open Run Visualizer modal and inspect node status/output.
4. **Knowledge Base & Domain Workspace (`@journey @knowledge`)**: Navigate to Knowledge Bases -> view collections/documents -> trigger query/search and verify rendered response without unhandled UI errors.

---

## 5. Official Best Practices Summary (Mandatory Rules)

### Playwright Rules
- **Test user-visible behavior:** Interact and assert as a real user; never assert internal React state, CSS class names, or DOM structure.
- **Strict isolation:** Create a fresh `browser.newContext()` per scenario/test. Never depend on test execution order or module-level mutable state. Reuse signed-in `storageState` fixtures when authentication is a precondition rather than the behavior under test.
- **User-facing locators only:** Prefer `getByRole`, `getByLabel`, `getByPlaceholder`, `getByText`, and intentional `getByTestId` (when no semantic contract exists). Scope with `filter({ has, hasText })` instead of brittle CSS/XPath or blind `.first()`/`.nth()`.
- **Web-first auto-retrying assertions:** Always use `await expect(locator).toBeVisible()`, `toHaveText()`, `toHaveURL()`, or `expect.poll(...)` for async backend state. **Never** use `page.waitForTimeout(...)`, `waitForLoadState('networkidle')`, manual `isVisible()` assertions, or `force: true` clicks.
- **Zero third-party flake:** Mock external third-party APIs (external LLM providers, OAuth providers, external webhooks) via `page.route(...)`; exercise our own local frontend + backend for true E2E journeys.
- **Diagnostics on failure:** Capture Playwright trace (`context.tracing`), screenshot, and console/page errors automatically in hooks (Cucumber) or `trace: 'on-first-retry'` (Playwright Test).

### Cucumber Rules
- **Declarative Gherkin:** Describe *what* the user accomplishes and *why*, not low-level clicks or selectors. Keep scenarios focused on one business rule (3–5 steps heuristic).
- **Use `Rule`, `Background`, `Scenario Outline` cleanly:** Keep `Background` minimal (visible domain context only); put browser/seed setup in hooks or API helpers.
- **Cucumber Expressions & thin steps:** Prefer `{string}`, `{int}`, `{word}` over broad regexes; keep step definitions thin by delegating UI mechanics to `e2e/pages/` Page Objects.
- **Scenario-scoped `GatewayWorld`:** Store per-scenario `context`, `page`, created resource IDs, and API helpers on `this: GatewayWorld` (never module globals) and clean up created test data in `After` hooks.
- **Meaningful tags:** Tag every scenario with `@feature:<domain>`, plus `@journey` / `@smoke` for major user journeys so targeted and full-journey runs execute cleanly.

---

## 6. Standard Execution Workflow

1. **Locate or create feature test:** Check `e2e/features/` and `e2e/specs/` for the feature being added or modified. Add or update its scenario/spec first (or alongside the UI change).
2. **Run targeted feature test:**
   - Cucumber: `pnpm --dir e2e test:cucumber --tags "@feature:<name>"`
   - Playwright Test: `pnpm --dir e2e test:pw e2e/specs/<feature>.spec.ts`
3. **Run Major User Journeys (mandatory after every feature addition/modification):**
   - `pnpm --dir e2e test:journeys` (runs `@journey` Cucumber scenarios and/or `@journey` Playwright specs).
4. **Report honestly:** Report exact commands run, pass/fail counts, any trace/screenshot artifacts on failure, and any missing runtime/server prerequisite (never claim tests ran if the app or suite is not yet set up).

---

## Verification Checklist

- [ ] Feature has an automated UI test (Cucumber `.feature` or Playwright `.spec.ts`) covering positive + negative UI states.
- [ ] Locators use user-facing APIs (`getByRole`, `getByLabel`, `getByText`, intentional `getByTestId`); zero brittle CSS/XPath or `waitForTimeout`.
- [ ] Scenarios/tests are completely isolated (`newContext()`, `GatewayWorld` state, cleanup in `After` hook).
- [ ] Feature test executed and passed.
- [ ] Major User Journeys (`@journey` / `@smoke`) executed and passed after the change.
