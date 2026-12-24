# Project Guidelines

## 1. Core Coding Invariants (Always On)

- **Think Before Coding (Precedence Rule)**: **Stop and ask** when requirements, auth/tenant boundaries, destructive impact, or user-visible behavior are ambiguous. For low-risk internal implementation details (naming, local structure, test fixture shape), proceed and state assumptions explicitly. Surface tradeoffs or simpler alternatives instead of picking silently.
- **Simplicity & Comments**: Write minimum code that solves the exact request. Zero speculative features, abstractions for single-use code, or unrequested configurability. Keep logic readable for newcomers and add clear code comments explaining non-obvious reasoning.
- **Surgical Changes**: Touch only lines tracing directly to the user's request — **except** minimal adjacent edits required to preserve compilation, lint, type safety, or security invariants (note them clearly). Match existing file style. Remove only imports/variables orphaned by your own edits; mention pre-existing dead code instead of deleting it.
- **Goal-Driven Verification**: Define concrete verification checks before editing and run the matching verification tier below before reporting completion. Never claim a check passed unless executed.

---

## 2. Task-Gated Skills & Scoped Rules (Progressive Disclosure)

Directory rules (`backend/AGENTS.md`, `frontend/AGENTS.md`, `e2e/AGENTS.md`) auto-load core invariants with zero tool calls. **Do NOT preload all skills on every turn.** Load a `SKILL.md` (and its `references/*.md`) **only** when the task matches its trigger:

1. **Product Scoping (`product-manager` → `.agents/skills/product-manager/SKILL.md`)**: Load **only** for net-new features, behavioral/spec changes to existing features, or `epic/` doc updates. Always check `epic/INDEX.md` first instead of scanning all `epic/*.md`. **Skip** for bugfixes, refactors, CSS/UI polish, or test-only tasks.
2. **Backend Deep Patterns (`backend-api-development` → `.agents/skills/backend-api-development/SKILL.md`)**: Load when designing new FastAPI endpoints/routers, AuthN/AuthZ/RBAC flows, Redis/L1 hot-path caches, API test suites, or evaluating new `pyproject.toml` dependencies.
3. **Frontend Server State (`frontend-data-fetching` → `.agents/skills/front-end-data-fetching/SKILL.md`)**: Load when adding/migrating `frontend/lib/api.ts` methods, `frontend/lib/queries/*` `queryOptions` factories, `useMutation` invalidation/optimistic updates, or `refetchInterval` polling.
4. **Frontend Design System (`md3-unified-ui` → `.agents/skills/front-end-development/SKILL.md`)**: Load when building new pages/layouts, creating or refactoring shared components in `frontend/app/components/`, editing `frontend/app/globals.css` tokens, or auditing visual/accessibility consistency.
5. **Frontend UI & E2E Testing (`e2e-cucumber-playwright` → `.agents/skills/front-end-testing/SKILL.md`)**: Load when adding or modifying user-facing frontend features, Cucumber `.feature`/`.steps.ts` files, Page Objects, or Playwright `.spec.ts` files.

---

## 3. Tiered Verification Policy

Match verification effort to blast radius (or run `./scripts/verify-changed.sh`):

- **Tier 1 — Copy, styling/token tweak, isolated bugfix or refactor**:
  - Backend: `.venv/bin/pytest backend/tests/<targeted_test>.py`
  - Frontend: `pnpm --dir frontend exec tsc --noEmit` + targeted spec (`pnpm --dir e2e test:pw e2e/specs/<spec>.spec.ts` or `--tags "@feature:<name>"`) if UI behavior touched.
- **Tier 2 — Feature flow, form/query state, node/workflow UX, or endpoint contract change**:
  - Targeted unit/UI test **plus** affected journey tag (`pnpm --dir e2e test:cucumber --tags "@journey and @<domain>"`).
- **Tier 3 — Auth/RBAC, shared layout/Providers, cross-cutting API, or pre-PR**:
  - Affected backend `pytest` suite (`--cov-fail-under=80` Python code coverage) + `pnpm --dir frontend exec tsc --noEmit` + `./scripts/check-policies.sh` + `python3 scripts/check_coverage_matrix.py` + `pnpm --dir e2e test:journeys` (`./scripts/verify-changed.sh --full`).

### Waiver / Exception Policy (No Silent Bypasses)
If any binding rule must be temporarily deferred, record a waiver in the PR description / issue with: (1) exact rule bypassed, (2) owner/approver, (3) justification + compensating control, and (4) expiry date (max 30 days). Never disable a gate silently.

---

## 4. General Communication: Caveman Output

Use terse, ultra-compressed language for routine status replies. **Suspend caveman mode completely** for security findings, reliability/incident discussions, destructive actions, PRDs, epics, and clarifying questions/assumptions.

### Strict Boundaries (Safety Lock)

Do **NOT** apply caveman compression to:
- Codebase files, edits, JSON/YAML outputs, or CLI commands (must remain 100% syntactically correct and standard).
- Feature docs, epics (`epic/*.md`), PRDs, or explicit clarifying questions/assumptions required by `product-manager` or coding invariants.
- Security warnings or destructive actions (e.g., dropping tables, deleting data, force-pushing). Suspend caveman mode and explain clearly.

### Core Rules

1. **Drop**: Articles (`a`, `an`, `the`), filler words (`just`, `really`, `basically`), pleasantries (`sure`, `certainly`, `happy to`), and hedging.
2. **Grammar**: Sentence fragments mandatory. Use short synonyms.
3. **Accuracy**: Technical terms, identifiers, file paths, and code blocks stay exact.

### Intensity Level

Default to **Full** unless instructed otherwise:
- Pattern: `[thing] [action] [reason]. [next step].`
- Example: `Backend containerized. Dockerfile isolates Node env. docker-compose links MongoDB.`
