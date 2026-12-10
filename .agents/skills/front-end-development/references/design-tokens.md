# Design Token Contract

`global.css` (or the repository's established canonical theme file) is the single source of truth. This document defines token categories and a recommended rounded shape profile; it does not require replacing an existing coherent naming scheme or brand theme.

## Token families

- **Color:** primary/on-primary/primary-container/on-primary-container; secondary equivalents; tertiary equivalents; error/on-error/error-container; background; surface and surface-container levels; on-surface; outline/outline-variant; inverse roles; scrim.
- **Semantic status:** success, warning, info and neutral roles, each with foreground/container roles. Map these to the theme rather than hardcoding colors.
- **Typography:** font family, display/headline/title/body/label roles, weight, size, line-height and letter-spacing.
- **Spacing:** a consistent base scale for page gutters, section gaps, component gaps and control padding.
- **Shape:** a semantic shape scale plus component-specific aliases. Rounded corners are the default; square corners are exceptional.
- **Elevation:** a restrained set of shadow/elevation levels.
- **Interaction:** focus ring, hover/pressed overlays, disabled opacity/roles, motion duration/easing.
- **Layout:** content max-widths, breakpoints, navigation dimensions and grid conventions.

## Shape scale and mandatory component mapping

Use the following MD3-inspired semantic scale as the default mapping when a project has no established shape tokens. These pixel values are product defaults for this skill, not a claim that every value is prescribed verbatim by the MD3 specification. If the project already has a coherent radius scale, map the semantic names to its existing values while preserving the component hierarchy below.

| Semantic token | Default value | Typical use |
|---|---:|---|
| `extra-small` | `4px` | Small compact elements, tight visual details |
| `small` | `8px` | Tooltips, compact menus, small controls |
| `medium` | `12px` | Text fields, dropdowns, standard menus |
| `large` | `16px` | Cards, panels, table containers |
| `extra-large` | `24px` | Dialogs, large overlays and prominent surfaces |
| `full` | `9999px` | Pill buttons, chips, badges and circular controls |

Component aliases should point to the semantic scale instead of duplicating raw values:

| Component | Default alias | Expected appearance |
|---|---|---|
| Primary / secondary buttons | `--radius-button` → `full` by default, or `large` when the product uses a less-pill enterprise treatment | Clearly rounded; consistent across button variants and sizes |
| Icon buttons | `--radius-icon-button` → `full` for circular controls, otherwise `large` | Circular or consistently rounded-square |
| Cards and panels | `--radius-card` → `large` | Rounded, restrained corners |
| Text fields and form controls | `--radius-field` → `medium` | Rounded, not square |
| Dialogs and modals | `--radius-dialog` → `extra-large` | More generous rounding than cards |
| Dropdowns / popovers / menus | `--radius-menu` → `medium` | Rounded floating surface |
| Chips / badges | `--radius-chip` → `full` | Pill shape |
| Tooltips | `--radius-tooltip` → `small` | Subtle rounding |
| Table outer container | `--radius-table` → `large` | Rounded outer boundary; keep internal row separators aligned |
| Chat bubbles | `--radius-message` → `large` | Rounded message surfaces; may use a subtly differentiated corner only when it improves speaker distinction |

Do not apply one radius indiscriminately to every component. The hierarchy is intentional: compact controls are moderately rounded, cards are more rounded, dialogs are generous, and chips/pill controls are fully rounded. Avoid square-corner defaults unless a documented product requirement, dense data-grid pattern, or existing design language calls for them.

## Implementation contract

1. Inspect current tokens before proposing names or values.
2. Keep semantic aliases separate from raw palette values. Components should consume semantic aliases.
3. Define light and dark values for the same semantic roles when the application supports both themes. Shape tokens normally remain the same across themes.
4. Map tokens to Tailwind utilities using the detected Tailwind major version; do not mix v3 and v4 syntax.
5. Avoid creating duplicate aliases that drift. Prefer one canonical token and a documented alias only when compatibility requires it.
6. Do not choose a new brand palette without user/product direction. If no theme exists, propose a restrained MD3-aligned baseline and make it easy to replace centrally.
7. Do not hardcode `rounded-[...]` or inline `border-radius` values in feature components when a shape token or shared component variant exists.
8. If a component needs an exception, document the reason and implement it as a reusable variant/token rather than a one-off page override.

## Example structure (illustrative only)

```css
:root {
  /* Semantic roles: replace values with the product's approved palette. */
  --color-primary: ...;
  --color-on-primary: ...;
  --color-primary-container: ...;
  --color-on-primary-container: ...;
  --color-surface: ...;
  --color-on-surface: ...;
  --color-surface-container: ...;
  --color-outline: ...;
  --color-outline-variant: ...;
  --color-error: ...;

  --font-sans: ...;
  --type-body-md-size: ...;
  --type-body-md-line-height: ...;
  --space-1: ...;

  /* Shape scale: use the project's canonical values if already defined. */
  --shape-extra-small: 4px;
  --shape-small: 8px;
  --shape-medium: 12px;
  --shape-large: 16px;
  --shape-extra-large: 24px;
  --shape-full: 9999px;

  /* Component aliases: map aliases to the scale; do not repeat raw values. */
  --radius-button: var(--shape-full);
  --radius-icon-button: var(--shape-full);
  --radius-card: var(--shape-large);
  --radius-field: var(--shape-medium);
  --radius-dialog: var(--shape-extra-large);
  --radius-menu: var(--shape-medium);
  --radius-chip: var(--shape-full);
  --radius-tooltip: var(--shape-small);
  --radius-table: var(--shape-large);
  --radius-message: var(--shape-large);

  --focus-ring-width: ...;
}
```

The ellipses are intentional placeholders, not valid final CSS values. Derive colors, typography and spacing from the existing theme or an approved palette. The shape values above are usable defaults when no project shape system exists.

## Tailwind mapping notes

- **Tailwind v4:** expose CSS variables through the project's existing `@theme` or `@theme inline` mapping (for example, map `--radius-card` to a named radius utility where appropriate).
- **Tailwind v3:** extend `theme.borderRadius` using the canonical CSS variables.
- Detect the installed major version first. Do not add both configuration styles.
- Prefer shared component classes/variants such as `rounded-card` or the project's established equivalents over arbitrary radius utilities.
