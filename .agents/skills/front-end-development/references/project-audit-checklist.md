# Existing application UI consistency audit

Use this checklist before a broad UI refactor. Record findings and fix the highest-impact inconsistencies first.

## Discovery

- [ ] Identify Next.js version and router type.
- [ ] Identify Tailwind major version and configuration location.
- [ ] Find canonical global stylesheet and root layout.
- [ ] Find font loading and theme/dark-mode mechanism.
- [ ] Inventory component library, headless primitives and icon package.
- [ ] Identify repeated components and duplicated style patterns.

## Visual consistency

- [ ] Font family and weights are consistent.
- [ ] Heading/body/label hierarchy is consistent.
- [ ] Semantic colors are used consistently.
- [ ] Spacing and page gutters follow a shared scale.
- [ ] Corner radii follow the documented shape scale: rounded buttons, cards, fields, dialogs, menus, chips, tooltips, tables and message bubbles.
- [ ] No accidental square-corner components or arbitrary one-off radius values remain.
- [ ] Elevation is purposeful and consistent.
- [ ] Buttons, fields, cards, tables and dialogs share variants and states.

## UX and accessibility

- [ ] Mobile/tablet/desktop layouts work without unintended overflow.
- [ ] Forms have labels, hints and useful validation messages.
- [ ] Keyboard navigation and visible focus work.
- [ ] Dialog/menu focus behavior is correct.
- [ ] Contrast is adequate and status is not color-only.
- [ ] Loading, empty, error and success states are designed.
- [ ] Reduced-motion preference is respected.

## Engineering quality

- [ ] No duplicate theme/token source was added.
- [ ] Shared components are used rather than copied markup.
- [ ] Client components are limited to interactive/browser-dependent areas.
- [ ] No avoidable hydration or console errors.
- [ ] Lint, typecheck, tests and build run successfully where available.

## Audit output

For each issue, report: route/component, inconsistency, user impact, recommended shared token/component change, scope/risk, and validation method. Prefer fixing the shared root cause over patching individual pages.
