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
1. **Reuse first**: Check `frontend/app/components/ui/{button,card,badge,dialog,form-field,empty-state,snackbar,chat-message}.tsx` and `frontend/app/components/{Tabs,Tooltip,Alert,SearchFilterBar,MetricCard,Skeleton}.tsx`. Extend variants before creating new files.
2. **Tokens & shapes**: Bind colors, borders, and radii strictly to `frontend/app/globals.css` semantic tokens (`--primary`, `--surface-container*`, `--outline*`, `--shape-*`). Add missing tokens centrally in `globals.css`, never as inline hex or ad-hoc `rounded-[...]`.
3. **States & a11y**: Cover `default`, `hover`, `focus-visible`, `disabled`, `loading`, `error`, and `empty` states; verify mobile/desktop widths, `<label>` bindings, keyboard/Escape navigation, and light/dark contrast.
4. **Verify**: Run `pnpm --dir frontend exec tsc --noEmit` plus the matching UI test tier in root `AGENTS.md`.
