"""
Reusable Deterministic Stream Filter, Dedup & Anomaly Gate (`stream_gate`).

Shared across:
- #57 ITSM Stream-to-Incident AIOps (drop INFO logs, collapse alert storms)
- #59 Social Sentiment Tracker (drop spam/bots, collapse reposts)
- #62 Personal Finance (drop promo noise, flag duplicate charges)
- #64 Inventory Management (suppress duplicate PO triggers)

Security & reliability invariants:
- Mandatory tenant scoping: Redis/local keys prefixed `stream_gate:{customer_id}:{workflow_id}:{fingerprint}`.
- Redis primary store with automatic bounded in-memory LRU/TTL fallback (`degraded_state=true`).
- Hard `max_incidents_per_batch` cap protects downstream LLM token budgets.
- Safe rule evaluation (zero `eval()`).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

import structlog

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import BaseNode

logger = structlog.get_logger(__name__)

_SEVERITY_RANK = {
    "debug": 0,
    "info": 1,
    "low": 1,
    "warn": 2,
    "warning": 2,
    "medium": 2,
    "sev3": 2,
    "error": 3,
    "high": 3,
    "sev2": 3,
    "critical": 4,
    "fatal": 4,
    "sev1": 4,
}


def _parse_csv(raw: Any) -> List[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if not raw:
        return []
    return [p.strip() for p in str(raw).split(",") if p.strip()]


def _parse_rules(raw: Any) -> List[Dict[str, Any]]:
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict)]
    if isinstance(raw, str) and raw.strip():
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            raise ValueError("Rules JSON must be a list of rule objects.")
        return [r for r in parsed if isinstance(r, dict)]
    return []


def _lookup(obj: Dict[str, Any], field: str) -> Any:
    cur: Any = obj
    for part in field.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _eval_rule(event: Dict[str, Any], rule: Dict[str, Any]) -> bool:
    field = str(rule.get("field") or "").strip()
    op = str(rule.get("op") or "eq").strip().lower()
    expected = rule.get("value")
    if not field:
        return False

    actual = _lookup(event, field)
    actual_str = "" if actual is None else str(actual)

    if op == "eq":
        return actual_str.lower() == str(expected).lower() if isinstance(expected, str) else actual == expected
    if op == "neq":
        return not (actual_str.lower() == str(expected).lower() if isinstance(expected, str) else actual == expected)
    if op == "in":
        items = expected if isinstance(expected, list) else [expected]
        norm_items = {str(x).lower() for x in items}
        return actual_str.lower() in norm_items
    if op == "not_in":
        items = expected if isinstance(expected, list) else [expected]
        norm_items = {str(x).lower() for x in items}
        return actual_str.lower() not in norm_items
    if op == "contains":
        return str(expected).lower() in actual_str.lower()
    if op == "regex":
        pattern = str(expected)
        if len(pattern) > 200:
            raise ValueError("Regex rule pattern exceeds maximum allowed length (200 chars).")
        return bool(re.search(pattern, actual_str, re.IGNORECASE))
    if op in ("gte", "lte"):
        try:
            a_num = float(actual)  # type: ignore[arg-type]
            e_num = float(expected)  # type: ignore[arg-type]
            return a_num >= e_num if op == "gte" else a_num <= e_num
        except (TypeError, ValueError):
            return False
    return False


def _compute_fingerprint(event: Dict[str, Any], group_by_fields: List[str]) -> str:
    parts = [f"{f}={str(_lookup(event, f) or '').strip().lower()}" for f in group_by_fields]
    raw = "|".join(parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _event_severity(event: Dict[str, Any], priority_field: str = "") -> str:
    if priority_field:
        val = _lookup(event, priority_field)
        if val not in (None, ""):
            return str(val).strip().lower()
    for key in ("severity", "level", "priority"):
        val = event.get(key)
        if val not in (None, ""):
            return str(val).strip().lower()
    return "info"


class _BoundedLocalTTLStore:
    """Thread-safe-enough single-process fallback when Redis is unavailable."""

    def __init__(self, max_entries: int = 5000) -> None:
        self._max_entries = max_entries
        self._data: OrderedDict[str, float] = OrderedDict()

    def try_acquire_cooldown(self, key: str, ttl_seconds: int) -> bool:
        """Return True if key was NOT active (and sets it now); False if suppressed."""
        now = time.monotonic()
        exp = self._data.get(key)
        if exp is not None and exp > now:
            self._data.move_to_end(key)
            return False
        self._data[key] = now + max(1, ttl_seconds)
        self._data.move_to_end(key)
        while len(self._data) > self._max_entries:
            self._data.popitem(last=False)
        return True

    def clear(self) -> None:
        self._data.clear()


# Shared process-local fallback store (keys always include customer_id + workflow_id).
_LOCAL_TTL_STORE = _BoundedLocalTTLStore()


async def _try_acquire_cooldown(
    redis_client: Any,
    key: str,
    ttl_seconds: int,
) -> Tuple[bool, bool]:
    """
    Attempt atomic cooldown acquisition.
    Returns `(acquired: bool, degraded_state: bool)`.
    """
    if ttl_seconds <= 0:
        return True, False
    if redis_client is not None:
        try:
            acquired = await redis_client.set(key, "1", ex=ttl_seconds, nx=True)
            return bool(acquired), False
        except Exception as exc:
            logger.warning("stream_gate_redis_fallback", key=key, error=str(exc))
            return _LOCAL_TTL_STORE.try_acquire_cooldown(key, ttl_seconds), True
    return _LOCAL_TTL_STORE.try_acquire_cooldown(key, ttl_seconds), True


class StreamGateNode(BaseNode):
    """Deterministic filter, sliding-window deduplicator, and anomaly threshold gate."""

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        try:
            data = json.loads(inp.data) if isinstance(inp.data, str) and inp.data.strip() else {}
        except json.JSONDecodeError:
            return NodeOutput(
                trace_id=inp.trace_id,
                data=json.dumps({}),
                response={},
                status="failure",
                error_code=400,
                error_message="Input data must be valid JSON containing 'events'.",
                violations=["invalid_json_input"],
            )
        if not isinstance(data, dict) or not isinstance(data.get("events"), list):
            return NodeOutput(
                trace_id=inp.trace_id,
                data=json.dumps({}),
                response={},
                status="failure",
                error_code=400,
                error_message="Input 'events' must be a list of event objects.",
                violations=["invalid_events_input"],
            )
        return None

    async def execute(self, inp: NodeInput) -> NodeOutput:
        config = inp.config or {}
        try:
            data = json.loads(inp.data) if isinstance(inp.data, str) and inp.data.strip() else (inp.data if isinstance(inp.data, dict) else {})
        except json.JSONDecodeError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        ctx = inp.context or {}
        meta = inp.metadata or {}

        def _fail(code: int, message: str, violation: str) -> NodeOutput:
            return NodeOutput(
                trace_id=inp.trace_id,
                data=json.dumps({}),
                response={},
                status="failure",
                error_code=code,
                error_message=message,
                violations=[violation],
            )

        customer_id = str(
            ctx.get("customer_id")
            or ctx.get("tenant_id")
            or meta.get("customer_id")
            or config.get("customer_id")
            or ""
        ).strip()
        if not customer_id:
            return _fail(400, "Missing tenant customer_id for stream_gate isolation.", "missing_tenant_id")

        workflow_id = str(
            ctx.get("workflow_id")
            or meta.get("workflow_id")
            or config.get("workflow_id")
            or "default"
        ).strip()

        raw_events = data.get("events")
        if not isinstance(raw_events, list):
            return _fail(400, "Input 'events' must be a list of event objects.", "invalid_events_input")

        try:
            drop_rules = _parse_rules(config.get("drop_rules_json", []))
            keep_rules = _parse_rules(config.get("keep_rules_json", []))
            bypass_rules = _parse_rules(config.get("bypass_rules_json", []))
        except ValueError as exc:
            return _fail(400, str(exc), "invalid_rules_json")

        group_by_fields = _parse_csv(config.get("group_by_fields", "service,error_code")) or ["service"]
        priority_field = str(config.get("priority_field") or "").strip()
        min_repeat_count = max(1, int(config.get("min_repeat_count", 3)))
        severity_bypass = {s.lower() for s in _parse_csv(config.get("severity_bypass_values", "critical,sev1,fatal"))}
        cooldown_ttl = max(0, int(config.get("cooldown_ttl_seconds", 300)))
        max_incidents = max(1, int(config.get("max_incidents_per_batch", 10)))
        max_samples = max(1, int(config.get("max_samples_per_incident", 3)))

        # Step 1: Deterministic noise filtering (drop rules, then optional keep rules)
        filtered_noise_count = 0
        kept: List[Dict[str, Any]] = []
        try:
            for ev in raw_events:
                if not isinstance(ev, dict):
                    filtered_noise_count += 1
                    continue
                if drop_rules and any(_eval_rule(ev, r) for r in drop_rules):
                    filtered_noise_count += 1
                    continue
                if keep_rules and not any(_eval_rule(ev, r) for r in keep_rules):
                    filtered_noise_count += 1
                    continue
                kept.append(ev)
        except ValueError as exc:
            return _fail(400, str(exc), "invalid_rules_json")

        # Step 2: Group & collapse duplicates by tenant-scoped fingerprint
        groups: Dict[str, Dict[str, Any]] = {}
        try:
            for ev in kept:
                fp = _compute_fingerprint(ev, group_by_fields)
                sev = _event_severity(ev, priority_field)
                ts = ev.get("timestamp") or ev.get("received_at") or ""
                rule_bypass = bool(bypass_rules and any(_eval_rule(ev, r) for r in bypass_rules))

                if fp not in groups:
                    group_keys = {f: _lookup(ev, f) for f in group_by_fields}
                    groups[fp] = {
                        "fingerprint": fp,
                        "group_keys": group_keys,
                        "count": 0,
                        "severity": sev,
                        "severity_rank": _SEVERITY_RANK.get(sev, 1),
                        "rule_bypass": False,
                        "first_seen": ts,
                        "last_seen": ts,
                        "sample_events": [],
                    }

                g = groups[fp]
                g["count"] += 1
                if rule_bypass:
                    g["rule_bypass"] = True
                if _SEVERITY_RANK.get(sev, 1) > g["severity_rank"]:
                    g["severity"] = sev
                    g["severity_rank"] = _SEVERITY_RANK.get(sev, 1)
                if ts:
                    if not g["first_seen"]:
                        g["first_seen"] = ts
                    g["last_seen"] = ts
                if len(g["sample_events"]) < max_samples:
                    g["sample_events"].append(ev)
        except ValueError as exc:
            return _fail(400, str(exc), "invalid_rules_json")

        # Step 3: Filter by repeat threshold / bypass, prioritize, then acquire cooldown ONLY for promoted groups
        # (acquiring cooldown before capping would silently suppress capped bursts in subsequent batches).
        redis_client = config.get("_redis_client")
        if redis_client is None and config.get("_ttl_store") is None:
            try:
                from app.core.config import get_redis_client
                redis_client = get_redis_client()
            except Exception:
                redis_client = None
        ttl_store_override = config.get("_ttl_store")
        degraded_state = False
        below_threshold_count = 0
        cooldown_suppressed_count = 0
        eligible: List[Dict[str, Any]] = []

        for g in groups.values():
            sev_match = g["severity"] in severity_bypass or g["rule_bypass"]
            if g["count"] < min_repeat_count and not sev_match:
                below_threshold_count += g["count"]
                continue
            eligible.append({
                "fingerprint": g["fingerprint"],
                "service": g["group_keys"].get("service", ""),
                "error_code": g["group_keys"].get("error_code", ""),
                "group_keys": g["group_keys"],
                "count": g["count"],
                "severity": g["severity"],
                "severity_rank": g["severity_rank"],
                "bypass_triggered": sev_match and g["count"] < min_repeat_count,
                "first_seen": g["first_seen"],
                "last_seen": g["last_seen"],
                "sample_events": g["sample_events"],
            })

        # Prioritize highest severity/priority, then highest repeat count.
        eligible.sort(key=lambda x: (x["severity_rank"], x["count"]), reverse=True)
        incidents: List[Dict[str, Any]] = []
        capped_count = 0

        for cand in eligible:
            if len(incidents) >= max_incidents:
                capped_count += 1
                continue
            scoped_key = f"stream_gate:{customer_id}:{workflow_id}:{cand['fingerprint']}"
            if ttl_store_override is not None:
                acquired = ttl_store_override.try_acquire_cooldown(scoped_key, cooldown_ttl)
                was_degraded = False
            else:
                acquired, was_degraded = await _try_acquire_cooldown(redis_client, scoped_key, cooldown_ttl)

            if was_degraded:
                degraded_state = True
            if not acquired:
                cooldown_suppressed_count += cand["count"]
                continue
            incidents.append(cand)

        input_count = len(raw_events)
        suppressed_count = filtered_noise_count + below_threshold_count + cooldown_suppressed_count + sum(
            max(0, inc["count"] - 1) for inc in incidents
        )
        dedup_ratio = round(1.0 - (len(incidents) / input_count), 4) if input_count > 0 else 0.0
        passed = len(incidents) > 0

        if passed:
            reason = f"Promoted {len(incidents)} incident(s) from {input_count} event(s) (dedup_ratio={dedup_ratio})."
        elif input_count == 0:
            reason = "Empty event batch."
        else:
            reason = (
                f"All {input_count} event(s) suppressed "
                f"(noise={filtered_noise_count}, below_threshold={below_threshold_count}, "
                f"cooldown={cooldown_suppressed_count})."
            )

        result = {
            "schema_version": "1.0",
            "passed": passed,
            "incidents": incidents,
            "groups": incidents,
            "incident_count": len(incidents),
            "input_event_count": input_count,
            "filtered_noise_count": filtered_noise_count,
            "below_threshold_count": below_threshold_count,
            "cooldown_suppressed_count": cooldown_suppressed_count,
            "capped_incident_count": capped_count,
            "suppressed_count": suppressed_count,
            "dedup_ratio": dedup_ratio,
            "degraded_state": degraded_state,
            "reason": reason,
        }
        return NodeOutput(
            trace_id=inp.trace_id,
            status="success",
            data=json.dumps(result),
            response=result,
        )
