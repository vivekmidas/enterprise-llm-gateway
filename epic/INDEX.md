# Epic & PRD Index (`epic/`)

Read this index first when running the `product-manager` skill. Open **only** the 1–2 matching epic/PRD files below instead of scanning the entire `epic/` directory. When adding a new epic file, append a row here.

## 1. Workflow Engine, Nodes, Agents & Studio

| ID / Tag | File | Scope, Stories & Key Touchpoints |
| --- | --- | --- |
| `EPIC-RESOURCE-001` | [epic_unified_resource_tool_hitl_model.md](./epic_unified_resource_tool_hitl_model.md) | **Canonical Architecture SOT:** Base Nodes (`nodes`), Tier-1 `tenant_node_configs` (`/api/studio/node-configs`), versioned Tier-2 `tenant_tools`/`tool_versions`, separate Anthropic/MCP read-only `context_resources` (`/api/studio/resources`, Phase 1: `STATIC_DOC` + `KNOWLEDGE_BASE`), `agent_resource_bindings` vs `agent_tool_bindings`, `/studio/mcp`, and unified `pending_actions` HITL |
| `EPIC-MCP-001` | [epic_mcp_hub.md](./epic_mcp_hub.md) | **Unified MCP Hub (Issues #10–#15):** External HTTP MCP registry (generic System Admin + tenant-scoped), in-UI test/sync/tool runner, per-tool Agent vs. Gateway MCP toggles, Agent `MCP_TOOL` binding, and Gateway MCP federation |
| `PRD-EXEC-001` / `FE-9` | [prd_workflow_execution_engine.md](./prd_workflow_execution_engine.md) | Core workflow execution engine, updated 5-layer property resolution (`EPIC-RESOURCE-001`), per-node isolated I/O protocol, flat JSON contracts, ancestor tree field mapper |
| `EPIC-AGENT-001` | [epic_agent_framework_and_studio_control_panel.md](./epic_agent_framework_and_studio_control_panel.md) | Enterprise Agent Framework, MCP support, unified `/studio` control panel & asset catalog (`STORY-AGENT-002` storage superseded by `EPIC-RESOURCE-001`) |
| `EPIC-PROPS-CONTRACT-001` | [epic_contract_definitions.md](./epic_contract_definitions.md) | Input/output contract schemas, `PropertiesPanel.tsx` & `FieldMapperModal.tsx` mapping protocol, `STORY-TRIGGER-CONTRACT-001` (`api_webhook_agent`) |
| `EPIC-NLP-001` | [epic_nlp_query_analyzer.md](./epic_nlp_query_analyzer.md) | Engine-agnostic NER node (`STORY-NLP-PROVIDER-002`, `STORY-NLP-NER-003`, `STORY-NLP-UI-004`), LLM fallback |
| Custom Nodes (Phase 2) | [epic_custom_node_publishing.md](./epic_custom_node_publishing.md) | Path-B custom plugins (disabled by default; System Admin opt-in), dynamic loader, `sync_workflows_runnability` auditor |
| Multiple Triggers | [epic_multiple_triggers.md](./epic_multiple_triggers.md) | Multiple trigger entry points and runtime trigger routing per workflow |
| Node Relabeling | [epic_node_relabeling.md](./epic_node_relabeling.md) | Custom node display labels on React Flow canvas (`CustomNode.tsx`) |
| Content Guard | [epic_unified_content_guard.md](./epic_unified_content_guard.md) | Unified Content Guard node, config blending, thread-safe pattern & PII guardrails |

## 2. Observability, Tracing & Run Control

| ID / Tag | File | Scope, Stories & Key Touchpoints |
| --- | --- | --- |
| Observability & Commits | [epic_workflow_observability_control.md](./epic_workflow_observability_control.md) | Production workflow observability (Part 1) + two-level draft/publish version commits & sandbox routing (Part 2) |
| Observability PRD (Part 1) | [prd_workflow_observability.md](./prd_workflow_observability.md) | Real-time node status, payload/latency audit (`RunVisualizerModal.tsx`), stop/interrupt & replay, Redis `TraceStore` |
| Scoped Logging | [epic_tenant_scoped_logging.md](./epic_tenant_scoped_logging.md) | Tenant- and owner-scoped trace indexing & authorized log retrieval via Redis + `/metrics` |
| `EPIC-DASHBOARD-001` | [epic_admin_execution_dashboard.md](./epic_admin_execution_dashboard.md) | System & Tenant Admin Dashboard (`30m`–`24h` timeseries, stacked tool bar, error/latency/tool charts, Phase 2 retention + quality/drift specs & tickets) |

## 3. Auth, RBAC, Multi-Tenancy & Architecture

| ID / Tag | File | Scope, Stories & Key Touchpoints |
| --- | --- | --- |
| `EPIC-AUTH-001` | [epic_unified_api_key_auth_middleware.md](./epic_unified_api_key_auth_middleware.md) | Tenant-scoped M2M API keys (`SHA-256`), dual-auth in `get_current_user`, `/admin/api-keys` UI |
| `EPIC-MCP-HOSTED-001` | [epic_mcp_authn_authz.md](./epic_mcp_authn_authz.md) | **Draft Spec:** Multiple Gateway-hosted MCP servers (`/api/mcp/{slug}`), many-to-many tool attachment with per-server scopes, optional OAuth/API-key auth, `tools/list` scope metadata, in-UI test & MELT |
| 3-Tier RBAC & Tenant Protect | [epic_legal_admin_tenant_administration.md](./epic_legal_admin_tenant_administration.md) | `module:submodule:permission` (`RoutePermissionDB`, `require_permission`) + `STORY-TENANT-PROTECT-001` (`is_protected` tenants) |
| Manifest RBAC Sync | [epic_manifest_driven_rbac_sync_engine_important.md](./epic_manifest_driven_rbac_sync_engine_important.md) | Declarative `manifest.json` discovery, non-destructive DB sync, tenant override > manifest baseline |
| `EPIC-ARCH-001` | [epic_gateway_workflow_engine_domain_plant_separation.md](./epic_gateway_workflow_engine_domain_plant_separation.md) | Decoupling core Gateway workflow engine from standalone domain plants (`client/`) |
| Plant Extraction Guide | [domain_plants_extraction_guide.md](./domain_plants_extraction_guide.md) | Companion guide for `EPIC-ARCH-001`: TypeScript/Python Gateway SDK usage & standalone plant repos |
| Multi-Domain DB Platform | [epic_multi_domain_multi_tenant_decoupling.md](./epic_multi_domain_multi_tenant_decoupling.md) | DB-driven `domains` & `customers` tables, zero-hardcoded domain routing |

## 4. Knowledge Platform, RAG & Legal Domain Workspaces

| ID / Tag | File | Scope, Stories & Key Touchpoints |
| --- | --- | --- |
| EKP V3 | [epic_enterprise_knowledge_platform_v3.md](./epic_enterprise_knowledge_platform_v3.md) | Enterprise Knowledge Platform V3: automated processing vs human compliance approval pipelines, versioning, hybrid search |
| `EPIC-RAG-003` | [epic_rag_ingestion_node_domain_deprecation.md](./epic_rag_ingestion_node_domain_deprecation.md) | `RAGIngestionNode`, in-place chunk replacement on version update, `DomainSchemaDB` deprecation |
| Retrieval Service | [epic_retrieval_service.md](./epic_retrieval_service.md) | Tenant-scoped multi-collection Qdrant + MySQL knowledge retrieval API & node integration |
| System & Domain Common KBs | [epic_system_tenant_common_knowledge_bases.md](./epic_system_tenant_common_knowledge_bases.md) | Cross-tenant shared knowledge bases (`/admin/knowledge`, `/admin/domains`), tri-path hybrid search, `STORY-SYSKB-04` |
| Legal Case Intake | [epic_legal_case_intake_workspace.md](./epic_legal_case_intake_workspace.md) | `STORY-INTAKE-01` dossier workspace & `STORY-INTAKE-02` multi-modal case intake + statutory section reckoner |
| Paralegal Strategy Sandbox | [epic_paralegal_case_analysis_interactive_strategy.md](./epic_paralegal_case_analysis_interactive_strategy.md) | Commercial case gap analysis, source traceability, dynamic enrichment & categorized action matrix |

## 5. Infrastructure & Deployment

| ID / Tag | File | Scope, Stories & Key Touchpoints |
| --- | --- | --- |
| AWS ECS Plan | [deployment_plan_aws_ecs.md](./deployment_plan_aws_ecs.md) | Container inventory, VPC/ALB/ECS Fargate architecture, secrets, and storage plan |
| Low-Cost Cloud Eval | [aws_cheaper_alternatives_evaluation.md](./aws_cheaper_alternatives_evaluation.md) | Cost/architecture comparison of DigitalOcean, Railway, Render, and Fly.io vs AWS ECS |

## 6. Deprecated / Superseded Epics (Historical Reference Only)

| ID / Tag | File | Superseded By & Reason |
| --- | --- | --- |
| Customer Nodes | [epic_customer_nodes.md](./epic_customer_nodes.md) | **Superseded by `EPIC-RESOURCE-001`** — 1-to-1 `customer_nodes.properties` replaced by `tenant_capability_entitlements` + 1-to-many `tenant_resources`. |
| `EPIC-LLM-001` | [epic_llm_nodes.md](./epic_llm_nodes.md) | **Superseded by `EPIC-RESOURCE-001`** — System Admin `nodes.system_properties` lock removed; Tenant Admin owns all tenant properties. Standardized LLM `context` & `output_contract` carried forward in `EPIC-RESOURCE-001` Section 4.5. |
