# UI Component Styling Standard

This document defines the product-wide visual treatment for common UI elements. Material Design 3 (MD3) is the foundation; the product's brand and established design tokens take precedence where they are already coherent and accessible.

## 1. Core rule

All components must use semantic design tokens and shared component variants. Do not hardcode brand hex values, one-off font sizes, radii, shadows, borders, or spacing in feature components. If a required token is missing, add it to the canonical theme (normally `global.css`) and map it to Tailwind using the configuration style appropriate to the installed Tailwind version.

## 2. Shape, corner radius and rounded treatment (mandatory)

Rounded corners are the default visual language for this skill. MD3 provides a shape system and component shape treatments; the exact pixel values below are our recommended product defaults, not a claim that MD3 mandates these exact values for every component. Read `references/design-tokens.md` for the canonical shape scale and aliases.

- Buttons: use the shared `--radius-button` token mapped to `medium` (`12px`) so actionable controls clearly separate from full-pill status badges. Never mix square, pill and random-radius buttons on sibling pages.
- Icon buttons: use a circular shape for standard icon-only actions, or the shared rounded-square variant where the component pattern requires it.
- Cards and panels: use `--radius-card` (recommended 16px).
- Text fields and form controls: use `--radius-field` (recommended 12px).
- Dialogs and large overlays: use `--radius-dialog` (recommended 24px).
- Menus, dropdowns and popovers: use `--radius-menu` (recommended 12px).
- Chips and badges: use `--radius-chip` (full/pill).
- Tooltips: use `--radius-tooltip` (recommended 8px).
- Table containers: use `--radius-table` (recommended 16px) on the outer container; do not round every cell independently.
- Chat bubbles: use `--radius-message` (recommended 16px), with a subtle speaker-specific corner variation only if it is part of the shared message component.

Rules:
- Do not use sharp square corners as the default. A square treatment requires a clear product reason (for example, a dense data grid or an existing established brand pattern).
- Never introduce arbitrary `rounded-[Npx]` utilities or inline border-radius values when a token exists.
- Keep radius values centralized in `global.css` and expose them through the project's Tailwind version-appropriate theme mapping.
- Do not use a single radius for every component; preserve the intentional hierarchy between controls, cards, dialogs and pills.
- When auditing an existing application, identify and fix accidental square-corner components in shared primitives first, rather than patching individual pages.

## 3. Action hierarchy and buttons

Use these variants consistently:

| Variant | Intended use | Visual treatment |
|---|---|---|
| `primary` | The main commit/continue action in a logical region | MD3 filled button using `primary` / `on-primary` |
| `secondary` | A meaningful alternative action | Filled-tonal using `secondary-container` / `on-secondary-container` |
| `outlined` | Lower-emphasis action, often alongside a primary action | Transparent/container surface with `outline` border and `on-surface` text |
| `text` | Tertiary actions, inline actions, low-emphasis navigation | No container; `primary` text and clear interactive states |
| `destructive` | Delete, revoke, remove, or irreversible action | Error semantic treatment; confirmation for high-impact actions |
| `icon` | Compact standalone action | Standard icon button dimensions, tooltip where useful, accessible name always |

### CTA rules

- Give each logical action area one visually dominant primary CTA. This is a hierarchy rule, not a hard limit on the number of primary actions on an entire page.
- Use action-oriented labels such as “Save changes”, “Create project”, or “Send invitation”. Avoid vague labels such as “Submit” when a clearer label fits.
- Place the primary action consistently (for example, end/right side of a form action row in LTR layouts); keep cancel/back actions visually quieter.
- Do not style every clickable element as a filled button. Links, tabs, menus, chips, and icon buttons have distinct roles.
- Destructive actions must not be confused with primary progression. Use error styling and a confirmation step when the action is consequential or difficult to reverse.
- Define shared sizes (for example `sm`, `md`, `lg`) centrally. Do not invent page-specific button heights or padding.
- Include default, hover, focus-visible, pressed, disabled, and loading states. Prevent layout shifts when loading labels or indicators appear.

### Spatial zoning: status vs CTAs (LTR)

Keep non-actionable identity/status metadata visually and spatially separated from actionable controls:

| Surface | Left (`start`) | Right (`end`) |
|---|---|---|
| **Page / panel header** | Title, subtitle, status/version `Badge`s | Secondary/outline actions, then 1 primary `Button` far-right |
| **Card header** | Card title + status `Badge` | Compact action/overflow `IconButton` |
| **Card / dialog / form footer** | Meta info (e.g., last saved) or low-emphasis destructive link | Cancel/Back (`ghost`/`outline`), then primary commit `Button` far-right |
| **Table rows** | Name + status/metadata `Badge` in own columns | Dedicated right-aligned `Actions` column (`IconButton`s or row menu) |
| **Filter / toolbar** | Search + filter chips | View toggles / `Export` / `Create` CTA |

On narrow viewports (`< 640px`), allow the right action group to wrap below the title/status row while keeping primary commit order consistent.

## 4. Cards, panels and containers

- Use semantic surface roles (`surface`, `surface-container-low`, `surface-container`, `surface-container-high`, etc.) rather than arbitrary fills.
- Default cards should be visually quiet: consistent radius, restrained border or tonal separation, and little or no shadow.
- Reserve elevation for meaningful hierarchy (menus, dialogs, floating surfaces, or a deliberately elevated card). Do not stack shadows on nested cards.
- Avoid unnecessary card-in-card nesting. Use spacing, headings, dividers, and surface variation to group content.
- Clickable cards must expose an obvious hover/focus treatment and a meaningful accessible interaction target. Do not make a whole card clickable if it contains conflicting nested actions.

## 5. Text fields and form controls

- Use the project's shared field component and accessible primitive. Prefer outlined fields as the default where this matches the product's established form language.
- Labels remain visible when a value is entered; placeholders are examples or hints, never the only label.
- Standardize field height, horizontal padding, label placement, radius, border width, helper text, and validation spacing.
- Focus uses `primary` (or the project's focus token) with a visible focus indicator; error uses `error` and `on-error-container`/appropriate semantic roles; disabled uses disabled tokens and reduced emphasis.
- Distinguish error, warning, success, read-only, and disabled states. Do not rely on color alone; include text or icons where appropriate.
- Associate helper and error messages programmatically with the input. Preserve keyboard and screen-reader behavior.
- Use consistent widths and responsive behavior; avoid arbitrary fixed widths that break narrow layouts.

## 6. Outlines, dividers and focus rings

- Use `outline` for controls that need a visible boundary and `outline-variant` for subtle separators or low-emphasis borders.
- Do not use strong outlines around every container. Use surface contrast and whitespace first; borders should clarify grouping or affordance.
- Dividers should be subtle and used only when spacing alone does not communicate grouping.
- Keyboard focus must be clearly visible and must not be removed. Use a centralized focus-ring token/style, with sufficient contrast against adjacent surfaces.
- Do not use the same border treatment for decorative containers, interactive fields, selected items, and focus states; their semantic roles differ.

## 7. Chips, badges and status indicators

- Use chips for selectable/filterable/compact categorical interaction; use badges for short status or count metadata. Do not interchange them without a reason.
- Keep filled tonal `Badge` variants flat (no border, `cursor-default`) and pill-shaped (`--radius-chip` / `full`) so they never visually compete with rounded-rectangle (`--radius-button` / `12px`) elevated (`shadow-xs`) buttons. Reserve `border` on badges for the `outline` variant only.
- Define semantic status variants centrally: `success`, `warning`, `error`, `info`, and `neutral`.
- Status colors must map to semantic tokens and maintain text/background contrast. Do not invent a new color for each status label.
- Never communicate status through color alone. Pair color with readable text and, where useful, a consistent icon.
- Keep chip and badge shapes, padding, font role, and icon spacing consistent. Avoid oversized pill badges for ordinary metadata.

## 8. Chat bubbles and message surfaces

For products with chat or messaging interfaces, define dedicated semantic tokens and components rather than reusing generic cards:

- `message-user`: user-authored message surface and readable foreground.
- `message-assistant`: assistant/system response surface and readable foreground.
- `message-system`: neutral event/status surface, visually distinct from authored messages.
- Optional `message-error` and `message-warning` for delivery or safety states.

Rules:
- User and assistant messages must be distinguishable without depending on color alone (alignment, avatar/label, or metadata may help).
- Keep bubble radius, maximum width, padding, paragraph spacing, and timestamp treatment consistent.
- Preserve readable contrast in light and dark themes.
- Do not use brand-primary fill for every assistant message by default; reserve strong primary color for meaningful emphasis or user messages only if that is the product convention.
- Support long text, links, code, lists, attachments, streaming, retry, and error states without overflow.
- On mobile, bubbles should use available width without touching viewport edges.

## 9. Dialogs, menus, tooltips and snackbars

- Use established accessible primitives and shared components; do not implement focus management from scratch when the project already has a library for it.
- Dialogs use the appropriate surface-container/elevation role, consistent shape, title/body/action spacing, and predictable action order.
- Menus and popovers use a consistent elevated surface, item height, selected/hover/focus treatment, and keyboard navigation.
- Tooltips are for supplementary labels, not essential instructions or the only accessible name.
- Snackbars/toasts communicate transient feedback. Persistent or actionable errors belong in an inline alert or page-level error state.

## 10. Tables, lists and navigation

- Standardize row height, cell padding, header typography, dividers, hover/selected states, empty states, and responsive overflow behavior.
- Do not use color fills on every table row unless the information hierarchy requires it.
- Navigation selected states must be consistent across sidebar, top navigation, tabs, and mobile navigation while respecting each pattern's role.
- Tabs represent peer views within a context; do not use tabs as a substitute for primary application navigation.

## 11. Motion and interaction feedback

- Use restrained, purposeful transitions for state changes. Follow reduced-motion preferences.
- Define motion durations/easing centrally if the product uses motion tokens.
- Every interactive element needs visible feedback for keyboard and pointer interaction. Touch behavior must not depend on hover.

## 12. Responsive and accessibility requirements

- Check common narrow, medium, and wide viewports; adapt layout without changing component semantics.
- Maintain WCAG 2.2 AA contrast targets and keyboard operability.
- Ensure targets are comfortably usable on touch screens and have accessible names, labels, and focus order.
- Test text zoom/reflow and long content where practical.

## 13. Adding a new visual pattern

Before adding a new style:
1. Search for an existing shared component/variant.
2. Confirm the semantic role and why existing variants do not fit.
3. Add or extend a token in the canonical theme if needed.
4. Implement the reusable component/variant, not a one-page special case.
5. Document usage and states, then update tests/stories or the audit checklist.

## 14. Default hierarchy examples

- Form footer: `primary` + `text` or `outlined` cancel/back.
- Page toolbar: one `primary` action, secondary actions outlined/text, overflow actions in a menu.
- Destructive confirmation: destructive action + neutral cancel.
- Empty state: concise explanation + one relevant primary CTA.
- Status display: semantic badge/chip + text label.
