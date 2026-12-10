# Material Design 3 implementation reference

This is a practical implementation guide, not a replacement for the official Material Design 3 specification. Use the official references for detailed component anatomy, accessibility, and token definitions:

- Material Design 3 styles: https://m3.material.io/styles
- Material Design 3 components: https://m3.material.io/components
- Material Design 3 foundations: https://m3.material.io/foundations
- Tailwind theme variables: https://tailwindcss.com/docs/theme
- Tailwind custom styles: https://tailwindcss.com/docs/adding-custom-styles
- Next.js CSS styling: https://nextjs.org/docs/app/getting-started/css
- Next.js font optimization: https://nextjs.org/docs/app/getting-started/fonts

## Semantic color roles

Prefer semantic roles over palette names. The exact token names should follow the repository's established naming convention.

| Role | Intended use |
|---|---|
| primary / on-primary | Main actions and their foreground |
| primary-container / on-primary-container | Tonal emphasis and contained actions |
| secondary / on-secondary | Supporting emphasis |
| tertiary / on-tertiary | Distinct complementary emphasis |
| surface / on-surface | Main page and content surfaces |
| surface-container-low through surface-container-highest | Layered surface hierarchy |
| surface-variant / on-surface-variant | Supporting surface and secondary content |
| outline / outline-variant | Strong and subtle boundaries |
| error / on-error and error-container roles | Error and destructive feedback |
| inverse-surface / inverse-on-surface | Inverse surfaces such as transient messages |

Do not assume a palette's numeric shade maps directly to a semantic role. Verify contrast for actual foreground/background pairs.

## Typography roles

Use a coherent type ramp with five role families:

- Display: rare, high-impact hero content.
- Headline: page and major section headings.
- Title: cards, dialogs, list groups and subsections.
- Body: primary reading content and supporting paragraphs.
- Label: buttons, tabs, form labels and compact metadata.

Each role needs a defined font size, line height, weight and (where needed) letter spacing. Choose values appropriate to the product and screen density; do not blindly force every MD3 reference size into a dense enterprise application.

## Shape and elevation

Define a small shape scale and apply it consistently. Common categories include small controls, medium cards/menus, and large dialogs/sheets. Use elevation/surface tonal hierarchy intentionally. Avoid decorative shadows on every element.

## State model

For interactive controls, consider:

- enabled/default
- hovered (pointer devices)
- focused and focus-visible
- pressed/active
- selected/checked
- disabled
- loading/busy
- invalid/error

Not every component uses every state. Do not encode state only through color; combine color with labels, icons, borders, or other cues as appropriate.

## Token architecture

A robust pattern is:

1. Define semantic CSS custom properties in the canonical global stylesheet.
2. Define light and dark values at the theme boundary (for example `:root` and `[data-theme="dark"]`, or the project's existing class strategy).
3. Map CSS variables to Tailwind theme utilities using the syntax supported by the installed Tailwind major version.
4. Consume semantic utilities in components; do not reference raw palette values in feature code.
5. Keep typography, spacing, shape, elevation, motion and layout tokens centralized alongside color tokens.

Tailwind v4 example (adapt names to the project):

```css
@import "tailwindcss";

:root {
  --md-sys-color-primary: /* project value */;
  --md-sys-color-on-primary: /* project value */;
  --md-sys-color-surface: /* project value */;
  --md-sys-color-on-surface: /* project value */;
  --md-sys-typescale-body-medium-size: 0.875rem;
  --md-sys-shape-corner-medium: 0.75rem;
}

@theme inline {
  --color-primary: var(--md-sys-color-primary);
  --color-on-primary: var(--md-sys-color-on-primary);
  --color-surface: var(--md-sys-color-surface);
  --color-on-surface: var(--md-sys-color-on-surface);
  --font-sans: var(--font-app);
}
```

This is illustrative only. Do not copy placeholder values or create a second token system if the project already has one. For Tailwind v3, extend `theme` in the existing config and reference CSS custom properties; do not use v4 `@theme` syntax.

## Component guidance

- Buttons: define a small set of semantic variants (filled, tonal, outlined, text) and consistent sizes. Use a real `button` element and expose loading/disabled states.
- Text fields: consistent label, supporting text, error text, leading/trailing adornments and focus treatment. Never rely only on placeholders.
- Cards: use for related content groups; avoid nesting cards repeatedly or using cards as a substitute for layout.
- Dialogs: clear title, concise content, predictable actions, accessible focus management and dismissal behavior.
- Navigation: use one consistent active/selected treatment and preserve keyboard semantics.
- Tables: consistent density, alignment, header treatment, row hover/selection and responsive overflow strategy.
- Feedback: use appropriate inline errors, alerts or snackbars; do not use transient messages for information users must retain.

## Product-specific adaptation

MD3 is a system, not a mandate to make every product look identical. Keep the product's brand personality, information density and user workflows while maintaining consistent roles, tokens, component behavior and accessibility.
