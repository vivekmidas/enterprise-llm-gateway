"""
Tests runtime trigger lifecycle sync in app.workflows.service:
- save_workflow(is_enabled=True) calls activate_workflow
- save_workflow(is_enabled=False) calls deactivate_workflow
- delete_workflow calls deactivate_workflow before deleting
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.workflows import service as wf_service
from app.workflows.class_models import WorkflowDefinition


def _make_wf(enabled: bool) -> WorkflowDefinition:
    return WorkflowDefinition(
        id="wf-sched-1",
        name="Scheduled Demo",
        user_id="user-1",
        customer_id="cust-1",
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
async def test_delete_workflow_deactivates_triggers():
    wf = _make_wf(enabled=True)
    with (
        patch.object(wf_service, "load_workflow_from_store", AsyncMock(return_value=wf)),
        patch.object(wf_service, "deactivate_workflow", AsyncMock()) as mock_deact,
        patch.object(wf_service, "delete_workflow_from_store", AsyncMock(return_value=True)),
    ):
        assert await wf_service.delete_workflow(wf.id, client_id="cust-1") is True
        mock_deact.assert_awaited_once_with(wf)
