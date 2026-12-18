import functools
import json
import re
import threading
from typing import Any, Dict, List, Optional

import fastjsonschema
from app.core.types.common import NodeInput
import structlog

logger = structlog.get_logger(__name__)
logger.bind(file="contract")



def debug_log(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        # logger.debug(
        #     "contracts_function_call",
        #     function=func.__name__,
        #     args=[type(arg).__name__ for arg in args],
        #     kwargs=list(kwargs.keys()),
        # )
        return func(*args, **kwargs)

    return wrapper


TYPE_ALIASES = {
    "str": "string",
    "text": "string",
    "textarea": "string",
    "float": "number",
    "double": "number",
    "int": "integer",
    "bool": "boolean",
    "dict": "object",
    "map": "object",
    "list": "array",
    "email": "string",
    "password": "string",
    "phone": "string",
    "phone_number": "string",
    "creditcard": "string",
    "credit_card": "string",
    "ip_address": "string",
    "pdf": "file",
    "doc": "file",
    "docx": "file",
    "image": "file",
    "png": "file",
    "jpg": "file",
    "jpeg": "file",
    "file": "file",
}

FORMAT_PATTERNS = {
    "email": r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    "phone": r"^\+?[0-9][0-9 .()-]{6,20}$",
    "credit_card": r"^[0-9][0-9 -]{11,22}[0-9]$",
    "url": r"^https?://[^\s/$.?#].[^\s]*$",
    "uuid": r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$",
    "date": r"^\d{4}-\d{2}-\d{2}$",
    "datetime": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}",
    "ip_address": r"^((25[0-5]|2[0-4]\d|1?\d?\d)(\.|$)){4}$",
}


@debug_log
def parse_input_data(inp: NodeInput) -> tuple[Any, List[str]]:
    logger.info("parse_input_data_started", trace_id=inp.trace_id, data_present=bool(inp.data))
    if not inp.data:
        return None, ["$.data is mandatory"]
    try:
        return json.loads(inp.data), []
    except (json.JSONDecodeError, TypeError):
        # Fall back to raw string
        return inp.data, []


@debug_log
def normalize_contract(contract: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(contract, dict) or not contract:
        return {}

    if isinstance(contract.get("rules"), list):
        return _schema_from_flat_rules(contract)

    raw = contract
    if isinstance(raw.get("properties"), dict) and isinstance(raw["properties"].get("rules"), dict):
        raw = raw["properties"]["rules"]
    elif isinstance(raw.get("rules"), dict):
        raw = raw["rules"]

    if raw.get("type") == "object" and isinstance(raw.get("properties"), dict):
        normalized = dict(raw)
        normalized["properties"] = {
            str(key).strip(): _normalize_field_rule(value) for key, value in raw.get("properties", {}).items()
        }
        normalized["required"] = _required_fields(normalized)
        return normalized

    properties = {
        str(key).strip(): _normalize_field_rule(value)
        for key, value in raw.items()
        if key not in {"type", "required", "mandatory", "additionalProperties"}
    }
    normalized = {
        "type": "object",
        "properties": properties,
        "additionalProperties": raw.get("additionalProperties", True),
    }
    normalized["required"] = _required_fields(raw, properties)
    return normalized

def _check_mandatory_fields(value: Any, schema: Dict[str, Any], path: str) -> List[str]:
    errors = []
    if not isinstance(schema, dict):
        return errors
    if schema.get("type") == "object":
        if not isinstance(value, dict):
            return errors
        required = _required_fields(schema)
        for field in required:
            if field not in value:
                errors.append(f"{path}.{field} is mandatory")
        properties = schema.get("properties", {})
        for field, field_schema in properties.items():
            if field in value:
                errors.extend(_check_mandatory_fields(value[field], field_schema, f"{path}.{field}"))
    elif schema.get("type") == "array":
        if not isinstance(value, list):
            return errors
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                errors.extend(_check_mandatory_fields(item, item_schema, f"{path}[{index}]"))
    return errors


def _expects_integer(schema: Dict[str, Any]) -> bool:
    schema_type = schema.get("type")
    if schema_type == "integer":
        return True
    if isinstance(schema_type, list):
        return "integer" in schema_type and "string" not in schema_type
    return False


def _allows_string(schema: Dict[str, Any]) -> bool:
    if not isinstance(schema, dict):
        return True
    schema_type = schema.get("type")
    if schema_type is None or schema_type == "string":
        return True
    if isinstance(schema_type, list):
        return "string" in schema_type
    return False


def _coerce_contract_values(value: Any, schema: Dict[str, Any]) -> tuple[Any, bool]:
    """Normalize form-sent values against the schema:
    - Treat empty/whitespace strings on optional non-string fields as None.
    - Coerce string values to int wherever the schema expects an integer.
    """
    if not isinstance(schema, dict) or not schema or value is None:
        return value, False

    if _expects_integer(schema):
        if isinstance(value, str):
            try:
                return int(value.strip()), True
            except ValueError:
                return value, False
        return value, False

    if schema.get("type") == "object" and isinstance(value, dict):
        properties = schema.get("properties")
        if not isinstance(properties, dict):
            return value, False
        required = set(schema.get("required", []))
        changed = False
        for field, field_schema in properties.items():
            if field not in value or value[field] is None:
                continue
            field_val = value[field]
            if (
                field not in required
                and isinstance(field_val, str)
                and field_val.strip() == ""
                and not _allows_string(field_schema)
            ):
                value[field] = None
                changed = True
                continue
            new_val, field_changed = _coerce_contract_values(field_val, field_schema)
            if field_changed:
                value[field] = new_val
                changed = True
        return value, changed

    if schema.get("type") == "array" and isinstance(value, list):
        item_schema = schema.get("items")
        if not isinstance(item_schema, dict):
            return value, False
        changed = False
        for index, item in enumerate(value):
            if item is not None:
                new_val, item_changed = _coerce_contract_values(item, item_schema)
                if item_changed:
                    value[index] = new_val
                    changed = True
        return value, changed

    return value, False


# @debug_log
def validate_contract(
    contract: Dict[str, Any],
    data: Any,  # NodeInput, NodeOutput, dict, or str
    node_name: str = "node",
    context_nodes: Optional[Dict[str, Any]] = None,  # DEPRECATED: context["nodes"] removed; kept for signature compat
    context_state: Optional[Dict[str, Any]] = None,
) -> List[str]:
    from app.core.types.common import NodeInput, NodeOutput

    schema = normalize_contract(contract)
    if not schema:
        return []

    is_input = isinstance(data, NodeInput)

    if is_input:
        logger.info("starting_validate_input_contract", contract=contract.get("rules"), name=node_name, trace_id=data.trace_id)
        body, errors = parse_input_data(data)
        logger.info("end_validate_input_contract", errors=errors, trace_id=data.trace_id)
        if errors:
            return errors

        wrapped_target_key = None
        # Validate direct flat JSON input against schema (no "data" envelope wrapping/unwrapping)
        if schema.get("type") == "object" and body is not None and not isinstance(body, dict):
            properties = schema.get("properties", {})
            required = schema.get("required", [])
            target_key = None
            if len(required) == 1:
                target_key = required[0]
            elif not required and len(properties) == 1:
                target_key = list(properties.keys())[0]
            if target_key and target_key in properties:
                body = {target_key: body}
                wrapped_target_key = target_key

        body, coerced = _coerce_contract_values(body, schema)
        if coerced:
            persisted = body[wrapped_target_key] if wrapped_target_key is not None else body
            if isinstance(persisted, (dict, list, int, float, bool)):
                data.data = json.dumps(persisted, default=str)
            else:
                data.data = str(persisted)

        if schema.get("type") == "object" and isinstance(body, dict):
            errors = []
            properties = schema.get("properties", {})
            required = set(schema.get("required", []))

            for field, field_schema in properties.items():
                if field not in body or body[field] is None:
                    if field in required:
                        errors.append(f"$.{field} is mandatory")
                    continue

                errors.extend(_validate_value(body[field], field_schema, f"$.{field}"))

            # Reject unknown top-level keys only when additionalProperties is explicitly False (e.g. strict_schema).
            if schema.get("additionalProperties") is False and properties:
                unknown = sorted(set(body.keys()) - set(properties.keys()))
                if unknown:
                    errors.append(f"$ contains unsupported field(s): {', '.join(unknown)}")

            return errors
    else:
        logger.info("starting validate_output_contract", contract=contract, name=node_name)
        if isinstance(data, NodeOutput):
            body_str = data.data
        else:
            body_str = data

        body = body_str
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except (json.JSONDecodeError, TypeError):
                pass

        # Build render context from the direct output body.
        from app.nodes.base import StateDict
        raw_state = context_state or {}
        render_context = {
            **(body if isinstance(body, dict) else {}),
            # DESIGN CHANGE (shared state refactor): shared variables via {{ state.<field> }}
            "state": StateDict(raw_state) if isinstance(raw_state, dict) else raw_state,
        }

        body = resolve_jinja_templates_in_data(body, render_context)
        body, _ = _coerce_contract_values(body, schema)

        # Persist resolved output payload directly as JSON (no "data" wrapper envelope)
        if isinstance(data, NodeOutput):
            if isinstance(body, (dict, list)):
                data.data = json.dumps(body, default=str)
            else:
                data.data = str(body)
        elif isinstance(data, dict):
            data.clear()
            if isinstance(body, dict):
                data.update(body)

        # Validate each defined schema property; skip optional (required: false) fields if missing or None
        if schema.get("type") == "object" and isinstance(body, dict):
            errors = []
            properties = schema.get("properties", {})
            required = set(schema.get("required", []))

            for field, field_schema in properties.items():
                # Skip optional fields when not present or None
                if field not in body or body[field] is None:
                    if field in required:
                        errors.append(f"$.{field} is mandatory")
                    continue

                # If array rule has UI default items={'type': 'string'}, validate array type without failing on object items
                check_schema = field_schema
                if (
                    isinstance(field_schema, dict)
                    and field_schema.get("type") == "array"
                    and field_schema.get("items") == {"type": "string"}
                ):
                    check_schema = {k: v for k, v in field_schema.items() if k != "items"}

                errors.extend(_validate_value(body[field], check_schema, f"$.{field}"))

            return errors

    return _validate_value(body, schema, "$")


# @debug_log
def validate_input_contract(
    contract: Dict[str, Any],
    inp: Any,
    node_name: str = "node",
) -> List[str]:
    return validate_contract(contract, inp, node_name)

#@debug_log
def _normalize_field_rule(rule: Any) -> Dict[str, Any]:
    if isinstance(rule, str):
        return {"type": _normalize_type(rule)}
    if isinstance(rule, list):
        return {"type": "array"}
    if isinstance(rule, bool):
        return {"type": "boolean"}
    if isinstance(rule, int):
        return {"type": "integer"}
    if isinstance(rule, float):
        return {"type": "number"}
    if not isinstance(rule, dict):
        return {"type": "json"}

    normalized = dict(rule)
    if "mandatory" in normalized and "required" not in normalized:
        normalized["required"] = normalized["mandatory"]

    if "type" in normalized:
        normalized["type"] = _normalize_type(normalized["type"])
    elif _looks_like_nested_properties(normalized):
        normalized["type"] = "object"
        normalized["properties"] = {
            key: _normalize_field_rule(value)
            for key, value in normalized.items()
            if key not in {"required", "mandatory", "values"}
        }
    elif "values" in normalized:
        normalized["type"] = "array" if isinstance(normalized.get("values"), list) else "json"

    if isinstance(normalized.get("properties"), dict):
        normalized["properties"] = {
            key: _normalize_field_rule(value) for key, value in normalized["properties"].items()
        }
        normalized["required"] = _required_fields(normalized)

    if isinstance(normalized.get("items"), dict):
        normalized["items"] = _normalize_field_rule(normalized["items"])
    elif isinstance(normalized.get("items"), str):
        normalized["items"] = {"type": _normalize_type(normalized["items"])}

    _normalize_constraint_aliases(normalized)
    return normalized


# @debug_log
def _schema_from_flat_rules(contract: Dict[str, Any]) -> Dict[str, Any]:
    root = {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": contract.get("additional_fields", contract.get("additionalProperties", True)),
    }

    rules = [rule for rule in contract.get("rules", []) if isinstance(rule, dict)]
    for rule in sorted(rules, key=lambda item: len(str(item.get("field_name", item.get("name", ""))).split("."))):
        field_name = str(rule.get("field_name", rule.get("name", ""))).strip()
        if not field_name:
            continue
        field_schema = _schema_from_flat_rule(rule)
        _insert_path_rule(root, field_name.split("."), field_schema, _as_bool(rule.get("required", False)))

    return root


# @debug_log
def _schema_from_flat_rule(rule: Dict[str, Any]) -> Dict[str, Any]:
    field_type = rule.get("field_type", rule.get("type", "json"))
    schema = {"type": _normalize_type(field_type)}
    semantic_format = _format_from_type(field_type)
    if semantic_format:
        schema["format"] = semantic_format

    passthrough_keys = {
        "nullable",
        "description",
        "default",
        "pattern",
        "format",
        "minimum",
        "maximum",
        "items",
        "redact",
        "require_uppercase",
        "require_lowercase",
        "require_number",
        "require_special",
        "stateable",
        "state_required",
    }
    for key in passthrough_keys:
        if key in rule:
            schema[key] = rule[key]

    if "allowed_values" in rule:
        schema["enum"] = rule["allowed_values"]
    if "enum" in rule:
        schema["enum"] = rule["enum"]
    if "min_length" in rule:
        schema["minLength"] = rule["min_length"]
    if "max_length" in rule:
        schema["maxLength"] = rule["max_length"]
    if "min_items" in rule:
        schema["minItems"] = rule["min_items"]
    if "max_items" in rule:
        schema["maxItems"] = rule["max_items"]
    if (
        "allow_negative" in rule
        and _as_bool(rule.get("allow_negative")) is False
        and schema["type"] in {"number", "integer"}
    ):
        schema.setdefault("minimum", 0)

    if schema.get("format") in {"phone_number", "creditcard"}:
        schema["format"] = "phone" if schema["format"] == "phone_number" else "credit_card"

    if isinstance(schema.get("items"), dict):
        schema["items"] = _schema_from_flat_rule(schema["items"])
    elif isinstance(schema.get("items"), str):
        schema["items"] = {"type": _normalize_type(schema["items"])}

    return schema


# @debug_log
def _insert_path_rule(
    root: Dict[str, Any], path_parts: List[str], field_schema: Dict[str, Any], required: bool
) -> None:
    current = root
    for index, part in enumerate(path_parts):
        is_leaf = index == len(path_parts) - 1
        properties = current.setdefault("properties", {})

        if is_leaf:
            existing = properties.get(part, {})
            properties[part] = _merge_field_schema(existing, field_schema)
            if required and part not in current.setdefault("required", []):
                current["required"].append(part)
            continue

        child = properties.setdefault(part, {"type": "object", "properties": {}, "required": []})
        child["type"] = "object"
        child.setdefault("properties", {})
        child.setdefault("required", [])
        if required and part not in current.setdefault("required", []):
            current["required"].append(part)
        current = child


# @debug_log
def _merge_field_schema(existing: Dict[str, Any], incoming: Dict[str, Any]) -> Dict[str, Any]:
    if not existing:
        return incoming

    merged = {**existing, **incoming}
    if existing.get("properties") or incoming.get("properties"):
        merged["properties"] = {**existing.get("properties", {}), **incoming.get("properties", {})}
    if existing.get("required") or incoming.get("required"):
        merged["required"] = list(dict.fromkeys(existing.get("required", []) + incoming.get("required", [])))
    return merged


#@debug_log
def _normalize_constraint_aliases(schema: Dict[str, Any]) -> None:
    if "min_length" in schema and "minLength" not in schema:
        schema["minLength"] = schema["min_length"]
    if "max_length" in schema and "maxLength" not in schema:
        schema["maxLength"] = schema["max_length"]
    if "allowed_values" in schema and "enum" not in schema:
        schema["enum"] = schema["allowed_values"]
    if (
        "allow_negative" in schema
        and _as_bool(schema.get("allow_negative")) is False
        and schema.get("type") in {"number", "integer"}
    ):
        schema.setdefault("minimum", 0)


# @debug_log
def _format_from_type(field_type: Any) -> Optional[str]:
    normalized = str(field_type or "").lower()
    if normalized == "phone_number":
        return "phone"
    if normalized in {"email", "password", "phone", "credit_card", "ip_address", "pdf", "doc", "docx", "image", "file"}:
        return normalized
    if normalized == "creditcard":
        return "credit_card"
    return None


@debug_log
def _looks_like_nested_properties(rule: Dict[str, Any]) -> bool:
    ignored = {"required", "mandatory", "values", "description", "default", "nullable"}
    return any(isinstance(value, dict) for key, value in rule.items() if key not in ignored)


@debug_log
def _required_fields(schema: Dict[str, Any], properties: Optional[Dict[str, Dict[str, Any]]] = None) -> List[str]:
    required = schema.get("required", schema.get("mandatory", []))
    if isinstance(required, str):
        required = [required]
    if not isinstance(required, list):
        required = []

    props = properties or schema.get("properties", {})
    for field, rules in props.items():
        if _as_bool(rules.get("required", rules.get("mandatory", False))) and field not in required:
            required.append(field)
    return required


_validator_cache = {}
_cache_lock = threading.Lock()

# Define the custom format checkers for fastjsonschema
def _is_email(val):
    if not isinstance(val, str):
        return True
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", val))

def _is_phone(val):
    if not isinstance(val, str):
        return True
    return bool(re.match(r"^\+?[0-9][0-9 .()-]{6,20}$", val))

def _is_credit_card(val):
    if not isinstance(val, str):
        return True
    return bool(re.match(r"^[0-9][0-9 -]{11,22}[0-9]$", val))

def _is_url(val):
    if not isinstance(val, str):
        return True
    return bool(re.match(r"^https?://[^\s/$.?#].[^\s]*$", val))

def _is_uuid(val):
    if not isinstance(val, str):
        return True
    return bool(re.match(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$", val))

def _is_date(val):
    if not isinstance(val, str):
        return True
    return bool(re.match(r"^\d{4}-\d{2}-\d{2}$", val))

def _is_datetime(val):
    if not isinstance(val, str):
        return True
    return bool(re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", val))

def _is_ip_address(val):
    if not isinstance(val, str):
        return True
    return bool(re.match(r"^((25[0-5]|2[0-4]\d|1?\d?\d)(\.|$)){4}$", val))

# File formats: pdf, doc, docx, image, file
def _is_pdf(val):
    errors = _validate_file_constraints(val, {"format": "pdf"}, "")
    return len(errors) == 0

def _is_doc(val):
    errors = _validate_file_constraints(val, {"format": "doc"}, "")
    return len(errors) == 0

def _is_docx(val):
    errors = _validate_file_constraints(val, {"format": "docx"}, "")
    return len(errors) == 0

def _is_image(val):
    errors = _validate_file_constraints(val, {"format": "image"}, "")
    return len(errors) == 0

def _is_file(val):
    errors = _validate_file_constraints(val, {"format": "file"}, "")
    return len(errors) == 0

CUSTOM_FORMATS = {
    "email": _is_email,
    "phone": _is_phone,
    "credit_card": _is_credit_card,
    "url": _is_url,
    "uuid": _is_uuid,
    "date": _is_date,
    "datetime": _is_datetime,
    "ip_address": _is_ip_address,
    "pdf": _is_pdf,
    "doc": _is_doc,
    "docx": _is_docx,
    "image": _is_image,
    "file": _is_file,
}

def clean_json_schema(schema: Any) -> Any:
    if isinstance(schema, list):
        return [clean_json_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema

    cleaned = {}
    for k, v in schema.items():
        if k == "required":
            if isinstance(v, list):
                cleaned[k] = [str(x) for x in v]
            continue
        elif k == "type":
            if v == "file":
                cleaned[k] = ["string", "object"]
            elif v == "json":
                cleaned[k] = ["string", "number", "integer", "boolean", "array", "object", "null"]
            else:
                cleaned[k] = clean_json_schema(v)
        elif k in {"properties", "items"}:
            cleaned[k] = clean_json_schema(v)
        elif k in {"nullable"}:
            pass
        elif k in {"mandatory", "stateable", "state_required", "redact", "additionalProperties", "additional_fields"}:
            pass
        else:
            cleaned[k] = clean_json_schema(v)

    if schema.get("nullable") is True and "type" in cleaned:
        t = cleaned["type"]
        if isinstance(t, str):
            if t != "null":
                cleaned["type"] = [t, "null"]
        elif isinstance(t, list):
            if "null" not in t:
                cleaned["type"] = t + ["null"]

    return cleaned

def get_validator(schema: dict):
    # Serialize schema to a stable key
    cleaned_schema = clean_json_schema(schema)
    schema_key = json.dumps(cleaned_schema, sort_keys=True)
    with _cache_lock:
        if schema_key not in _validator_cache:
            try:
                _validator_cache[schema_key] = fastjsonschema.compile(cleaned_schema, formats=CUSTOM_FORMATS)
            except Exception as e:
                logger.error("fastjsonschema_compile_failed", schema=schema, cleaned_schema=cleaned_schema, error=str(e))
                _validator_cache[schema_key] = fastjsonschema.compile(cleaned_schema)
        return _validator_cache[schema_key]

def translate_error(e: fastjsonschema.JsonSchemaValueException, path: str) -> List[str]:
    rule = e.rule
    msg = e.message
    
    # Path extraction: e.name is the variable name inside the compiled code, e.g. 'data.user_id' or 'data' or 'data[0]'
    clean_path = e.name
    if clean_path.startswith("data."):
        clean_path = "$." + clean_path[5:]
    elif clean_path == "data":
        clean_path = "$"
    elif clean_path.startswith("data["):
        clean_path = "$" + clean_path[4:]
    else:
        clean_path = path

    # If the clean_path is relative to the sub-validator's root ($), resolve to absolute path using parent path
    if clean_path.startswith("$") and path != "$":
        if clean_path == "$":
            clean_path = path
        elif clean_path.startswith("$."):
            clean_path = path + clean_path[1:]
        elif clean_path.startswith("$["):
            clean_path = path + clean_path[1:]

    # If the clean_path does not start with $, but we have a custom path, use the custom path
    if not clean_path.startswith("$"):
        if path.startswith("$"):
            clean_path = path
        else:
            clean_path = f"$.{clean_path}" if clean_path else "$"

    if rule == 'required':
        # E.g. "data.customer must contain ['id'] properties"
        import re
        match = re.search(r"must contain \['(.*)'\] properties", msg)
        if match:
            missing_field = match.group(1)
            if clean_path == "$":
                return [f"$.{missing_field} is mandatory"]
            else:
                return [f"{clean_path}.{missing_field} is mandatory"]
        return [f"{clean_path} is mandatory"]

    if rule == 'type':
        # E.g. "data.message must be string" -> "$.message expected string, got int"
        expected = e.rule_definition
        if isinstance(expected, list):
            expected_str = " or ".join(expected)
        else:
            expected_str = str(expected)
        
        got_type = type(e.value).__name__
        if got_type == "dict":
            got_type = "object"
        elif got_type == "list":
            got_type = "array"
        elif got_type == "bool":
            got_type = "bool"
        return [f"{clean_path} expected {expected_str}, got {got_type}"]

    if rule == 'minLength':
        return [f"{clean_path} length must be at least {e.rule_definition}"]

    if rule == 'maxLength':
        return [f"{clean_path} length must be at most {e.rule_definition}"]

    if rule == 'minimum':
        return [f"{clean_path} must be greater than or equal to {e.rule_definition}"]

    if rule == 'maximum':
        return [f"{clean_path} must be less than or equal to {e.rule_definition}"]

    if rule == 'format':
        fmt = e.rule_definition
        if fmt == "phone":
            return [f"{clean_path} must be a valid phone"]
        elif fmt == "credit_card":
            return [f"{clean_path} must be a valid credit_card"]
        elif fmt == "email":
            return [f"{clean_path} must be a valid email"]
        return [f"{clean_path} must be a valid {fmt}"]

    if rule == 'pattern':
        return [f"{clean_path} must match pattern {e.rule_definition}"]

    if rule == 'enum':
        return [f"{clean_path} must be one of {e.rule_definition}"]

    friendly_msg = msg
    if friendly_msg.startswith("data."):
        friendly_msg = f"{clean_path}." + friendly_msg[5:] if clean_path == "$" else clean_path + friendly_msg[4:]
    elif friendly_msg.startswith("data "):
        friendly_msg = f"{clean_path} " + friendly_msg[5:]
    return [friendly_msg]

@debug_log
def _validate_password(value: str, schema: Dict[str, Any], path: str) -> List[str]:
    errors = []
    if _as_bool(schema.get("require_uppercase", False)) and not re.search(r"[A-Z]", value):
        errors.append(f"{path} must contain an uppercase letter")
    if _as_bool(schema.get("require_lowercase", False)) and not re.search(r"[a-z]", value):
        errors.append(f"{path} must contain a lowercase letter")
    if _as_bool(schema.get("require_number", False)) and not re.search(r"\d", value):
        errors.append(f"{path} must contain a number")
    if _as_bool(schema.get("require_special", False)) and not re.search(r"[^A-Za-z0-9]", value):
        errors.append(f"{path} must contain a special character")
    return errors

def _has_custom_constraints(schema: Dict[str, Any]) -> bool:
    if not isinstance(schema, dict):
        return False
    fmt = schema.get("format")
    if schema.get("type") == "file" or (isinstance(fmt, str) and fmt.lower() in {"pdf", "doc", "docx", "image", "file", "password"}):
        return True
    if schema.get("type") == "object" and "properties" in schema:
        return any(_has_custom_constraints(p) for p in schema["properties"].values())
    if schema.get("type") == "array" and "items" in schema:
        return _has_custom_constraints(schema["items"])
    return False

@debug_log
def _validate_value(value: Any, schema: Dict[str, Any], path: str) -> List[str]:
    if not isinstance(schema, dict) or not schema:
        return []

    # File constraints check must run first as fastjsonschema skips format check on objects
    field_format = schema.get("format")
    is_file_type = schema.get("type") == "file" or (isinstance(field_format, str) and field_format.lower() in {"pdf", "doc", "docx", "image", "file"})
    if is_file_type:
        file_errors = _validate_file_constraints(value, schema, path)
        if file_errors:
            return file_errors

    # Run top-level compiled validator
    validator_failed = False
    validation_exc = None
    try:
        validator = get_validator(schema)
        validator(value)
    except fastjsonschema.JsonSchemaValueException as ex:
        validator_failed = True
        validation_exc = ex

    if not validator_failed and not _has_custom_constraints(schema):
        return []

    errors = []
    
    # 1. Custom password validation check if applicable
    if isinstance(value, str) and schema.get("type") == "string" and schema.get("format") == "password":
        errors.extend(_validate_password(value, schema, path))
        if errors:
            return errors

    # 3. Recurse properties if it is an object
    if schema.get("type") == "object" and isinstance(value, dict):
        # Check required
        required = set(schema.get("required", []))
        for field in required:
            if field not in value or value[field] is None:
                errors.append(f"{path}.{field} is mandatory")
        
        # Check properties
        properties = schema.get("properties", {})
        for field, field_schema in properties.items():
            if field not in value or value[field] is None:
                continue
            errors.extend(_validate_value(value[field], field_schema, f"{path}.{field}"))
        
        # Check additionalProperties
        # if schema.get("additionalProperties") is False:
        #     unknown = sorted(set(value) - set(properties))
        #     if unknown:
        #         errors.append(f"{path} contains unsupported field(s): {', '.join(unknown)}")

    # 4. Recurse array items if it is an array
    elif schema.get("type") == "array" and isinstance(value, list):
        # Check minItems/maxItems
        if schema.get("minItems") is not None and len(value) < schema["minItems"]:
            errors.append(f"{path} must contain at least {schema['minItems']} item(s)")
        if schema.get("maxItems") is not None and len(value) > schema["maxItems"]:
            errors.append(f"{path} must contain at most {schema['maxItems']} item(s)")
        
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                errors.extend(_validate_value(item, item_schema, f"{path}[{index}]"))

    # If it is a leaf failure or we didn't collect any nested errors, translate the error at this path
    if not errors and validator_failed and validation_exc:
        errors.extend(translate_error(validation_exc, path))
        
    return errors

@debug_log
def _normalize_type(value: Any) -> Any:
    if isinstance(value, list):
        if not value:
            return ["string", "number", "integer", "boolean", "array", "object", "null"]
        normalized_list = []
        for item in value:
            norm = _normalize_type(item)
            if isinstance(norm, list):
                normalized_list.extend(norm)
            else:
                normalized_list.append(norm)
        return list(dict.fromkeys(normalized_list))
    normalized = str(value or "json").strip().lower()
    resolved = TYPE_ALIASES.get(normalized, normalized)
    if resolved == "file":
        return ["string", "object"]
    if resolved == "json":
        return ["string", "number", "integer", "boolean", "array", "object", "null"]
    if resolved not in {"string", "number", "integer", "boolean", "array", "object", "null"}:
        return "string"
    return resolved


@debug_log
def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "y"}
    return bool(value)


@debug_log
def _validate_file_constraints(value: Any, schema: Dict[str, Any], path: str) -> List[str]:
    errors = []
    field_format = str(schema.get("format") or "file").lower()

    # Extract extension or mime-type for validation
    ext = ""
    mime = ""

    if isinstance(value, str):
        # Could be path, url, or base64 data url
        if value.startswith("data:"):
            # e.g., data:application/pdf;base64,...
            match = re.match(r"^data:([^;]+);", value)
            if match:
                mime = match.group(1).lower()
        else:
            # simple path or url, check extension
            match = re.search(r"\.([a-zA-Z0-9]+)(?:[?#]|$)", value)
            if match:
                ext = match.group(1).lower()
    elif isinstance(value, dict):
        mime = str(value.get("mime_type") or value.get("mimeType") or value.get("content_type") or "").lower()
        file_name = str(value.get("file_name") or value.get("fileName") or value.get("name") or "").lower()
        if file_name:
            match = re.search(r"\.([a-zA-Z0-9]+)$", file_name)
            if match:
                ext = match.group(1)
        # fallback to checking file path/url inside the dictionary
        path_or_url = str(value.get("file_path") or value.get("filePath") or value.get("url") or "").lower()
        if path_or_url and not ext:
            match = re.search(r"\.([a-zA-Z0-9]+)(?:[?#]|$)", path_or_url)
            if match:
                ext = match.group(1)

    if field_format == "pdf":
        if ext and ext != "pdf":
            errors.append(f"{path} must be a PDF file (.pdf)")
        if mime and mime != "application/pdf":
            errors.append(f"{path} must be application/pdf")

    elif field_format in {"doc", "docx"}:
        if ext and ext not in {"doc", "docx"}:
            errors.append(f"{path} must be a Word document (.doc, .docx)")
        if mime and mime not in {"application/msword", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}:
            errors.append(f"{path} must be a Word document mime-type")

    elif field_format == "image":
        if ext and ext not in {"png", "jpg", "jpeg", "gif", "webp", "bmp", "svg"}:
            errors.append(f"{path} must be an image file (.png, .jpg, .jpeg, etc.)")
        if mime and not mime.startswith("image/"):
            errors.append(f"{path} must be an image mime-type (image/*)")

    return errors


# @debug_log
def validate_output_contract(
    contract: Dict[str, Any],
    output: Any,  # NodeOutput or dict or str
    node_name: str = "node",
    context_nodes: Optional[Dict[str, Any]] = None
) -> List[str]:
    return validate_contract(contract, output, node_name, context_nodes)


def _resolve_single_expression(expr: str, context: Dict[str, Any]) -> Any:
    expr = expr.strip()
    lookup_expr = _normalize_lookup_expression(expr)

    # Support root[].field or similar path extraction
    if '[]' in lookup_expr:
        resolved = _extract_list_values(lookup_expr, context)
        if resolved is not None:
            return resolved

    # Try to resolve directly via dotted path lookup first
    if '.' in lookup_expr or lookup_expr in context:
        if not any(c in lookup_expr for c in ['"', "'", '(', ')']):
            resolved = _resolve_dotted_path(lookup_expr, context)
            if resolved is not None:
                return resolved

    # Otherwise, fall back to standard Jinja NativeTemplate render
    try:
        try:
            from jinja2.nativetypes import NativeTemplate
        except ImportError:
            from jinja2 import Template as NativeTemplate
        from jinja2 import Undefined

        tpl = NativeTemplate(f"{{{{ {expr} }}}}")
        rendered = tpl.render(**context)
        if isinstance(rendered, Undefined):
            return None
        return rendered
    except KeyError:
        raise
    except Exception:
        return None


def _normalize_lookup_expression(expr: str) -> str:
    stripped = expr.strip()
    if len(stripped) < 2 or stripped[0] != stripped[-1] or stripped[0] not in {"'", '"'}:
        return stripped

    unquoted = stripped[1:-1].strip()
    if re.match(r"^[A-Za-z_]\w*(?:\[\])?(?:\.[A-Za-z_]\w*(?:\[\])?)*$", unquoted):
        return unquoted
    return stripped


def _resolve_dotted_path(dotted_path: str, obj: Any) -> Any:
    parts = [p.strip() for p in dotted_path.split('.') if p.strip()]
    current = obj
    for part in parts:
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif hasattr(current, part):
            current = getattr(current, part)
        else:
            return None
    return current


def _extract_list_values(expr: str, context: Dict[str, Any]) -> Optional[List[Any]]:
    path = expr.strip().strip("'\"")
    if '[]' not in path:
        return None

    left_part, right_part = path.split('[]', 1)
    left_part = left_part.strip()
    right_part = right_part.strip()

    if right_part.startswith('.'):
        field_name = right_part[1:]
    else:
        field_name = right_part

    target_list = None
    if left_part:
        target_list = _resolve_dotted_path(left_part, context)
        if target_list is None:
            for candidate in ["input_data", "inputdata", "data", "output"]:
                cand_ctx = context.get(candidate)
                if cand_ctx:
                    target_list = _resolve_dotted_path(left_part, cand_ctx)
                    if target_list is not None:
                        break

    if target_list is None or not isinstance(target_list, list):
        for candidate in ["input_data", "inputdata", "data", "output"]:
            cand_ctx = context.get(candidate)
            if isinstance(cand_ctx, list):
                target_list = cand_ctx
                break
            elif isinstance(cand_ctx, dict):
                if left_part and left_part in cand_ctx and isinstance(cand_ctx[left_part], list):
                    target_list = cand_ctx[left_part]
                    break
                elif 'data' in cand_ctx and isinstance(cand_ctx['data'], list):
                    target_list = cand_ctx['data']
                    break
                elif 'root' in cand_ctx and isinstance(cand_ctx['root'], list):
                    target_list = cand_ctx['root']
                    break

    if target_list is None or not isinstance(target_list, list):
        if isinstance(context, list):
            target_list = context
        elif isinstance(context, dict):
            for v in context.values():
                if isinstance(v, list):
                    target_list = v
                    break

    if not isinstance(target_list, list):
        return None

    result = []
    for item in target_list:
        if isinstance(item, dict):
            if field_name:
                val = _resolve_dotted_path(field_name, item)
                result.append(val)
            else:
                result.append(item)
        else:
            result.append(item)
    return result


def resolve_jinja_templates_in_data(template: Any, render_context: Dict[str, Any]) -> Any:
    if isinstance(template, dict):
        return {k: resolve_jinja_templates_in_data(v, render_context) for k, v in template.items()}
    elif isinstance(template, list):
        return [resolve_jinja_templates_in_data(i, render_context) for i in template]
    elif isinstance(template, str) and "{{" in template and "}}" in template:
        match = re.match(r"^\{\{\s*(.*?)\s*\}\}$", template.strip())
        if match:
            expr = match.group(1)
            resolved = _resolve_single_expression(expr, render_context)
            if resolved is not None:
                return resolved
            return template

        pattern = re.compile(r"\{\{\s*(.*?)\s*\}\}")
        def replace_match(m):
            expr = m.group(1)
            resolved = _resolve_single_expression(expr, render_context)
            if resolved is not None:
                if isinstance(resolved, (list, dict)):
                    return json.dumps(resolved)
                return str(resolved)
            return m.group(0)
        try:
            return pattern.sub(replace_match, template)
        except Exception:
            return template
    return template


def contract_from_expected_output(expected_output: Any) -> Optional[Dict[str, Any]]:
    """
    Parses the expected_output configuration and generates a dynamic contract schema definition.

    Args:
        expected_output: The expected output configuration (JSON string or dict).

    Returns:
        A dictionary representing the output contract schema with version and rules, or None.
    """
    if not expected_output:
        return None

    parsed = None
    if isinstance(expected_output, str):
        try:
            parsed = json.loads(expected_output)
        except Exception:
            return None
    else:
        parsed = expected_output

    if not isinstance(parsed, dict):
        return None

    rules = []
    for key, val in parsed.items():
        field_type = "string"
        if isinstance(val, bool):
            field_type = "boolean"
        elif isinstance(val, int):
            field_type = "integer"
        elif isinstance(val, float):
            field_type = "number"
        elif isinstance(val, dict):
            field_type = "object"
        elif isinstance(val, list):
            field_type = "array"

        rules.append({
            "field_name": key,
            "field_type": field_type
        })

    return {
        "version": "1.0",
        "rules": rules
    }


# ==============================================================================
# BLOCK COMMENT: UNIVERSAL ADDITIVE OUTPUT CONTRACT HELPERS
# Reference: EPIC-NLP-001 / STORY-NLP-ADDITIVE-001
# Description:
#     1. `contract_to_flat_rules` normalizes both flat `rules` arrays and nested
#        JSON Schema `properties` dicts into a uniform flat rule list. Inherited
#        rules strip `stateable`/`state_required` and relax `required` to `False`
#        so optional/unwrapped inputs never fail output validation while still
#        surfacing in downstream `{}` mappers.
#     2. `build_additive_output_contract` merges across ALL nodes:
#        (upstream `output_contract` + node `input_contract` + base `output_contract`
#         + dynamic `expected_output` + saved instance `stateable`/`required`
#         overrides) so every node preserves existing fields and appends newly
#         produced fields.
# ==============================================================================
def _flatten_properties_dict(
    properties: Dict[str, Any],
    required_list: List[str],
    prefix: str,
    inherited_origin: bool,
    out: List[Dict[str, Any]],
) -> None:
    req_set = {str(x) for x in (required_list or [])}
    for prop_name, prop_def in properties.items():
        clean_name = str(prop_name).strip()
        if not clean_name:
            continue
        full_path = f"{prefix}.{clean_name}" if prefix else clean_name
        norm_def = _normalize_field_rule(prop_def)
        ftype = norm_def.get("type", "json")
        is_req = False if inherited_origin else (clean_name in req_set or _as_bool(norm_def.get("required", False)))

        rule_entry: Dict[str, Any] = {
            "field_name": full_path,
            "field_type": ftype,
            "required": is_req,
            "origin": "inherited" if inherited_origin else norm_def.get("origin", "added"),
        }
        if not inherited_origin and norm_def.get("stateable"):
            rule_entry["stateable"] = True
        else:
            rule_entry["stateable"] = False

        for extra_k in ("description", "format", "items", "enum", "minimum", "maximum", "nullable"):
            if extra_k in norm_def:
                rule_entry[extra_k] = norm_def[extra_k]

        out.append(rule_entry)

        if ftype == "object" and isinstance(norm_def.get("properties"), dict) and norm_def["properties"]:
            child_req = norm_def.get("required") if isinstance(norm_def.get("required"), list) else []
            _flatten_properties_dict(norm_def["properties"], child_req, full_path, inherited_origin, out)


def contract_to_flat_rules(
    contract: Optional[Dict[str, Any]],
    *,
    inherited_origin: bool = False,
) -> List[Dict[str, Any]]:
    """
    Converts either flat `rules` contracts or JSON Schema `properties` contracts
    into a canonical list of rule dicts.
    """
    if not isinstance(contract, dict) or not contract:
        return []

    if isinstance(contract.get("rules"), list):
        out: List[Dict[str, Any]] = []
        for raw_rule in contract["rules"]:
            if not isinstance(raw_rule, dict):
                continue
            fname = str(raw_rule.get("field_name") or raw_rule.get("name") or "").strip()
            if not fname:
                continue
            r_copy = dict(raw_rule)
            r_copy["field_name"] = fname
            r_copy["field_type"] = r_copy.get("field_type") or r_copy.get("type") or "string"
            if inherited_origin:
                r_copy["required"] = False
                r_copy["stateable"] = False
                r_copy.pop("state_required", None)
                r_copy["origin"] = "inherited"
            else:
                has_explicit_req = "required" in raw_rule or "mandatory" in raw_rule
                r_copy["required"] = _as_bool(raw_rule.get("required", raw_rule.get("mandatory", False)))
                r_copy["_explicit_required"] = has_explicit_req
                r_copy["stateable"] = _as_bool(r_copy.get("stateable", False))
                r_copy.setdefault("origin", "added")
            out.append(r_copy)
        return out

    normalized = normalize_contract(contract)
    if not normalized or not isinstance(normalized.get("properties"), dict):
        return []

    flat_out: List[Dict[str, Any]] = []
    _flatten_properties_dict(
        normalized.get("properties", {}),
        normalized.get("required", []),
        "",
        inherited_origin,
        flat_out,
    )
    return flat_out


def build_node_output_contract(
    base_output_contract: Optional[Dict[str, Any]] = None,
    dynamic_output_contract: Optional[Dict[str, Any]] = None,
    saved_output_contract: Optional[Dict[str, Any]] = None,
    preserve_saved_custom_rules: bool = False,
) -> Dict[str, Any]:
    """
    Builds the isolated `output_contract` for a single node (PRD-EXEC-001 / FE-9).

    Combines only THIS node's own base or dynamic output contract with saved
    instance `stateable` / `required` overlays (and custom rules for webhook
    triggers). Upstream node fields are never inherited here; downstream nodes
    reference ancestors via `nodes.<node_id>.output.<field>`.
    """
    has_own_output = bool(
        (isinstance(base_output_contract, dict) and (base_output_contract.get("rules") or base_output_contract.get("properties")))
        or (isinstance(dynamic_output_contract, dict) and ("rules" in dynamic_output_contract or "properties" in dynamic_output_contract))
        or (preserve_saved_custom_rules and isinstance(saved_output_contract, dict) and (saved_output_contract.get("rules") or saved_output_contract.get("properties")))
    )
    if not has_own_output:
        return {}

    rules_by_name: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []

    def _upsert(rule: Dict[str, Any]) -> None:
        fname = rule["field_name"]
        if fname not in rules_by_name:
            order.append(fname)
            rules_by_name[fname] = dict(rule)
        else:
            rules_by_name[fname] = {**rules_by_name[fname], **rule}

    for r in contract_to_flat_rules(base_output_contract, inherited_origin=False):
        _upsert(r)

    for r in contract_to_flat_rules(dynamic_output_contract, inherited_origin=False):
        _upsert(r)

    if isinstance(saved_output_contract, dict) and saved_output_contract:
        for sr in contract_to_flat_rules(saved_output_contract, inherited_origin=False):
            fname = sr["field_name"]
            if fname in rules_by_name:
                if "stateable" in sr:
                    rules_by_name[fname]["stateable"] = _as_bool(sr.get("stateable", False))
                if sr.get("_explicit_required"):
                    rules_by_name[fname]["required"] = _as_bool(sr.get("required", False))
            elif preserve_saved_custom_rules:
                _upsert(sr)

    if not order:
        return {}

    cleaned_rules: List[Dict[str, Any]] = []
    for k in order:
        entry = dict(rules_by_name[k])
        entry.pop("_explicit_required", None)
        cleaned_rules.append(entry)

    return {
        "version": "1.0",
        "rules": cleaned_rules,
        "additional_fields": True,
    }


def build_additive_output_contract(
    input_contract: Optional[Dict[str, Any]] = None,
    base_output_contract: Optional[Dict[str, Any]] = None,
    upstream_output_contract: Optional[Dict[str, Any]] = None,
    dynamic_output_contract: Optional[Dict[str, Any]] = None,
    saved_output_contract: Optional[Dict[str, Any]] = None,
    preserve_saved_custom_rules: bool = False,
) -> Dict[str, Any]:
    """
    Backward-compatible alias delegating to `build_node_output_contract` (PRD-EXEC-001 / FE-9).
    Upstream and input contracts are intentionally NOT merged into this node's output_contract.
    """
    return build_node_output_contract(
        base_output_contract=base_output_contract,
        dynamic_output_contract=dynamic_output_contract,
        saved_output_contract=saved_output_contract,
        preserve_saved_custom_rules=preserve_saved_custom_rules,
    )


