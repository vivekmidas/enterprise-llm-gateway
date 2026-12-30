"""Static contract audit: node manifest `source` URLs must match registered FastAPI GET routes.

Prevents regressions like `agent_invoke_node/manifest.json` referencing
`"source": "/api/studio/agents"` when only `POST /api/studio/agents` existed (405).

Run with: pytest --noconftest backend/tests/test_node_manifest_sources.py -v
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

BACKEND_DIR = Path(__file__).resolve().parent.parent
APP_DIR = BACKEND_DIR / "app"
MAIN_PY = APP_DIR / "main.py"
NODES_DIR = APP_DIR / "nodes"


def _normalize_path(path: str) -> str:
    cleaned = re.sub(r"/+", "/", path.strip())
    if cleaned != "/":
        cleaned = cleaned.rstrip("/")
    return cleaned or "/"


def _module_to_file(module: str) -> Path | None:
    rel = Path(*module.split("."))
    candidate = BACKEND_DIR / rel.with_suffix(".py")
    if candidate.is_file():
        return candidate
    init_candidate = BACKEND_DIR / rel / "__init__.py"
    if init_candidate.is_file():
        return init_candidate
    return None


def _parse_imports(tree: ast.Module) -> dict[str, tuple[Path, str]]:
    """Map local alias -> (file_path, exported_name)."""
    imports: dict[str, tuple[Path, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            target = _module_to_file(node.module)
            if target is None:
                continue
            for alias in node.names:
                local_name = alias.asname or alias.name
                imports[local_name] = (target, alias.name)
    return imports


def _collect_main_router_mounts() -> list[tuple[Path, str, str]]:
    """Return list of (router_file, router_var_name, mount_prefix) from app/main.py."""
    tree = ast.parse(MAIN_PY.read_text(encoding="utf-8"), filename=str(MAIN_PY))
    imports = _parse_imports(tree)

    mounts: list[tuple[Path, str, str]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr != "include_router" or not node.args:
            continue
        first_arg = node.args[0]
        mount_prefix = ""
        for kw in node.keywords:
            if kw.arg == "prefix" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                mount_prefix = kw.value.value

        if isinstance(first_arg, ast.Name) and first_arg.id in imports:
            file_path, exported_name = imports[first_arg.id]
            mounts.append((file_path, exported_name, mount_prefix))
        elif isinstance(first_arg, ast.Attribute) and isinstance(first_arg.value, ast.Name):
            mod_name = first_arg.value.id
            if mod_name in imports:
                mod_file, _ = imports[mod_name]
                sub_file = mod_file.parent / f"{first_arg.value.id}.py" if mod_file.name == "__init__.py" else mod_file
                if mod_file.name == "__init__.py":
                    sub_dir_init = mod_file.parent / first_arg.attr
                    if sub_dir_init.is_file():
                        sub_file = sub_dir_init
                mounts.append((sub_file, first_arg.attr, mount_prefix))
    return mounts


def _collect_get_routes_in_file(
    py_file: Path,
    router_var: str,
    visited: set[tuple[Path, str]] | None = None,
) -> list[str]:
    """Return full route paths for `@<router_var>.get(...)`, following nested `include_router`."""
    if visited is None:
        visited = set()
    key = (py_file.resolve(), router_var)
    if key in visited or not py_file.is_file():
        return []
    visited.add(key)

    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    imports = _parse_imports(tree)
    router_prefix = ""
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            if any(isinstance(t, ast.Name) and t.id == router_var for t in node.targets):
                fn = node.value.func
                fn_name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
                if fn_name == "APIRouter":
                    for kw in node.value.keywords:
                        if kw.arg == "prefix" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                            router_prefix = kw.value.value

    routes: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                if dec.func.attr != "get":
                    continue
                if not (isinstance(dec.func.value, ast.Name) and dec.func.value.id == router_var):
                    continue
                if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                    routes.append(_normalize_path(f"{router_prefix}/{dec.args[0].value}"))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            # Follow nested `<router_var>.include_router(sub_router, prefix=...)`
            if node.func.attr != "include_router" or not node.args:
                continue
            if not (isinstance(node.func.value, ast.Name) and node.func.value.id == router_var):
                continue
            sub_prefix = ""
            for kw in node.keywords:
                if kw.arg == "prefix" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    sub_prefix = kw.value.value
            first_arg = node.args[0]
            if isinstance(first_arg, ast.Name) and first_arg.id in imports:
                sub_file, sub_var = imports[first_arg.id]
                for r in _collect_get_routes_in_file(sub_file, sub_var, visited):
                    routes.append(_normalize_path(f"{router_prefix}/{sub_prefix}/{r}"))
    return routes


def collect_registered_get_routes() -> set[str]:
    routes: set[str] = set()
    for py_file, router_var, mount_prefix in _collect_main_router_mounts():
        if not py_file.is_file():
            continue
        for r in _collect_get_routes_in_file(py_file, router_var):
            routes.add(_normalize_path(f"{mount_prefix}/{r}"))
    return routes


def collect_manifest_api_sources() -> list[tuple[Path, str, str]]:
    """Return list of (manifest_path, prop_key, source_url) for API-backed node manifest props."""
    results: list[tuple[Path, str, str]] = []
    for manifest_path in sorted(NODES_DIR.rglob("manifest.json")):
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        for section in ("user_properties", "system_properties"):
            raw_props = data.get(section) or []
            props = raw_props.values() if isinstance(raw_props, dict) else raw_props
            for prop in props:
                if not isinstance(prop, dict):
                    continue
                source = prop.get("source")
                if isinstance(source, str) and source.startswith("/api/"):
                    results.append((manifest_path, str(prop.get("key", "")), source))
    return results


def _matches_any_route(source_path: str, routes: set[str]) -> bool:
    norm = _normalize_path(source_path)
    if norm in routes:
        return True
    for route in routes:
        if "{" not in route:
            continue
        pattern = "^" + re.sub(r"\{[^/]+\}", r"[^/]+", re.escape(route).replace(r"\{", "{").replace(r"\}", "}")) + "$"
        if re.match(pattern, norm):
            return True
    return False


# Pre-existing broken manifest sources tracked separately (do NOT add new entries):
# - mail_reader_tool: oauth.py is mounted at /admin/oauth/credentials (no /api prefix)
# - s3_watcher: /api/credentials route does not exist
LEGACY_MISSING_ALLOWLIST: set[tuple[str, str]] = {
    ("app/nodes/built_in/mails/mail_reader_tool/manifest.json", "credential_id"),
    ("app/nodes/built_in/storage/s3_watcher/manifest.json", "credential_id"),
}


def test_all_node_manifest_api_sources_have_get_route():
    routes = collect_registered_get_routes()
    sources = collect_manifest_api_sources()
    assert sources, "Expected at least one node manifest prop with an /api/ source URL."

    missing: list[str] = []
    for manifest_path, prop_key, source_url in sources:
        rel = manifest_path.relative_to(BACKEND_DIR).as_posix()
        if (rel, prop_key) in LEGACY_MISSING_ALLOWLIST:
            continue
        source_path = urlsplit(source_url).path
        if not _matches_any_route(source_path, routes):
            missing.append(f"{rel} [{prop_key}]: GET {source_path} (from {source_url})")

    assert not missing, (
        "Node manifest `source` URLs do not match any registered FastAPI GET route:\n"
        + "\n".join(f"  - {m}" for m in missing)
    )
