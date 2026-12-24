"""Static FastAPI route-protection audit (runs without optional runtime deps).

Policy enforced (matches backend/AGENTS.md):
  Every @router.<method>(...) endpoint under backend/app/api/ must either:
    1. Appear in PUBLIC_ALLOWLIST (explicitly reviewed unauthenticated routes), OR
    2. Enforce BOTH authentication AND authorization via:
         - combined/RBAC guard (`dynamic_api_guard`, `require_permission`, `get_current_admin`), OR
         - explicit `get_current_user` (flagged as auth-only when no RBAC guard is present).

Run with: pytest --noconftest backend/tests/test_route_protection_audit.py -v
"""

from __future__ import annotations

import ast
from pathlib import Path

API_DIR = Path(__file__).resolve().parent.parent / "app" / "api"

HTTP_METHODS = {"get", "post", "put", "patch", "delete"}
AUTHN_GUARDS = {"get_current_user"}
AUTHZ_GUARDS = {
    "get_current_admin",
    "dynamic_api_guard",
    "require_permission",
    "require_admin_or_system_admin",
    "require_system_admin",
    "require_mcp_access",
    "require_studio_access",
}

# Explicitly allowlisted (relative_path, route_path) pairs intentionally public.
PUBLIC_ALLOWLIST: set[tuple[str, str]] = {
    ("root/router.py", "/"),
    ("root/router.py", "/health"),
    ("root/router.py", "/health/live"),
    ("root/router.py", "/health/ready"),
    ("auth/router.py", "/login"),
    ("auth/router.py", "/register"),
    ("auth/router.py", "/refresh"),
    ("auth/router.py", "/logout"),
    # OAuth callbacks authenticated via one-time CSRF state nonce
    ("admin/oauth.py", "/callback/{provider}"),
    ("admin/oauth.py", "/callback/success"),
    ("studio/router.py", "/mcp-servers/oauth/callback"),
}


def _names_in_node(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id)
        elif isinstance(child, ast.Attribute):
            names.add(child.attr)
    return names


def _router_guards(tree: ast.Module) -> set[str]:
    guards: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            fn = node.value.func
            fn_name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
            if fn_name == "APIRouter":
                for kw in node.value.keywords:
                    if kw.arg == "dependencies":
                        guards |= _names_in_node(kw.value) & (AUTHN_GUARDS | AUTHZ_GUARDS)
    return guards


def find_route_issues() -> tuple[list[str], list[str]]:
    unguarded: list[str] = []
    authn_only: list[str] = []
    for py_file in sorted(API_DIR.rglob("*.py")):
        rel = py_file.relative_to(API_DIR).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        r_guards = _router_guards(tree)

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                if dec.func.attr not in HTTP_METHODS:
                    continue
                route_path = ""
                if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                    route_path = dec.args[0].value
                if (rel, route_path) in PUBLIC_ALLOWLIST:
                    continue
                dec_guards: set[str] = set()
                for kw in dec.keywords:
                    if kw.arg == "dependencies":
                        dec_guards |= _names_in_node(kw.value) & (AUTHN_GUARDS | AUTHZ_GUARDS)
                sig_guards = _names_in_node(node.args) & (AUTHN_GUARDS | AUTHZ_GUARDS)
                effective = r_guards | dec_guards | sig_guards
                label = f"{rel}:{node.lineno} {dec.func.attr.upper()} {route_path} ({node.name})"
                if not effective:
                    unguarded.append(label)
                elif not (effective & AUTHZ_GUARDS):
                    authn_only.append(label)
    return unguarded, authn_only


def test_all_non_public_routes_have_auth_and_authz_guard() -> None:
    unguarded, authn_only = find_route_issues()
    assert not unguarded and not authn_only, (
        f"Route protection audit failed: {len(unguarded)} unguarded, {len(authn_only)} authn-only (no RBAC guard).\n"
        + ("Unguarded:\n" + "\n".join(f"  - {i}" for i in unguarded) + "\n" if unguarded else "")
        + ("AuthN-only (missing dynamic_api_guard / require_permission / get_current_admin):\n"
           + "\n".join(f"  - {i}" for i in authn_only[:25])
           + (f"\n  ... ({len(authn_only) - 25} more)" if len(authn_only) > 25 else "")
           if authn_only else "")
    )
