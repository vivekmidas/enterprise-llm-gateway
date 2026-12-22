"""
First-order Workflow Approval Gate Node (STORY-HITL-WF-001).

Evaluates ordered Approval Rules (first match wins) against incoming payload
and workflow context:
- If an explicit rule with action == "auto_approve" matches, completes immediately
  with decision="AUTO_APPROVED".
- Otherwise pauses workflow execution safely by returning `paused_hitl=True`
  metadata; the WorkflowExecutor persists a `PendingActionDB` record with
  `resume_snapshot` and halts downstream edges until a human decides or SLA/hold
  expires (fail-safe: NEVER auto-approves on timeout or unmatched rules).
"""

from __future__ import annotations

import ast
import json
import operator
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import structlog

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode

logger = structlog.get_logger(__name__)

MIN_SLA_SECONDS = 1
MAX_SLA_SECONDS = 604800  # 7 days
DEFAULT_SLA_SECONDS = 1800

_TEMPLATE_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")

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


def _coerce_numeric(val: Any) -> Any:
    if isinstance(val, (int, float, bool)) or val is None:
        return val
    if isinstance(val, str):
        s = val.strip().replace(",", "")
        if not s:
            return val
        try:
            return float(s) if "." in s else int(s)
        except ValueError:
            return val
    return val


def _lookup_path(env: Dict[str, Any], path: str) -> Any:
    parts = [p.strip() for p in path.split(".") if p.strip()]
    cur: Any = env
    for part in parts:
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _eval_ast(node: ast.AST, env: Dict[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_ast(node.body, env)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        low = node.id.lower()
        if low == "true":
            return True
        if low == "false":
            return False
        if low == "null" or low == "none":
            return None
        return _coerce_numeric(env.get(node.id))
    if isinstance(node, ast.Attribute):
        base = _eval_ast(node.value, env)
        if isinstance(base, dict):
            return _coerce_numeric(base.get(node.attr))
        return None
    if isinstance(node, ast.Subscript):
        base = _eval_ast(node.value, env)
        key = _eval_ast(node.slice, env)
        if isinstance(base, dict):
            return _coerce_numeric(base.get(key))
        if isinstance(base, list) and isinstance(key, int) and 0 <= key < len(base):
            return _coerce_numeric(base[key])
        return None
    if isinstance(node, ast.List):
        return [_eval_ast(el, env) for el in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_eval_ast(el, env) for el in node.elts)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_eval_ast(node.operand, env))
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        return _BIN_OPS[type(node.op)](_eval_ast(node.left, env), _eval_ast(node.right, env))
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            return all(bool(_eval_ast(v, env)) for v in node.values)
        if isinstance(node.op, ast.Or):
            return any(bool(_eval_ast(v, env)) for v in node.values)
    if isinstance(node, ast.Compare):
        left = _coerce_numeric(_eval_ast(node.left, env))
        for op, comparator in zip(node.ops, node.comparators):
            if type(op) not in _CMP_OPS:
                return False
            right = _coerce_numeric(_eval_ast(comparator, env))
            try:
                if not _CMP_OPS[type(op)](left, right):
                    return False
            except TypeError:
                return False
            left = right
        return True
    return False


def _collect_expr_values(node: ast.AST, env: Dict[str, Any], out: Dict[str, Any]) -> None:
    """Collect values of identifiers/paths referenced by a rule condition AST."""
    if isinstance(node, ast.Name):
        low = node.id.lower()
        if low not in {"true", "false", "null", "none"}:
            out[node.id] = env.get(node.id)
        return
    if isinstance(node, (ast.Attribute, ast.Subscript)):
        key = ast.unparse(node)
        out[key] = _eval_ast(node, env)
        return
    for child in ast.iter_child_nodes(node):
        _collect_expr_values(child, env, out)


def evaluate_rule_condition(
    condition: str,
    env: Dict[str, Any],
    trace_id: Optional[str] = None,
) -> bool:
    """Safely evaluate a rule condition via AST whitelist (no raw eval)."""
    expr = (condition or "").strip()
    if not expr or expr.lower() in {"default", "else", "*"}:
        logger.info(
            "approval_gate_evaluate_rule_condition",
            trace_id=trace_id,
            condition=expr or "default",
            received_values={},
            result=True,
            reason="default_fallback",
        )
        return True
    expr = expr.replace("&&", " and ").replace("||", " or ")
    try:
        tree = ast.parse(expr, mode="eval")
        received_values: Dict[str, Any] = {}
        _collect_expr_values(tree, env, received_values)
        result = bool(_eval_ast(tree, env))
        logger.info(
            "approval_gate_evaluate_rule_condition",
            trace_id=trace_id,
            condition=expr,
            received_values=received_values,
            result=result,
        )
        return result
    except Exception as exc:
        logger.warning(
            "approval_gate_evaluate_rule_condition_error",
            trace_id=trace_id,
            condition=expr,
            error=str(exc),
            result=False,
        )
        return False


def render_template(template: str, env: Dict[str, Any]) -> str:
    if not template:
        return ""

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        val = _lookup_path(env, key)
        if val is None:
            return ""
        if isinstance(val, (dict, list)):
            return json.dumps(val)
        return str(val)

    return _TEMPLATE_RE.sub(_replace, template).strip()


def _clamp_sla(raw: Any, fallback: int = DEFAULT_SLA_SECONDS) -> int:
    try:
        val = int(float(raw))
    except (TypeError, ValueError):
        return fallback
    return max(MIN_SLA_SECONDS, min(MAX_SLA_SECONDS, val))


def _parse_rules(raw_rules: Any) -> List[Dict[str, Any]]:
    if isinstance(raw_rules, list):
        return [r for r in raw_rules if isinstance(r, dict)]
    if isinstance(raw_rules, str) and raw_rules.strip():
        try:
            parsed = json.loads(raw_rules)
            if isinstance(parsed, list):
                return [r for r in parsed if isinstance(r, dict)]
        except Exception:
            return []
    return []


def _parse_field_list(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(f).strip() for f in raw if str(f).strip()]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(f).strip() for f in parsed if str(f).strip()]
        except Exception:
            return [s.strip() for s in raw.split(",") if s.strip()]
    return []


def _build_env(payload: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
    env: Dict[str, Any] = {}
    state_vars = context.get("state")
    if isinstance(state_vars, dict):
        env.update(state_vars)
    env.update(payload)
    env["output"] = payload
    env["context"] = context
    if isinstance(context.get("nodes"), dict):
        env["nodes"] = context["nodes"]
    return env


def _resolve_approver(
    rule_or_cfg: Dict[str, Any],
    env: Dict[str, Any],
    fallback_role: str,
    prefix: str = "",
) -> Tuple[str, Optional[str]]:
    """Returns (assigned_approver_role, assigned_approver_user_id). Fails safe to fallback_role."""
    a_type = str(rule_or_cfg.get(f"{prefix}approver_type") or "role").strip().lower()
    role = str(rule_or_cfg.get(f"{prefix}approver_role") or fallback_role or "tenant_admin").strip()
    user_id = str(rule_or_cfg.get(f"{prefix}approver_user_id") or "").strip() or None
    expr = str(rule_or_cfg.get(f"{prefix}approver_expression") or "").strip()

    if a_type == "user" and user_id:
        return role or fallback_role or "tenant_admin", user_id
    if a_type == "expression" and expr:
        resolved = render_template(expr, env) if "{{" in expr else _lookup_path(env, expr)
        resolved_str = str(resolved or "").strip()
        if resolved_str:
            return role or fallback_role or "tenant_admin", resolved_str
        return fallback_role or "tenant_admin", None
    return role or fallback_role or "tenant_admin", None


def _select_matched_rule(
    rules: List[Dict[str, Any]],
    env: Dict[str, Any],
    trace_id: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], int]:
    """First-match-wins evaluation in declared priority order."""
    ordered = sorted(
        enumerate(rules),
        key=lambda pair: (
            int(pair[1].get("priority")) if str(pair[1].get("priority", "")).isdigit() else pair[0] + 1,
            pair[0],
        ),
    )
    for idx, rule in ordered:
        cond = str(rule.get("condition") or "").strip()
        if evaluate_rule_condition(cond, env, trace_id=trace_id):
            return rule, idx + 1
    return None, 0


class ApprovalGateNode(BaseNode):
    """First-order HITL Approval Gate node with tiered first-match-wins rules."""

    name = "approval_gate"

    async def init(self) -> None:
        return None

    async def validate_input(self, node_input: NodeInput) -> Optional[str]:
        return None

    async def execute(self, node_input: NodeInput) -> NodeOutput:
        cfg = node_input.config or {}
        context = node_input.context if isinstance(node_input.context, dict) else {}

        # Parse incoming payload safely
        raw_data = node_input.data
        payload: Dict[str, Any] = {}
        if isinstance(raw_data, dict):
            payload = dict(raw_data)
        elif isinstance(raw_data, str) and raw_data.strip():
            try:
                parsed = json.loads(raw_data)
                if isinstance(parsed, dict):
                    payload = parsed
                else:
                    payload = {"value": parsed}
            except Exception:
                payload = {"value": raw_data}

        env = _build_env(payload, context)
        title = str(cfg.get("title") or "Approval Required").strip() or "Approval Required"
        summary_tpl = str(cfg.get("summary_template") or "").strip()
        summary = render_template(summary_tpl, env) if summary_tpl else title
        if not summary:
            summary = title

        default_role = str(cfg.get("default_approver_role") or "tenant_admin").strip() or "tenant_admin"
        default_sla = _clamp_sla(cfg.get("default_sla_seconds"), DEFAULT_SLA_SECONDS)
        on_expire_raw = str(cfg.get("on_expire_action") or "expired").strip().lower()
        on_expire_action = "ESCALATED" if on_expire_raw == "escalated" else "EXPIRED"
        default_escalation_role = str(cfg.get("escalation_role") or "tenant_admin").strip() or "tenant_admin"
        hold_timeout_raw = cfg.get("hold_timeout_seconds")
        hold_timeout_seconds: Optional[int] = None
        if hold_timeout_raw not in (None, "", 0, "0"):
            hold_timeout_seconds = _clamp_sla(hold_timeout_raw, 3600)

        allow_hold = bool(cfg.get("allow_hold", True))
        allow_escalate = bool(cfg.get("allow_escalate", True))

        context_fields = _parse_field_list(cfg.get("context_fields"))
        if context_fields:
            context_snapshot = {k: env.get(k) for k in context_fields if k in env}
        else:
            context_snapshot = dict(payload)

        rules = _parse_rules(cfg.get("approval_rules"))
        matched_rule, rule_pos = _select_matched_rule(rules, env, trace_id=node_input.trace_id)

        if matched_rule is not None:
            rule_label = str(matched_rule.get("label") or f"Rule {rule_pos}").strip()
            rule_cond = str(matched_rule.get("condition") or "default").strip() or "default"
            matched_summary = f"{rule_label} ({rule_cond})"
            action = str(matched_rule.get("action") or "require_approval").strip().lower()

            # Explicit auto-approve rule ONLY (never implicit)
            if action == "auto_approve":
                logger.info(
                    "approval_gate_decision",
                    trace_id=node_input.trace_id,
                    decision="AUTO_APPROVED",
                    matched_rule=matched_summary,
                    received_values=context_snapshot,
                )
                now_iso = datetime.now(timezone.utc).isoformat()
                out = {
                    "decision": "AUTO_APPROVED",
                    "approved_by": None,
                    "approved_by_name": "System Rule",
                    "comment": f"Auto-approved by explicit rule: {matched_summary}",
                    "matched_rule": matched_summary,
                    "pending_action_id": None,
                    "decided_at": now_iso,
                    "modified_payload": payload,
                }
                return NodeOutput(
                    trace_id=node_input.trace_id,
                    data=json.dumps(out),
                    metadata={
                        "paused_hitl": False,
                        "approval_outcome": "auto_approved",
                        "condition_result": "auto_approved",
                        "matched_rule_summary": matched_summary,
                    },
                )

            assigned_role, assigned_user_id = _resolve_approver(matched_rule, env, default_role)
            sla_seconds = _clamp_sla(matched_rule.get("sla_seconds"), default_sla)
            escalation_role = str(matched_rule.get("escalation_role") or default_escalation_role).strip() or "tenant_admin"
            logger.info(
                "approval_gate_decision",
                trace_id=node_input.trace_id,
                decision="PENDING_APPROVAL",
                matched_rule=matched_summary,
                assigned_approver_role=assigned_role,
                assigned_approver_user_id=assigned_user_id,
                sla_seconds=sla_seconds,
                received_values=context_snapshot,
            )
        else:
            # Fail safe: no rule matched -> require approval by default approver (NEVER auto-approve)
            matched_summary = f"Default fallback -> {default_role}"
            assigned_role, assigned_user_id = _resolve_approver(cfg, env, default_role, prefix="default_")
            sla_seconds = default_sla
            escalation_role = default_escalation_role
            logger.info(
                "approval_gate_decision",
                trace_id=node_input.trace_id,
                decision="PENDING_APPROVAL",
                matched_rule=matched_summary,
                reason="no_rule_matched_fallback",
                assigned_approver_role=assigned_role,
                assigned_approver_user_id=assigned_user_id,
                sla_seconds=sla_seconds,
                received_values=context_snapshot,
            )

        # Signal WorkflowExecutor to persist PendingActionDB + resume_snapshot and pause safely
        return NodeOutput(
            trace_id=node_input.trace_id,
            data=json.dumps(payload),
            metadata={
                "paused_hitl": True,
                "approval_outcome": "pending",
                "pause_reason": f"Awaiting Approval ({title})",
                "title": title,
                "summary": summary,
                "assigned_approver_role": assigned_role,
                "assigned_approver_user_id": assigned_user_id,
                "escalation_role": escalation_role,
                "sla_seconds": sla_seconds,
                "on_expire_action": on_expire_action,
                "hold_timeout_seconds": hold_timeout_seconds,
                "allow_hold": allow_hold,
                "allow_escalate": allow_escalate,
                "matched_rule_summary": matched_summary,
                "context_snapshot": context_snapshot,
                "proposed_payload": payload,
            },
        )
