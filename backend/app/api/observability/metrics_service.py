"""
Aggregated Metrics / KPI query service (EPIC-DASHBOARD-001 / DASH-P1-02 / #44).

Reads strictly from structured, indexed MySQL telemetry tables
(`execution_telemetry` and `tool_invocation_telemetry`) using explicit column
projection (zero `SELECT *`). Uses Redis only for optional short-TTL response
caching (`30s ± 10%` jitter) with transparent fallback to MySQL if Redis is
unreachable. Enforces per-caller read rate limiting and emits audit logs on
`system_admin` cross-tenant drill-downs.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.observability.metrics_schemas import (
    ActivityDimension,
    ErrorBreakdownItem,
    ExecutionBucket,
    FilterOptions,
    FleetPanel,
    KpiSummary,
    LatencyPercentile,
    MetricsKpiResponse,
    ProviderHealthItem,
    StackedActivityBucket,
    StackedActivitySeries,
    TenantFleetItem,
    TimeRangePreset,
    ToolLatencyBucket,
    ToolLatencySeries,
)
from app.models.db_models import ExecutionTelemetryDB, ToolInvocationTelemetryDB

logger = structlog.get_logger("enterprise_llm_gateway.metrics_kpi")

# Range preset -> (total window minutes, bucket granularity minutes)
RANGE_CONFIG: Dict[TimeRangePreset, Tuple[int, int]] = {
    "30m": (30, 1),
    "1h": (60, 1),
    "6h": (360, 15),
    "12h": (720, 30),
    "18h": (1080, 30),
    "24h": (1440, 60),
}

CACHE_TTL_SECONDS = 30
MAX_STACKED_SERIES = 8
DEFAULT_LATENCY_SERIES = 5
RATE_LIMIT_MAX_REQUESTS = 30
RATE_LIMIT_WINDOW_SECONDS = 60

# In-process sliding-window fallback limiter (bounded per user key)
_rate_buckets: Dict[str, List[float]] = {}


def check_rate_limit(caller_key: str, *, now: Optional[float] = None, max_requests: int = RATE_LIMIT_MAX_REQUESTS) -> Optional[int]:
    """
    Sliding-window read rate limiter for dashboard polling.
    Returns `retry_after_seconds` when exceeded, or `None` when allowed.
    """
    ts = time.monotonic() if now is None else now
    cutoff = ts - RATE_LIMIT_WINDOW_SECONDS
    hits = [t for t in _rate_buckets.get(caller_key, []) if t > cutoff]
    if len(hits) >= max_requests:
        _rate_buckets[caller_key] = hits
        retry_after = max(1, math.ceil(RATE_LIMIT_WINDOW_SECONDS - (ts - hits[0])))
        return retry_after
    hits.append(ts)
    _rate_buckets[caller_key] = hits
    # Bound dictionary growth opportunistically
    if len(_rate_buckets) > 2048:
        stale = [k for k, v in _rate_buckets.items() if not v or v[-1] <= cutoff]
        for k in stale:
            _rate_buckets.pop(k, None)
    return None


def reset_rate_limiter() -> None:
    """Clear rate limiter state (used by tests)."""
    _rate_buckets.clear()


def _percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile (0..100) for small/medium per-bucket lists."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 2)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return round(float(ordered[lo]), 2)
    weight = rank - lo
    return round(float(ordered[lo] + (ordered[hi] - ordered[lo]) * weight), 2)


def _floor_bucket(dt: datetime, bucket_minutes: int) -> datetime:
    minute = (dt.minute // bucket_minutes) * bucket_minutes
    return dt.replace(minute=minute, second=0, microsecond=0)


def _build_buckets(window_start: datetime, window_end: datetime, bucket_minutes: int) -> List[datetime]:
    cursor = _floor_bucket(window_start, bucket_minutes)
    end_floor = _floor_bucket(window_end, bucket_minutes)
    buckets: List[datetime] = []
    step = timedelta(minutes=bucket_minutes)
    while cursor <= end_floor:
        buckets.append(cursor)
        cursor += step
    return buckets


def _iso_utc(dt: datetime) -> str:
    return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")


def _status_group(status: Optional[str]) -> str:
    s = (status or "").lower()
    if s in ("running", "in_progress"):
        return "running"
    if s in ("failed", "error", "timeout"):
        return "failed"
    if s in ("stopped", "cancelled", "canceled"):
        return "stopped"
    return "completed"


def _make_cache_key(tenant_scope: str, params: Dict[str, Any]) -> str:
    digest = hashlib.sha256(json.dumps(params, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]
    return f"gateway:metrics_kpi:v1:{tenant_scope}:{digest}"


async def _get_cached_response(redis_client: Any, cache_key: str) -> Optional[MetricsKpiResponse]:
    if redis_client is None:
        return None
    try:
        raw = await redis_client.get(cache_key)
        if not raw:
            return None
        return MetricsKpiResponse.model_validate_json(raw)
    except Exception as exc:
        logger.debug("metrics_kpi_cache_read_failed", error=str(exc))
        return None


async def _set_cached_response(redis_client: Any, cache_key: str, response: MetricsKpiResponse) -> None:
    if redis_client is None:
        return
    try:
        jitter = random.uniform(0.9, 1.1)
        ttl = max(5, int(CACHE_TTL_SECONDS * jitter))
        await redis_client.set(cache_key, response.model_dump_json(), ex=ttl)
    except Exception as exc:
        logger.debug("metrics_kpi_cache_write_failed", error=str(exc))


async def query_metrics_kpi(
    db: AsyncSession,
    *,
    range_preset: TimeRangePreset,
    target_customer_id: Optional[str],
    include_fleet: bool,
    workflow_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    tools: Optional[List[str]] = None,
    status: Optional[str] = None,
    environment: Optional[str] = None,
    dimension: ActivityDimension = "tool",
    latency_percentile: LatencyPercentile = "p95",
    redis_client: Any = None,
    now_utc: Optional[datetime] = None,
) -> MetricsKpiResponse:
    """Compute role-scoped Metrics / KPI response from MySQL telemetry tables."""
    tenant_scope = target_customer_id or "all"
    cache_params = {
        "range": range_preset,
        "wf": workflow_id,
        "agent": agent_id,
        "tools": sorted(tools) if tools else None,
        "status": status,
        "env": environment,
        "dim": dimension,
        "pct": latency_percentile,
        "fleet": include_fleet,
    }
    cache_key = _make_cache_key(tenant_scope, cache_params)
    cached = await _get_cached_response(redis_client, cache_key)
    if cached is not None:
        return cached

    window_minutes, bucket_minutes = RANGE_CONFIG[range_preset]
    window_end = (now_utc or datetime.utcnow()).replace(tzinfo=None)
    window_start = window_end - timedelta(minutes=window_minutes)
    bucket_dts = _build_buckets(window_start, window_end, bucket_minutes)

    # ---- Explicit column projection for execution_telemetry (zero SELECT *) ----
    exec_stmt = select(
        ExecutionTelemetryDB.customer_id,
        ExecutionTelemetryDB.workflow_id,
        ExecutionTelemetryDB.agent_id,
        ExecutionTelemetryDB.status,
        ExecutionTelemetryDB.error_code,
        ExecutionTelemetryDB.latency_ms,
        ExecutionTelemetryDB.prompt_tokens,
        ExecutionTelemetryDB.completion_tokens,
        ExecutionTelemetryDB.total_tokens,
        ExecutionTelemetryDB.estimated_cost_usd,
        ExecutionTelemetryDB.provider_name,
        ExecutionTelemetryDB.guardrail_triggered,
        ExecutionTelemetryDB.hitl_pending,
        ExecutionTelemetryDB.started_at,
    ).where(ExecutionTelemetryDB.started_at >= window_start)

    if target_customer_id is not None:
        exec_stmt = exec_stmt.where(ExecutionTelemetryDB.customer_id == target_customer_id)
    if workflow_id:
        exec_stmt = exec_stmt.where(ExecutionTelemetryDB.workflow_id == workflow_id)
    if agent_id:
        exec_stmt = exec_stmt.where(ExecutionTelemetryDB.agent_id == agent_id)
    if status:
        exec_stmt = exec_stmt.where(ExecutionTelemetryDB.status == status.lower())
    if environment:
        exec_stmt = exec_stmt.where(ExecutionTelemetryDB.environment == environment.lower())

    exec_rows = (await db.execute(exec_stmt)).mappings().all()

    # ---- Explicit column projection for tool_invocation_telemetry ----
    tool_stmt = select(
        ToolInvocationTelemetryDB.workflow_id,
        ToolInvocationTelemetryDB.agent_id,
        ToolInvocationTelemetryDB.tool_name,
        ToolInvocationTelemetryDB.status,
        ToolInvocationTelemetryDB.error_code,
        ToolInvocationTelemetryDB.latency_ms,
        ToolInvocationTelemetryDB.started_at,
    ).where(ToolInvocationTelemetryDB.started_at >= window_start)

    if target_customer_id is not None:
        tool_stmt = tool_stmt.where(ToolInvocationTelemetryDB.customer_id == target_customer_id)
    if workflow_id:
        tool_stmt = tool_stmt.where(ToolInvocationTelemetryDB.workflow_id == workflow_id)
    if agent_id:
        tool_stmt = tool_stmt.where(ToolInvocationTelemetryDB.agent_id == agent_id)
    if status:
        tool_stmt = tool_stmt.where(ToolInvocationTelemetryDB.status == status.lower())
    if environment:
        tool_stmt = tool_stmt.where(ToolInvocationTelemetryDB.environment == environment.lower())

    tool_rows = (await db.execute(tool_stmt)).mappings().all()

    # ---- Aggregate KPI + Execution Buckets ----
    total_executions = len(exec_rows)
    failed_total = 0
    active_running = 0
    prompt_tokens_total = 0
    completion_tokens_total = 0
    total_tokens_sum = 0
    cost_total = 0.0
    pending_hitl = 0
    guardrail_total = 0
    all_latencies: List[float] = []
    error_counts: Dict[str, int] = defaultdict(int)
    workflow_opts: set[str] = set()
    agent_opts: set[str] = set()
    tool_opts: set[str] = set()

    exec_by_bucket: Dict[datetime, Dict[str, Any]] = {
        b: {
            "total": 0,
            "completed": 0,
            "running": 0,
            "failed": 0,
            "stopped": 0,
            "latencies": [],
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost": 0.0,
            "guardrails": 0,
        }
        for b in bucket_dts
    }

    tenant_stats: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"count": 0, "failed": 0, "cost": 0.0})
    provider_stats: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"count": 0, "failed": 0, "latencies": []})

    for row in exec_rows:
        grp = _status_group(row["status"])
        latency = float(row["latency_ms"] or 0.0)
        p_tok = int(row["prompt_tokens"] or 0)
        c_tok = int(row["completion_tokens"] or 0)
        t_tok = int(row["total_tokens"] or 0)
        cost = float(row["estimated_cost_usd"] or 0.0)
        gr = bool(row["guardrail_triggered"])

        all_latencies.append(latency)
        prompt_tokens_total += p_tok
        completion_tokens_total += c_tok
        total_tokens_sum += max(t_tok, p_tok + c_tok)
        cost_total += cost
        if grp == "failed":
            failed_total += 1
            code = row["error_code"] or "unknown"
            error_counts[code] += 1
        elif grp == "running":
            active_running += 1
        if row["hitl_pending"]:
            pending_hitl += 1
        if gr:
            guardrail_total += 1

        if row["workflow_id"]:
            workflow_opts.add(str(row["workflow_id"]))
        if row["agent_id"]:
            agent_opts.add(str(row["agent_id"]))

        b_key = _floor_bucket(row["started_at"], bucket_minutes)
        if b_key in exec_by_bucket:
            slot = exec_by_bucket[b_key]
            slot["total"] += 1
            slot[grp] += 1
            slot["latencies"].append(latency)
            slot["prompt_tokens"] += p_tok
            slot["completion_tokens"] += c_tok
            slot["cost"] += cost
            if gr:
                slot["guardrails"] += 1

        if include_fleet:
            cust = str(row["customer_id"] or "unassigned")
            tenant_stats[cust]["count"] += 1
            if grp == "failed":
                tenant_stats[cust]["failed"] += 1
            tenant_stats[cust]["cost"] += cost

            prov = str(row["provider_name"] or "unknown")
            provider_stats[prov]["count"] += 1
            if grp == "failed":
                provider_stats[prov]["failed"] += 1
            provider_stats[prov]["latencies"].append(latency)

    terminal_count = total_executions - active_running
    error_rate_pct = round((failed_total / terminal_count) * 100.0, 2) if terminal_count > 0 else 0.0

    kpi = KpiSummary(
        total_executions=total_executions,
        error_rate_pct=error_rate_pct,
        p95_latency_ms=_percentile(all_latencies, 95),
        active_running=active_running,
        prompt_tokens=prompt_tokens_total,
        completion_tokens=completion_tokens_total,
        total_tokens=total_tokens_sum,
        estimated_cost_usd=round(cost_total, 6),
        pending_hitl_approvals=pending_hitl,
        guardrail_triggers=guardrail_total,
    )

    executions_timeseries = []
    for b_dt in bucket_dts:
        slot = exec_by_bucket[b_dt]
        b_term = slot["total"] - slot["running"]
        b_err = round((slot["failed"] / b_term) * 100.0, 2) if b_term > 0 else 0.0
        executions_timeseries.append(
            ExecutionBucket(
                bucket_start=_iso_utc(b_dt),
                total=slot["total"],
                completed=slot["completed"],
                running=slot["running"],
                failed=slot["failed"],
                stopped=slot["stopped"],
                error_rate_pct=b_err,
                p50_latency_ms=_percentile(slot["latencies"], 50),
                p95_latency_ms=_percentile(slot["latencies"], 95),
                p99_latency_ms=_percentile(slot["latencies"], 99),
                prompt_tokens=slot["prompt_tokens"],
                completion_tokens=slot["completion_tokens"],
                estimated_cost_usd=round(slot["cost"], 6),
                guardrail_triggers=slot["guardrails"],
            )
        )

    # ---- Aggregate Stacked Tool/Agent Activity & Multi-Line Latency ----
    selected_tool_set = set(tools) if tools else None
    dim_counts: Dict[str, int] = defaultdict(int)
    dim_latencies: Dict[str, List[float]] = defaultdict(list)
    stacked_raw: Dict[datetime, Dict[str, int]] = {b: defaultdict(int) for b in bucket_dts}
    latency_raw: Dict[datetime, Dict[str, List[float]]] = {b: defaultdict(list) for b in bucket_dts}

    for row in tool_rows:
        t_name = str(row["tool_name"] or "unknown")
        a_name = str(row["agent_id"] or "unassigned")
        tool_opts.add(t_name)
        if row["agent_id"]:
            agent_opts.add(a_name)
        if row["workflow_id"]:
            workflow_opts.add(str(row["workflow_id"]))

        if selected_tool_set is not None and t_name not in selected_tool_set:
            continue

        if _status_group(row["status"]) == "failed":
            error_counts[row["error_code"] or "tool_error"] += 1

        dim_key = t_name if dimension == "tool" else a_name
        dim_counts[dim_key] += 1
        lat = float(row["latency_ms"] or 0.0)
        dim_latencies[dim_key].append(lat)

        b_key = _floor_bucket(row["started_at"], bucket_minutes)
        if b_key in stacked_raw:
            stacked_raw[b_key][dim_key] += 1
            latency_raw[b_key][dim_key].append(lat)

    # Top-8 + "Other" capping for stacked bar chart
    ranked_by_count = [k for k, _ in sorted(dim_counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    top_stacked = ranked_by_count[:MAX_STACKED_SERIES]
    has_other = len(ranked_by_count) > MAX_STACKED_SERIES
    series_keys = list(top_stacked) + (["Other"] if has_other else [])
    top_stacked_set = set(top_stacked)

    stacked_buckets: List[StackedActivityBucket] = []
    for b_dt in bucket_dts:
        counts_map = {k: 0 for k in series_keys}
        for k, v in stacked_raw[b_dt].items():
            if k in top_stacked_set:
                counts_map[k] += v
            elif has_other:
                counts_map["Other"] += v
        stacked_buckets.append(StackedActivityBucket(bucket_start=_iso_utc(b_dt), counts=counts_map))

    # Top-5 slowest by default for multi-line latency chart (or explicit filter)
    pct_val = 50.0 if latency_percentile == "p50" else 95.0
    available_series = sorted(dim_latencies.keys())
    if selected_tool_set is not None and dimension == "tool":
        active_series = [s for s in available_series if s in selected_tool_set][:MAX_STACKED_SERIES]
    else:
        ranked_by_latency = sorted(
            dim_latencies.items(),
            key=lambda kv: (-_percentile(kv[1], pct_val), kv[0]),
        )
        active_series = [k for k, _ in ranked_by_latency[:DEFAULT_LATENCY_SERIES]]

    latency_buckets: List[ToolLatencyBucket] = []
    for b_dt in bucket_dts:
        values_map: Dict[str, Optional[float]] = {}
        for s_key in active_series:
            lats = latency_raw[b_dt].get(s_key)
            values_map[s_key] = _percentile(lats, pct_val) if lats else None
        latency_buckets.append(ToolLatencyBucket(bucket_start=_iso_utc(b_dt), values=values_map))

    # Error breakdown sorted desc
    error_breakdown = [
        ErrorBreakdownItem(error_code=code, count=cnt)
        for code, cnt in sorted(error_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    # Fleet panel (system_admin only)
    fleet: Optional[FleetPanel] = None
    if include_fleet:
        top_tenants = [
            TenantFleetItem(
                customer_id=cust,
                executions=s["count"],
                error_rate_pct=round((s["failed"] / s["count"]) * 100.0, 2) if s["count"] > 0 else 0.0,
                estimated_cost_usd=round(s["cost"], 6),
            )
            for cust, s in sorted(tenant_stats.items(), key=lambda kv: (-kv[1]["count"], kv[0]))[:10]
        ]
        provider_health = [
            ProviderHealthItem(
                provider_name=prov,
                executions=s["count"],
                error_rate_pct=round((s["failed"] / s["count"]) * 100.0, 2) if s["count"] > 0 else 0.0,
                p95_latency_ms=_percentile(s["latencies"], 95),
            )
            for prov, s in sorted(provider_stats.items(), key=lambda kv: (-kv[1]["count"], kv[0]))
        ]
        fleet = FleetPanel(top_tenants=top_tenants, provider_health=provider_health)

    response = MetricsKpiResponse(
        range_preset=range_preset,
        bucket_minutes=bucket_minutes,
        window_start=_iso_utc(window_start),
        window_end=_iso_utc(window_end),
        tenant_scope=tenant_scope,
        kpi=kpi,
        executions_timeseries=executions_timeseries,
        tool_activity_stacked=StackedActivitySeries(
            dimension=dimension,
            series_keys=series_keys,
            buckets=stacked_buckets,
        ),
        tool_latency_timeseries=ToolLatencySeries(
            dimension=dimension,
            percentile=latency_percentile,
            active_series=active_series,
            available_series=available_series,
            buckets=latency_buckets,
        ),
        error_breakdown=error_breakdown,
        fleet=fleet,
        filter_options=FilterOptions(
            workflows=sorted(workflow_opts),
            agents=sorted(agent_opts),
            tools=sorted(tool_opts),
        ),
    )
    await _set_cached_response(redis_client, cache_key, response)
    return response
