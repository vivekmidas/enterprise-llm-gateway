# Epic: Engine-Agnostic NER Node (`EPIC-NLP-001`)

**Epic ID:** `EPIC-NLP-001`
**Status:** Active (v4, NER-only; workflow I/O isolation moved to `PRD-EXEC-001 / FE-9`)
**Target Node:** `nlp_query_analyzer` (`backend/app/nodes/built_in/nlp/nlp_analyzer/`)
**Related Epics:** `PRD-EXEC-001` (Workflow Execution Engine / `FE-9` Per-Node Isolated I/O), `EPIC-NODE-SOT-001` (Manifest SOT), `EPIC-PROPS-CONTRACT-001` (Contracts & Mapping), `EPIC-CONTRACT-VAL-001` (Validation & `context.state`)

---

## 0. Revision Log

| Version | Change |
| :--- | :--- |
| v1 | Hybrid spaCy + LLM node with sentiment, PII, intent, custom fields, dynamic `output_contract`. |
| v2 | Storage boundary: `customer_nodes` = `is_enabled` only; node config in `workflow_node_properties`. Universal additive `output_contract` (all nodes). |
| **v3** | **NER only.** Sentiment removed (the existing `sentiment_analyzer` node owns it — no duplicated effort). Intent removed (separate node). Engine-agnostic provider registry (spaCy / HuggingFace / custom). LLM fallback **on failure only**. **Static** `output_contract` declaring all fields, so downstream nodes always know what's coming. Single `message` input; no `data` field in contracts. |
| **v4** | **Scoped strictly to NLP node.** Removed `STORY-NLP-ADDITIVE-001` (universal flat additive merging caused downstream key collisions and envelope ambiguity). Per-node isolated I/O (`{"data": ...}` envelope + ancestor node mapping) is now governed by the main workflow execution specification (`PRD-EXEC-001 / FE-9`). |

---

## 1. Problem Statement & Objective

### 1.1 Problem
1. Downstream nodes cannot discover which fields the NLP node produces when output fields are dynamic.
2. Hard-coding spaCy locks tenants out of other NER engines (HuggingFace, in-house models).
3. Sentiment logic would duplicate the existing `sentiment_analyzer` node.

### 1.2 Objective
`nlp_query_analyzer` (`v3.0.0`) becomes an **engine-agnostic Named Entity Recognition node**:
1. Takes a single `message` (mapped from any upstream field, e.g. `{{ chat_message }}`).
2. Runs the NER provider selected from a System Admin–governed registry (spaCy, HuggingFace, or a custom plugin).
3. Maps each engine's native labels onto a **fixed set of output fields** declared statically in `output_contract`; unavailable fields return `"NA"`.
4. Falls back to the tenant's LLM Profile **only when the provider fails** (load error, inference exception, timeout).
5. Loads models on demand only (never at startup), with LRU + idle-TTL eviction.

### 1.3 Out of Scope
- **Sentiment** → existing `sentiment_analyzer` node.
- **Intent** → separate future node.
- **PII redaction** → existing guard nodes (`unified_content_guard` / Presidio).

---

## 2. Personas & Storage Boundaries

| Persona | Route | Storage | Responsibility |
| :--- | :--- | :--- | :--- |
| **System Admin** | `/admin/nodes` | `nodes.system_properties` | Registers allowed NER providers (`nlp_providers`), default provider, cache limits, LLM fallback permission & limits. Assigns node to tenants via `customer_nodes.is_enabled`. |
| **Workflow Developer / Tenant Admin** | `/workflow-builder` | `workflow_node_properties` | Picks `nlp_provider`, optional `llm_profile_id`, toggles `llm_fallback_enabled`, maps `message`, marks output fields `stateable`. |
| **Runtime** | Workflow execution | read-only | Checks `customer_nodes.is_enabled`; resolves config from `workflow_node_properties` + `nodes`. |

`customer_nodes` holds **no** NLP configuration (entitlement only).

---

## 3. Stories

> [!NOTE]
> Workflow-wide input/output envelope handling and cross-node field mapping are governed by `PRD-EXEC-001 / FE-9` (`epic/prd_workflow_execution_engine.md`), not `EPIC-NLP-001`. `nlp_query_analyzer` emits only its own static `output_contract` fields wrapped via `BaseNode.set_output_data()`.

### `STORY-NLP-PROVIDER-002` — Engine-Agnostic NER Provider Registry
- **Provider interface** (`providers/base.py`): `load()` and `extract(text) -> List[Entity{text, label, start, end, score}]`.
- **Built-in adapters:**
  - `spacy` — `nlp(text).ents`
  - `huggingface` — `transformers.pipeline("token-classification", aggregation_strategy="simple")`; optional dependency, fails fast if missing.
- **Custom adapter:** `engine: "custom"` + `class_path` (e.g. `plugins.acme.ner:AcmeProvider`). Loaded **only** from the approved plugin directory; editable only by System Admin.
- **Label normalization:** each registry entry has a `label_map` (native → canonical field). spaCy labels map 1:1 by default. Unmapped labels are kept in `entities_raw`.
- **Model cache:** the existing `NLPModelManager` is generalized to cache any provider instance by provider key (LRU `cache_max_models` + idle TTL `model_idle_ttl_seconds`; disk dir `NLP_MODEL_CACHE_DIR`; zero startup load).

### `STORY-NLP-NER-003` — NER Execution, LLM Fallback on Failure & `"NA"` Annotation
- `input_contract`: `message` (`string`, required). Empty or whitespace message → all output fields `"NA"`, `status="success"`, no model load.
- `validate_input`: `nlp_provider` must exist in the `nlp_providers` registry (else `400`).
- **Execution:** provider runs inside `asyncio.to_thread`; entities are grouped by canonical field, deduplicated, and comma-joined.
- `email` / `phone`: regex extraction, independent of the engine.
- **LLM fallback — on failure only:**
  - Triggered when the provider fails to load, raises during inference, or times out.
  - **Not** triggered when fields are simply `"NA"`.
  - Requires `llm_fallback_allowed` (System) and `llm_fallback_enabled` (User) to both be true, plus a resolvable `llm_profile_id` / tenant profile.
  - The LLM is asked to return the same canonical JSON keys.
  - If fallback is disabled or also fails → `status="failure"` with a descriptive error.
- `analysis_source` = `local` or `llm`; `nlp_provider_used` = registry key.

### `STORY-NLP-UI-004` — Minimal UI Cleanup
- Remove the v1 NLP-specific custom-fields repeater and dynamic output preview from `PropertiesPanel.tsx`.
- `nlp_provider` renders through the existing generic `choice` dropdown (options = registry keys).
- Output fields show in the existing **Data Contracts** tab with `Stateable` toggles (the node's own static `output_contract`).

---

## 4. Field Specification

### 4.1 `system_properties` (System Admin → `NodeDB`)

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `nlp_providers` | `textarea` (JSON) | spaCy `en_core_web_sm` / `md` / `lg` entries | Registry: `[{key, engine, model, label_map, class_path?}]`. |
| `default_provider` | `string` | `spacy_sm` | Used when the workflow does not select a provider. |
| `cache_max_models` | `number` | `2` | Maximum provider models in RAM (LRU eviction). |
| `model_idle_ttl_seconds` | `number` | `300` | Idle time before a model is unloaded. |
| `llm_fallback_allowed` | `boolean` | `true` | System-wide permission for LLM fallback. |
| `llm_timeout_seconds` | `number` | `15` | LLM fallback timeout. |
| `llm_max_retries` | `number` | `1` | LLM fallback retries. |

### 4.2 `user_properties` (→ `workflow_node_properties`)

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `nlp_provider` | `choice` | `default_provider` | Registry key (dropdown). |
| `llm_fallback_enabled` | `boolean` | `false` | Use the LLM when the provider fails. |
| `llm_profile_id` | `source` (`/api/llm-profiles`) | `""` | LLM profile for fallback. |

### 4.3 `input_contract`

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `message` | `string` | yes | Text to analyze; map from upstream (e.g. `{{ chat_message }}`). |

### 4.4 `output_contract` (static; all `string` unless noted; `"NA"` when absent)

| Group | Fields |
| :--- | :--- |
| NER (18) | `person`, `norp`, `fac`, `org`, `gpe`, `loc`, `product`, `event`, `work_of_art`, `law`, `language`, `date`, `time`, `percent`, `money`, `quantity`, `ordinal`, `cardinal` |
| Contact (2) | `email`, `phone` |
| Extensibility | `entities_raw` (`array` of `{text, label, start, end, score}`) |
| Audit | `nlp_provider_used`, `analysis_source` (`local` / `llm`) |

Upstream node fields remain isolated on their originating nodes (`PRD-EXEC-001 / FE-9`) and are referenced downstream via `{{ nodes.<node_id>.output.data.<field> }}`.

#### Expected `manifest.json` Static `output_contract` Example
```json
{
  "version": "1.0",
  "rules": [
    { "field_name": "person", "field_type": "string", "required": true, "stateable": false, "description": "Extracted PERSON entities (comma-joined) or 'NA'." },
    { "field_name": "norp", "field_type": "string", "required": true, "stateable": false, "description": "Extracted NORP entities (nationalities/groups) or 'NA'." },
    { "field_name": "fac", "field_type": "string", "required": true, "stateable": false, "description": "Extracted FAC entities (facilities) or 'NA'." },
    { "field_name": "org", "field_type": "string", "required": true, "stateable": false, "description": "Extracted ORG entities (organizations) or 'NA'." },
    { "field_name": "gpe", "field_type": "string", "required": true, "stateable": false, "description": "Extracted GPE entities (countries/cities/states) or 'NA'." },
    { "field_name": "loc", "field_type": "string", "required": true, "stateable": false, "description": "Extracted LOC entities (non-GPE locations) or 'NA'." },
    { "field_name": "product", "field_type": "string", "required": true, "stateable": false, "description": "Extracted PRODUCT entities or 'NA'." },
    { "field_name": "event", "field_type": "string", "required": true, "stateable": false, "description": "Extracted EVENT entities or 'NA'." },
    { "field_name": "work_of_art", "field_type": "string", "required": true, "stateable": false, "description": "Extracted WORK_OF_ART entities or 'NA'." },
    { "field_name": "law", "field_type": "string", "required": true, "stateable": false, "description": "Extracted LAW entities or 'NA'." },
    { "field_name": "language", "field_type": "string", "required": true, "stateable": false, "description": "Extracted LANGUAGE entities or 'NA'." },
    { "field_name": "date", "field_type": "string", "required": true, "stateable": false, "description": "Extracted DATE entities or 'NA'." },
    { "field_name": "time", "field_type": "string", "required": true, "stateable": false, "description": "Extracted TIME entities or 'NA'." },
    { "field_name": "percent", "field_type": "string", "required": true, "stateable": false, "description": "Extracted PERCENT entities or 'NA'." },
    { "field_name": "money", "field_type": "string", "required": true, "stateable": false, "description": "Extracted MONEY entities or 'NA'." },
    { "field_name": "quantity", "field_type": "string", "required": true, "stateable": false, "description": "Extracted QUANTITY entities or 'NA'." },
    { "field_name": "ordinal", "field_type": "string", "required": true, "stateable": false, "description": "Extracted ORDINAL entities or 'NA'." },
    { "field_name": "cardinal", "field_type": "string", "required": true, "stateable": false, "description": "Extracted CARDINAL entities or 'NA'." },
    { "field_name": "email", "field_type": "string", "required": true, "stateable": false, "description": "Extracted email addresses (comma-joined) or 'NA'." },
    { "field_name": "phone", "field_type": "string", "required": true, "stateable": false, "description": "Extracted phone numbers (comma-joined) or 'NA'." },
    { "field_name": "entities_raw", "field_type": "array", "required": true, "stateable": false, "description": "Raw entity spans: [{text, label, start, end, score}]." },
    { "field_name": "nlp_provider_used", "field_type": "string", "required": true, "stateable": false, "description": "Registry key of the NER provider executed." },
    { "field_name": "analysis_source", "field_type": "string", "required": true, "stateable": false, "description": "Execution source: 'local' or 'llm'." }
  ],
  "additional_fields": true
}
```

---

## 5. Example

**Upstream (`trigger_1`):** `{"data": {"chat_message": "Alice Smith from Acme Corp paid $450 on 2 Dec. Mail alice@acme.io", "user_id": "u-9"}}`
**Mapping:** `message = {{ nodes.trigger_1.output.data.chat_message }}`, `nlp_provider = spacy_sm`

**Runtime Output Payload (isolated `nlp_query_analyzer` output via `BaseNode.set_output_data()`):**
```json
{
  "data": {
    "person": "Alice Smith",
    "org": "Acme Corp",
    "money": "$450",
    "date": "2 Dec",
    "email": "alice@acme.io",
    "phone": "NA",
    "gpe": "NA",
    "...": "NA",
    "entities_raw": [{"text": "Alice Smith", "label": "PERSON", "start": 0, "end": 11, "score": null}],
    "nlp_provider_used": "spacy_sm",
    "analysis_source": "local"
  }
}
```

---

## 6. Flow

```mermaid
flowchart LR
    M["message"] --> V{"Empty?"}
    V -- yes --> NA["All fields = NA"]
    V -- no --> P["Provider from registry"]
    P --> OK{"Provider ok?"}
    OK -- yes --> MAP["label_map to output fields"]
    OK -- "no (load / inference / timeout)" --> FB{"Fallback allowed and enabled?"}
    FB -- yes --> LLM["LLM Profile returns output fields"]
    FB -- no --> ERR["status = failure"]
    LLM --> MAP
    MAP --> OUT["Output: {"data": {NER fields, NA fill}}"]
```

---

## 7. Constraints

- **Serverless:** lazy imports; no runtime model downloads; `NLP_MODEL_CACHE_DIR` can point to `/tmp` or EFS. HuggingFace (`transformers` + `torch`) is an **optional** dependency because of its size.
- **Security:** custom `class_path` providers load only from the approved plugin directory; registry is editable by System Admin only.
- **Testing:** `TESTDB` only, never `ENTERPRISEDB`.
