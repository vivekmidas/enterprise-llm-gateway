from fastapi import Depends, HTTPException, status, Request, Path
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import Tuple, Any, Optional, List, Dict
from app.core.database import get_db
from app.core.security.jwt import decode_access_token
from app.core.types.users import User
from app.models.db_models import UserDB
from app.core.config import get_settings
settings = get_settings()


# ==============================================================================
# BLOCK COMMENT: HTTPBEARER WITH COOKIE FALLBACK (AUTO_ERROR=FALSE)
# Allows reading auth token from HttpOnly cookie or Authorization header
# ==============================================================================
security_bearer = HTTPBearer(auto_error=False)

async def resolve_role_for_user(
    db: AsyncSession,
    role_id: Optional[str] = None,
    role_str: Optional[str] = None,
    customer_id: Optional[str] = None
) -> Optional[Any]:
    """
    Resolves the RoleDB entity for a user given role_id, role_type/name, and customer_id.
    Resolution order:
    1. Exact RoleDB.id match if role_id provided.
    2. Exact RoleDB.id match if role_str matches a UUID / role ID.
    3. Tenant custom role matching role_type or role_name if customer_id provided.
    4. System preset role matching role_type or role_name.
    5. Legacy role aliases (admin -> tenant_admin, user -> tenant_user, system_admin -> system_admin).
    """
    from app.models.db_models import RoleDB
    from sqlalchemy import or_

    # 1. Look up by explicit role_id
    if role_id:
        res = await db.execute(select(RoleDB).where(RoleDB.id == str(role_id)))
        role_obj = res.scalar_one_or_none()
        if role_obj:
            return role_obj

    if not role_str:
        return None

    clean_str = str(role_str).strip()

    # 2. Check if role_str is actually an ID
    res = await db.execute(select(RoleDB).where(RoleDB.id == clean_str))
    role_obj = res.scalar_one_or_none()
    if role_obj:
        return role_obj

    # 3. Check customer-specific custom role
    if customer_id:
        res = await db.execute(
            select(RoleDB).where(
                RoleDB.customer_id == str(customer_id),
                or_(
                    RoleDB.role_type == clean_str,
                    RoleDB.role_name == clean_str,
                    RoleDB.role_type == clean_str.lower().replace(" ", "_")
                )
            )
        )
        role_obj = res.scalars().first()
        if role_obj:
            return role_obj

    # BLOCK COMMENT: RESOLVE SYSTEM-WIDE OR PRESET ROLES (customer_id IS NULL OR is_system_preset IS TRUE)
    # 4. Check system preset or system-wide (customer_id is NULL) role by role_type or role_name
    res = await db.execute(
        select(RoleDB).where(
            or_(RoleDB.is_system_preset == True, RoleDB.customer_id.is_(None)),
            or_(
                RoleDB.role_type == clean_str,
                RoleDB.role_name == clean_str,
                RoleDB.role_type == clean_str.lower().replace(" ", "_")
            )
        )
    )
    role_obj = res.scalars().first()
    if role_obj:
        return role_obj

    return None


# BLOCK COMMENT: COMMON USER ROLE & ROLE_ID RESOLUTION HELPER
async def resolve_role_and_id(
    db: AsyncSession,
    role_id: Optional[str] = None,
    role_str: Optional[str] = None,
    customer_id: Optional[str] = None,
    default_role: str = "tenant_user"
) -> Tuple[Optional[Any], str, Optional[str]]:
    """
    Common reusable function to resolve role object, assigned role string, and assigned role ID.
    Returns: (role_obj, assigned_role, assigned_role_id)
    """
    role_obj = await resolve_role_for_user(
        db,
        role_id=role_id,
        role_str=role_str,
        customer_id=customer_id
    )
    assigned_role = role_obj.role_type if role_obj else (role_str or default_role)
    assigned_role_id = str(role_obj.id) if role_obj else (str(role_id) if role_id else None)
    return role_obj, assigned_role, assigned_role_id


# ==============================================================================
# BLOCK COMMENT: GET CURRENT USER DEPENDENCY SUPPORTING DUAL-AUTH, M2M & JWT SESSIONS
# Module: backend/app/api/auth/dependencies.py
# Epic: EPIC-AUTH-001 / Story 1.3
# Capabilities:
# 1. Dual-Authentication: If both X-API-Key and JWT token are supplied, validates both
#    and strictly verifies api_key.customer_id == jwt_user.customer_id (fails 403 on mismatch).
# 2. Headless M2M Auth: If only X-API-Key (or Bearer gw_live_...) is supplied,
#    resolves service account User with tenant customer_id and scopes.
# 3. Direct Session Auth: If only JWT / cookie is supplied, resolves interactive user.
# ==============================================================================
async def resolve_authorized_modules(
    db: AsyncSession,
    permissions_list: List[str],
    permission_methods_map: Dict[str, List[str]],
    role_str: Optional[str] = None,
    role_type_val: Optional[str] = None,
    customer_id: Optional[str] = None,
    include_internal_routes: bool = False,
) -> List[Dict[str, Any]]:
    """
    Returns only modules from ModuleDB/PermissionDB whose permissions match
    the role's granted permissions (from RolePermissionDB) and allowed HTTP methods.
    """
    from app.models.db_models import ModuleDB, PermissionDB
    from sqlalchemy import or_

    is_sysadmin = (
        (role_type_val or "").lower() == "system_admin"
        or (role_str or "").lower() == "system_admin"
        or "*:*:*" in permissions_list
    )
    if not is_sysadmin and not permissions_list:
        return []

    filters = [ModuleDB.customer_id.is_(None)]
    if customer_id:
        filters.append(ModuleDB.customer_id == str(customer_id))

    mod_res = await db.execute(select(ModuleDB).where(or_(*filters)))
    mod_map: Dict[str, Any] = {}
    for m in mod_res.scalars().all():
        if m.id not in mod_map or m.customer_id is not None:
            mod_map[m.id] = m
    sorted_mods = sorted(mod_map.values(), key=lambda x: (x.display_order or 0, x.module, x.label))

    perm_res = await db.execute(select(PermissionDB))
    perms_by_module_id: Dict[str, List[Any]] = {}
    for p in perm_res.scalars().all():
        if p.module_id:
            perms_by_module_id.setdefault(p.module_id, []).append(p)

    user_ctx = User(
        id="rbac-resolver",
        role=role_str or "user",
        role_type=role_type_val,
        email="rbac@local",
        permissions=permissions_list,
        permission_methods=permission_methods_map,
    )

    authorized_modules: List[Dict[str, Any]] = []
    for m in sorted_mods:
        allowed_actions: List[str] = []
        allowed_methods_union: List[str] = []

        for p in perms_by_module_id.get(m.id, []):
            act_name = p.action or p.id.split(":")[-1]
            defined_methods = [meth.upper() for meth in (p.http_methods or [])] or ["GET"]
            matched_methods = defined_methods if is_sysadmin else [
                meth for meth in defined_methods if user_ctx.has_permission(p.id, meth)
            ]
            if not matched_methods:
                continue

            allowed_actions.append(act_name)
            for meth in matched_methods:
                if meth not in allowed_methods_union:
                    allowed_methods_union.append(meth)

        if not allowed_actions:
            continue

        entry: Dict[str, Any] = {
            "id": m.id,
            "module": m.module,
            "submodule": m.submodule,
            "label": m.label,
            "description": m.description,
            "icon": m.icon,
            "display_order": m.display_order,
            "allowed_actions": allowed_actions,
            "allowed_methods": allowed_methods_union,
        }
        if include_internal_routes:
            entry["_route_patterns"] = m.route_patterns if isinstance(m.route_patterns, list) else []
        authorized_modules.append(entry)

    return authorized_modules


async def resolve_user_rbac_and_modules(
    db: AsyncSession,
    db_user: Any,
) -> Dict[str, Any]:
    """
    Shared RBAC & module resolver for both /auth/login and get_current_user (/auth/me).
    Resolves RoleDB, RolePermissionDB (permissions + allowed_methods), authorized modules, and default_route.
    """
    from app.models.db_models import RoleDB, RolePermissionDB

    role_obj = None
    if db_user.role_id:
        role_res = await db.execute(select(RoleDB).where(RoleDB.id == db_user.role_id))
        role_obj = role_res.scalar_one_or_none()

    if not role_obj:
        role_obj = await resolve_role_for_user(
            db,
            role_id=db_user.role_id,
            role_str=db_user.role,
            customer_id=db_user.customer_id,
        )
        if role_obj and not db_user.role_id:
            db_user.role_id = role_obj.id
            await db.commit()

    permissions_list: List[str] = []
    permission_methods_map: Dict[str, List[str]] = {}
    role_id_val = None
    role_name_val = None
    role_type_val = db_user.role

    if role_obj:
        role_id_val = str(role_obj.id)
        role_name_val = role_obj.role_name
        role_type_val = role_obj.role_type

        perm_res = await db.execute(select(RolePermissionDB).where(RolePermissionDB.role_id == role_obj.id))
        rps = perm_res.scalars().all()
        permissions_list = [p.permission_id for p in rps]
        permission_methods_map = {p.permission_id: p.allowed_methods for p in rps if p.allowed_methods}
        if role_type_val == "system_admin" and not permissions_list:
            permissions_list = ["*:*:*"]
    elif (db_user.role or "").lower() == "system_admin":
        permissions_list = ["*:*:*"]

    modules_with_routes = await resolve_authorized_modules(
        db=db,
        permissions_list=permissions_list,
        permission_methods_map=permission_methods_map,
        role_str=db_user.role,
        role_type_val=role_type_val,
        customer_id=db_user.customer_id,
        include_internal_routes=True,
    )

    # Compute destination default_route internally before stripping route_patterns from modules
    has_wf_builder = any(m["id"] == "workflow_builder" for m in modules_with_routes)
    has_wf_design = any(
        p in permissions_list
        for p in (
            "workflows:builder:edit",
            "workflows:builder:create",
            "workflows:builder:manage",
            "workflows:*:*", "*:*:*",
        )
    )
    has_admin_module = any(
        m.get("module") == "admin" or m.get("id") == "admin_nodes"
        for m in modules_with_routes
    )
    is_admin_role = (
        db_user.role in ("system_admin", "tenant_admin")
        or role_type_val in ("system_admin", "tenant_admin")
    )
    is_wf_designer = (
        db_user.role == "workflow_designer"
        or role_type_val == "workflow_designer"
        or (has_wf_builder and has_wf_design and not is_admin_role and db_user.role != "tenant_user")
    )

    # STORY-AGENT-001: Post-login landing route resolution
    # - workflow_designer and tenant_admin land on /studio (Unified Studio Control Panel)
    # - system_admin lands on /admin (with 1-click Header switch to /studio)
    # - tenant_user lands on /home (ordinary user workspace)
    is_sysadmin_role = db_user.role == "system_admin" or role_type_val == "system_admin"
    is_tenant_admin_role = db_user.role in ("tenant_admin", "admin") or role_type_val == "tenant_admin"
    is_tenant_user_role = db_user.role == "tenant_user" or role_type_val == "tenant_user"

    if is_sysadmin_role:
        default_route = "/admin"
    elif is_wf_designer or is_tenant_admin_role:
        default_route = "/studio"
    elif is_tenant_user_role:
        default_route = "/home"
    elif has_admin_module:
        default_route = "/admin"
    else:
        first_ui_route = next(
            (pat for m in modules_with_routes for pat in (m.get("_route_patterns") or []) if pat and "*" not in pat),
            None,
        )
        default_route = first_ui_route or ("/admin" if db_user.customer_id is None and is_admin_role else "/")

    # Strip internal _route_patterns before returning modules in /auth/me & /auth/login
    modules = [
        {k: v for k, v in m.items() if k != "_route_patterns"}
        for m in modules_with_routes
    ]

    return {
        "role_id": role_id_val,
        "role_name": role_name_val,
        "role_type": role_type_val,
        "permissions": permissions_list,
        "permission_methods": permission_methods_map,
        "modules": modules,
        "default_route": default_route,
    }


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_bearer),
    db: AsyncSession = Depends(get_db)
) -> User:
    from app.core.security.api_keys import lookup_api_key
    from datetime import datetime

    # 1. Extract API Key (via X-API-Key header or Authorization: Bearer gw_live_...)
    raw_api_key = request.headers.get("X-API-Key")
    jwt_token = None

    if credentials and credentials.credentials:
        if credentials.credentials.startswith("gw_live_"):
            raw_api_key = credentials.credentials
        else:
            jwt_token = credentials.credentials
    elif request.headers.get("Authorization") and request.headers.get("Authorization").startswith("Bearer "):
        bearer_val = request.headers.get("Authorization").split()[1]
        if bearer_val.startswith("gw_live_"):
            raw_api_key = bearer_val
        else:
            jwt_token = bearer_val

    # Only fall back to ambient browser cookie when no explicit API key is supplied.
    # Dual-Auth applies only when caller explicitly supplies both X-API-Key and Authorization: Bearer <JWT>.
    if not jwt_token and not raw_api_key and request.cookies.get("token"):
        jwt_token = request.cookies.get("token")

    # If neither API key nor JWT provided -> 401
    if not raw_api_key and not jwt_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 2. Validate API Key if present
    api_key_obj = None
    if raw_api_key:
        api_key_obj = await lookup_api_key(db, raw_api_key)
        if not api_key_obj:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid, inactive, or expired API Key",
                headers={"WWW-Authenticate": "Bearer"},
            )
        # Touch last_used_at timestamp
        api_key_obj.last_used_at = datetime.utcnow()
        await db.commit()

    # ==========================================================================
    # BLOCK COMMENT: TENANT-OWNED SERVICE PRINCIPAL M2M RESOLUTION
    # Reference: EPIC-AUTH-001 / STORY-TENANT-KEY-OWNERSHIP-001
    # Description:
    #   Resolves headless API key authentication strictly from `api_key_obj.customer_id`
    #   and `api_key_obj.role_id` (or explicit scopes / workflow runner defaults).
    #   1. Decouples runtime identity from `api_key_obj.user_id` (audit creator) so keys
    #      created by `system_admin` on behalf of a tenant execute as that tenant's
    #      service principal (`id="apikey:<id>"`, `customer_id=api_key_obj.customer_id`).
    #   2. Blocks privilege escalation: never falls back to `creator_user.role` and
    #      never grants `system_admin` or `*:*:*` wildcard permissions to an API key.
    # ==========================================================================
    # 3. Pure Headless M2M Mode (API Key ONLY, no JWT)
    if api_key_obj and not jwt_token:
        from app.models.db_models import RoleDB, RolePermissionDB

        role_obj = None
        if api_key_obj.role_id:
            role_res = await db.execute(select(RoleDB).where(RoleDB.id == str(api_key_obj.role_id)))
            candidate_role = role_res.scalar_one_or_none()
            if candidate_role and (candidate_role.role_type or "").lower() != "system_admin":
                role_obj = candidate_role

        permissions_list: List[str] = []
        permission_methods_map: Dict[str, List[str]] = {}
        role_id_val = None
        role_name_val = None
        role_type_val = "service_account"

        if role_obj:
            role_id_val = str(role_obj.id)
            role_name_val = role_obj.role_name
            perm_stmt = select(RolePermissionDB).where(RolePermissionDB.role_id == role_obj.id)
            perm_res = await db.execute(perm_stmt)
            rps = perm_res.scalars().all()
            permissions_list = [p.permission_id for p in rps if p.permission_id != "*:*:*"]
            permission_methods_map = {
                p.permission_id: p.allowed_methods
                for p in rps
                if p.allowed_methods and p.permission_id != "*:*:*"
            }

        if not permissions_list:
            if api_key_obj.scopes and isinstance(api_key_obj.scopes, list) and len(api_key_obj.scopes) > 0:
                permissions_list = [s for s in api_key_obj.scopes if s != "*:*:*"]
            elif not role_obj:
                # Default tenant API key capability: execute workflows & poll traces within owning tenant
                permissions_list = [
                    "workflows:builder:execute",
                    "admin:workflows:execute",
                    "workflows:builder:view",
                ]

        return User(
            id=f"apikey:{api_key_obj.id}",
            role=role_name_val or "service_account",
            email=f"key-{api_key_obj.key_prefix}@service.gateway",
            customer_id=str(api_key_obj.customer_id),
            name=api_key_obj.name,
            status="active",
            role_id=role_id_val,
            role_name=role_name_val,
            role_type=role_type_val,
            permissions=permissions_list,
            permission_methods=permission_methods_map,
            api_key_id=str(api_key_obj.id),
            allowed_workflow_ids=api_key_obj.allowed_workflow_ids if isinstance(api_key_obj.allowed_workflow_ids, list) else None,
        )

    # 4. Validate JWT Token (Direct UI Mode or Dual-Auth Mode)
    payload = decode_access_token(jwt_token)
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing user information",
        )
    
    # BLOCK COMMENT: RESOLVE CUSTOMER ALLOWED_DOMAINS, DOMAIN SCHEMA, AND DEFAULT ROUTE
    from app.models.db_models import CustomerDB, RoleDB, RolePermissionDB, DomainSchemaDB
    stmt = (
        select(UserDB, CustomerDB.domain, CustomerDB.allowed_domains)
        .outerjoin(CustomerDB, UserDB.customer_id == CustomerDB.id)
        .where(UserDB.id == user_id)
    )
    result = await db.execute(stmt)
    row = result.first()
    
    if not row:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )
        
    db_user, domain, allowed_domains_raw = row
    allowed_domains_list = allowed_domains_raw if (allowed_domains_raw and isinstance(allowed_domains_raw, list)) else []
    primary_domain_ref = allowed_domains_list[0] if allowed_domains_list else None
    
    domain_schema = None
    if primary_domain_ref:
        domain_stmt = select(DomainSchemaDB).where(
            (DomainSchemaDB.id == str(primary_domain_ref)) | (DomainSchemaDB.domain_key == str(primary_domain_ref))
        )
        domain_res = await db.execute(domain_stmt)
        domain_schema = domain_res.scalar_one_or_none()

    domain_id_val = domain_schema.id if domain_schema else (payload.get("domain_id") or (str(primary_domain_ref) if primary_domain_ref else None))
    domain_key_val = domain_schema.domain_key if domain_schema else (payload.get("domain_key") or (str(primary_domain_ref) if primary_domain_ref else None))

    # is user active, if not error
    if db_user.status != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is deactivated or suspended",
        )

    # 5. Dual-Authentication Cross-Validation: API Key and User must belong to same customer
    if api_key_obj:
        if str(api_key_obj.customer_id) != str(db_user.customer_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-tenant access denied: API Key and User token belong to different tenants",
            )
        
    rbac_ctx = await resolve_user_rbac_and_modules(db=db, db_user=db_user)

    return User(
        id=str(db_user.id),
        role=db_user.role,
        email=db_user.email_id,
        customer_id=db_user.customer_id,
        domain=domain,
        domain_id=domain_id_val,
        domain_key=domain_key_val,
        allowed_domains=allowed_domains_list,
        default_route=rbac_ctx["default_route"],
        name=db_user.name,
        status=db_user.status,
        role_id=rbac_ctx["role_id"],
        role_name=rbac_ctx["role_name"],
        role_type=rbac_ctx["role_type"],
        permissions=rbac_ctx["permissions"],
        permission_methods=rbac_ctx["permission_methods"],
        modules=rbac_ctx["modules"],
        api_key_id=str(api_key_obj.id) if api_key_obj else None,
        allowed_workflow_ids=api_key_obj.allowed_workflow_ids if (api_key_obj and isinstance(api_key_obj.allowed_workflow_ids, list)) else None,
    )


# ==============================================================================
# BLOCK COMMENT: ADMIN & DYNAMIC ROUTE-PERMISSION INTERCEPTOR ENGINE
# Supports role checks, wildcard and :manage capabilities, and dynamic in-memory
# matching of HTTP method + API path against RoutePermissionDB entries.
# ==============================================================================
@staticmethod
async def get_current_admin(
    current_user: User = Depends(get_current_user)
) -> User:
    # BLOCK COMMENT: ADMIN CHECK SUPPORTING TENANT ADMIN, SYSTEM ADMIN, ADMIN & WILDCARDS
    if (
        current_user.role in ["system_admin", "admin", "tenant_admin"]
        or current_user.role_type in ["system_admin", "tenant_admin", "admin"]
        or "*:*:*" in (current_user.permissions or [])
        or has_permission_scope(current_user.permissions, "admin:*:*")
    ):
        return current_user
    raise HTTPException(status_code=403, detail="Admin or System Admin privileges required")


def has_permission_scope(user_permissions: List[str], required_permission: str) -> bool:
    """Checks canonical 3-tier permission scope (exact, wildcards, and same-submodule :manage/:admin)."""
    if not user_permissions or not isinstance(user_permissions, list):
        return False
    if "*:*:*" in user_permissions:
        return True

    from app.core.types.users import canonical_permission_matches
    return any(up and canonical_permission_matches(up, required_permission) for up in user_permissions)


import re
from typing import List, Dict

# In-memory cached route permission rules
_CACHED_ROUTE_RULES: List[Dict[str, Any]] = []

def _glob_to_regex(glob: str) -> re.Pattern:
    """Converts glob pattern (e.g. /api/knowledge/bases/**) into compiled regex."""
    norm = glob.strip()
    if len(norm) > 1 and norm.endswith("/"):
        norm = norm.rstrip("/")
    escaped = re.escape(norm).replace(r"\*\*", ".*").replace(r"\*", "[^/]+")
    return re.compile(f"^{escaped}/?$")


async def reload_route_permissions_cache(db: AsyncSession):
    """
    ===========================================================================
    BLOCK COMMENT: MULTI-PATH ROUTE PERMISSION CACHE LOADER
    Reference: EPIC-RBAC-1TO1-001 / STORY-CANONICAL-ROUTE-PERMS-001
    Description:
        Reloads route permissions from RoutePermissionDB into memory cache.
        Supports comma-separated multi-path patterns per rule.
    ===========================================================================
    """
    global _CACHED_ROUTE_RULES
    from app.models.db_models import RoutePermissionDB
    stmt = select(RoutePermissionDB)
    res = await db.execute(stmt)
    rules = res.scalars().all()

    new_cache = []
    for r in rules:
        if not r.pattern:
            continue
        sub_patterns = [p.strip() for p in r.pattern.split(",") if p.strip()]
        for pat in sub_patterns:
            new_cache.append({
                "id": r.id,
                "pattern": pat,
                "http_method": (r.http_method or "*").upper(),
                "permission_id": r.permission_id,
                "regex": _glob_to_regex(pat),
                "customer_id": r.customer_id
            })

    # Sort order:
    # 1. Exact HTTP method before wildcard '*'
    # 2. Exact paths (no '*') before wildcard paths ('*', '**')
    # 3. Longer pattern length first (most specific rule wins)
    new_cache.sort(
        key=lambda r: (
            0 if r["http_method"] != "*" else 1,
            0 if "*" not in r["pattern"] else (1 if "**" not in r["pattern"] else 2),
            -len(r["pattern"])
        )
    )
    _CACHED_ROUTE_RULES = new_cache


def _candidate_paths_for_matching(path: str) -> List[str]:
    """
    Generates normalized path variants so /roles, /api/roles, and /api/admin/roles
    (or /workflows and /api/workflows) match seamlessly against RoutePermissionDB.
    """
    clean = (path or "/").strip()
    if len(clean) > 1 and clean.endswith("/"):
        clean = clean.rstrip("/")

    variants = [clean]
    if clean.startswith("/api/admin/"):
        without_api = "/admin/" + clean[len("/api/admin/"):]
        without_api_admin = "/" + clean[len("/api/admin/"):]
        variants.extend([without_api, without_api_admin, "/api" + without_api_admin])
    elif clean.startswith("/api/"):
        without_api = "/" + clean[len("/api/"):]
        variants.extend([without_api, "/admin" + without_api, "/api/admin" + without_api])
    elif clean.startswith("/admin/"):
        without_admin = "/" + clean[len("/admin/"):]
        variants.extend(["/api" + clean, "/api" + without_admin, without_admin])
    else:
        variants.extend(["/api" + clean, "/admin" + clean, "/api/admin" + clean])

    seen = []
    for v in variants:
        if v not in seen:
            seen.append(v)
    return seen


def get_matching_route_permissions(arg1: str, arg2: str, customer_id: Optional[str] = None) -> List[str]:
    """
    Returns all distinct permission IDs matching (method, path) against cached RoutePermissionDB rules,
    ordered by specificity (exact HTTP method & exact path first).
    """
    if arg1.startswith("/"):
        path, http_method = arg1, arg2
    else:
        http_method, path = arg1, arg2

    norm_method = (http_method or "GET").upper()
    path_variants = _candidate_paths_for_matching(path)
    matched_perms: List[str] = []

    # First pass: exact path match on primary path
    for rule in _CACHED_ROUTE_RULES:
        if rule.get("customer_id") and customer_id and str(rule["customer_id"]) != str(customer_id):
            continue
        rule_meth = rule.get("http_method", "*")
        if rule_meth == "*" or rule_meth == norm_method:
            if rule["regex"].match(path_variants[0]):
                pid = rule["permission_id"]
                if pid not in matched_perms:
                    matched_perms.append(pid)

    if matched_perms:
        return matched_perms

    # Second pass: normalized /api <-> /admin <-> / path equivalents (explicit HTTP verb API rules)
    for variant in path_variants[1:]:
        for rule in _CACHED_ROUTE_RULES:
            if rule.get("customer_id") and customer_id and str(rule["customer_id"]) != str(customer_id):
                continue
            rule_meth = rule.get("http_method", "*")
            if rule_meth != "*" and rule_meth == norm_method:
                if rule["regex"].match(variant):
                    pid = rule["permission_id"]
                    if pid not in matched_perms:
                        matched_perms.append(pid)

    return matched_perms


def get_required_permission_for_request(arg1: str, arg2: str, customer_id: Optional[str] = None) -> Optional[str]:
    """Finds primary required permission ID matching (method, path) against cached route rules."""
    matches = get_matching_route_permissions(arg1, arg2, customer_id)
    return matches[0] if matches else None


async def dynamic_api_guard(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
) -> User:
    """
    Dynamic API route guard dependency.
    Evaluates incoming request (method, path) against ALL matching RoutePermissionDB rules
    and checks user x:y:z permissions including HTTP method-level filtering.
    """
    global _CACHED_ROUTE_RULES
    if not _CACHED_ROUTE_RULES:
        await reload_route_permissions_cache(db)

    path = request.url.path
    method = request.method

    # Super admins and system admins bypass
    if (
        current_user.role == "system_admin"
        or current_user.role_type == "system_admin"
        or "*:*:*" in (current_user.permissions or [])
    ):
        return current_user

    # Allow authenticated users to view their own customer tenant details
    if method == "GET" and current_user.customer_id:
        clean_path = path.rstrip("/")
        if clean_path in (
            f"/admin/customers/{current_user.customer_id}",
            f"/api/admin/customers/{current_user.customer_id}",
        ):
            return current_user

    matched_perms = get_matching_route_permissions(method, path, current_user.customer_id)
    if matched_perms:
        if not any(current_user.has_permission(perm, method) for perm in matched_perms):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access Denied: Missing required capability '{matched_perms[0]}' for {method} {path}"
            )

    return current_user


def require_permission(required_permission: str):
    """FastAPI dependency to enforce required x:y:z permission key and HTTP method (HTTP 403 on denial)."""
    async def dependency(
        request: Request = None,
        current_user: User = Depends(get_current_user)
    ) -> User:
        if (
            current_user.role == "system_admin"
            or current_user.role_type == "system_admin"
            or current_user.has_permission(required_permission, request.method if request else None)
        ):
            return current_user
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access Denied: Missing required permission '{required_permission}'"
        )
    return dependency


def require_resource(resource_type: str, resource_id: Any = None):

    async def dependency(
        request: Request,
        current_user: User = Depends(get_current_user),
    ):
        return await _require_resource_access(
            resource_type=resource_type,
            resource_id=resource_id,
            current_user=current_user,
            request=request,
        )

    return dependency

async def _require_resource_access(
    resource_type: str = None,
    resource_id: str | Any = None,
    current_user: User = None,
    request: Request = None
) -> Any:
    if not resource_type and request:
        if "workflow_id" in request.path_params:
            resource_type = "workflow"
            resource_id = request.path_params["workflow_id"]
        elif "user_id" in request.path_params:
            resource_type = "user"
            resource_id = request.path_params["user_id"]
        elif "knowledge_base_id" in request.path_params:
            resource_type = "knowledge_base"
            resource_id = request.path_params["knowledge_base_id"]
        elif "webhook_path" in request.path_params:
            return current_user

    if not resource_type or not resource_id:
        return current_user

    owner_id = None
    actual_tenant_id = None
    resource = None

    if resource_type == "workflow":
        from app.workflows.service import get_workflow
        try:
            resource = await get_workflow(resource_id)
            owner_id = resource.user_id
            actual_tenant_id = resource.customer_id
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Workflow {resource_id} not found: {str(e)}"
            )

    elif resource_type == "user":
        from app.models.db_models import UserDB
        from app.core.database import AsyncSessionLocal
        try:
            async with AsyncSessionLocal() as session:
                int_id = int(resource_id)
                stmt = select(UserDB).where(UserDB.id == int_id)
                result = await session.execute(stmt)
                resource = result.scalar_one_or_none()
            if not resource:
                raise FileNotFoundError
            owner_id = resource.id
            actual_tenant_id = resource.customer_id
        except (ValueError, FileNotFoundError):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"User {resource_id} not found"
            )
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to fetch user {resource_id}: {str(e)}"
            )

    elif resource_type == "knowledge_base":
        from app.models.db_models import KnowledgeBaseDB
        from app.core.database import AsyncSessionLocal
        try:
            async with AsyncSessionLocal() as session:
                int_id = int(resource_id)
                stmt = select(KnowledgeBaseDB).where(KnowledgeBaseDB.id == int_id)
                result = await session.execute(stmt)
                resource = result.scalar_one_or_none()
            if not resource:
                raise FileNotFoundError
            owner_id = resource.created_by
            actual_tenant_id = resource.customer_id
        except (ValueError, FileNotFoundError):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Knowledge base {resource_id} not found"
            )
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to fetch knowledge base {resource_id}: {str(e)}"
            )

    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported resource type: {resource_type}"
        )

    # Check permissions
    # 1. System Admin check
    if current_user.role == "system_admin" or current_user.role_type == "system_admin" or "*:*:*" in (current_user.permissions or []):
        return resource

    # 2. Tenant check (admin or tenant member)
    is_tenant_member = (
        actual_tenant_id is not None 
        and current_user.customer_id is not None 
        and str(actual_tenant_id) == str(current_user.customer_id)
    )

    if is_tenant_member:
        if resource_type in ("workflow", "knowledge_base"):
            # Any tenant member (admin or standard user) has access
            return resource
        elif resource_type == "user":
            # For user resources, only tenant admin has access to other users' profiles
            if current_user.role in ("admin", "tenant_admin") or current_user.role_type in ("admin", "tenant_admin"):
                return resource

    # 3. User Owner check
    if owner_id is not None and current_user.id is not None and str(owner_id) == str(current_user.id):
        return resource

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Access denied: You must be the owner, a tenant admin, or a system admin to perform this action.",
    )





# @staticmethod
# def require_user_owner_tenant_admin_system_admin(resource_id:str,resource_type:str):
#     owner_id = None
#     actual_tenant_id = None
#     if resource_type == "workflow":
#         from app.workflows.store import get_workflow
#         workflow = get_workflow(resource_id)
#         owner_id = workflow.owner_id
#         actual_tenant_id = workflow.customer_id
#     # elif resource_type == "node":
#     #     from app.applications.store import get_application
#     #     application = get_application(resource_id)
#     #     owner_id = application.owner_id
#     #     actual_tenant_id = application.customer_id
#     # elif resource_type == "user":
#     #     from app.deployments.store import get_deployment
#     #     deployment = get_deployment(resource_id)
#     #     owner_id = deployment.owner_id
#     #     actual_tenant_id = deployment.customer_id

#     user_state = request.state.user
#     role = user_state.get("role")
#     curr_user_id = user_state.get("id")
#     tenant = user_state.get("tenant")

#     # 1. System Admin check
#     if role == "system_admin":
#         return

#     # 2. Tenant Admin check
#     if role == "admin" and actual_tenant_id is not None and tenant is not None and str(actual_tenant_id) == str(tenant):
#         return

#     # 3. User Owner check
#     if owner_id is not None and curr_user_id is not None and str(owner_id) == str(curr_user_id):
#         return

#     raise HTTPException(
#         status_code=status.HTTP_403_FORBIDDEN,
#         detail="Access denied: You must be the owner, a tenant admin, or a system admin to perform this action.",
#     )

async def require_system_admin(current_user: User = Depends(get_current_user)) -> User:
    if (
        (current_user.role or "").lower() != "system_admin"
        and (current_user.role_type or "").lower() != "system_admin"
        and "*:*:*" not in (current_user.permissions or [])
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="System Admin privileges required",
        )
    return current_user


async def require_admin(current_user: User = Depends(get_current_user)) -> User:
    user_role = (current_user.role or "").lower()
    role_type = (current_user.role_type or "").lower()
    permissions = current_user.permissions or []
    if (
        user_role in ["admin", "tenant_admin", "system_admin"]
        or role_type in ["admin", "tenant_admin", "system_admin"]
        or "*:*:*" in permissions
        or "admin:*:*" in permissions
    ):
        return current_user
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Admin privileges required",
    )


async def require_admin_or_system_admin(current_user: User = Depends(get_current_user)) -> User:
    user_role = (current_user.role or "").lower()
    role_type = (current_user.role_type or "").lower()
    permissions = current_user.permissions or []

    if (
        user_role in ["admin", "system_admin", "tenant_admin"]
        or role_type in ["admin", "system_admin", "tenant_admin"]
        or "*:*:*" in permissions
        or "admin:*:*" in permissions
        or "tenant:admin:*" in permissions
        or any(p.startswith("admin:") for p in permissions)
    ):
        return current_user

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Admin privileges required",
    )

require_resource_access = _require_resource_access

@staticmethod
def require_tenant(user: User) -> int:
    if user.customer_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User is not associated with a customer tenant.",
        )

    return user.customer_id


async def verify_node_tenant_access(
    node_name: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
) -> User:
    """
    FastAPI dependency to verify node tenant authorization.
    Super admin bypasses check. For tenant admin and users, verifies CustomerNodeDB assignment and enablement.
    """
    if current_user.role == "system_admin" or current_user.role_type == "system_admin":
        return current_user

    if current_user.customer_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User is not associated with a customer tenant."
        )

    from app.models.db_models import CustomerNodeDB, NodeDB
    stmt = select(CustomerNodeDB.is_enabled).where(
        CustomerNodeDB.customer_id == current_user.customer_id,
        CustomerNodeDB.node_name == node_name
    )
    is_node_enabled = (await db.execute(stmt)).scalar_one_or_none()

    if not is_node_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Node '{node_name}' is disabled or not assigned to your tenant."
        )

    # STORY-AGENT-002: Parent Base Node entitlement cascade for Configured Tools
    node_meta = (
        await db.execute(
            select(NodeDB.is_configured_tool, NodeDB.parent_node_name).where(NodeDB.name == node_name)
        )
    ).one_or_none()
    if node_meta and node_meta[0] and node_meta[1]:
        parent_enabled = (
            await db.execute(
                select(CustomerNodeDB.is_enabled).where(
                    CustomerNodeDB.customer_id == current_user.customer_id,
                    CustomerNodeDB.node_name == str(node_meta[1]),
                )
            )
        ).scalar_one_or_none()
        if not parent_enabled:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Parent Base Tool '{node_meta[1]}' is disabled or not assigned to your tenant.",
            )

    return current_user


