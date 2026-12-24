---
name: frontend-development
description: Frontend development standards for implementing, modifying, and maintaining application features in the Next.js frontend. Covers architecture, reusable components, TypeScript, API integration, accessibility, testing, coverage, and regression prevention.
---

# Frontend Development Skill

## 1. Core Principles

- Follow existing project architecture, conventions, and coding standards.
- Prefer reusable, maintainable, and modular components.
- Use TypeScript with explicit types; avoid `any` unless justified.
- Reuse existing utilities, hooks, components, and API services before creating new ones.
- Avoid unnecessary dependencies, duplicated logic, and hardcoded configuration.
- Handle loading, empty, success, and error states appropriately.

## 2. Product & Design Alignment

- Follow approved requirements, acceptance criteria, and applicable user personas.
- Do not introduce functional changes outside the approved scope.
- Follow existing design tokens and shared UI components.
- Delegate design-system, Material 3, shared UI primitive, and visual consistency work to `md3-unified-ui`.
- Ensure responsive layouts, accessibility, and light/dark theme compatibility where applicable.

## 3. API, State & Security

- Use established API clients and service-layer patterns.
- Keep API calls and business logic separate from presentation components.
- Implement appropriate loading, error, retry, and empty states.
- Enforce role-based UI permissions without treating frontend checks as backend authorization.
- Never expose secrets, credentials, or sensitive configuration in frontend code.

## 4. Mandatory Testing

Every new or modified feature must include appropriate automated tests.

| Test level | Responsibility |
|---|---|
| Unit | Utilities, hooks, and isolated logic |
| Component | Rendering, interactions, and validation |
| Integration | API integration and component interactions |
| E2E | Complete user workflows |
| BDD | Business scenarios using Cucumber |

Use `e2e-cucumber-playwright` for E2E and BDD testing.

Test applicable scenarios:
- Happy path and negative cases.
- Input validation and boundary conditions.
- Loading, empty, and error states.
- Role-based access and permissions.
- Data persistence and navigation.
- Regression of impacted functionality.

Test all applicable personas: `system_admin`, `tenant_admin`, `workflow_designer`, and `tenant_user`.

## 5. Code Coverage

- Maintain a minimum of **80% coverage** for statements, branches, functions, and lines.
- New or modified code must meet the coverage target.
- Do not reduce existing coverage.
- If the existing baseline is below 80%, improve it progressively without introducing coverage regressions.
- Coverage must be measured through actual test instrumentation.

## 6. Regression & Defect Handling

- Every bug fix must include a regression test.
- Identify impacted components, pages, and workflows; add regression tests to prevent recurrence.