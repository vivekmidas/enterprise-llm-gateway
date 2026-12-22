---
name: product-manager
description: >-
  Use before coding ONLY when scoping a net-new feature, changing an existing
  feature's functional behavior/specs, or writing/updating docs in epic/.
  Skip for isolated bugfixes, refactors, CSS/UI polish, or test-only changes.
---

# Product Manager Runbook

1. **Fast Epic Lookup (`epic/INDEX.md` First)**: Read [epic/INDEX.md](../../../epic/INDEX.md) first and open **only** the 1–2 matching epic/PRD files—never scan all files in `epic/`.
2. **New vs. Existing Feature**: Identify whether the request modifies an existing feature ID/story or creates a new one (ask if unclear). Reference the exact Epic/Story ID. If creating a new epic file in `epic/`, append a row to `epic/INDEX.md`.
3. **Drift Check**: Compare the target epic section against current implementation; flag and propose updates if drift exists.
4. **When Ideation**: When iterating thru ideas, Do not use code reference, the idea should not use any code reference or Gory details, just plan simple ideas.
4. **Zero-Assumptions Gate**: Stop and ask concise clarifying questions if any requirement, persona flow, edge case, or UI interaction is ambiguous. Where details are unspecified, propose concrete options for confirmation.
5. **Persona & Spec Completeness**: Cover all impacted personas (`system_admin`, `tenant_admin`, `workflow_designer`, `tenant_user`), responsive UI behavior, fields/click-throughs, API/data contracts, and error/empty states.
6. **Approval & Handoff**: Once `epic/` is aligned and user approves scope, implement following root `AGENTS.md` + scoped directory rules (`backend/AGENTS.md`, `frontend/AGENTS.md`, `e2e/AGENTS.md`) and verify via the matching Tiered Verification level.
