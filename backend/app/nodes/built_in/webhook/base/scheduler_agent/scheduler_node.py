import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Set
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.types.common import NodeInput, NodeOutput
from app.nodes.base import TriggerNode
from app.nodes.properties import safe_float

VALID_SCHEDULE_MODES = {"cron", "interval", "once"}
VALID_INTERVAL_UNITS = {"seconds": 1, "minutes": 60, "hours": 3600, "days": 86400}
VALID_TARGET_TYPES = {"workflow", "agent"}
VALID_OVERLAP_POLICIES = {"skip", "allow"}
VALID_MISFIRE_POLICIES = {"skip", "run_once"}


def _get_timezone(tz_name: Optional[str]) -> ZoneInfo:
    name = (tz_name or "UTC").strip() or "UTC"
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Invalid IANA timezone: {name!r}") from exc


def _parse_iso_utc(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_cron_field(field: str, min_val: int, max_val: int) -> Set[int]:
    """Parse one standard cron field supporting '*', '*/step', 'a', 'a-b', 'a-b/step', and commas."""
    text = field.strip()
    if not text:
        raise ValueError("Cron field cannot be empty.")

    values: Set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Invalid cron segment in {field!r}.")
        step = 1
        if "/" in part:
            base, step_str = part.split("/", 1)
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"Cron step must be positive in {field!r}.")
        else:
            base = part

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            lo_s, hi_s = base.split("-", 1)
            start, end = int(lo_s), int(hi_s)
        else:
            num = int(base)
            start, end = num, num

        if start < min_val or end > max_val or start > end:
            raise ValueError(f"Cron value {part!r} out of range [{min_val}, {max_val}].")
        values.update(range(start, end + 1, step))

    if not values:
        raise ValueError(f"Cron field {field!r} resolved to no values.")
    return values


def _parse_cron_expression(expr: str) -> tuple[Set[int], Set[int], Set[int], Set[int], Set[int]]:
    parts = (expr or "").split()
    if len(parts) != 5:
        raise ValueError(f"Cron expression must have 5 fields (min hour dom mon dow), got {expr!r}.")
    minutes = parse_cron_field(parts[0], 0, 59)
    hours = parse_cron_field(parts[1], 0, 23)
    days = parse_cron_field(parts[2], 1, 31)
    months = parse_cron_field(parts[3], 1, 12)
    # Standard cron weekday: 0=Sun..6=Sat (7 also treated as Sunday).
    raw_dow = parse_cron_field(parts[4].replace("7", "0"), 0, 6)
    return minutes, hours, days, months, raw_dow


def _to_cron_weekday(dt: datetime) -> int:
    # Python weekday(): Mon=0..Sun=6 -> cron: Sun=0, Mon=1..Sat=6
    return (dt.weekday() + 1) % 7


def _next_cron_run_utc(cron_expr: str, tz_name: str, now_utc: datetime) -> datetime:
    minutes, hours, days, months, dows = _parse_cron_expression(cron_expr)
    tz = _get_timezone(tz_name)
    candidate = now_utc.astimezone(tz).replace(second=0, microsecond=0) + timedelta(minutes=1)
    # Search up to 366 days ahead to guard against impossible dates like Feb 31.
    max_checks = 366 * 24 * 60
    for _ in range(max_checks):
        if (
            candidate.month in months
            and candidate.day in days
            and _to_cron_weekday(candidate) in dows
            and candidate.hour in hours
            and candidate.minute in minutes
        ):
            return candidate.astimezone(timezone.utc)
        candidate += timedelta(minutes=1)
    raise ValueError(f"No matching run time found within 1 year for cron {cron_expr!r}.")


def compute_next_run_at(config: Dict[str, Any], now_utc: Optional[datetime] = None) -> Optional[datetime]:
    """Compute the next UTC fire time for cron, interval, or once schedules."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    mode = str(config.get("schedule_mode") or "interval").strip().lower()
    if mode not in VALID_SCHEDULE_MODES:
        raise ValueError(f"Invalid schedule_mode: {mode!r}")

    if mode == "interval":
        # Backward compatibility with legacy `interval` / `unit` keys.
        raw_val = config.get("interval_value", config.get("interval", 60))
        interval_val = safe_float(raw_val, -1.0)
        if interval_val <= 0:
            raise ValueError(f"interval_value must be > 0, got {raw_val!r}")
        unit = str(config.get("interval_unit") or config.get("unit") or "minutes").strip().lower()
        mult = VALID_INTERVAL_UNITS.get(unit)
        if mult is None:
            raise ValueError(f"Invalid interval_unit: {unit!r}")
        return now + timedelta(seconds=interval_val * mult)

    if mode == "cron":
        cron_expr = str(config.get("cron_expression") or "").strip()
        if not cron_expr:
            raise ValueError("'cron_expression' is required when schedule_mode is 'cron'.")
        tz_name = str(config.get("timezone") or "UTC")
        return _next_cron_run_utc(cron_expr, tz_name, now)

    # once
    run_at_raw = str(config.get("run_at_iso") or "").strip()
    if not run_at_raw:
        raise ValueError("'run_at_iso' is required when schedule_mode is 'once'.")
    run_at = _parse_iso_utc(run_at_raw)
    if run_at > now:
        return run_at
    misfire = str(config.get("misfire_policy") or "skip").strip().lower()
    if misfire == "run_once":
        return now
    return None


def resolve_payload_template(config: Dict[str, Any]) -> Dict[str, Any]:
    """Parse configured payload_template (dict or JSON string) safely."""
    raw = config.get("payload_template")
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("'payload_template' must decode to a JSON object.")
        return parsed
    raise ValueError("'payload_template' must be a JSON object or string.")


def build_trigger_envelope(
    config: Dict[str, Any],
    schedule_id: str,
    fired_at: Optional[datetime] = None,
    payload_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    ts = (fired_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    payload = payload_override if payload_override is not None else resolve_payload_template(config)
    return {
        "trigger_type": "schedule",
        "schedule_id": schedule_id,
        "run_id": str(uuid.uuid4()),
        "fired_at": ts.isoformat(),
        "timezone": str(config.get("timezone") or "UTC"),
        "target_type": str(config.get("target_type") or "workflow"),
        "payload": payload,
    }


def validate_scheduler_config(config: Dict[str, Any]) -> Optional[str]:
    """Return error message if scheduler config is invalid, else None."""
    try:
        mode = str(config.get("schedule_mode") or "interval").strip().lower()
        if mode not in VALID_SCHEDULE_MODES:
            return f"Invalid schedule_mode: {mode!r}"
        _get_timezone(str(config.get("timezone") or "UTC"))

        target_type = str(config.get("target_type") or "workflow").strip().lower()
        if target_type not in VALID_TARGET_TYPES:
            return f"Invalid target_type: {target_type!r}"

        overlap = str(config.get("overlap_policy") or "skip").strip().lower()
        if overlap not in VALID_OVERLAP_POLICIES:
            return f"Invalid overlap_policy: {overlap!r}"

        misfire = str(config.get("misfire_policy") or "skip").strip().lower()
        if misfire not in VALID_MISFIRE_POLICIES:
            return f"Invalid misfire_policy: {misfire!r}"

        resolve_payload_template(config)

        if mode == "interval":
            raw_val = config.get("interval_value", config.get("interval", 60))
            if safe_float(raw_val, -1.0) <= 0:
                return f"interval_value must be > 0, got {raw_val!r}"
            unit = str(config.get("interval_unit") or config.get("unit") or "minutes").strip().lower()
            if unit not in VALID_INTERVAL_UNITS:
                return f"Invalid interval_unit: {unit!r}"
        elif mode == "cron":
            cron_expr = str(config.get("cron_expression") or "").strip()
            if not cron_expr:
                return "'cron_expression' is required when schedule_mode is 'cron'."
            _parse_cron_expression(cron_expr)
        elif mode == "once":
            run_at_raw = str(config.get("run_at_iso") or "").strip()
            if not run_at_raw:
                return "'run_at_iso' is required when schedule_mode is 'once'."
            _parse_iso_utc(run_at_raw)
        return None
    except Exception as exc:
        return str(exc)


class SchedulerAgent(TriggerNode):
    """Trigger node that fires a workflow or agent on a cron, interval, or one-time schedule."""

    async def init(self) -> None:
        await super().init()
        self._tasks: Dict[str, asyncio.Task] = {}
        self._in_flight: Set[str] = set()

    async def validate_input(self, inp: NodeInput) -> Optional[NodeOutput]:
        err = validate_scheduler_config(inp.config or {})
        if err:
            return NodeOutput(
                trace_id=inp.trace_id,
                data=inp.data,
                status="failure",
                error_message=err,
                error_code=400,
                violations=["invalid_scheduler_config"],
            )
        return None

    async def activate(self, agent_node_id: str, workflow_config: Dict[str, Any]) -> None:
        """Start background scheduler task for this trigger instance when enabled."""
        await super().activate(agent_node_id, workflow_config)

        nodes = workflow_config.get("nodes_structure", [])
        node_data = next((n for n in nodes if n.get("id") == agent_node_id), {})
        overrides = (
            node_data.get("data", {}).get("user_properties")
            or node_data.get("data", {}).get("properties")
            or node_data.get("config")
            or {}
        )
        base_props = self.properties if isinstance(self.properties, dict) else {}
        config = {**base_props, **(overrides if isinstance(overrides, dict) else {})}

        if not hasattr(self, "_tasks"):
            self._tasks = {}
        if not hasattr(self, "_in_flight"):
            self._in_flight = set()

        if agent_node_id in self._tasks:
            self._tasks.pop(agent_node_id).cancel()

        if config.get("enabled", True) is False:
            self.logger.info("scheduler_instance_disabled", agent_node_id=agent_node_id)
            return

        err = validate_scheduler_config(config)
        if err:
            self.logger.error("scheduler_invalid_config", agent_node_id=agent_node_id, error=err)
            return

        self._tasks[agent_node_id] = asyncio.create_task(
            self._instance_scheduler_loop(agent_node_id, config)
        )
        self.logger.info(
            "scheduler_instance_activated",
            agent_node_id=agent_node_id,
            schedule_mode=config.get("schedule_mode", "interval"),
            timezone=config.get("timezone", "UTC"),
        )

    async def deactivate(self, agent_node_id: str) -> None:
        """Cancel the background task and clear workflow config for a specific scheduler instance."""
        if hasattr(self, "_tasks") and agent_node_id in self._tasks:
            self._tasks.pop(agent_node_id).cancel()
            self.logger.info("scheduler_instance_deactivated", agent_node_id=agent_node_id)
        if hasattr(self, "_in_flight"):
            self._in_flight.discard(agent_node_id)
        if hasattr(self, "_workflows"):
            self._workflows.pop(agent_node_id, None)

    async def _instance_scheduler_loop(self, agent_node_id: str, config: Dict[str, Any]) -> None:
        """Background loop honoring cron/interval/once cadence and overlap_policy."""
        mode = str(config.get("schedule_mode") or "interval").strip().lower()
        overlap_policy = str(config.get("overlap_policy") or "skip").strip().lower()

        while True:
            try:
                next_run = compute_next_run_at(config)
            except Exception as exc:
                self.logger.error(
                    "scheduler_compute_next_run_failed",
                    agent_node_id=agent_node_id,
                    mode=mode,
                    error=str(exc),
                    exc_info=True,
                )
                return

            if next_run is None:
                self.logger.info("scheduler_no_future_run", agent_node_id=agent_node_id, mode=mode)
                return

            sleep_seconds = max(0.0, (next_run - datetime.now(timezone.utc)).total_seconds())
            await asyncio.sleep(sleep_seconds)

            if overlap_policy == "skip" and agent_node_id in self._in_flight:
                self.logger.info("scheduler_skipped_overlap", agent_node_id=agent_node_id)
                if mode == "once":
                    return
                continue

            self._in_flight.add(agent_node_id)
            envelope: Optional[Dict[str, Any]] = None
            try:
                envelope = build_trigger_envelope(config, schedule_id=agent_node_id, fired_at=next_run)
                self.logger.info(
                    "scheduler_firing",
                    agent_node_id=agent_node_id,
                    run_id=envelope["run_id"],
                    trace_id=envelope["run_id"],
                    target_type=envelope["target_type"],
                    schedule_mode=mode,
                )
                trigger_context = {
                    "metadata": {
                        "source": self.name or "scheduler_agent",
                        "trigger_type": "schedule",
                        "schedule_id": agent_node_id,
                        "schedule_mode": mode,
                        "run_id": envelope["run_id"],
                        "fired_at": envelope["fired_at"],
                        "timezone": envelope["timezone"],
                    }
                }
                result = await self.execute_dynamic_agent(
                    agent_node_id=agent_node_id,
                    payload=envelope["payload"],
                    trace_id=envelope["run_id"],
                    context=trigger_context,
                )
                if isinstance(result, dict) and result.get("status") == "failure":
                    self.logger.error(
                        "scheduler_execution_returned_failure",
                        agent_node_id=agent_node_id,
                        trace_id=envelope["run_id"],
                        error_code=result.get("error_code"),
                        error_message=result.get("error_message"),
                    )
            except asyncio.CancelledError:
                self.logger.info("scheduler_loop_cancelled", agent_node_id=agent_node_id)
                raise
            except Exception as exc:
                self.logger.error(
                    "scheduler_execution_failed",
                    agent_node_id=agent_node_id,
                    trace_id=envelope["run_id"] if envelope else None,
                    error=str(exc),
                    exc_info=True,
                )
            finally:
                self._in_flight.discard(agent_node_id)

            if mode == "once":
                return

    async def execute(self, inp: NodeInput) -> NodeOutput:
        """
        Inside a workflow graph, emit the configured trigger payload (or merge incoming JSON payload)
        so downstream nodes receive flat fields + schedule metadata.
        """
        err = validate_scheduler_config(inp.config or {})
        if err:
            return NodeOutput(
                trace_id=inp.trace_id,
                data=inp.data,
                status="failure",
                error_message=err,
                error_code=400,
                violations=["invalid_scheduler_config"],
            )

        incoming: Dict[str, Any] = {}
        if inp.data:
            try:
                parsed = json.loads(inp.data)
                if isinstance(parsed, dict):
                    incoming = parsed
            except (json.JSONDecodeError, TypeError):
                incoming = {}

        template_payload = resolve_payload_template(inp.config or {})
        merged_payload = {**template_payload, **incoming}
        envelope = build_trigger_envelope(
            inp.config or {},
            schedule_id=inp.trace_id,
            payload_override=merged_payload,
        )
        # Flatten payload keys alongside envelope metadata for seamless downstream expression access.
        output_data = {**merged_payload, "trigger_meta": {k: v for k, v in envelope.items() if k != "payload"}}
        return NodeOutput(
            trace_id=inp.trace_id,
            data=json.dumps(output_data),
            status="success",
            metadata={"trigger_type": "schedule", "run_id": envelope["run_id"]},
        )
