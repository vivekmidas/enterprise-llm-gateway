"""
Tests runtime trigger lifecycle sync in app.workflows.service:
- save_workflow(is_enabled=True) calls activate_workflow
- save_workflow(is_enabled=False) calls deactivate_workflow
- delete_workflow enforces tenant ownership and deactivates triggers only after delete succeeds
- deactivate_workflow looks up trigger nodes and calls agent.deactivate(node_id)
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.nodes.registry import NodesRegistry
from app.workflows import service as wf_service
from app.workflows.class_models import WorkflowDefinition


def _make_wf(enabled: bool, customer_id: str = "cust-1") -> WorkflowDefinition:
    return WorkflowDefinition(
        id="wf-sched-1",
        name="Scheduled Demo",
        user_id="user-1",
        customer_id=customer_id,
        is_enabled=enabled,
        version="1",
        nodes_structure=[
            {
                "id": "sched_node_1",
                "type": "trigger",
                "data": {"name": "scheduler_agent", "properties": {"node_type": "TRIGGER"}},
            }
        ],
        edges=[],
    )


@pytest.mark.asyncio
async def test_save_enabled_workflow_activates_triggers():
    wf = _make_wf(enabled=True)
    with (
        patch.object(wf_service, "save_workflow_to_store", AsyncMock(return_value={"id": wf.id})),
        patch.object(wf_service, "get_compiled_workflow", AsyncMock(return_value=object())),
        patch.object(wf_service, "activate_workflow", AsyncMock()) as mock_act,
        patch.object(wf_service, "deactivate_workflow", AsyncMock()) as mock_deact,
    ):
        await wf_service.save_workflow(wf, customer_id="cust-1")
        mock_act.assert_awaited_once_with(wf)
        mock_deact.assert_not_awaited()


@pytest.mark.asyncio
async def test_save_disabled_workflow_deactivates_triggers():
    wf = _make_wf(enabled=False)
    with (
        patch.object(wf_service, "save_workflow_to_store", AsyncMock(return_value={"id": wf.id})),
        patch.object(wf_service, "activate_workflow", AsyncMock()) as mock_act,
        patch.object(wf_service, "deactivate_workflow", AsyncMock()) as mock_deact,
    ):
        await wf_service.save_workflow(wf, customer_id="cust-1")
        mock_deact.assert_awaited_once_with(wf)
        mock_act.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_workflow_deactivates_triggers_after_delete():
    wf = _make_wf(enabled=True)
    call_order: list[str] = []

    async def _fake_delete(*args, **kwargs):
        call_order.append("delete")
        return True

    async def _fake_deactivate(*args, **kwargs):
        call_order.append("deactivate")

    with (
        patch.object(wf_service, "load_workflow_from_store", AsyncMock(return_value=wf)) as mock_load,
        patch.object(wf_service, "deactivate_workflow", AsyncMock(side_effect=_fake_deactivate)) as mock_deact,
        patch.object(wf_service, "delete_workflow_from_store", AsyncMock(side_effect=_fake_delete)),
    ):
        assert await wf_service.delete_workflow(wf.id, client_id="cust-1") is True
        mock_load.assert_awaited_once_with(wf.id, None, customer_id="cust-1")
        mock_deact.assert_awaited_once_with(wf)
        assert call_order == ["delete", "deactivate"]


@pytest.mark.asyncio
async def test_delete_workflow_skips_deactivate_when_delete_returns_false():
    wf = _make_wf(enabled=True)
    with (
        patch.object(wf_service, "load_workflow_from_store", AsyncMock(return_value=wf)),
        patch.object(wf_service, "deactivate_workflow", AsyncMock()) as mock_deact,
        patch.object(wf_service, "delete_workflow_from_store", AsyncMock(return_value=False)),
    ):
        assert await wf_service.delete_workflow(wf.id, client_id="cust-1") is False
        mock_deact.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_workflow_rejects_cross_tenant():
    wf = _make_wf(enabled=True, customer_id="cust-owner")
    with (
        patch.object(wf_service, "load_workflow_from_store", AsyncMock(return_value=wf)),
        patch.object(wf_service, "deactivate_workflow", AsyncMock()) as mock_deact,
        patch.object(wf_service, "delete_workflow_from_store", AsyncMock()) as mock_del,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await wf_service.delete_workflow(wf.id, client_id="cust-other")
        assert exc_info.value.status_code == 403
        mock_deact.assert_not_awaited()
        mock_del.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_workflow_logs_warning_when_deactivate_fails():
    wf = _make_wf(enabled=True)
    with (
        patch.object(wf_service, "load_workflow_from_store", AsyncMock(return_value=wf)),
        patch.object(wf_service, "deactivate_workflow", AsyncMock(side_effect=RuntimeError("boom"))),
        patch.object(wf_service, "delete_workflow_from_store", AsyncMock(return_value=True)),
        patch.object(wf_service.logger, "warning") as mock_warn,
    ):
        assert await wf_service.delete_workflow(wf.id, client_id="cust-1") is True
        mock_warn.assert_called_once()


@pytest.mark.asyncio
async def test_deactivate_workflow_calls_trigger_agent_deactivate():
    wf = WorkflowDefinition(
        id="wf-sched-2",
        name="Mixed Workflow",
        user_id="user-1",
        customer_id="cust-1",
        is_enabled=False,
        version="1",
        nodes_structure=[
            {
                "id": "sched_node_1",
                "type": "trigger",
                "data": {"name": "scheduler_agent", "properties": {"node_type": "TRIGGER"}},
            },
            {
                "id": "unnamed_node",
                "type": "trigger",
                "data": {"properties": {"node_type": "TRIGGER"}},
            },
            {
                "id": "worker_node_1",
                "type": "agent",
                "data": {"name": "llm_node", "properties": {"node_type": "NODE"}},
            },
        ],
        edges=[],
    )
    mock_trigger = MagicMock()
    mock_trigger.deactivate = AsyncMock()
    mock_worker = MagicMock()
    mock_worker.deactivate = AsyncMock()

    def _get_node(name: str):
        return {"scheduler_agent": mock_trigger, "llm_node": mock_worker}.get(name)

    with patch.object(NodesRegistry, "get_node", side_effect=_get_node) as mock_get:
        await wf_service.deactivate_workflow(wf)

    mock_trigger.deactivate.assert_awaited_once_with("sched_node_1")
    mock_worker.deactivate.assert_not_awaited()
    assert mock_get.call_count == 2
