"""
Global FastAPI exception handlers for SQLAlchemy database errors.

Why this module exists:
- Without explicit handlers, SQLAlchemy `IntegrityError` / `DataError` escape
  to Starlette's outermost `ServerErrorMiddleware`, which returns a plain-text
  500 *without* CORS headers. Browsers turn that into `TypeError: Failed to fetch`.
- Registering handlers on `IntegrityError` and `DataError` runs inside
  Starlette's `ExceptionMiddleware` (inside `CORSMiddleware`), so CORS headers
  are preserved and the frontend receives a clear JSON `{detail, error_code}`.
"""

from __future__ import annotations

import re
from typing import Tuple

import structlog
from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DataError, IntegrityError

logger = structlog.get_logger(__name__)

# Patterns for MySQL, SQLite, and PostgreSQL integrity/data errors
_MYSQL_DUP_RE = re.compile(r"Duplicate entry '([^']*)' for key '([^']*)'", re.IGNORECASE)
_MYSQL_NOT_NULL_RE = re.compile(r"Column '([^']+)' cannot be null", re.IGNORECASE)
_MYSQL_TOO_LONG_RE = re.compile(r"Data too long for column '([^']+)'", re.IGNORECASE)

_SQLITE_UNIQUE_RE = re.compile(r"UNIQUE constraint failed:\s*(.+)", re.IGNORECASE)
_SQLITE_NOT_NULL_RE = re.compile(r"NOT NULL constraint failed:\s*(.+)", re.IGNORECASE)

_PG_DUP_KEY_RE = re.compile(r"Key \(([^)]+)\)=\(([^)]+)\) already exists", re.IGNORECASE)
_PG_NOT_NULL_RE = re.compile(r'null value in column "([^"]+)"', re.IGNORECASE)

_IGNORE_COMPOSITE_COLS = {"customer_id", "tenant_id", "id", "org_id"}


def _humanize_field(raw: str) -> str:
    """Turn a DB column or constraint key name into a readable field label."""
    cleaned = raw.strip().strip("`'\"")
    # Drop table prefix like `tenant_tools.slug` -> `slug`
    if "." in cleaned:
        cleaned = cleaned.rsplit(".", 1)[-1]
    return cleaned.replace("_", " ")


def _extract_field_from_constraint_name(key_name: str) -> str | None:
    """Infer user-facing field name from constraint names like `uq_tenant_tool_customer_slug`."""
    lower = key_name.lower().rsplit(".", 1)[-1]
    for candidate in ("slug", "name", "email", "username", "tool_slug", "code", "title"):
        if candidate in lower:
            return candidate.replace("_", " ")
    return None


def _parse_mysql_duplicate(entry: str, key_name: str) -> str:
    field = _extract_field_from_constraint_name(key_name)
    # Composite keys in MySQL look like '<customer_uuid>-<slug>'
    value = entry
    if field and "-" in entry and len(entry) > 36:
        parts = entry.split("-", 5)
        if len(parts) == 6 and len("-".join(parts[:5])) == 36:
            value = parts[5]

    if field and value:
        return f"Duplicate {field}: '{value}' already exists. Please choose a different {field}."
    if field:
        return f"Duplicate {field}: a record with this {field} already exists."
    if value:
        return f"Duplicate value: '{value}' already exists."
    return "A record with the same unique value already exists."


def parse_integrity_error(exc: IntegrityError) -> Tuple[int, str, str]:
    """
    Map a SQLAlchemy `IntegrityError` to `(http_status, user_message, error_code)`.
    Never exposes raw SQL statements or stack traces to callers.
    """
    raw_msg = str(getattr(exc, "orig", exc))
    lower = raw_msg.lower()

    # 1. Duplicate / UNIQUE constraint violations -> 409 Conflict
    mysql_dup = _MYSQL_DUP_RE.search(raw_msg)
    if mysql_dup:
        return (
            status.HTTP_409_CONFLICT,
            _parse_mysql_duplicate(mysql_dup.group(1), mysql_dup.group(2)),
            "DUPLICATE_ENTRY",
        )

    sqlite_uniq = _SQLITE_UNIQUE_RE.search(raw_msg)
    if sqlite_uniq:
        raw_cols = [c.strip().rsplit(".", 1)[-1] for c in sqlite_uniq.group(1).split(",")]
        meaningful = [_humanize_field(c) for c in raw_cols if c.lower() not in _IGNORE_COMPOSITE_COLS]
        label = ", ".join(meaningful) if meaningful else _humanize_field(raw_cols[-1])
        return (
            status.HTTP_409_CONFLICT,
            f"Duplicate {label}: a record with this {label} already exists. Please choose a different {label}.",
            "DUPLICATE_ENTRY",
        )

    pg_dup = _PG_DUP_KEY_RE.search(raw_msg)
    if pg_dup:
        cols = [c.strip() for c in pg_dup.group(1).split(",")]
        vals = [v.strip() for v in pg_dup.group(2).split(",")]
        pairs = [(c, v) for c, v in zip(cols, vals) if c.lower() not in _IGNORE_COMPOSITE_COLS]
        if pairs:
            field_label = _humanize_field(pairs[0][0])
            val = pairs[0][1]
            return (
                status.HTTP_409_CONFLICT,
                f"Duplicate {field_label}: '{val}' already exists. Please choose a different {field_label}.",
                "DUPLICATE_ENTRY",
            )
        return (
            status.HTTP_409_CONFLICT,
            "A record with the same unique value already exists.",
            "DUPLICATE_ENTRY",
        )

    if "duplicate" in lower or "unique constraint" in lower or "1062" in lower:
        return (
            status.HTTP_409_CONFLICT,
            "A record with the same name or identifier already exists.",
            "DUPLICATE_ENTRY",
        )

    # 2. Foreign key constraint violations -> 400 Bad Request
    if "foreign key" in lower or "1451" in lower or "1452" in lower:
        if "1451" in lower or "cannot delete or update a parent row" in lower or "still referenced" in lower:
            return (
                status.HTTP_400_BAD_REQUEST,
                "Cannot delete or modify this record because other records still depend on it.",
                "FOREIGN_KEY_REFERENCED",
            )
        return (
            status.HTTP_400_BAD_REQUEST,
            "Invalid reference: the selected parent or related item does not exist.",
            "FOREIGN_KEY_VIOLATION",
        )

    # 3. NOT NULL constraint violations -> 400 Bad Request
    mysql_nn = _MYSQL_NOT_NULL_RE.search(raw_msg)
    if mysql_nn:
        field = _humanize_field(mysql_nn.group(1))
        return (
            status.HTTP_400_BAD_REQUEST,
            f"Required field '{field}' cannot be empty.",
            "MISSING_REQUIRED_FIELD",
        )

    sqlite_nn = _SQLITE_NOT_NULL_RE.search(raw_msg)
    if sqlite_nn:
        field = _humanize_field(sqlite_nn.group(1))
        return (
            status.HTTP_400_BAD_REQUEST,
            f"Required field '{field}' cannot be empty.",
            "MISSING_REQUIRED_FIELD",
        )

    pg_nn = _PG_NOT_NULL_RE.search(raw_msg)
    if pg_nn:
        field = _humanize_field(pg_nn.group(1))
        return (
            status.HTTP_400_BAD_REQUEST,
            f"Required field '{field}' cannot be empty.",
            "MISSING_REQUIRED_FIELD",
        )

    # 4. Generic constraint fallback -> 409 Conflict
    return (
        status.HTTP_409_CONFLICT,
        "The request conflicts with existing data or a database constraint.",
        "CONSTRAINT_VIOLATION",
    )


def parse_data_error(exc: DataError) -> Tuple[int, str, str]:
    """Map a SQLAlchemy `DataError` to `(400, user_message, 'INVALID_DATA')`."""
    raw_msg = str(getattr(exc, "orig", exc))
    too_long = _MYSQL_TOO_LONG_RE.search(raw_msg)
    if too_long:
        field = _humanize_field(too_long.group(1))
        return (
            status.HTTP_400_BAD_REQUEST,
            f"Value for '{field}' is too long.",
            "INVALID_DATA",
        )
    return (
        status.HTTP_400_BAD_REQUEST,
        "One or more fields contain an invalid value or exceed the allowed length.",
        "INVALID_DATA",
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Attach global SQLAlchemy constraint/data error handlers to the FastAPI app."""

    @app.exception_handler(IntegrityError)
    async def integrity_error_handler(request: Request, exc: IntegrityError) -> JSONResponse:
        status_code, detail, error_code = parse_integrity_error(exc)
        logger.warning(
            "database_integrity_error",
            method=request.method,
            path=request.url.path,
            status_code=status_code,
            error_code=error_code,
            orig=str(getattr(exc, "orig", exc)),
        )
        return JSONResponse(
            status_code=status_code,
            content={"detail": detail, "error_code": error_code},
        )

    @app.exception_handler(DataError)
    async def data_error_handler(request: Request, exc: DataError) -> JSONResponse:
        status_code, detail, error_code = parse_data_error(exc)
        logger.warning(
            "database_data_error",
            method=request.method,
            path=request.url.path,
            status_code=status_code,
            error_code=error_code,
            orig=str(getattr(exc, "orig", exc)),
        )
        return JSONResponse(
            status_code=status_code,
            content={"detail": detail, "error_code": error_code},
        )
