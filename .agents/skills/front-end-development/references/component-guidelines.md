# Shared Component Guidelines

## Component architecture

- Search the codebase and existing UI library before creating a component.
- Put shared primitives in the repository's established shared UI location; do not impose a new folder structure if one already exists.
- Keep feature-specific composition in feature folders and reusable visual behavior in shared components.
- Use TypeScript props, semantic HTML, composable APIs and explicit variants/sizes.
- Prefer the project's installed accessible component primitives. Avoid adding dependencies unless a real gap exists.

## Minimum shared component inventory

Button, IconButton, Link, TextField, TextArea, Select, Checkbox, Radio, Switch, FormField, Card, Badge, Chip, Avatar, Divider, Tabs, Breadcrumbs, Menu, Tooltip, Dialog, Drawer, Alert, Snackbar/Toast, Table, Pagination, Skeleton, EmptyState and ErrorState.

Not every application needs every component. Add components as product requirements arise.

## Variant contract

Components should expose a small intentional set of variants and sizes. Examples:

- Button: `primary`, `secondary`, `outlined`, `text`, `destructive`; sizes such as `sm`, `md`, `lg`.
- TextField: `default`, `error`, `success`, `disabled`, `readOnly` states; size variants only if needed.
- Card: `default`, `outlined`, `elevated`, `interactive` where useful.
- Badge: `neutral`, `success`, `warning`, `error`, `info`.

These are semantic examples. Reuse established project naming when it already communicates the same meaning.

## Shape contract

- Every shared component must use the component-specific radius alias from `references/design-tokens.md` (for example `--radius-button`, `--radius-card`, `--radius-field`, `--radius-dialog`).
- Rounded corners are the default. Do not ship square-corner buttons, cards, fields or dialogs by accident.
- Do not hardcode component radii in feature-level JSX/Tailwind classes. A shape exception must be a documented reusable variant.

## State and behavior contract

For each interactive component, implement applicable default, hover, focus-visible, pressed, selected, disabled, loading, error and success states. Ensure keyboard and screen-reader behavior is correct. Do not create clickable non-semantic containers when a button or link is appropriate.

## Component Reuse – Mandatory

- Always inspect the existing component library before creating UI components.
- Reuse existing components and variants wherever possible.
- Do not duplicate components with similar functionality.
- Prefer composition and configurable props over duplicated implementations.
- Extend existing components without breaking backward compatibility.
- New reusable components must be placed in the shared component library.
- Page-specific components should only contain genuinely page-specific logic.
- All components must use centralized design tokens.
- Document new components and their supported variants.
- Before completing a task, audit for duplicate components and inconsistent styling.

## Documentation and quality

Document non-obvious variants and usage constraints. Add stories/tests if the repository uses Storybook or a component test framework. Update the visual audit checklist when adding a new reusable pattern.
