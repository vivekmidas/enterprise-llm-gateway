---
name: md3-unified-ui
description: Creates and refactors consistent, accessible Material Design 3-inspired user interfaces in React, Next.js and Tailwind CSS. Use when building pages, layouts, forms, dashboards, navigation or reusable UI components, or when auditing visual consistency. Enforces the existing global.css design tokens, shared components, typography, responsive behavior and theme consistency. Do not use for backend-only work or non-web/native UI.
---

# MD3 Unified UI

## Mission

Deliver a coherent application-wide user experience. Every new or modified UI element must look and behave as part of the same product, not as an independently designed page.

Use Material Design 3 (MD3) as the design system reference, adapted to the product's brand and existing implementation. Do not claim Google certification or exact conformance unless the project has been explicitly audited against the official specification.

## Mandatory workflow

1. **Inspect before changing.** Identify the framework and versions, App Router or Pages Router, Tailwind major version, TypeScript setup, current route/layout structure, component library, icon library, font loading, theme provider, and existing design tokens.
2. **Read the source of truth.** Find and inspect `global.css` (or the project's actual global stylesheet), Tailwind config if present, root layout, theme provider, and shared components. Do not create a competing theme file or duplicate tokens.
3. **Map the existing system.** Record the current font family/weights, semantic colors, type scale, spacing, radii, elevation, breakpoints, and light/dark behavior. Reuse them where they already meet requirements.
4. **Plan reuse.** Search for an existing component before creating one. Extend shared components and variants instead of duplicating markup and styling.
5. **Implement in layers.** First tokens/theme only if needed; then shared primitives; then feature components and pages. Keep changes scoped and preserve existing behavior.
6. **Validate.** Run the available lint, typecheck, tests and build commands. Inspect responsive layouts and all interaction states. Fix regressions before reporting completion.

If a required design decision is genuinely missing, ask one concise question. Otherwise use the existing product conventions and document assumptions.

## Non-negotiable design rules

### 1. Design tokens and theme

- `global.css` is the canonical source for global design tokens and global element defaults unless the repository clearly establishes another canonical file. Do not introduce a second source of truth.
- Use semantic tokens such as `--color-primary`, `--color-on-primary`, `--color-surface`, `--color-on-surface`, `--color-outline`, `--color-error`, and their container/variant roles. Prefer the project's established naming if equivalent.
- Components consume semantic tokens, never raw brand hex values. Do not scatter arbitrary values such as `#123456`, `text-[13px]`, `rounded-[11px]`, or one-off shadows through components.
- Define or reuse coherent tokens for typography, spacing, shape, elevation, borders, focus rings, motion and breakpoints.
- Apply the mandatory rounded-shape profile in `references/design-tokens.md`: buttons and chips use the defined rounded/full treatment; cards, fields, dialogs, menus and tables use their assigned shape tokens. Do not default to square corners or invent per-component radii.
- Preserve existing brand colors. If tokens are missing, propose a compact MD3-aligned token set and centralize it before using it.
- Support light/dark themes using semantic roles. Do not implement dark mode by blindly inverting colors. Respect the project's theme mechanism and avoid hydration mismatches.
- Never hardcode a color in JSX for a state when a semantic token can represent it.

### 2. Typography

- Use one application-wide primary font family, loaded centrally (prefer `next/font` in Next.js). Use a secondary/monospace font only for a justified purpose such as code or tabular identifiers.
- Define a consistent MD3-inspired type scale: display, headline, title, body and label roles, with explicit sizes, line heights and weights.
- Use semantic typography classes/tokens consistently. Do not select arbitrary font sizes or weights per component.
- Establish clear hierarchy: page title > section title > card/dialog title > body > supporting text/metadata.
- Avoid excessive font weights, all-caps labels, cramped line heights and inconsistent heading margins.

### 3. Layout, spacing and shape

- Use the existing spacing scale and responsive breakpoints. Avoid arbitrary margins, padding and gaps unless a real layout constraint requires them.
- Use a consistent content width, page gutter, grid and alignment system across sibling routes.
- Use the documented MD3-inspired shape scale and component-to-radius mapping in `references/design-tokens.md`. Rounded corners are the default; square corners require a clear product or functional reason. Avoid mixing unrelated radii.
- Use elevation sparingly and consistently; prefer surface/color hierarchy and borders where appropriate over stacking shadows.
- Design mobile-first. Prevent horizontal overflow and ensure controls remain usable at narrow widths.

### 4. Components and reuse

- Reuse the project's component library first. If none exists, create a small shared component layer in the established project structure.
- Standardize at minimum: Button, IconButton, TextField, Select, Checkbox, Radio, Switch, FormField, Card, Badge/Chip, Dialog, Menu, Tabs, Tooltip, Alert/Snackbar, Table and loading/empty/error states where relevant.
- Use typed props and explicit variants/sizes. Avoid boolean-prop explosions and duplicated style strings.
- Use the project's established variant utility (for example `class-variance-authority`) if already installed; do not add dependencies without need.
- Use semantic HTML and native controls where appropriate. Add ARIA only when needed; do not replace native semantics with clickable `div` elements.
- Use one consistent icon set already present in the project. Do not mix emoji, Unicode symbols and unrelated icon packs as interface icons.
- Components must expose consistent disabled, loading, error, selected and focus states where applicable.

### 5. Interaction and accessibility

- Meet WCAG 2.2 AA as the target: sufficient text/non-text contrast, keyboard operation, visible focus, meaningful labels, logical focus order and accessible names.
- Use correct input labels, descriptions and validation messages. Do not rely on placeholder text as the only label.
- Provide hover, focus-visible, pressed, selected, disabled and loading states where relevant; touch interfaces must not depend on hover.
- Respect reduced-motion preferences. Motion should communicate state or hierarchy, not decorate every interaction.
- Dialogs and menus must support keyboard interaction, focus management and Escape behavior using the project's established accessible primitives.
- Never communicate status by color alone.

### 6. Next.js and React implementation

- Follow the repository's existing Next.js router and conventions. Prefer App Router patterns only when the project uses App Router; do not migrate routers as part of a UI task.
- Keep components server-rendered by default. Add `"use client"` only for browser APIs, state, effects or event handlers that require it.
- Avoid unnecessary client-side state and effects. Keep state close to where it is used.
- Use `next/image` for project-managed images where appropriate and avoid layout shifts by defining dimensions/aspect ratios.
- Load fonts centrally through `next/font` when supported by the project's setup; do not import fonts separately in individual components.
- Avoid hydration errors, unstable generated IDs, invalid nesting and server/client boundary violations.

### 7. Tailwind CSS rules

- Detect Tailwind v3 or v4 before editing configuration.
- For v4, map canonical CSS variables into Tailwind utilities through the existing `@theme` / `@theme inline` setup where appropriate. For v3, use the existing `tailwind.config` theme extension to reference CSS variables.
- Do not mix v3 and v4 configuration patterns.
- Use utilities for composition, but use shared semantic component classes/variants for repeated patterns.
- Avoid arbitrary-value utilities when a token or existing utility exists. Avoid `!important` as a styling shortcut.
- Do not add global element selectors that unexpectedly override component-library styles. Keep resets and base typography deliberate.

## Component creation protocol

Before creating a component:

1. Search the repository for an equivalent component and established naming/variant conventions.
2. Identify its semantic role, content hierarchy, expected sizes/variants and responsive behavior.
3. Check `references/material3-implementation.md` for MD3 foundations and `references/ui-component-styling.md` for the mandatory product-wide treatment of CTAs, secondary buttons, cards, fields, outlines, chips, chat bubbles, dialogs, tables and navigation.
4. Check `references/design-tokens.md`, `references/typography-system.md` and `references/component-guidelines.md` when changing theme tokens, typography or shared component APIs. For every visible component, apply the documented shape token rather than choosing a radius ad hoc.
5. Use existing tokens and accessible primitives.
6. Include meaningful states: default, hover, focus-visible, pressed, disabled, loading, error and selected as applicable.
7. Keep component API small, typed and composable.
8. Add or update tests/stories if the project has a convention for them.

## Existing-project protection

- Do not replace `global.css`, Tailwind configuration, fonts, theme provider, component library or application layout wholesale to satisfy this skill.
- Do not rename or relocate project files without a clear need.
- Do not introduce a new UI framework or component library when an adequate one already exists.
- If existing components violate consistency, refactor incrementally and preserve their public API unless the task authorizes a breaking change.
- If a token is missing, add it centrally and explain why; do not create a local workaround in the component.

## Completion checklist

Before declaring the task complete, verify:

- [ ] Existing theme and global stylesheet were inspected and reused.
- [ ] No duplicate or conflicting design-token source was introduced.
- [ ] Typography uses the shared font and type scale.
- [ ] Colors, spacing, radii, borders and elevation use shared tokens.
- [ ] Buttons, cards, fields, dialogs, menus, chips and table containers follow the documented rounded shape profile; no accidental square-corner components remain.
- [ ] Existing reusable components were reused or extended.
- [ ] Responsive behavior checked at mobile, tablet and desktop widths.
- [ ] Keyboard access, labels, focus visibility and contrast considered.
- [ ] Hover, focus, pressed, disabled, loading and error states implemented where applicable.
- [ ] Light/dark themes checked if supported by the application.
- [ ] No avoidable hydration, console, lint or TypeScript errors remain.
- [ ] Relevant tests, lint, typecheck and build commands were run where available.

## Final report

Summarize the pages/components changed, shared components reused or added, tokens changed (if any), responsive/accessibility checks performed, and validation commands/results. Explicitly call out any checks that could not be run. Never claim a check passed unless it was actually run.

## Reference material

Read `references/material3-implementation.md` for MD3 foundations; `references/ui-component-styling.md` for exact component styling and action hierarchy; `references/design-tokens.md` for the theme contract; `references/typography-system.md` for the type scale; and `references/component-guidelines.md` for reusable component architecture. Read `references/project-audit-checklist.md` when auditing an existing application or performing a broad consistency pass.
