"""Unit tests for generic LogFileReaderNode (local + S3, security, cursor, rotation)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import Any, Dict

import pytest

from app.core.types.common import NodeInput
from app.nodes.built_in.storage.log_file_reader import LogFileReaderNode


def _make_input(
    *,
    data: Dict[str, Any] | None = None,
    config: Dict[str, Any] | None = None,
    customer_id: str | None = "tenant-a",
    workflow_id: str = "wf-log-1",
) -> NodeInput:
    ctx: Dict[str, Any] = {"workflow_id": workflow_id}
    if customer_id is not None:
        ctx["customer_id"] = customer_id
    return NodeInput(
        trace_id="trace-log-1",
        data=json.dumps(data or {}),
        config=config or {},
        context=ctx,
    )


class _FakeS3Client:
    def __init__(self, body: bytes, etag: str = '"etag-1"'):
        self.body = body
        self.etag = etag
        self.last_range: str | None = None

    def head_object(self, Bucket: str, Key: str) -> Dict[str, Any]:
        return {"ETag": self.etag, "ContentLength": len(self.body)}

    def get_object(self, Bucket: str, Key: str, Range: str | None = None) -> Dict[str, Any]:
        self.last_range = Range
        if Range and Range.startswith("bytes="):
            start_s, end_s = Range[6:].split("-", 1)
            start = int(start_s)
            end = int(end_s) if end_s else len(self.body) - 1
            chunk = self.body[start : end + 1]
        else:
            chunk = self.body
        return {"Body": io.BytesIO(chunk)}


@pytest.mark.asyncio
async def test_local_incremental_partial_line_and_tenant_filter(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOG_READER_ALLOWED_DIRS", str(tmp_path))
    log_file = tmp_path / "gateway.jsonl"
    log_file.write_text(
        '{"event":"a1","customer_id":"tenant-a","level":"error"}\n'
        '{"event":"b1","customer_id":"tenant-b","level":"error"}\n'
        '{"event":"no_tenant","level":"error"}\n'
        'not-json\n'
        '{"event":"partial","customer_id":"tenant-a"'  # no trailing newline
    )
    node = LogFileReaderNode()
    store: Dict[str, Any] = {}
    cfg = {
        "source_type": "local",
        "file_path": "gateway.jsonl",
        "start_from": "beginning",
        "enforce_tenant_filter": True,
        "_cursor_store": store,
    }

    out1 = await node.execute(_make_input(config=cfg))
    assert out1.status == "success"
    p1 = json.loads(out1.data)
    assert [e["event"] for e in p1["events"]] == ["a1"]
    assert p1["stats"]["filtered_out"] == 2
    assert p1["stats"]["dead_letters"] == 1

    # Complete the partial line and append one duplicate
    with log_file.open("a") as fh:
        fh.write('}\n{"event":"a1","customer_id":"tenant-a","level":"error"}\n')

    out2 = await node.execute(_make_input(config=cfg))
    assert out2.status == "success"
    p2 = json.loads(out2.data)
    assert [e["event"] for e in p2["events"]] == ["partial"]
    assert p2["stats"]["deduped"] == 1


@pytest.mark.asyncio
async def test_local_start_from_end_and_truncation_reset(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOG_READER_ALLOWED_DIRS", str(tmp_path))
    log_file = tmp_path / "gateway.jsonl"
    log_file.write_text('{"event":"old","customer_id":"tenant-a"}\n')
    node = LogFileReaderNode()
    store: Dict[str, Any] = {}
    cfg = {"source_type": "local", "file_path": "gateway.jsonl", "start_from": "end", "_cursor_store": store}

    out1 = await node.execute(_make_input(config=cfg))
    assert json.loads(out1.data)["events"] == []

    # Append new line after initial tail
    with log_file.open("a") as fh:
        fh.write('{"event":"new1","customer_id":"tenant-a"}\n')
    out2 = await node.execute(_make_input(config=cfg))
    assert [e["event"] for e in json.loads(out2.data)["events"]] == ["new1"]

    # Truncate file -> size < offset triggers reset
    log_file.write_text('{"event":"fresh","customer_id":"tenant-a"}\n')
    out3 = await node.execute(_make_input(config=cfg))
    p3 = json.loads(out3.data)
    assert p3["stats"]["rotated"] is True
    assert [e["event"] for e in p3["events"]] == ["fresh"]


@pytest.mark.asyncio
async def test_local_security_blocks_traversal_extension_symlink_and_missing_tenant(tmp_path: Path, monkeypatch):
    allowed = tmp_path / "logs"
    allowed.mkdir()
    secret = tmp_path / "secret.jsonl"
    secret.write_text('{"event":"leak","customer_id":"tenant-a"}\n')
    symlink = allowed / "link.jsonl"
    os.symlink(secret, symlink)
    (allowed / "bad.env").write_text("SECRET=1\n")

    monkeypatch.setenv("LOG_READER_ALLOWED_DIRS", str(allowed))
    node = LogFileReaderNode()
    store: Dict[str, Any] = {}

    # Missing customer_id fails closed
    out_tenant = await node.execute(_make_input(config={"source_type": "local", "file_path": "a.jsonl"}, customer_id=None))
    assert out_tenant.status == "failure" and out_tenant.error_code == 400

    # Parent traversal rejected
    out_trav = await node.execute(_make_input(config={"source_type": "local", "file_path": "../secret.jsonl", "_cursor_store": store}))
    assert out_trav.status == "failure" and out_trav.error_code == 400

    # Absolute path outside allowlist rejected
    out_abs = await node.execute(_make_input(config={"source_type": "local", "file_path": str(secret), "_cursor_store": store}))
    assert out_abs.status == "failure" and out_abs.error_code == 400

    # Disallowed extension rejected
    out_ext = await node.execute(_make_input(config={"source_type": "local", "file_path": "bad.env", "_cursor_store": store}))
    assert out_ext.status == "failure" and out_ext.error_code == 400

    # Symlink escape rejected
    out_sym = await node.execute(_make_input(config={"source_type": "local", "file_path": "link.jsonl", "_cursor_store": store}))
    assert out_sym.status == "failure" and out_sym.error_code == 400


@pytest.mark.asyncio
async def test_s3_incremental_range_and_etag_rotation():
    line1 = b'{"event":"s3-1","customer_id":"tenant-a"}\n'
    line2 = b'{"event":"s3-2","customer_id":"tenant-a"}\n'
    fake_s3 = _FakeS3Client(line1, etag='"v1"')
    node = LogFileReaderNode()
    store: Dict[str, Any] = {}
    cfg = {
        "source_type": "s3",
        "file_path": "s3://ops-logs/gateway.jsonl",
        "start_from": "beginning",
        "mock_s3_client": fake_s3,
        "_cursor_store": store,
    }

    out1 = await node.execute(_make_input(config=cfg))
    p1 = json.loads(out1.data)
    assert out1.status == "success"
    assert [e["event"] for e in p1["events"]] == ["s3-1"]
    assert fake_s3.last_range == f"bytes=0-{len(line1) - 1}"

    # Append without changing etag -> reads only new byte range
    fake_s3.body = line1 + line2
    out2 = await node.execute(_make_input(config=cfg))
    p2 = json.loads(out2.data)
    assert [e["event"] for e in p2["events"]] == ["s3-2"]
    assert fake_s3.last_range == f"bytes={len(line1)}-{len(line1 + line2) - 1}"

    # ETag rotates -> resets cursor to 0, dedupes s3-1/s3-2, emits s3-3
    line3 = b'{"event":"s3-3","customer_id":"tenant-a"}\n'
    fake_s3.body = line1 + line2 + line3
    fake_s3.etag = '"v2"'
    out3 = await node.execute(_make_input(config=cfg))
    p3 = json.loads(out3.data)
    assert p3["stats"]["rotated"] is True
    assert p3["stats"]["deduped"] == 2
    assert [e["event"] for e in p3["events"]] == ["s3-3"]


def test_unc_network_path_allowlist_and_traversal(monkeypatch):
    from app.nodes.built_in.storage.log_file_reader.log_file_reader_node import (
        _get_allowed_dirs,
        _validate_local_path,
    )

    monkeypatch.setenv("LOG_READER_ALLOWED_DIRS", r"\\filesrv\ops-logs, //nas01/app-logs")
    allowed = _get_allowed_dirs()
    exts = (".jsonl", ".log")

    # Matching UNC forms (backslash and forward-slash) succeed
    assert str(_validate_local_path(r"\\filesrv\ops-logs\gateway.jsonl", allowed, exts)).endswith("gateway.jsonl")
    assert str(_validate_local_path("//filesrv/ops-logs/sub/gateway.jsonl", allowed, exts)).endswith("gateway.jsonl")
    assert str(_validate_local_path(r"\\nas01\app-logs\gateway.log", allowed, exts)).endswith("gateway.log")

    # Un-allowlisted UNC share rejected (prevents SSRF / NTLM leak / arbitrary share read)
    with pytest.raises(ValueError, match="outside LOG_READER_ALLOWED_DIRS"):
        _validate_local_path(r"\\evil-server\share\gateway.jsonl", allowed, exts)

    # UNC parent traversal rejected
    with pytest.raises(ValueError, match="parent traversal"):
        _validate_local_path(r"\\filesrv\ops-logs\..\secret\gateway.jsonl", allowed, exts)

    # Disallowed extension rejected on UNC
    with pytest.raises(ValueError, match="Unsupported file extension"):
        _validate_local_path(r"\\filesrv\ops-logs\creds.env", allowed, exts)


@pytest.mark.asyncio
async def test_local_default_reads_generic_logs_without_customer_id(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOG_READER_ALLOWED_DIRS", str(tmp_path))
    log_file = tmp_path / "gateway.jsonl"
    log_file.write_text('{"event":"starting_gateway","level":"info"}\n')
    node = LogFileReaderNode()
    store: Dict[str, Any] = {}
    cfg = {
        "source_type": "local",
        "file_path": "gateway.jsonl",
        "start_from": "beginning",
        "_cursor_store": store,
    }
    out = await node.execute(_make_input(config=cfg))
    assert out.status == "success"
    payload = json.loads(out.data)
    assert [e["event"] for e in payload["events"]] == ["starting_gateway"]
    assert payload["stats"]["filtered_out"] == 0
