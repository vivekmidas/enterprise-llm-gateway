import pytest
from httpx import AsyncClient

@pytest.mark.asyncio
async def test_workflow_export_and_import(client: AsyncClient, system_admin_headers: dict):
    # 1. Create a base workflow to test export
    base_id = "test-export-import-wf-1"
    create_payload = {
        "id": base_id,
        "name": "Original Export Workflow",
        "user_id": "admin-user",
        "is_enabled": False,
        "nodes": [
            {
                "id": "node-1",
                "type": "custom",
                "data": {
                    "name": "Start",
                    "group": "Start",
                    "properties": {"foo": "bar"}
                }
            }
        ],
        "edges": [],
        "category": "testing",
        "description": "Workflow for testing export and import"
    }

    create_res = await client.post("/workflows", json=create_payload, headers=system_admin_headers)
    assert create_res.status_code == 201

    # 2. Export single workflow (GET /workflows/{id}/export)
    export_res = await client.get(f"/workflows/{base_id}/export", headers=system_admin_headers)
    assert export_res.status_code == 200
    export_data = export_res.json()
    assert export_data["version"] == "1.0"
    assert export_data["export_type"] == "workflow_backup"
    assert export_data["count"] == 1
    assert len(export_data["workflows"]) == 1
    exported_wf = export_data["workflows"][0]
    assert exported_wf["name"] == "Original Export Workflow"

    # 3. Export bulk workflows (POST /workflows/export)
    bulk_export_res = await client.post(
        "/workflows/export",
        json={"workflow_ids": [base_id]},
        headers=system_admin_headers
    )
    assert bulk_export_res.status_code == 200
    bulk_data = bulk_export_res.json()
    assert bulk_data["count"] == 1
    assert bulk_data["workflows"][0]["name"] == "Original Export Workflow"

    # 4. Import the exported workflow (Duplicate Name Handling - No Overwrite)
    # Since "Original Export Workflow" already exists, import must name it "Original Export Workflow (Copy)"
    import_res = await client.post(
        "/workflows/import",
        json=export_data,
        headers=system_admin_headers
    )
    assert import_res.status_code == 201
    import_data = import_res.json()
    assert import_data["status"] == "success"
    assert import_data["imported_count"] == 1
    assert len(import_data["workflows"]) == 1
    first_imported = import_data["workflows"][0]
    assert first_imported["name"] == "Original Export Workflow (Copy)"
    assert first_imported["id"] != base_id  # Fresh unique ID

    # 5. Import again to verify second copy naming
    import_res_2 = await client.post(
        "/workflows/import",
        json=export_data,
        headers=system_admin_headers
    )
    assert import_res_2.status_code == 201
    import_data_2 = import_res_2.json()
    assert import_data_2["workflows"][0]["name"] == "Original Export Workflow (Copy 2)"

    # 6. Verify Unrunnable status when node is missing from registry
    bad_node_payload = {
        "version": "1.0",
        "workflows": [
            {
                "name": "Missing Node Workflow",
                "nodes": [
                    {
                        "id": "unregistered-1",
                        "type": "custom",
                        "data": {
                            "name": "non_existent_unregistered_node_99999"
                        }
                    }
                ],
                "edges": []
            }
        ]
    }
    bad_import_res = await client.post(
        "/workflows/import",
        json=bad_node_payload,
        headers=system_admin_headers
    )
    assert bad_import_res.status_code == 201
    bad_data = bad_import_res.json()
    assert bad_data["workflows"][0]["is_runnable"] is False
    assert any("not registered" in w for w in bad_data["workflows"][0]["warnings"])
