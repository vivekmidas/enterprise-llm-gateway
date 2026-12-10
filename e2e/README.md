# Frontend E2E Test Suite (Cucumber + Playwright)

End-to-end UI tests organized by **user profile** so anyone can read, run, and extend scenarios with minimal setup.

## Folder Layout

```text
e2e/
├── features/                     # Plain-English Cucumber BDD journeys by user profile
│   ├── system-admin/             # Full platform administrator journeys
│   ├── tenant-admin/             # Single-tenant administrator journeys
│   ├── workflow-designer/        # Workflow builder & access-guard journeys
│   └── tenant-user/              # Standard end-user access & session journeys
├── specs/                        # Feature-level Playwright Test specs (*.spec.ts)
│   ├── auth/
│   └── system-admin/
├── pages/                        # Shared Page Objects (UI locators in one place)
├── steps/                        # Reusable Cucumber step definitions
└── support/                      # Profiles, API helpers, GatewayWorld, lifecycle hooks
```

## Quick Start

1. Install dependencies and Chromium (first time only):
   ```bash
   pnpm --dir e2e install
   pnpm --dir e2e install:browsers
   ```
2. Start backend (`http://localhost:8000`) and frontend (`http://localhost:3000`).
3. Run tests:
   ```bash
   # Mandatory after every feature addition or modification:
   pnpm --dir e2e test:journeys

   # Fast smoke suite:
   pnpm --dir e2e test:smoke

   # Run one user profile folder:
   pnpm --dir e2e test:system-admin
   pnpm --dir e2e test:tenant-admin
   pnpm --dir e2e test:workflow-designer
   pnpm --dir e2e test:tenant-user

   # Run Playwright feature specs:
   pnpm --dir e2e test:pw

   # Run a single feature tag:
   pnpm --dir e2e test:cucumber --tags "@feature:admin-users"

   # Watch live browser while debugging:
   HEADLESS=false pnpm --dir e2e test:system-admin
   ```

## How to Add or Edit a Scenario (No Framework Expertise Needed)

1. Open the user profile folder under `e2e/features/<profile>/`.
2. Add a short `Scenario:` (3–5 steps) reusing the plain-English steps below:
   - `Given I am signed in as a "system_admin"` (or `"tenant_admin"`, `"workflow_designer"`, `"tenant_user"`)
   - `Given I am on the login page`
   - `When I sign in with email "..." and password "..."`
   - `When I open the "/admin/users" page`
   - `When I create a test user named "Maya Patel"`
   - `When I switch role to "Designer"`
   - `When I log out`
   - `Then I should be on a page matching "/admin"`
   - `Then I should see the heading "User Management"`
   - `Then I should see the login error "Invalid credential or password does not match"`
   - `Then the created test user should appear in the user list`
   - `Then I should be redirected away from "/admin"`
3. Tag every scenario with `@feature:<name>` (and `@journey` for core journeys).
4. Verify step matching without launching a browser:
   ```bash
   pnpm --dir e2e test:dry
   ```

## Environment Variables (Optional)

| Variable | Default | Purpose |
| --- | --- | --- |
| `E2E_BASE_URL` | `http://localhost:3000` | Frontend URL |
| `E2E_API_URL` | `http://localhost:8000` | Backend API URL |
| `HEADLESS` | `true` | Set `false` to watch the browser |
| `E2E_SYSTEM_ADMIN_EMAIL` / `_PASSWORD` | `admin@gateway.com` / `test` | System admin test credentials |
| `E2E_TENANT_ADMIN_EMAIL` / `_PASSWORD` | `tenant_admin@gateway.com` / `test` | Tenant admin test credentials |
| `E2E_WORKFLOW_DESIGNER_EMAIL` / `_PASSWORD` | `designer@gateway.com` / `test` | Auto-provisioned via API if absent |
| `E2E_TENANT_USER_EMAIL` / `_PASSWORD` | `user@gateway.com` / `test` | Standard user test credentials |
