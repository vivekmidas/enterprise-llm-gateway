"""Tests for global SQLAlchemy exception handlers and CORS preservation."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from sqlalchemy.exc import DataError, IntegrityError

from app.core.error_handlers import (
    parse_data_error,
    parse_integrity_error,
    register_exception_handlers,
)


def _make_integrity(msg: str) -> IntegrityError:
    return IntegrityError("INSERT INTO t VALUES (1)", {}, Exception(msg))


def _make_data(msg: str) -> DataError:
    return DataError("INSERT INTO t VALUES (1)", {}, Exception(msg))


def test_mysql_duplicate_composite_slug():
    exc = _make_integrity(
        "(1062, \"Duplicate entry '12345678-1234-1234-1234-123456789abc-my_tool' for key 'tenant_tools.uq_tenant_tool_customer_slug'\")"
    )
    code, msg, err_code = parse_integrity_error(exc)
    assert code == 409
    assert err_code == "DUPLICATE_ENTRY"
    assert "slug" in msg.lower()
    assert "my_tool" in msg
    assert "already exists" in msg.lower()


def test_mysql_duplicate_name():
    exc = _make_integrity("(1062, \"Duplicate entry 'billing_bot' for key 'nodes.uq_nodes_name'\")")
    code, msg, err_code = parse_integrity_error(exc)
    assert code == 409
    assert err_code == "DUPLICATE_ENTRY"
    assert "name" in msg.lower()
    assert "billing_bot" in msg


def test_sqlite_unique_constraint():
    exc = _make_integrity("UNIQUE constraint failed: tenant_tools.customer_id, tenant_tools.slug")
    code, msg, err_code = parse_integrity_error(exc)
    assert code == 409
    assert err_code == "DUPLICATE_ENTRY"
    assert "slug" in msg.lower()
    assert "customer_id" not in msg.lower()


def test_postgres_duplicate_key():
    exc = _make_integrity(
        'duplicate key value violates unique constraint "uq_tenant_tool_customer_slug"\n'
        "DETAIL:  Key (customer_id, slug)=(abc-123, invoice_lookup) already exists."
    )
    code, msg, err_code = parse_integrity_error(exc)
    assert code == 409
    assert err_code == "DUPLICATE_ENTRY"
    assert "slug" in msg.lower()
    assert "invoice_lookup" in msg


def test_foreign_key_violations():
    ref_exc = _make_integrity(
        "(1451, 'Cannot delete or update a parent row: a foreign key constraint fails')"
    )
    code, msg, err_code = parse_integrity_error(ref_exc)
    assert code == 400
    assert err_code == "FOREIGN_KEY_REFERENCED"
    assert "depend" in msg.lower()

    fk_exc = _make_integrity(
        "(1452, 'Cannot add or update a child row: a foreign key constraint fails')"
    )
    code, msg, err_code = parse_integrity_error(fk_exc)
    assert code == 400
    assert err_code == "FOREIGN_KEY_VIOLATION"
    assert "does not exist" in msg.lower()


def test_not_null_violation():
    exc = _make_integrity("(1048, \"Column 'slug' cannot be null\")")
    code, msg, err_code = parse_integrity_error(exc)
    assert code == 400
    assert err_code == "MISSING_REQUIRED_FIELD"
    assert "slug" in msg


def test_data_error_too_long():
    exc = _make_data("(1406, \"Data too long for column 'slug' at row 1\")")
    code, msg, err_code = parse_data_error(exc)
    assert code == 400
    assert err_code == "INVALID_DATA"
    assert "slug" in msg


def test_integrity_error_response_preserves_cors_headers():
    app = FastAPI()
    register_exception_handlers(app)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:3000"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.post("/boom")
    async def boom():
        raise _make_integrity(
            "(1062, \"Duplicate entry 'dup_tool' for key 'uq_tenant_tool_customer_slug'\")"
        )

    client = TestClient(app, raise_server_exceptions=False)
    res = client.post("/boom", headers={"Origin": "http://localhost:3000"})

    assert res.status_code == 409
    assert res.headers.get("access-control-allow-origin") == "http://localhost:3000"
    body = res.json()
    assert body["error_code"] == "DUPLICATE_ENTRY"
    assert "dup_tool" in body["detail"]
    assert "already exists" in body["detail"].lower()
