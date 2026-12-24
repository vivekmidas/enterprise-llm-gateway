---
name: md3-unified-ui
description: >-
  MD3-aligned design system, token, and component creation runbook for frontend/
  and client/. Stack facts and everyday UI rules auto-load via frontend/AGENTS.md;
  load this skill ONLY when creating new shared UI primitives, new page layouts,
  editing frontend/app/globals.css tokens, or running a UI consistency audit.
---

# MD3 Unified UI Runbook

Fixed stack facts (`Next.js 16 App Router`, `Tailwind v4`, `frontend/app/globals.css`, `frontend/app/components/ui/`) auto-load in [frontend/AGENTS.md](../../../frontend/AGENTS.md)—do **not** spend tool calls re-discovering router, Tailwind version, or fonts.

## Reference Routing (Open Only What You Need)

| Task | Reference File |
| --- | --- |
| CTA hierarchy, buttons, cards, fields, chips, chat bubbles, dialogs, tables, nav | [ui-component-styling.md](./references/ui-component-styling.md) |
| Semantic CSS variables, `--shape-*` radius mapping, light/dark surface pairs | [design-tokens.md](./references/design-tokens.md) |
| Type scale roles (display, headline, title, body, label) | [typography-system.md](./references/typography-system.md) |
| Shared primitive prop/variant API design (`cva`, states, composition) | [component-guidelines.md](./references/component-guidelines.md) |
| MD3 tonal elevation, state layers, accessibility foundations | [material3-implementation.md](./references/material3-implementation.md) |
| Broad multi-page visual consistency audit | [project-audit-checklist.md](./references/project-audit-checklist.md) |

## Component & Page Creation Protocol
1. **Reuse first (mandatory search before creating):**
   - Check `frontend/app/components/ui/` (`badge`, `button`, `card`, `chat-message`, `dialog`, `empty-state`, `form-field`, `snackbar`, `index.ts`) and `frontend/app/components/` (`Alert`, `Breadcrumb`, `ChoiceCheckboxList`, `HasPermission`, `MetricCard`, `SearchFilterBar`, `Skeleton`, `Tabs`, `Tooltip`) before authoring any new primitive or modal.
   - Extend an existing component with typed variants (`cva`) rather than duplicating markup across pages.
   - **Single UI kit per surface:** Do **not** mix `@mui/material`, `@base-ui/react`, and custom Tailwind `ui/` primitives arbitrarily inside the same new component — default to `frontend/app/components/ui/` (Tailwind v4 + `cva` + `@base-ui/react` where headless behavior is needed).
   - **Prevent monolith growth:** Keep new components focused and composable; extract repeated sub-sections/hooks instead of adding large unrelated logic blocks into oversized files (e.g., `PropertiesPanel.tsx`, `RunVisualizerModal.tsx`).
2. **Tokens & shapes:** Bind colors, borders, and radii strictly to `frontend/app/globals.css` semantic tokens (`--primary`, `--surface-container*`, `--outline*`, `--shape-*`). Add missing tokens centrally in `globals.css`, never as inline hex, arbitrary `text-[13px]`, `!important`, or ad-hoc `rounded-[...]`.
3. **States, a11y & enterprise security:**
   - Cover `default`, `hover`, `focus-visible`, `disabled`, `loading`, `error`, and `empty` states; verify mobile/desktop widths, explicit `<label>` bindings, keyboard/Escape navigation, focus restoration, and non-color-only status indicators.
   - **Never** store raw provider API keys/secrets in browser state, `localStorage`, or `console.log`. Use `fetch` via `frontend/lib/api.ts` (not `axios` for new calls), honor `AbortSignal`, and clean up streaming/SSE connections on unmount.
4. **Frontend testing strategy (match actual repo tooling):**
   - Today `frontend/package.json` has **no** Vitest/Jest/RTL runner and `e2e/package.json` has **no** `@axe-core/playwright`. Never claim component unit tests ran unless added.
   - Required checks today:
     - **Static:** `pnpm --dir frontend exec tsc --noEmit` + `pnpm --dir frontend lint` (for touched files).
     - **Screen/State Matrix (Playwright Test):** Add/update `e2e/specs/<domain>/*.spec.ts` covering positive/negative form validation, loading/empty/error states, RBAC guards, and keyboard/dialog flows with mocked external APIs (`page.route`).
     - **Critical Journeys (Cucumber):** Update matching `@journey` feature only when a core cross-page business flow changes.
     - **Coverage Manifest:** Map new/changed UI acceptance criteria in [qa/coverage-matrix.yaml](../../../qa/coverage-matrix.yaml).
   - **Recommended next additions (flag before installing):** Add `vitest` + `@testing-library/react` for complex pure logic/stateful UI components, and `@axe-core/playwright` for automated WCAG 2.2 AA gates.

## Completion Gate
- [ ] Reused existing primitives from `frontend/app/components/ui/` / `frontend/app/components/` (no duplicate UI component or mixed UI kit).
- [ ] Tokens/shapes sourced solely from `frontend/app/globals.css`; all interactive/empty/error/loading states + a11y basics verified.
- [ ] Zero raw secrets in client state/logs; zero hardcoded `http://localhost:8000`; `tsc --noEmit` + targeted Playwright/Cucumber spec green.
- [ ] Policy check green: `./scripts/check-policies.sh`.
