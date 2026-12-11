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

## 1. Runner Selection
- **Cucumber (`e2e/features/<profile>/*.feature` + `e2e/steps/*.steps.ts`)**: Cross-page business flows, RBAC persona guards, `@journey` / `@smoke` living specs. Tag every scenario with `@feature:<domain>`.
- **Playwright Test (`e2e/specs/*.spec.ts`)**: Focused component/screen validation matrices, form error states, network retry/failure handling.
- Reuse shared Page Objects in `e2e/pages/` and session/API seeders in `e2e/support/`.

## 2. Major User Journeys Registry (`@journey`)
1. `@journey @auth` — Login -> role default redirect -> non-admin route guard -> logout & back-nav block.
2. `@journey @admin` — Tenant/User/Role/API-Key CRUD + tenant filter + reload persistence.
3. `@journey @workflow-builder` — Canvas open -> node property edit -> save/run -> `RunVisualizerModal` status/output check.
4. `@journey @knowledge` — Knowledge Bases navigation -> collection/doc view -> query/search response render.

## 3. Tiered Execution Gate (Saves Time Without Losing Safety)
- **Tier 1 (Copy / CSS / isolated UI bugfix)**: `pnpm --dir e2e typecheck` + targeted spec (`pnpm --dir e2e test:pw e2e/specs/<spec>.spec.ts` or `test:cucumber --tags "@feature:<name>"`).
- **Tier 2 (Feature flow / state / route change)**: Targeted feature test **+** matching journey tag (`pnpm --dir e2e test:cucumber --tags "@journey and @<domain>"`).
- **Tier 3 (Auth/RBAC / shared layout / cross-cutting API / pre-PR)**: Targeted test **+** full `pnpm --dir e2e test:journeys`.
- Report exact commands run, pass/fail counts, and any missing server prerequisites honestly.
