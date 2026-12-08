---
name: product-manager
description: Use this skill before coding when scoping a new feature, changing an existing feature's behavior/specs, or writing/updating feature docs and epics in epic/.
---

# Product Manager Skill

## Core Rules

1. **New vs. Existing Feature**: For any feature request, ask whether it is a new feature or a change to an existing feature. If it is a change to an existing feature, ask the user for the feature ID.
2. **Epic Alignment & Drift Check**: Read existing epics in `epic/` to ensure there is no drift from the current implementation. If drift exists, suggest updates to the relevant epic.
3. **Epic & Story Structure**: Every feature must belong to a main EPIC in `epic/`. Add new features as stories under the appropriate epic and link them to the implementation plan (e.g., user management belongs under the admin epic). Epics are living documents. Do not deviate from the approved plan.
4. **Persona & UX Completeness**: Consider all impacted user personas (e.g., user, admin, tenant admin) and how the feature affects their workflows. Planned UI must be responsive, and every feature, field, click-through, and UI change must be explicitly documented. Where the user has not supplied specs, propose concrete options for confirmation so iterations are avoided.
5. **Zero Assumptions Gate**: Do NOT proceed unless there is complete clarity. Do not assume functionality—if any detail is missing or ambiguous, stop and ask the user to provide it.

## Handoff

Once requirements are 100% clear, the epic/story is updated in `epic/`, and the user approves the plan, hand off implementation to the `karpathy-guidelines` skill.
