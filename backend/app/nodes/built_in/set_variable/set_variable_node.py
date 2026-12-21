import ast
import json
import operator
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode

MAX_VARIABLES = 50
MAX_OUTPUT_BYTES = 256 * 1024  # 256 KB runtime guardrail

VALID_TYPES = {"string", "number", "boolean", "list", "object", "date", "null"}
VALID_SOURCE_MODES = {"static", "node_ref", "expression"}
VALID_SCOPES = {"output", "context"}
VALID_MERGE_STRATEGIES = {"overwrite", "keep_existing", "fail_on_overwrite"}
VALID_CAST_ERRORS = {"fail", "use_default", "skip"}

RESERVED_KEYS = {"__proto__", "constructor", "prototype", "nodes", "config", "metadata"}
VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Safe AST operator tables (no raw Python eval).
_BIN_OPS: Dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}
_UNARY_OPS: Dict[type, Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Not: operator.not_,
}
_CMP_OPS: Dict[type, Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Expected ISO-8601 date string, got {value!r}")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _add_days(value: Any, days: Any) -> str:
    dt = _parse_iso_datetime(value)
    return (dt + timedelta(days=float(days))).isoformat()


def _default_helper(value: Any, fallback: Any) -> Any:
    return fallback if value is None or value == "" else value


_SAFE_FUNCS: Dict[str, Callable[..., Any]] = {
    "now_iso": _now_iso,
    "add_days": _add_days,
    "lower": lambda s: "" if s is None else str(s).lower(),
    "upper": lambda s: "" if s is None else str(s).upper(),
    "trim": lambda s: "" if s is None else str(s).strip(),
    "len": len,
    "default": _default_helper,
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "round": round,
    "min": min,
    "max": max,
}


def _resolve_dotted_attr(obj: Any, attr: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(attr)
    return None


def _eval_ast_node(node: ast.AST, env: Dict[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body, env)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        if node.id == "true":
            return True
        if node.id == "false":
            return False
        if node.id == "null":
            return None
        return None
    if isinstance(node, ast.List):
        return [_eval_ast_node(el, env) for el in node.elts]
    if isinstance(node, ast.Tuple):
        return [_eval_ast_node(el, env) for el in node.elts]
    if isinstance(node, ast.Dict):
        return {
            _eval_ast_node(k, env): _eval_ast_node(v, env)
            for k, v in zip(node.keys, node.values)
            if k is not None
        }
    if isinstance(node, ast.UnaryOp):
        op = _UNARY_OPS.get(type(node.op))
        if not op:
            raise ValueError(f"Unsupported unary operator: {type(node.op).__name__}")
        return op(_eval_ast_node(node.operand, env))
    if isinstance(node, ast.BinOp):
        op = _BIN_OPS.get(type(node.op))
        if not op:
            raise ValueError(f"Unsupported binary operator: {type(node.op).__name__}")
        left = _eval_ast_node(node.left, env)
        right = _eval_ast_node(node.right, env)
        # Reject Python sequence/bool arithmetic quirks (e.g. "50" * 10 -> "505050...", True * 5 -> 5).
        if not isinstance(node.op, ast.Add):
            for operand in (left, right):
                if isinstance(operand, bool) or not isinstance(operand, (int, float)):
                    raise ValueError(
                        f"Arithmetic operator {type(node.op).__name__} requires numeric operands, got {type(operand).__name__}."
                    )
        return op(left, right)
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            res: Any = True
            for val in node.values:
                res = _eval_ast_node(val, env)
                if not res:
                    return res
            return res
        if isinstance(node.op, ast.Or):
            res = False
            for val in node.values:
                res = _eval_ast_node(val, env)
                if res:
                    return res
            return res
        raise ValueError(f"Unsupported bool operator: {type(node.op).__name__}")
    if isinstance(node, ast.Compare):
        left = _eval_ast_node(node.left, env)
        for op_node, comparator in zip(node.ops, node.comparators):
            cmp_fn = _CMP_OPS.get(type(op_node))
            if not cmp_fn:
                raise ValueError(f"Unsupported comparison: {type(op_node).__name__}")
            right = _eval_ast_node(comparator, env)
            if not cmp_fn(left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return _eval_ast_node(node.body, env) if _eval_ast_node(node.test, env) else _eval_ast_node(node.orelse, env)
    if isinstance(node, ast.Attribute):
        # Prevent dunder/attribute traversal; only allow dict key lookup.
        if node.attr.startswith("_"):
            raise ValueError(f"Disallowed attribute access: {node.attr}")
        return _resolve_dotted_attr(_eval_ast_node(node.value, env), node.attr)
    if isinstance(node, ast.Subscript):
        container = _eval_ast_node(node.value, env)
        key = _eval_ast_node(node.slice, env)
        if container is None:
            return None
        return container[key]
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _SAFE_FUNCS:
            raise ValueError("Only allowlisted helper functions may be called in expressions.")
        if node.keywords:
            raise ValueError("Keyword arguments are not supported in expressions.")
        args = [_eval_ast_node(arg, env) for arg in node.args]
        return _SAFE_FUNCS[node.func.id](*args)
    raise ValueError(f"Unsupported expression syntax: {type(node).__name__}")


def safe_eval_expression(expr: str, env: Dict[str, Any]) -> Any:
    """Safely evaluate a deterministic variable expression using Python AST."""
    parsed = ast.parse(expr, mode="eval")
    return _eval_ast_node(parsed, env)


def coerce_value(value: Any, var_type: str) -> Any:
    """Coerce a resolved value to the declared variable type."""
    if var_type == "null":
        return None
    if var_type == "string":
        if value is None:
            return ""
        if isinstance(value, (dict, list)):
            return json.dumps(value)
        return str(value)
    if var_type == "number":
        if isinstance(value, bool):
            raise ValueError(f"Cannot coerce boolean {value!r} to number")
        if isinstance(value, (int, float)):
            return value
        if isinstance(value, str):
            text = value.strip()
            if not text:
                raise ValueError("Cannot coerce empty string to number")
            return float(text) if ("." in text or "e" in text.lower()) else int(text)
        raise ValueError(f"Cannot coerce {type(value).__name__} to number")
    if var_type == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            norm = value.strip().lower()
            if norm in {"true", "1", "yes"}:
                return True
            if norm in {"false", "0", "no"}:
                return False
        raise ValueError(f"Cannot coerce {value!r} to boolean")
    if var_type == "list":
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return []
            if text.startswith("["):
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return parsed
                raise ValueError("JSON string did not decode to a list")
            return [part.strip() for part in text.split(",") if part.strip()]
        raise ValueError(f"Cannot coerce {type(value).__name__} to list")
    if var_type == "object":
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
            raise ValueError("JSON string did not decode to an object")
        raise ValueError(f"Cannot coerce {type(value).__name__} to object")
    if var_type == "date":
        return _parse_iso_datetime(value).isoformat()
    raise ValueError(f"Unsupported variable type: {var_type!r}")


class SetVariableNode(BaseNode):
    """Assign typed workflow variables into flat node output and optionally context.state."""

    async def init(self) -> None:
        await super().init()

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        raw_vars = inp.config.get("variables")
        if raw_vars is None:
            return NodeOutput(
                trace_id=inp.trace_id,
                data=inp.data,
                status="failure",
                error_message="'variables' property is required for Set Variables node.",
                error_code=400,
                violations=["missing_configuration"],
            )
        if isinstance(raw_vars, str):
            try:
                raw_vars = json.loads(raw_vars)
            except json.JSONDecodeError as exc:
                return NodeOutput(
                    trace_id=inp.trace_id,
                    data=inp.data,
                    status="failure",
                    error_message=f"'variables' must be valid JSON list: {exc}",
                    error_code=400,
                    violations=["invalid_configuration"],
                )
        if not isinstance(raw_vars, list):
            return NodeOutput(
                trace_id=inp.trace_id,
                data=inp.data,
                status="failure",
                error_message="'variables' must be a list of variable definitions.",
                error_code=400,
                violations=["invalid_configuration"],
            )
        if len(raw_vars) > MAX_VARIABLES:
            return NodeOutput(
                trace_id=inp.trace_id,
                data=inp.data,
                status="failure",
                error_message=f"Too many variables ({len(raw_vars)}); max allowed is {MAX_VARIABLES}.",
                error_code=400,
                violations=["limit_exceeded"],
            )
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        raw_vars = inp.config.get("variables", [])
        variables: List[Dict[str, Any]] = json.loads(raw_vars) if isinstance(raw_vars, str) else list(raw_vars)

        merge_strategy = str(inp.config.get("merge_strategy") or "overwrite").strip()
        if merge_strategy not in VALID_MERGE_STRATEGIES:
            return self._fail(inp, f"Invalid merge_strategy: {merge_strategy!r}", 400, "invalid_configuration")

        on_cast_error = str(inp.config.get("on_cast_error") or "fail").strip()
        if on_cast_error not in VALID_CAST_ERRORS:
            return self._fail(inp, f"Invalid on_cast_error: {on_cast_error!r}", 400, "invalid_configuration")

        include_passthrough = bool(inp.config.get("include_input_passthrough", False))

        # Parse upstream payload without mutating original input string.
        try:
            parsed_input: Any = json.loads(inp.data) if inp.data else {}
        except (json.JSONDecodeError, TypeError):
            parsed_input = inp.data

        workflow_context = inp.context if isinstance(inp.context, dict) else {}
        existing_state = workflow_context.get("state") if isinstance(workflow_context.get("state"), dict) else {}

        template_ctx: Dict[str, Any] = {
            "input_data": parsed_input,
            "context": workflow_context,
            "state": existing_state,
            "metadata": inp.metadata or {},
            "nodes": workflow_context.get("nodes") if isinstance(workflow_context.get("nodes"), dict) else {},
        }

        assigned_output: Dict[str, Any] = dict(parsed_input) if (include_passthrough and isinstance(parsed_input, dict)) else {}
        context_updates: Dict[str, Any] = {}
        local_vars: Dict[str, Any] = {}

        for idx, spec in enumerate(variables):
            if not isinstance(spec, dict):
                return self._fail(inp, f"Variable entry at index {idx} must be an object.", 400, "invalid_configuration")

            name = str(spec.get("name") or "").strip()
            if not name or not VAR_NAME_RE.match(name):
                return self._fail(inp, f"Invalid variable name {name!r} at index {idx}.", 400, "invalid_variable_name")
            if name in RESERVED_KEYS:
                return self._fail(inp, f"Variable name {name!r} is reserved.", 400, "reserved_variable_name")

            var_type = str(spec.get("type") or "string").strip().lower()
            if var_type not in VALID_TYPES:
                return self._fail(inp, f"Unsupported type {var_type!r} for variable {name!r}.", 400, "invalid_type")

            source_mode = str(spec.get("source_mode") or "static").strip().lower()
            if source_mode not in VALID_SOURCE_MODES:
                return self._fail(inp, f"Unsupported source_mode {source_mode!r} for variable {name!r}.", 400, "invalid_source_mode")

            scope = str(spec.get("scope") or "output").strip().lower()
            if scope not in VALID_SCOPES:
                return self._fail(inp, f"Unsupported scope {scope!r} for variable {name!r}.", 400, "invalid_scope")

            if scope == "context" and name in existing_state:
                if merge_strategy == "fail_on_overwrite":
                    return self._fail(inp, f"Variable {name!r} already exists in context.state.", 409, "variable_exists")
                if merge_strategy == "keep_existing":
                    existing_val = existing_state[name]
                    assigned_output[name] = existing_val
                    local_vars[name] = existing_val
                    continue

            raw_value = spec.get("value")
            try:
                if source_mode == "static":
                    resolved = raw_value
                elif source_mode == "node_ref":
                    resolved = self._resolve_variables(raw_value, {**template_ctx, "vars": local_vars})
                    resolved = self.transpose_resolved_value(resolved)
                else:  # expression
                    if not isinstance(raw_value, str) or not raw_value.strip():
                        raise ValueError(f"Expression for variable {name!r} must be a non-empty string.")
                    eval_env = {**template_ctx, "vars": local_vars}
                    resolved = safe_eval_expression(raw_value, eval_env)
            except Exception as exc:
                return self._fail(inp, f"Failed to resolve variable {name!r}: {exc}", 400, "resolution_error")

            try:
                typed_value = coerce_value(resolved, var_type)
            except Exception as exc:
                if on_cast_error == "skip":
                    continue
                if on_cast_error == "use_default":
                    try:
                        typed_value = coerce_value(spec.get("default_value"), var_type)
                    except Exception as def_exc:
                        return self._fail(
                            inp,
                            f"Cast failed for {name!r} ({exc}) and default_value invalid ({def_exc}).",
                            400,
                            "cast_error",
                        )
                else:
                    return self._fail(inp, f"Cast failed for variable {name!r} ({var_type}): {exc}", 400, "cast_error")

            assigned_output[name] = typed_value
            local_vars[name] = typed_value
            if scope == "context":
                context_updates[name] = typed_value

        serialized = json.dumps(assigned_output)
        if len(serialized.encode("utf-8")) > MAX_OUTPUT_BYTES:
            return self._fail(inp, f"Set Variables output exceeds {MAX_OUTPUT_BYTES} bytes limit.", 400, "output_too_large")

        metadata: Dict[str, Any] = {
            "assigned_keys": list(local_vars.keys()),
            "context_keys": list(context_updates.keys()),
        }
        # Workflow engine automatically deep-merges metadata["state_published"] into context["state"].
        if context_updates:
            metadata["state_published"] = context_updates

        return NodeOutput(
            trace_id=inp.trace_id,
            data=serialized,
            status="success",
            metadata=metadata,
        )

    @staticmethod
    def _fail(inp: NodeInput, message: str, code: int, violation: str) -> NodeOutput:
        return NodeOutput(
            trace_id=inp.trace_id,
            data=inp.data,
            status="failure",
            error_message=message,
            error_code=code,
            violations=[violation],
        )
