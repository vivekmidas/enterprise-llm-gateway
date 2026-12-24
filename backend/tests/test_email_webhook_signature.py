"""Unit tests for HMAC-SHA256 verification on email webhooks (isolated, no optional Gmail import)."""

import ast
import hashlib
import hmac
from pathlib import Path
from typing import Optional

import pytest
from fastapi import HTTPException, status


def _load_verify_fn():
    src = Path(__file__).resolve().parent.parent / "app" / "api" / "webhooks" / "email.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    fn_node = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "verify_webhook_signature"
    )
    ns = {"hashlib": hashlib, "hmac": hmac, "Optional": Optional, "HTTPException": HTTPException, "status": status}
    exec(compile(ast.Module(body=[fn_node], type_ignores=[]), str(src), "exec"), ns)
    return ns["verify_webhook_signature"]


verify_webhook_signature = _load_verify_fn()


def test_valid_hmac_signature_passes() -> None:
    body = b'{"event":"email"}'
    secret = "whsec_test_secret_123"
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    verify_webhook_signature(body, sig, secret, "production")


def test_missing_or_invalid_signature_rejected_with_401() -> None:
    body = b'{"event":"email"}'
    secret = "whsec_test_secret_123"
    with pytest.raises(HTTPException) as exc1:
        verify_webhook_signature(body, None, secret, "production")
    assert exc1.value.status_code == 401

    with pytest.raises(HTTPException) as exc2:
        verify_webhook_signature(body, "sha256=deadbeef", secret, "production")
    assert exc2.value.status_code == 401


def test_missing_secret_fails_closed_in_production_only() -> None:
    with pytest.raises(HTTPException) as exc:
        verify_webhook_signature(b"{}", None, None, "production")
    assert exc.value.status_code == 401

    # Allowed in dev/test for local debugging
    verify_webhook_signature(b"{}", None, None, "development")
