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
3. **GitHub Issue Gate (No Issue, No Build — with Incident Exception)**: Do **not** implement any new feature until a matching GitHub Issue exists. Break large epics into small, shippable issues (one issue per story/slice). **Exception:** Urgent production incidents, security hotfixes, or tiny isolated bugfixes may start immediately on a dedicated hotfix branch, provided the tracking issue and brief post-fix note are opened before merge.
4. **1:1 Feature Branch per Issue**: Start every new feature on a new branch linked 1:1 to its GitHub Issue (e.g. `feat/<issue-number>-<short-slug>`). Link commits and PRs back to the issue (`Closes #<issue-number>`). Do not build new features directly on `main`.
5. **New vs. Existing Feature & Epic Sync**: Identify whether the request modifies an existing feature ID/story or creates a new one (ask if unclear). Update the matching features, stories, and epic docs in `epic/` accordingly (and append a row to `epic/INDEX.md` when adding a new epic).
6. **Drift Check**: Compare the target epic section against current product behavior; flag and propose doc updates if drift exists.
7. **Zero-Assumptions Gate**: Stop and ask concise clarifying questions if any requirement, persona flow, edge case, or UI interaction is ambiguous. Where details are unspecified, propose concrete options for confirmation.
8. **Persona, Testable Criteria & Gateway Impact**: Cover all impacted personas (`system_admin`, `tenant_admin`, `workflow_designer`, `tenant_user`), user journeys, and error/empty states. Every spec must include:
   - **Atomic, testable acceptance criteria** mapped to [qa/coverage-matrix.yaml](../../../qa/coverage-matrix.yaml) (`critical` / `important`, persona, positive/negative polarity).
   - **Enterprise gateway impact check:** AuthZ/RBAC change, tenant isolation (SQL + Qdrant), audit logging, rate/cost quota impact, and expected failure modes (timeouts, provider `429`/`500`, Redis outage).
9. **Competitor Benchmark & Modular Design Check (Every Requirement)**: Before finalizing any new feature, node, connector, or behavior change:
   - Benchmark how leading tools (**n8n**, **Zapier**, **Dify**, **Langflow**, and domain leaders like **ServiceNow/PagerDuty** where relevant) solve the exact problem.
   - Aim to **match or beat** their functionality — call out where our governed multi-tenant strengths (RBAC, HITL, cited RAG, MCP Hub, deterministic gates, tracing) elevate the UX.
   - **Design modular, extensible code:** Prefer clean base classes / shared primitives (e.g., `BaseStreamListenerNode`, reusable `stream_gate`, `agent_invoke_node`) over niche single-use nodes so new brokers, providers, or domains plug in later without duplicating logic.
10. **Declarative Sample Catalogs (No Per-Workflow/Agent/Tool Scripts)**:
    - All new sample/test node configs, tools, agents, and workflows must be added as JSON entries inside `backend/scripts/sample_agents_and_workflows.json` and loaded/smoke-tested in one command via `backend/scripts/load_workflows.py` (`--list`, `--load --all`, `--dry-run`, `--name`).
    - Never commit raw secrets in the catalog — use `${ENV_VAR}` placeholders (e.g. `${SMTP_GMAIL_PASSWORD}`); preserve existing DB secret values when env vars are unset.
    - Store test input fixtures in JSON/JSONL files (never hardcode event payloads in Python); loaders create starter fixtures only when missing so tester edits are preserved.
11. **External Spec Review Loop (High-Risk / Multi-Node Epics)**: Before implementing complex specs (new triggers, multi-tenant state, security/HITL flows, or cross-domain connectors), run an iterative external LLM review loop (e.g., OpenAI via `OPENAI_API_KEY` read in-memory from `backend/.env` — **never** print or commit the key):
    - Request strict JSON: `{ verdict: "CONVERGED" | "REVISE", critical_blockers[], concrete_suggestions[], node_reusability_check, summary }`.
    - Audit existing-node reuse, DAG vs. Agent vs. Hybrid fit, contract/versioning, code-level tenant isolation, failure modes, and testability.
    - Resolve every blocker, re-submit with prior blockers listed, and loop up to **max 3 rounds** until `CONVERGED` (0 blockers). Escalate to the user if still `REVISE` after 3 rounds.
    - Append a concise **External Review Log** to the spec doc before handing off to build.
12. **Approval & Handoff**: Once the GitHub Issue exists, `epic/` is updated, competitor/modularity check and external review (if required) are complete, and user approves scope, switch to the feature branch, implement following root `AGENTS.md` + scoped directory rules (`backend/AGENTS.md`, `frontend/AGENTS.md`, `e2e/AGENTS.md`), and verify via the matching Tiered Verification level.

## Testing Acceptance Criteria (Mandatory)

Every new or modified feature must include testable acceptance criteria.

The handoff to development must identify:
- Expected successful behaviour.
- Negative and validation scenarios.
- Applicable personas and permission boundaries.
- Loading, empty and error states.
- Existing user journeys affected.
- Expected regression coverage.

Development must map these acceptance criteria to automated test cases.

A feature is not considered complete merely because its functional acceptance criteria are met. Corresponding automated tests must also pass.