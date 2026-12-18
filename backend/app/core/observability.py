# src/core/observability.py
import structlog
import sys
import logging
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
def setup_structlog():
    """Configure structlog - single place for all logging config"""
    processors = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.ExceptionRenderer(),
    ]

    # Pretty console in dev, JSON in production
    if sys.stdout.isatty():
        processors.append(structlog.dev.ConsoleRenderer())
    else:
        processors.append(structlog.processors.JSONRenderer())

    structlog.configure(
        processors=processors,
        wrapper_class=structlog.stdlib.BoundLogger,
        #logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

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