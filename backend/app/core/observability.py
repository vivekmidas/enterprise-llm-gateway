# src/core/observability.py
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

import structlog
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import Counter, Histogram 

"""Filters out spans with SpanKind.INTERNAL to reduce terminal noise."""
def on_end(self, span: ReadableSpan) -> None:
        # Do not process/export spans that are marked as INTERNAL
        if span.kind == trace.SpanKind.INTERNAL:
            return
        super().on_end(span)

def filter_http_methods(_, __, event_dict):
    """Filter out logs that specify an HTTP method other than GET or POST."""
    method = event_dict.get("method") or event_dict.get("http_method")
    if method and str(method).upper() not in ["GET", "POST"] :
        raise structlog.DropEvent
    print(event_dict)
    #name = event_dict.get("name")
    return event_dict

# ========================= METRICS (M in MELT) =========================
REQUEST_COUNTER = Counter(
    'http_requests_total', 
    'Total HTTP requests', 
    ['method', 'endpoint', 'status_code']
)

REQUEST_LATENCY = Histogram(
    'http_request_duration_seconds',
    'HTTP request latency in seconds',
    ['method', 'endpoint']
)

TOKEN_USAGE = Counter(
    'llm_tokens_total',
    'Total tokens used by LLMs',
    ['provider', 'model', 'direction']  # direction: input/output
)

EXECUTION_COUNTER = Counter(
    'gateway_executions_total',
    'Total executions across agents, tools, resources, MCP, and workflows',
    ['entity_type', 'entity_slug', 'source', 'status']
)

EXECUTION_LATENCY = Histogram(
    'gateway_execution_duration_seconds',
    'Execution duration in seconds across agents, tools, resources, MCP, and workflows',
    ['entity_type', 'entity_slug', 'source']
)

HITL_EVENTS_COUNTER = Counter(
    'gateway_hitl_events_total',
    'Human-in-the-loop pause and decision events',
    ['event', 'tool_slug']
)

# ========================= STRUCTLOG SETUP (L + E in MELT) =========================
_SENSITIVE_KEY_MARKERS = (
    "password",
    "passwd",
    "secret",
    "access_token",
    "refresh_token",
    "auth_token",
    "id_token",
    "api_token",
    "bearer",
    "api_key",
    "apikey",
    "access_key",
    "authorization",
    "cookie",
    "credential",
    "private_key",
    "dsn",
    "connection_string",
)
_SAFE_TOKEN_COUNT_SUFFIXES = ("_tokens", "token_count", "token_usage")
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_DEFAULT_LOG_FILE = _BACKEND_DIR / "logs" / "gateway.jsonl"


def _is_sensitive_key(key: str) -> bool:
    lk = key.lower()
    if lk.endswith(_SAFE_TOKEN_COUNT_SUFFIXES):
        return False
    return lk == "token" or any(marker in lk for marker in _SENSITIVE_KEY_MARKERS)


def _redact_value(value, depth: int = 0):
    if depth > 6:
        return value
    if isinstance(value, dict):
        return {
            k: ("***REDACTED***" if isinstance(k, str) and _is_sensitive_key(k) else _redact_value(v, depth + 1))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item, depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item, depth + 1) for item in value)
    return value


def _redact_sensitive_fields(_, __, event_dict):
    """Recursively mask common secret keys before rendering to console or JSONL file."""
    for key in list(event_dict.keys()):
        if _is_sensitive_key(key):
            event_dict[key] = "***REDACTED***"
        else:
            event_dict[key] = _redact_value(event_dict[key])
    return event_dict


def _env_int(name: str, default: int) -> int:
    try:
        val = int(os.getenv(name, str(default)))
        return val if val > 0 else default
    except ValueError:
        return default


def setup_structlog():
    """Configure structlog with console output and rotating JSONL file output.

    Note: RotatingFileHandler is thread-safe (single process). For multi-worker
    production deployments, set GATEWAY_LOG_FILE=off and ship JSON stdout instead.
    """
    shared_processors = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        _redact_sensitive_fields,
    ]

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    console_renderer = (
        structlog.dev.ConsoleRenderer()
        if sys.stdout.isatty()
        else structlog.processors.JSONRenderer(default=str)
    )
    console_formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            console_renderer,
        ],
    )
    json_formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(default=str),
        ],
    )

    root_logger = logging.getLogger()
    # Close & replace only handlers managed by this module (prevents duplicates and FD leaks).
    kept_handlers = []
    for h in root_logger.handlers:
        if getattr(h, "_gateway_obs_handler", False):
            try:
                h.close()
            except Exception:
                pass
        else:
            kept_handlers.append(h)
    root_logger.handlers = kept_handlers

    log_level_name = os.getenv("GATEWAY_LOG_LEVEL", "INFO").upper()
    root_logger.setLevel(getattr(logging, log_level_name, logging.INFO))

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(console_formatter)
    console_handler._gateway_obs_handler = True  # type: ignore[attr-defined]
    root_logger.addHandler(console_handler)

    raw_log_file = os.getenv("GATEWAY_LOG_FILE", str(_DEFAULT_LOG_FILE)).strip()
    if raw_log_file and raw_log_file.lower() not in ("off", "false", "none", "0"):
        try:
            log_path = Path(raw_log_file)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                log_path,
                maxBytes=_env_int("GATEWAY_LOG_MAX_BYTES", 10 * 1024 * 1024),
                backupCount=_env_int("GATEWAY_LOG_BACKUP_COUNT", 5),
                encoding="utf-8",
            )
            file_handler.setFormatter(json_formatter)
            file_handler._gateway_obs_handler = True  # type: ignore[attr-defined]
            root_logger.addHandler(file_handler)
        except OSError as exc:
            root_logger.warning("Failed to initialize JSONL log file handler: %s", exc)

logger = structlog.get_logger("enterprise_llm_gateway")


# ========================= TRACING (T in MELT) =========================
def _parse_otlp_headers(raw: str | None) -> dict[str, str]:
    """Parse OTEL_EXPORTER_OTLP_HEADERS ('k1=v1,k2=v2') into a header dict."""
    headers: dict[str, str] = {}
    if not raw:
        return headers
    for part in raw.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k:
                headers[k] = v
    return headers


def setup_tracing():
    """
    OpenTelemetry tracing setup supporting both OTLP/HTTP (Langfuse v3, Phoenix, Tempo)
    and OTLP/gRPC (Tempo, Jaeger, OTel Collector) via standard OTEL_* env vars.
    """
    import os
    from opentelemetry.sdk.resources import Resource

    service_name = os.getenv("OTEL_SERVICE_NAME", "enterprise-llm-gateway")
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    trace.set_tracer_provider(provider)

    if os.getenv("ENABLE_TRACING", "false").lower() == "true":
        protocol = os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf").strip().lower()
        endpoint = os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
        headers = _parse_otlp_headers(os.getenv("OTEL_EXPORTER_OTLP_HEADERS"))
        try:
            if protocol in ("http/protobuf", "http", "http/json"):
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                    OTLPSpanExporter as HTTPOTLPSpanExporter,
                )

                http_endpoint = endpoint or "http://127.0.0.1:4318/v1/traces"
                if endpoint and not endpoint.rstrip("/").endswith("/v1/traces"):
                    http_endpoint = f"{endpoint.rstrip('/')}/v1/traces"
                exporter = HTTPOTLPSpanExporter(endpoint=http_endpoint, headers=headers or None)
            else:
                grpc_endpoint = endpoint or "http://127.0.0.1:4317"
                exporter = OTLPSpanExporter(endpoint=grpc_endpoint, headers=tuple(headers.items()) if headers else None)

            provider.add_span_processor(BatchSpanProcessor(exporter))
            logger.info("otel_exporter_initialized", protocol=protocol, endpoint=endpoint or "default")
        except Exception as e:
            logger.warning("Failed to initialize OTLPSpanExporter", protocol=protocol, error=str(e))


# ========================= MAIN SETUP =========================
def setup_observability(app):
    """Call this once in main.py - full MELT in one function"""
    setup_structlog()
    setup_tracing()
    
    # Instrument FastAPI
    FastAPIInstrumentor.instrument_app(app)
    logger.info("Observability initialized with structlog + OpenTelemetry + Prometheus")
    return app

# Helper for easy structured logging
def get_logger():
    return logger