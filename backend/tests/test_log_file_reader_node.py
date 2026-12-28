"""Unit tests for generic Network / Local LogFileReaderNode."""

from __future__ import annotations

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


@pytest.mark.asyncio
async def test_local_incremental_partial_line_and_dedup(tmp_path: Path):
    log_file = tmp_path / "gateway.jsonl"
    log_file.write_text(
        '{"event":"a1","level":"error"}\n'
        '{"event":"b1","level":"info"}\n'
        'not-json\n'
        '{"event":"partial"'  # no trailing newline
    )
    node = LogFileReaderNode()
    store: Dict[str, Any] = {}
    cfg = {
        "allowed_dirs": str(tmp_path),
        "file_name": "gateway.jsonl",
        "start_from": "beginning",
        "_cursor_store": store,
    }

    out1 = await node.execute(_make_input(config=cfg))
    assert out1.status == "success"
    p1 = json.loads(out1.data)
    assert [e["event"] for e in p1["events"]] == ["a1", "b1"]
    assert p1["stats"]["dead_letters"] == 1
    assert "filtered_out" not in p1["stats"]

    # Complete the partial line and append one duplicate
    with log_file.open("a") as fh:
        fh.write('}\n{"event":"a1","level":"error"}\n')

    out2 = await node.execute(_make_input(config=cfg))
    assert out2.status == "success"
    p2 = json.loads(out2.data)
    assert [e["event"] for e in p2["events"]] == ["partial"]
    assert p2["stats"]["deduped"] == 1


@pytest.mark.asyncio
async def test_missing_allowed_dirs_fails_closed(tmp_path: Path):
    log_file = tmp_path / "gateway.jsonl"
    log_file.write_text('{"event":"starting_gateway","level":"info"}\n')
    node = LogFileReaderNode()
    out = await node.execute(
        _make_input(config={"file_name": str(log_file), "start_from": "beginning", "_cursor_store": {}})
    )
    assert out.status == "failure"
    assert out.error_code == 400
    assert "allowed_dirs" in (out.error_message or "")


@pytest.mark.asyncio
async def test_local_start_from_end_and_truncation_reset(tmp_path: Path):
    log_file = tmp_path / "gateway.jsonl"
    log_file.write_text('{"event":"old"}\n')
    node = LogFileReaderNode()
    store: Dict[str, Any] = {}
    cfg = {
        "allowed_dirs": str(tmp_path),
        "file_name": "gateway.jsonl",
        "start_from": "end",
        "_cursor_store": store,
    }

    out1 = await node.execute(_make_input(config=cfg))
    assert json.loads(out1.data)["events"] == []

    with log_file.open("a") as fh:
        fh.write('{"event":"new1"}\n')
    out2 = await node.execute(_make_input(config=cfg))
    assert [e["event"] for e in json.loads(out2.data)["events"]] == ["new1"]

    log_file.write_text('{"event":"fresh"}\n')
    out3 = await node.execute(_make_input(config=cfg))
    p3 = json.loads(out3.data)
    assert p3["stats"]["rotated"] is True
    assert [e["event"] for e in p3["events"]] == ["fresh"]


@pytest.mark.asyncio
async def test_local_security_blocks_traversal_extension_symlink_and_missing_tenant(tmp_path: Path):
    allowed = tmp_path / "logs"
    allowed.mkdir()
    secret = tmp_path / "secret.jsonl"
    secret.write_text('{"event":"leak"}\n')
    symlink = allowed / "link.jsonl"
    os.symlink(secret, symlink)
    (allowed / "bad.env").write_text("SECRET=1\n")

    node = LogFileReaderNode()
    store: Dict[str, Any] = {}
    base_cfg = {"allowed_dirs": str(allowed), "_cursor_store": store}

    out_tenant = await node.execute(
        _make_input(config={**base_cfg, "file_name": "a.jsonl"}, customer_id=None)
    )
    assert out_tenant.status == "failure" and out_tenant.error_code == 400

    out_trav = await node.execute(_make_input(config={**base_cfg, "file_name": "../secret.jsonl"}))
    assert out_trav.status == "failure" and out_trav.error_code == 400

    out_abs = await node.execute(_make_input(config={**base_cfg, "file_name": str(secret)}))
    assert out_abs.status == "failure" and out_abs.error_code == 400

    out_ext = await node.execute(_make_input(config={**base_cfg, "file_name": "bad.env"}))
    assert out_ext.status == "failure" and out_ext.error_code == 400

    out_sym = await node.execute(_make_input(config={**base_cfg, "file_name": "link.jsonl"}))
    assert out_sym.status == "failure" and out_sym.error_code == 400


def test_unc_network_path_allowlist_and_traversal():
    from app.nodes.built_in.storage.log_file_reader.log_file_reader_node import (
        _parse_allowed_dirs,
        _validate_local_path,
    )

    allowed = _parse_allowed_dirs(r"\\filesrv\ops-logs, //nas01/app-logs")
    exts = (".jsonl", ".log")

    assert str(_validate_local_path(r"\\filesrv\ops-logs\gateway.jsonl", allowed, exts)).endswith("gateway.jsonl")
    assert str(_validate_local_path("//filesrv/ops-logs/sub/gateway.jsonl", allowed, exts)).endswith("gateway.jsonl")
    assert str(_validate_local_path(r"\\nas01\app-logs\gateway.log", allowed, exts)).endswith("gateway.log")

    with pytest.raises(ValueError, match="outside Tier-1 allowed_dirs"):
        _validate_local_path(r"\\evil-server\share\gateway.jsonl", allowed, exts)

    with pytest.raises(ValueError, match="parent traversal"):
        _validate_local_path(r"\\filesrv\ops-logs\..\secret\gateway.jsonl", allowed, exts)

    with pytest.raises(ValueError, match="Unsupported file extension"):
        _validate_local_path(r"\\filesrv\ops-logs\creds.env", allowed, exts)


@pytest.mark.asyncio
async def test_upstream_data_cannot_override_config_file_name(tmp_path: Path):
    primary = tmp_path / "gateway.jsonl"
    primary.write_text('{"event":"primary"}\n')
    other = tmp_path / "other.jsonl"
    other.write_text('{"event":"other"}\n')

    node = LogFileReaderNode()
    cfg = {
        "allowed_dirs": str(tmp_path),
        "file_name": "gateway.jsonl",
        "start_from": "beginning",
        "_cursor_store": {},
    }
    out = await node.execute(
        _make_input(
            data={"file_name": "other.jsonl", "start_from": "end", "max_lines": 1},
            config=cfg,
        )
    )
    assert out.status == "success"
    payload = json.loads(out.data)
    assert [e["event"] for e in payload["events"]] == ["primary"]
    assert payload["source_id"].endswith("gateway.jsonl")
