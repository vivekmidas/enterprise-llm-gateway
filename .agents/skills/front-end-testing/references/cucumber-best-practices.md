# Cucumber Best Practices

Use this reference when writing or reviewing Gherkin `.feature` files, step definitions, `GatewayWorld`, hooks, and tags in `e2e/`.

Official sources:
- https://cucumber.io/docs/bdd/better-gherkin
- https://cucumber.io/docs/gherkin/reference
- https://cucumber.io/docs/gherkin/step-organization
- https://cucumber.io/docs/cucumber/state
- https://cucumber.io/docs/cucumber/cucumber-expressions
- https://github.com/cucumber/cucumber-js/blob/main/docs/support_files/world.md

---

## 1. Write Declarative Gherkin (Golden Rule)

Treat `.feature` files as living specifications that any product manager, QA engineer, or developer can read without opening code.

- Describe **what** the user achieves and **why**, never **how** the DOM is structured.
- Avoid CSS selectors, button class names, internal API paths, or multi-step form mechanics in `.feature` files.

```gherkin
# ✅ Declarative, behavior-focused
@journey @feature:admin-users @admin
Scenario: Tenant admin creates a new user in their tenant
  Given I am signed in as a "tenant_admin"
  When I create a user named "Asha Rao" with email "asha@tenant.test" and role "tenant_user"
  Then "asha@tenant.test" should appear in the user list for my tenant

# ❌ Imperative UI script (brittle, hard to read)
Scenario: Click add user button and type inputs
  Given I open "http://localhost:3000/login"
  When I fill "#email-input" with "admin@tenant.test"
  And I click "button.bg-primary"
  And I wait 2000 milliseconds
  And I click "div.modal input[name=name]"
```

Exception: Procedural interaction wording is valid **only** when the interaction itself is the behavior under test (e.g., keyboard accessibility, Escape closing a modal, drag-and-drop node wiring on the Workflow Builder canvas).

## 2. Keep Scenarios Focused & Properly Structured

- **One rule/behavior per scenario:** Aim for 3–5 steps as a review heuristic. Long scenarios usually test multiple behaviors or leak UI clicks into Gherkin.
- **`Given` / `When` / `Then` discipline:**
  - `Given`: Initial precondition/state (past or present tense).
  - `When`: The single key user action or business event.
  - `Then`: Observable user-visible outcome(s).
  - Avoid chaining multiple `When`/`Then` cycles in one scenario unless testing an inherently sequential journey.
- **Use `Rule`:** Group scenarios illustrating the same business rule (e.g., `Rule: Tenant admins can only manage users inside their own tenant`).
- **Use `Background` sparingly:** Only include 1–2 lines of domain context shared by every scenario in the file/rule. Never hide DB seeding, server health checks, or auth token generation in `Background` (put infrastructure setup in hooks).
- **Use `Scenario Outline` + `Examples`:** Use for data-driven matrices (e.g., RBAC role access table across routes, or invalid login/form validation cases) instead of copy-pasting nearly identical scenarios.

## 3. Organize & Reuse Steps Cleanly

- Step definitions share **one global matching namespace** across all files under `e2e/steps/`.
- Organize step files by **domain capability** (`auth.steps.ts`, `admin-users.steps.ts`, `workflow-builder.steps.ts`, `knowledge.steps.ts`), not 1-to-1 per feature file.
- Reuse an existing step only when the domain action and observable behavior genuinely match; never distort wording or add vague catch-all steps just to lower step counts.
- Delegate UI locators and page actions to `e2e/pages/` Page Objects so step definitions stay thin (typically 2–6 lines each).

## 4. Prefer Cucumber Expressions Over Regex

Use readable Cucumber Expressions for parameters:
- `{string}` for visible labels, names, emails, messages, roles
- `{int}` / `{float}` for counts and numeric thresholds
- `{word}` for single-token identifiers
- Custom `defineParameterType(...)` for recurring domain enums (e.g., `{role}` matching `system_admin | tenant_admin | workflow_designer | tenant_user`).

Use regex only for small, bounded natural-language alternatives (e.g., `/^I (enable|disable) the workflow$/`). Avoid broad `.*` regexes that collide in the global namespace.

## 5. Scenario-Scoped `GatewayWorld` & Hooks

Cucumber instantiates a fresh `World` object for every scenario.

- Define `GatewayWorld extends World` in `e2e/support/world.ts` holding `context`, `page`, `apiRequest`, `currentRole`, and a `cleanupCallbacks: Array<() => Promise<void>>` list for deterministic teardown.
- Always declare step and hook functions with `async function (this: GatewayWorld, ...)` (not arrow functions) so `this` is strongly typed and explicitly owned by the scenario.
- Keep **hooks** (`BeforeAll`, `Before`, `After`, `AfterAll`) strictly for:
  - Browser launch/close (`BeforeAll` / `AfterAll`)
  - Per-scenario `BrowserContext` + `Page` + tracing setup (`Before`)
  - Conditional tagged setup (e.g., `Before({ tags: '@auth:fresh' }, ...)` for clean unauthenticated context)
  - Failure screenshot + Playwright trace attachment + resource cleanup (`After`)
- Never hide business preconditions inside hooks if the reader needs to know them to understand the scenario.

## 6. Intentional Tag Taxonomy (`enterprise-llm-gateway`)

Every `.feature` or `Scenario` must carry explicit, runner-recognized tags:

| Tag | Purpose |
| --- | --- |
| `@journey` | Major end-to-end user journey — **must run after every new feature addition or modification** |
| `@smoke` | Fast critical-path sanity checks (login, dashboard load, core navigation) |
| `@feature:<name>` | Links scenario to a feature area (e.g., `@feature:admin-users`, `@feature:workflow-builder`, `@feature:api-keys`, `@feature:knowledge`) |
| `@auth` / `@rbac` / `@admin` / `@workflow-builder` / `@knowledge` | Domain filter tags |
| `@negative` | Negative/error/permission-denial scenarios (401/403 UI handling, form validation) |
| `@wip` | Work-in-progress scenarios excluded from default CI/regression runs |

## Review Questions

- Does the scenario read like a real specification of product behavior without opening step code?
- Does it prove one coherent business rule or user outcome?
- Are all scenarios tagged with `@feature:<name>` (and `@journey` if a core product flow)?
- Is all mutable scenario state stored on `this: GatewayWorld` (zero module globals) and cleaned up in `After`?
- Could any new Cucumber Expression overlap an existing step in the global namespace?
- Are Playwright assertions (`expect(locator)...`) used inside steps/Page Objects with zero `waitForTimeout`?
