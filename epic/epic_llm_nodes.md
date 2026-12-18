# [DEPRECATED] Epic: Standardized LLM Nodes — Prompt Governance, Profile Binding & Compulsory Context (`EPIC-LLM-001`)

> [!CAUTION]
> **Status: DEPRECATED — Superseded by [`EPIC-RESOURCE-001`](./epic_unified_resource_tool_hitl_model.md)**  
> The v2 governance model locking `system_prompt` and `user_prompt` exclusively to System Admin `nodes.system_properties` is superseded: `nodes` (`NodeDB`) now stores Base Node blueprints only with **zero System Admin properties**, and Tenant Admins own all tenant `system_properties` via `tenant_resources` and `tenant_tools`. The standardized LLM execution contract (compulsory `context` input mapping and unified `output_contract`) is carried forward in `EPIC-RESOURCE-001` Section 4.5. Retained for historical reference only.

**Epic ID:** `EPIC-LLM-001`
**Status:** Deprecated — Superseded by `EPIC-RESOURCE-001`
**Target Nodes:** `BaseLLMNode`, `ollama_node`, `openai_node`, `gemini_node` (`backend/app/nodes/built_in/llm/`)
**Related Epics:** `PRD-EXEC-001` (`FE-9` Per-Node Isolated I/O), `EPIC-NODE-SOT-001` (`STORY-MANIFEST-LOCK-001`), `EPIC-PROPS-CONTRACT-001` (Input/Output Contracts & Mapping)

---

## 0. Revision Log

| Version | Change |
| :--- | :--- |
| v1 | Initial specification unifying `ollama_node`, `openai_node`, and `gemini_node` under `BaseLLMNode`: mandatory `system_prompt`, `user_prompt`, `llm_profile_id`, and `context`; strict separation between System Admin node configuration and Workflow Designer runtime usage; standard single-system + context-bearing user message assembly. |
| **v2** | **Strictest prompt governance:** Moved `user_prompt` into `system_properties` alongside `system_prompt` and `llm_profile_id` (`user_properties: []`). Neither `system_prompt` nor `user_prompt` can be overridden by Workflow Designers or Tenant Admins; Workflow Designers strictly map compulsory `input_contract.context`. Fixed UI empty-string snap-back bug and disabled browser autofill (`autoComplete="off"`). |

---

## 1. Problem Statement & Objective

### 1.1 Problem
1. **Unenforced prompt & context contracts:** `BaseLLMNode` currently only checks for `user_prompt`/runtime `prompt`, allowing requests to be sent without `system_prompt` or `context`.
2. **System prompt overridable by non-admins:** `system_prompt` is declared in `user_properties` across all LLM manifests, allowing Workflow Designers and Tenant Admins to alter the node's core role/guardrails. Additionally, `PUT /nodes/customer/config/{node_name}` and runtime `CustomerNodeDB` loading do not strip `system_properties` keys for non-system-admins.
3. **Provider manifest drift:** `openai_node` and `gemini_node` still require `prompt` instead of `context`, type `context` as `string` (rejecting JSON objects/arrays), expose `temperature`/`max_tokens` as editable `user_properties`, and omit `model`/`timestamp`/`finish_reason` from `output_contract`.
4. **Profile binding not strictly enforced:** LLM nodes can fall back to ad-hoc URLs/models rather than binding strictly to an approved `LLMProfile` (which controls endpoint, model, `temperature`, `max_tokens`, `top_p`, `top_k`, `context_length`, and `timeout_seconds` via `ProviderPresetDB`).
5. **Message assembly bugs:**
   - Substring check (`"context" in system_prompt` / `user_prompt_cfg`) silently drops `context` whenever a prompt contains the English word `"context"` alongside another `{{ ... }}` variable.
   - `BaseNode.run()` pre-renders `{{ prompt }}` in `inp.config["user_prompt"]`, causing `BaseLLMNode._assemble_messages()` to append `runtime_prompt` a second time.
   - Two consecutive `role: "system"` messages are sent to Ollama/OpenAI when `context` is not interpolated via `{{ context }}`.
   - `GeminiNode` ignores `top_k` even though Gemini's `generationConfig` supports `topK`.
   - `BaseLLMNode._extract_and_filter_input()` rejects `list` payloads for `context` (e.g., RAG chunks or SQL rows).

### 1.2 Objective
Every built-in LLM provider node (`ollama_node`, `openai_node`, `gemini_node`) enforces a single, unified security and execution contract through `BaseLLMNode`:
1. **Mandatory Node Configuration (Admin):** Saving/configuring an LLM node requires non-empty `system_prompt` (defining the node's role), non-empty default `user_prompt`, and a bound `llm_profile_id` (whose profile supplies mandatory execution parameters: `model`, `temperature`, `max_tokens`, `top_p`, `top_k`, `context_length`, `timeout_seconds`, endpoint, and credentials; RAG-only fields like `score_threshold` on the shared profile are ignored by `BaseLLMNode`).
2. **Immutable System Prompt & Optional User Prompt Override (Workflow Usage):**
   - `system_prompt` lives exclusively in `system_properties`, is sourced strictly from node properties (never from `LLMProfile` or workflow instance overrides), and cannot be modified by Tenant Admins or Workflow Designers.
   - `user_prompt` is optional in Workflow Builder; when left blank/omitted, runtime execution uses the System Admin's configured default `user_prompt`.
3. **Compulsory Context Mapping:** `context` (typed `json`, accepting `string`, `object`, or `array`) is a required `input_contract` field on all LLM nodes and must be mapped from upstream workflow fields.
4. **Standardized Request Assembly & Output Contract:** `BaseLLMNode` guarantees every outgoing LLM HTTP request includes `system_prompt`, `user_prompt`, and `context`, applies all profile generation parameters (`model`, `temperature`, `max_tokens`, `top_p`, `top_k`, `context_length`), and returns the standardized `output_contract` (`answer`, `usage`, `model`, `timestamp`, `finish_reason`) inside the universal `{"data": ...}` envelope (`PRD-EXEC-001 / FE-9`).

---

## 2. Personas & Governance Matrix

| Persona | Route / Surface | Capabilities & Constraints |
| :--- | :--- | :--- |
| **System Admin** | `/admin/nodes` (`PUT /nodes/customer/config/{node_name}`) | Configures mandatory `system_prompt` (role definition), mandatory default `user_prompt`, and `llm_profile_id`. UI prompts the admin to define the node's role in `system_prompt` and blocks saving if any compulsory property is empty. Backend enforces the same validation with HTTP `400`. |
| **Tenant Admin** | `/admin/nodes` (`PUT /nodes/customer/config/{node_name}`) | Cannot see or overwrite `system_prompt`, and cannot overwrite `user_prompt` or other locked `system_properties`; may bind tenant-scoped `llm_profile_id` (`tenant_editable: true`) and enable/disable nodes. |
| **Workflow Designer / User** | `/workflow-builder` (`PropertiesPanel.tsx`, `PUT /workflows/{id}/nodes/{node_id}/properties`) | `system_prompt` is completely hidden (scrubbed from API responses and never rendered in UI). `user_prompt` and `llm_profile_id` are locked in `system_properties` (read-only, cannot be overridden). Workflow Designers strictly map compulsory `input_contract.context` from upstream ancestor fields or `state`. |
| **Runtime Engine** | `BaseNode.run()` → `BaseLLMNode.execute()` | Loads `system_prompt` strictly from `NodeDB.system_properties`; resolves `model`/endpoint/sampling params strictly from bound `LLMProfile` (ignoring RAG-only `score_threshold`); resolves `user_prompt` (workflow override → admin default); validates non-empty `context`, `system_prompt`, `user_prompt`, and resolved profile before sending HTTP request. |

---

## 3. Stories & Technical Specifications

### `STORY-LLM-001` — Unified LLM Node Manifests & Strict `system_properties` Lock
- **Manifest alignment (`ollama_node`, `openai_node`, `gemini_node`):**
  - `system_properties`:
    - `system_prompt` (`type: "textarea"`, `required: true`, `secret_to_non_admin: true`, helper/description explicitly prompting the admin to define the node's role).
    - `user_prompt` (`type: "textarea"`, `required: true`, locked to System Admin; cannot be overridden by Workflow Designers or Tenant Admins).
    - `llm_profile_id` (`type: "source"`, `source: "/api/llm-profiles?type=generation"`, `required: true`, `tenant_editable: true`, binding the node to an approved LLM Profile; locked from workflow designers).
  - `user_properties`: `[]` (empty — Workflow Designers only map `input_contract.context`).
  - `input_contract`:
    - `properties`:
      - `context`: `{"type": "json", "description": "Compulsory upstream data (string, JSON object, or JSON array) passed to the LLM."}`
      - `history` (optional): array of `{role, content}` messages.
    - `required`: `["context"]`
    - `additionalProperties`: `true` (extra upstream keys ignored and logged).
  - `output_contract`:
    - Unified across all 3 nodes: `answer` (string, required), `usage` (`prompt_tokens`, `completion_tokens`, `total_tokens`), `model` (string), `timestamp` (date-time string), `finish_reason` (string).
- **Security lock fix:**
  - `PUT /nodes/customer/config/{node_name}` (`backend/app/api/nodes/router.py`): Exclude `system_properties` keys from `manifest_allowed_keys` when `current_user.role != "system_admin"` (also restores passing `test_ollama_system_properties_locked_from_tenant_admin`).
  - `backend/app/workflows/service.py`: Strip `sys_only_keys` from `CustomerNodeDB.properties` as well as `WorkflowNodePropertyDB.properties` when building `effective_config`.

### `STORY-LLM-002` — Compulsory Node Configuration Validation (Backend + Admin UI)
- **Backend (`PUT /nodes/customer/config/{node_name}`):**
  - When configuring an LLM node (`ollama_node`, `openai_node`, `gemini_node` — or any node whose manifest properties declare `"required": true`), validate that all required properties (`system_prompt`, `user_prompt`, `llm_profile_id`) are non-empty after trimming; return HTTP `400` with explicit field-level error messages if any are missing/empty.
  - Validate that the bound `LLMProfile` exists and has required generation parameters configured (`model`, `temperature`, `max_tokens`, `top_p`, `top_k`, `context_length`, endpoint).
- **Frontend Admin UI (`frontend/app/admin/nodes/page.tsx`):**
  - Display clear required indicators (`*`) and guidance banner/helper text on `system_prompt` instructing the admin to describe the node's role and boundaries.
  - Block `handleSaveNode()` with inline field-level error messages if `system_prompt`, `user_prompt`, or `llm_profile_id` is empty.
- **Frontend Workflow Builder UI (`frontend/app/components/PropertiesPanel.tsx`):**
  - Completely hide `system_prompt` from non-system-admins (scrubbed by backend APIs and filtered in UI). Display `llm_profile_id` read-only in Runtime System (locked from workflow designers).
  - Render `user_prompt` as optional with placeholder indicating fallback to the System Admin configured default when left empty.
  - Highlight `context` as mandatory (`*`) in Input Parameters and warn/block saving when `mapping_template.context` is empty.

### `STORY-LLM-003` — `BaseLLMNode` Standard Request Assembly & Provider Forwarding
- **Strict Property Sourcing (`BaseLLMNode._merge_execution_properties`):**
  - `system_prompt`: Read **exclusively** from `self.system_properties` (never from `profile_config` or workflow `config`).
  - `user_prompt`: Read from workflow `config.get("user_prompt")` if non-empty, else fallback to System Admin node default (`self.user_properties` / `self.properties`).
  - `base_url`, `api_key`, `model`, `temperature`, `max_tokens`, `top_p`, `top_k`, `context_length`, `timeout_seconds`: Read from resolved `LLMProfile` (`ProfileResolver.resolve_execution_context(..., model_type="generation")`). Ignore RAG-only `score_threshold`.
- **Compulsory Pre-Flight Enforcement (`BaseLLMNode.execute`):**
  - Fail fast with `400 contract_violation` if any of the following is missing/empty:
    1. Resolved `LLMProfile` (`llm_profile_id` / endpoint / `model`)
    2. `system_prompt`
    3. `user_prompt` (after fallback to admin default)
    4. `context` (accepting non-empty `str`, `dict`, or `list`)
- **Standard Message Assembly (`BaseLLMNode._assemble_messages`):**
  - Detect explicit Jinja `context` placeholders via exact regex (`\{\{\s*context(?:\b|\.|\[|\s*\|)[^}]*\}\}`) instead of substring `"context" in ...`.
  - Resolve `{{ context }}` placeholders in `system_prompt` / `user_prompt` safely without duplicating `runtime_prompt`.
  - Emit the standard chat message layout:
    1. Single `{"role": "system", "content": system_prompt}` message.
    2. Optional `history` turns (`user`/`assistant`).
    3. Final `{"role": "user", "content": final_user_content}` message — if `context` was not interpolated via `{{ context }}`, prepend `Context:\n<context_str>\n\n` directly into the `user` message (`Context:\n<context>\n\n<user_prompt>`).
- **Provider Adapters:**
  - `OllamaNode`: Sends `model`, `messages`, `stream: false`, `options: {temperature, num_predict, num_ctx, top_p, top_k}`.
  - `OpenAINode`: Sends `model`, `messages`, `temperature`, `max_tokens`, `top_p`.
  - `GeminiNode`: Maps `role: "system"` to `systemInstruction`, `user`/`assistant` to `contents`, and forwards `temperature`, `maxOutputTokens`, `topP`, and `topK` (when present) in `generationConfig`.
- **Output Packaging:**
  - Persist `{answer, usage, model, timestamp, finish_reason}` via `BaseNode.set_output_data()` into `{"data": ...}` and validate against `output_contract`.

---

## 4. Verification & Acceptance Criteria

1. Saving an LLM node in `/admin/nodes` or via `PUT /nodes/customer/config/{node_name}` with empty `system_prompt`, empty `user_prompt`, or empty `llm_profile_id` is rejected with HTTP `400` and a clear prompt/error message.
2. Tenant Admin cannot overwrite `system_properties` (including `system_prompt`); `test_ollama_system_properties_locked_from_tenant_admin` passes.
3. Workflow Designer cannot override `system_prompt` via UI or `PUT /workflows/{id}/nodes/{node_id}/properties`; runtime `BaseLLMNode` ignores any injected `config["system_prompt"]`.
4. Leaving `user_prompt` blank in a workflow node falls back to the System Admin's configured `user_prompt`; providing a workflow `user_prompt` overrides only `user_prompt`.
5. Running any LLM node (`ollama_node`, `openai_node`, `gemini_node`) without `context` fails with `400 contract_violation`.
6. Running any LLM node with string, JSON object, or JSON array `context` succeeds and sends all three (`system_prompt`, `user_prompt`, `context`) in the outgoing HTTP request payload (verified even when prompts contain the English word `"context"` alongside other Jinja variables).
7. `GeminiNode` forwards `topK` when `top_k` is provided by the LLM Profile; `OllamaNode` forwards `options.top_k` and `options.num_ctx`; `BaseLLMNode` safely ignores `score_threshold`.
8. Response is packaged in `{"data": {answer, usage, model, timestamp, finish_reason}}` and passes `output_contract` validation across all 3 LLM nodes.
