# Typography System

## Principle

Use one primary application font family and one shared type scale. Load fonts centrally (prefer `next/font` in Next.js). Components must not independently choose font families, arbitrary sizes, or weights.

## Roles

Use MD3-inspired semantic roles and map them to project-specific tokens/classes:

- Display: rare, high-impact hero numbers or marketing statements.
- Headline: page-level and major section headings.
- Title: cards, dialogs, panels, and subsection headings.
- Body: primary reading content and descriptions.
- Label: buttons, field labels, tabs, metadata and compact UI labels.

For each role define size, line-height, weight and letter-spacing centrally. Provide responsive adjustments only through documented tokens or semantic classes.

## Rules

- Establish hierarchy consistently: page title > section title > component title > body > supporting metadata.
- Use font weights deliberately; do not compensate for poor hierarchy by making everything bold.
- Keep body text comfortable to read and line lengths controlled for long-form content.
- Use tabular numerals for financial values, metrics, dates or aligned numeric columns when appropriate.
- Use a monospace family only for code, technical identifiers, or content where fixed-width alignment improves readability.
- Keep form labels, helper text, errors, buttons and table metadata consistent across the application.
- Avoid all-caps labels unless required by an established brand convention.
- Verify typography in both themes and at narrow viewport widths.
