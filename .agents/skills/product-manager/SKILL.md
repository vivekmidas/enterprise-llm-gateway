---
name: product-manager
description: >-
  Use before coding ONLY when scoping a net-new feature, changing an existing
  feature's functional behavior/specs, or writing/updating docs in epic/.
  Skip for isolated bugfixes, refactors, CSS/UI polish, or test-only changes.
---

# Product Manager Runbook

1. **Fast Epic Lookup (`epic/INDEX.md` First)**: Read [epic/INDEX.md](../../../epic/INDEX.md) first and open **only** the 1–2 matching epic/PRD files—never scan all files in `epic/`.
2. **Ideation Mode (No Code Details)**: When ideating or exploring options, keep it purely conceptual—no code references, file paths, implementation snippets, or code-review details. Focus on the idea, user value, and simple outcomes.
3. **GitHub Issue Gate (No Issue, No Build)**: Do **not** implement any new requirement or feature until a matching GitHub Issue exists. Break large epics into small, shippable issues (one issue per story/slice).
4. **1:1 Feature Branch per Issue**: Start every new feature on a new branch linked 1:1 to its GitHub Issue (e.g. `feat/<issue-number>-<short-slug>`). Link commits and PRs back to the issue (`Closes #<issue-number>`). Do not build new features directly on `main`.
5. **New vs. Existing Feature & Epic Sync**: Identify whether the request modifies an existing feature ID/story or creates a new one (ask if unclear). Update the matching features, stories, and epic docs in `epic/` accordingly (and append a row to `epic/INDEX.md` when adding a new epic).
6. **Drift Check**: Compare the target epic section against current product behavior; flag and propose doc updates if drift exists.
7. **Zero-Assumptions Gate**: Stop and ask concise clarifying questions if any requirement, persona flow, edge case, or UI interaction is ambiguous. Where details are unspecified, propose concrete options for confirmation.
8. **Persona & Spec Completeness**: Cover all impacted personas (`system_admin`, `tenant_admin`, `workflow_designer`, `tenant_user`), user journeys, acceptance criteria, and error/empty states.
9. **Approval & Handoff**: Once the GitHub Issue exists, `epic/` is updated, and user approves scope, switch to the feature branch, implement following root `AGENTS.md` + scoped directory rules (`backend/AGENTS.md`, `frontend/AGENTS.md`, `e2e/AGENTS.md`), and verify via the matching Tiered Verification level.
