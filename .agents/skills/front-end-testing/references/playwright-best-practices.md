# Playwright Best Practices

Use this reference when writing or reviewing locators, assertions, isolation, auth state, Page Objects, network mocking, or diagnostics in `e2e/`.

Official sources:
- https://playwright.dev/docs/best-practices
- https://playwright.dev/docs/locators
- https://playwright.dev/docs/actionability
- https://playwright.dev/docs/test-assertions
- https://playwright.dev/docs/test-timeouts
- https://playwright.dev/docs/browser-contexts
- https://playwright.dev/docs/auth
- https://playwright.dev/docs/mock
- https://playwright.dev/docs/pom
- https://playwright.dev/docs/trace-viewer

---

## 1. Test User-Visible Behavior & Keep Tests Isolated

Playwright is built around clean, lightweight `BrowserContext` instances so no test or scenario ever leaks cookies, `localStorage`, `sessionStorage`, or DOM state into another.

- Create a fresh `browser.newContext()` per scenario (Cucumber `Before` hook) or rely on Playwright Test's built-in `context`/`page` fixture.
- Never depend on a prior scenario having run first.
- Keep scenario state on `GatewayWorld` (Cucumber) or test-local variables (Playwright Test) — never module globals.
- Create unique test data per run (e.g., `e2e-user-${crypto.randomUUID().slice(0, 8)}@test.local`) so parallel workers never collide, and delete created records in teardown (`After` hook / `afterEach`).

## 2. Reuse Auth State (`storageState`) When Auth Is a Precondition

Per official Playwright auth guidance:
- Test the full login/logout UI flow inside dedicated `@auth` scenarios.
- For non-auth journeys (Admin Users, Workflow Builder, Knowledge Bases), authenticate once via API (`request.post('/auth/login', ...)`) or a setup step and load `storageState` into the new `BrowserContext` (`browser.newContext({ storageState })`) instead of typing into `/login` before every scenario.
- Keep separate `storageState` profiles per role (`system_admin`, `tenant_admin`, `workflow_designer`, `tenant_user`) to test RBAC boundaries cleanly without cross-role bleed.

## 3. Select Locators by User Contract

Prefer built-in user-facing locators that match how users and assistive technologies perceive the UI:

- **Interactive controls:** `page.getByRole('button', { name: 'Add User' })`, `getByRole('link', ...)`, `getByRole('tab', ...)`
- **Form controls:** `page.getByLabel('Work Email')` (or `getByPlaceholder(...)` when no `<label>` exists)
- **Non-interactive content:** `page.getByText(...)`, `getByRole('heading', { name: ... })`
- **Fallback without semantic contract:** Intentional `data-testid` via `page.getByTestId(...)`

Rules:
- Never add fake ARIA roles solely to satisfy a locator; fix real product accessibility when a control lacks an accessible name.
- Avoid brittle CSS selectors (`.btn-primary > div:nth-child(2)`) and XPath.
- Locators are strict for single-element actions. Narrow matches by scoping to a semantic region (`dialog.getByRole(...)`) or chaining `.filter({ has, hasText })`. Treat `.first()`, `.last()`, or `.nth()` as a review smell unless list order itself is the product contract.

## 4. Use Web-First Auto-Retrying Assertions

Playwright assertions automatically retry until the condition holds or the timeout expires.

```ts
// ✅ Web-first retrying assertions
await expect(page).toHaveURL(/\/admin\/users/);
await expect(page.getByRole('row', { name: email })).toBeVisible();
await expect(page.getByRole('button', { name: 'Save' })).toBeEnabled();
await expect(dialog).toBeHidden();

// ✅ Non-DOM async state (API/eventual consistency)
await expect
  .poll(async () => (await apiRequest.get(`/api/jobs/${jobId}`)).json())
  .toMatchObject({ status: 'completed' });

// ❌ Never do manual non-retrying checks or arbitrary sleeps
expect(await locator.isVisible()).toBe(true);
await page.waitForTimeout(2000);
await page.waitForLoadState('networkidle');
```

**Timeout domains (critical in Cucumber + Playwright):**
- Cucumber step/hook timeouts, Playwright action timeouts (`context.setDefaultTimeout`), and Playwright `expect` assertion timeouts (default `5s`) are **separate budgets**.
- Put an explicit `{ timeout: 15_000 }` directly on the specific assertion waiting on a slow backend operation (e.g., document ingestion or workflow run completion); never bloat global timeouts to hide real bugs.

## 5. Rely on Actionability & Event Synchronization

- Locator actions (`click`, `fill`, `selectOption`) automatically wait for visibility, stability, and enabled state. Do not stack manual waits before every action.
- Never use `{ force: true }` to bypass overlays, disabled buttons, or hit-target failures.
- For one-shot events (downloads, popups, specific API responses), register the listener **before** triggering the action:
  ```ts
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().includes('/admin/users') && r.request().method() === 'POST'),
    dialog.getByRole('button', { name: 'Create User' }).click(),
  ]);
  expect(response.status()).toBe(201);
  ```

## 6. Avoid Third-Party Flake (`page.route`)

- Never depend on external third-party networks (external OpenAI/Anthropic APIs, external OAuth providers, external webhooks) in UI tests.
- Mock or intercept external third-party requests with `page.route(...)` while still exercising our own local `frontend/` + `backend/` for E2E journeys.

## 7. Share Thin Page Objects (`e2e/pages/`)

Encapsulate repeated screen locators and user-level actions inside Page Object classes under `e2e/pages/` (e.g., `LoginPage`, `AdminUsersPage`, `WorkflowBuilderPage`, `RunVisualizerModal`) so both Cucumber steps and Playwright `.spec.ts` files reuse identical locators without duplication. Keep assertions inside steps/specs (or explicit semantic verification helpers), not hidden inside navigation methods.

## 8. Diagnostics & Trace Capture

- **Playwright Test (`playwright.config.ts`):** Configure `trace: 'on-first-retry'`, `screenshot: 'only-on-failure'`, `video: 'retain-on-failure'`, and fail/log on uncaught `pageerror` events.
- **Cucumber (`e2e/support/hooks.ts`):** Start `await this.context.tracing.start({ screenshots: true, snapshots: true })` in `Before`; on failure in `After`, save trace zip (`tracing.stop({ path })`) and attach screenshot (`await this.page.screenshot()`) to the Cucumber report; on pass, call `tracing.stop()` without saving to disk.

## 9. Persona Full-Journey Coverage, Functional Categorization & Bug Workflow

- **Categorize by functionality:** Place specs under `e2e/specs/<domain>/` (e.g., `auth/`, `studio/`, `workflow-designer/`, `system-admin/`, `tenant-admin/`) and group `test.describe('<Functionality>', ...)` blocks by user capability.
- **Full persona journeys (mandatory for all new features):** Exercise the entire end-to-end journey per relevant persona (`system_admin`, `tenant_admin`, `workflow_designer`, plus `tenant_user` access guards). Include both positive and negative inputs at every critical step (e.g., for Agent Studio: valid & invalid login -> landing page verification -> create agent -> run existing agent with proper input and improper input).
- **Bug remediation workflow:** When a test reveals a defect:
  1. Raise a ticket (persona, repro steps, expected vs. actual, trace/screenshot).
  2. Create a dedicated branch.
  3. Fix the issue.
  4. Test it (re-run failing journey + impacted tests).
  5. Merge once green.

## Review Questions

- Would every locator survive a Tailwind/DOM refactor that preserves user-visible behavior?
- Does every scenario/test start with a clean `BrowserContext` and clean up created data?
- Are all assertions web-first auto-retrying (`expect(locator)...` / `expect.poll`) with zero `waitForTimeout` or `networkidle`?
- Are third-party external APIs mocked so network outages cannot flake the suite?
- Are failure traces and screenshots captured automatically?
