"""Unit tests for system vs user property scope tagging in Studio blueprints."""

import json
from pathlib import Path
from types import SimpleNamespace

from app.api.studio.tools_service import _build_property_fields_for_user

BUILT_IN_DIR = Path(__file__).resolve().parents[1] / "app" / "nodes" / "built_in"


def _admin_user():
    return SimpleNamespace(role="tenant_admin", roles=["tenant_admin"], customer_id="cust_1", id="u_1")


def _load_manifest(rel_path: str) -> dict:
    return json.loads((BUILT_IN_DIR / rel_path).read_text(encoding="utf-8"))


def test_log_notification_properties_tagged_user():
    manifest = _load_manifest("notifications/log_notification_node/manifest.json")
    fields = _build_property_fields_for_user(
        manifest["user_properties"],
        manifest["system_properties"],
        {},
        _admin_user(),
    )
    assert {f.key: f.scope for f in fields} == {"subject": "user", "to": "user"}


def test_email_notification_separates_system_and_user():
    manifest = _load_manifest("notifications/email_notification_node/manifest.json")
    fields = _build_property_fields_for_user(
        manifest["user_properties"],
        manifest["system_properties"],
        {},
        _admin_user(),
    )
    by_key = {f.key: f.scope for f in fields}
    assert by_key["smtp_host"] == "system"
    assert by_key["smtp_password"] == "system"
    assert by_key["smtp_tls_mode"] == "system"
    assert by_key["smtp_timeout_seconds"] == "system"
    assert by_key["from_address"] == "system"
    assert by_key["from_name"] == "system"
    assert by_key["dry_run"] == "user"
    assert by_key["subject"] == "user"
    assert by_key["to"] == "user"
    assert by_key["cc"] == "user"
    assert by_key["bcc"] == "user"
    assert by_key["reply_to"] == "user"
    assert by_key["priority"] == "user"


def test_mysql_credentials_in_system_scope():
    manifest = _load_manifest("databases/mysql/manifest.json")
    fields = _build_property_fields_for_user(
        manifest["user_properties"],
        manifest["system_properties"],
        {},
        _admin_user(),
    )
    by_key = {f.key: f.scope for f in fields}
    assert by_key["host"] == "system"
    assert by_key["username"] == "system"
    assert by_key["password"] == "system"
    assert "allow_node_testing" not in by_key  # skipped internal key


def test_outlier_manifests_have_no_duplicate_keys_and_secrets_in_system():
    cases = [
        ("storage/s3_watcher/manifest.json", {"bucket_name", "aws_access_key_id", "aws_secret_access_key", "credential_id", "endpoint_url"}),
        ("vector_dbs/generic_llm_vector_db/manifest.json", {"url", "db_type", "api_key", "embedding_api_url", "embedding_api_key"}),
        ("rag_node/manifest.json", {"knowledge_bases", "ip", "port", "path"}),
    ]
    for rel_path, expected_system in cases:
        manifest = _load_manifest(rel_path)
        sys_keys = [e["key"] for e in manifest["system_properties"]]
        usr_keys = [e["key"] for e in manifest["user_properties"]]
        assert set(sys_keys).isdisjoint(usr_keys), f"duplicate keys in {rel_path}: {set(sys_keys) & set(usr_keys)}"
        assert expected_system.issubset(set(sys_keys)), f"missing system keys in {rel_path}"
