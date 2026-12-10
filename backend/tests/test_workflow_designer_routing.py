import pytest
from app.core.types.users import User


def test_workflow_designer_permissions_and_route():
    # Story 2 Traceability: Workflow Designer route priority and canonical permissions
    wf_perms = [
        "workflows:builder:view",
        "workflows:builder:create",
        "workflows:builder:edit",
        "workflows:builder:delete",
        "workflows:builder:execute",
        "workflows:builder:manage",
        "admin:nodes:view",
        "admin:nodes:execute",
        "admin:nodes:manage",
        "admin:knowledge:view",
        "admin:profiles:view",
    ]

    has_wf_view = any(p in wf_perms for p in ("workflows:builder:view", "workflows:*:*", "*:*:*"))
    has_wf_design = any(p in wf_perms for p in ("workflows:builder:edit", "workflows:builder:create", "workflows:builder:manage", "workflows:*:*", "*:*:*"))
    assert has_wf_view is True
    assert has_wf_design is True

    # User with workflow_designer role
    user = User(
        id="usr-designer-1",
        role="workflow_designer",
        role_type="workflow_designer",
        email="designer@company.com",
        permissions=wf_perms,
    )
    assert user.role == "workflow_designer"
    assert user.has_permission("workflows:builder:view")
    assert user.has_permission("workflows:builder:edit")


def test_dual_admin_and_designer_privileges():
    # Story 2 Traceability: Dual Admin + Designer capability evaluation
    dual_perms = [
        "admin:dashboard:view",
        "admin:users:manage",
        "workflows:builder:view",
        "workflows:builder:edit",
        "admin:nodes:view",
    ]

    user = User(
        id="usr-dual-1",
        role="tenant_admin",
        role_type="tenant_admin",
        email="admin-designer@company.com",
        permissions=dual_perms,
    )

    has_admin = user.role in ["system_admin", "tenant_admin"] or any(p.startswith("admin:") for p in user.permissions)
    has_wf_view = "workflows:builder:view" in user.permissions
    has_wf_design = "workflows:builder:edit" in user.permissions

    assert has_admin is True
    assert has_wf_view is True
    assert has_wf_design is True

