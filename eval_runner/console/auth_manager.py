import importlib
import json
import logging
import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from agentv_runtime.discovery import get_registered_extension
from agentv_runtime.scope import (
    ScopePolicy,
    ScopeToken,
    get_active_scope_policy as _get_runtime_scope_policy,
    set_active_scope_policy as _set_runtime_scope_policy,
)
from eval_runner.interfaces.auth import AuthorizationBackend, AuthPrincipal
from eval_runner.runtime_services import resolve_authorization_backend

logger = logging.getLogger(__name__)


class Permission:
    """
    Standard Granular Permission Nodes for the AES Evaluation Harness (Strict PBAC).
    Enterprise plugins can define custom strings (e.g., "billing:admin").
    """

    # 1. Read-Only Nodes
    SCENARIOS_READ = "scenarios:read"
    RUNS_READ = "runs:read"
    DOCS_READ = "docs:read"
    DEBUG_READ = "debugger:read"
    IDENTITY_READ = "identity:read"

    # 2. Operator Nodes (Execution)
    EVAL_TRIGGER = "eval:trigger"
    DEMO_EXECUTE = "demo:execute"
    INDEX_REFRESH = "index:refresh"
    DEBUG_EVENT = "debugger:event"
    CERTIFY_WRITE = "certify:write"
    HITL_RESOLVE = "hitl:resolve"
    RUNS_WRITE = "runs:write"
    EXTENSIONS_RUN = "extensions:run"

    # 3. Admin Nodes (Destructive / Config)
    SCENARIOS_WRITE = "scenarios:write"
    SCENARIOS_DELETE = "scenarios:delete"
    DEBUG_RESET = "debugger:reset"
    SYSTEM_CONFIG = "system:config"

    @classmethod
    def ADMIN(cls) -> list[str]:
        """Authoritative set of all granular permission nodes (AgentV v1.6.0 Standard)."""
        return [
            cls.SCENARIOS_READ,
            cls.RUNS_READ,
            cls.DOCS_READ,
            cls.DEBUG_READ,
            cls.IDENTITY_READ,
            cls.EVAL_TRIGGER,
            cls.DEMO_EXECUTE,
            cls.INDEX_REFRESH,
            cls.DEBUG_EVENT,
            cls.CERTIFY_WRITE,
            cls.HITL_RESOLVE,
            cls.RUNS_WRITE,
            cls.EXTENSIONS_RUN,
            cls.SCENARIOS_WRITE,
            cls.SCENARIOS_DELETE,
            cls.DEBUG_RESET,
            cls.SYSTEM_CONFIG,
        ]


CONTEXT_VERSION = "2"
CONTEXT_FIELDS = ("org_id", "tenant_id", "workspace_id", "active_environment")


def get_active_scope_policy() -> ScopePolicy:
    """Return scope governance supplied by the active authorization backend."""
    return _get_runtime_scope_policy()


def set_active_scope_policy(policy: ScopePolicy | None) -> None:
    """Explicitly override scope governance for tests or embedding applications."""
    _set_runtime_scope_policy(policy)


def normalize_entitlements(user: dict) -> dict:
    """Return a fail-closed, provider-owned normalized principal.

    A principal without any context claims is a valid unscoped service
    principal. When explicit CP v2 entitlement claims are provided, the v2
    contract is mandatory. When a generic context dictionary is provided,
    its key-values are normalized as opaque scope tags.
    """
    has_cp_v2_claims = "context_version" in user or "authorized_contexts" in user
    has_legacy_context = any(k in user for k in CONTEXT_FIELDS)

    # 1. Generic principal with opaque context or unscoped
    if not has_cp_v2_claims and not has_legacy_context:
        context = user.get("context")
        if context is not None:
            if not isinstance(context, dict) or any(
                not isinstance(k, str) or not isinstance(v, str) or not k or not v
                for k, v in context.items()
            ):
                raise ValueError("invalid active entitlement context")
            result = dict(user)
            result["context"] = dict(context)
            return result
        return dict(user)

    version = user.get("context_version")
    context = user.get("context")
    entries = user.get("authorized_contexts")
    if context is None and has_legacy_context:
        context = {field: user.get(field) for field in CONTEXT_FIELDS}
    if entries is None and has_legacy_context:
        entries = [
            {
                "org_id": context.get("org_id"),
                "tenant_id": context.get("tenant_id"),
                "workspace_id": context.get("workspace_id"),
                "environments": [context.get("active_environment")],
            }
        ]
        version = version or CONTEXT_VERSION
    if (
        version != CONTEXT_VERSION
        or not isinstance(context, dict)
        or not isinstance(entries, list)
        or not entries
    ):
        raise ValueError("invalid configured principal entitlements")
    if set(context) != set(CONTEXT_FIELDS) or any(
        not isinstance(context[k], str) or not context[k] for k in CONTEXT_FIELDS
    ):
        raise ValueError("invalid active entitlement context")
    normalized_entries = []
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {
            "org_id",
            "tenant_id",
            "workspace_id",
            "environments",
        }:
            raise ValueError("malformed authorized context")
        key = tuple(entry.get(k) for k in CONTEXT_FIELDS[:-1])
        environments = entry.get("environments")
        if (
            key in seen
            or any(not isinstance(v, str) or not v for v in key)
            or not isinstance(environments, list)
            or not environments
            or any(not isinstance(v, str) or not v for v in environments)
            or len(set(environments)) != len(environments)
        ):
            raise ValueError("duplicate or malformed authorized context")
        seen.add(key)
        normalized_entries.append(
            {**{k: entry[k] for k in CONTEXT_FIELDS[:-1]}, "environments": list(environments)}
        )
    active_key = tuple(context[k] for k in CONTEXT_FIELDS[:-1])
    match = next(
        (
            entry
            for entry in normalized_entries
            if tuple(entry[k] for k in CONTEXT_FIELDS[:-1]) == active_key
        ),
        None,
    )
    if match is None or context["active_environment"] not in match["environments"]:
        raise ValueError("active context is not authorized")
    result = dict(user)
    result.update(context)
    result.update(
        {
            "context_version": CONTEXT_VERSION,
            "context": dict(context),
            "authorized_contexts": normalized_entries,
        }
    )
    return result


class AuthManager(ABC):
    """Base interface for authentication and PBAC integration."""

    @abstractmethod
    def authenticate(self, credentials: str) -> dict | None:
        """Verify credentials and return a user profile (id, name, permissions)."""
        pass

    @abstractmethod
    def verify_token(self, token: str) -> dict | None:
        """Verify OAuth2/OIDC JWT Bearer token."""
        pass

    @abstractmethod
    def has_permission(self, user: dict, permission_node: str) -> bool:
        """Check if a user has the required granular permission node."""
        pass

    def get_service_credential(self) -> str | None:
        return None

    def get_authorization_backend(self) -> AuthorizationBackend | None:
        """Return the active AuthorizationBackend governing this provider, if any."""
        return None


class StaticKeyProvider(AuthManager):
    """Default OSS provider: Single Master/Root Key maps to explicit granular nodes."""

    def __init__(self, key: str, backend: AuthorizationBackend | None = None):
        from .. import config

        self.key = key
        self.backend = (
            backend if backend is not None else resolve_authorization_backend(master_key=key)
        )
        self._uses_configured_backend = (
            backend is not None
            or get_registered_extension("authorization_backends") is not None
            or any((config.OIDC_JWKS_URL, config.OIDC_ISSUER, config.OIDC_AUDIENCE))
        )
        if not self._uses_configured_backend:
            self._register_demo_principals()

    def get_authorization_backend(self) -> AuthorizationBackend:
        """Expose the sole identity and permission authority."""
        return self.backend

    def _register_demo_principals(self) -> None:
        """Load explicit local demo identities only when demo mode is enabled.

        This deliberately is not a production identity source: each credential
        is registered in the in-memory reference backend at startup and all
        tenant/workspace/environment claims originate from that verified
        principal, never a Console request.
        """
        from .. import config

        fixture_path = os.getenv("AGENTV_DEMO_IDENTITIES_FILE", "").strip()
        if not getattr(config, "ENABLE_DEMO", False) or not fixture_path:
            return
        if not callable(getattr(self.backend, "register_key", None)):
            return

        try:
            payload = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
            principals = payload.get("principals", [])
            if not isinstance(principals, list):
                raise ValueError("'principals' must be a list")
            for item in principals:
                if not isinstance(item, dict):
                    raise ValueError("each principal must be an object")
                api_key = str(item["api_key"])
                principal_id = str(item["id"])
                permissions = item.get("permissions", [])
                roles = item.get("roles", [])
                if not isinstance(permissions, list) or not isinstance(roles, list):
                    raise ValueError("permissions and roles must be lists")
                metadata = {
                    claim: item[claim]
                    for claim in (
                        "name",
                        "email",
                        "role",
                        "roles",
                        "org_id",
                        "tenant_id",
                        "workspace_id",
                        "active_environment",
                        "context_version",
                        "context",
                        "authorized_contexts",
                    )
                    if item.get(claim) is not None
                }
                self.backend.register_key(
                    api_key,
                    principal_id=principal_id,
                    roles=[str(role) for role in roles],
                    permissions=[str(permission) for permission in permissions],
                    metadata=metadata,
                )
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Invalid demo identity fixture: {fixture_path}") from exc

    def authenticate(self, credentials: str) -> dict | None:
        if not isinstance(credentials, str) or not credentials:
            return None
        try:
            principal = self.backend.validate_token(credentials)
            if not isinstance(principal, AuthPrincipal):
                return None
            if (
                not isinstance(principal.principal_id, str)
                or not principal.principal_id
                or not isinstance(principal.metadata, dict)
                or not isinstance(principal.permissions, list)
                or not isinstance(principal.roles, list)
                or any(not isinstance(p, str) or not p for p in principal.permissions)
                or any(not isinstance(r, str) or not r for r in principal.roles)
            ):
                return None
            user = {
                **principal.metadata,
                "id": principal.principal_id,
                "name": principal.metadata.get("name", principal.principal_id),
                "permissions": list(principal.permissions),
                "roles": list(principal.roles),
                "type": principal.metadata.get("type", "backend-auth"),
            }
            if (
                not self._uses_configured_backend
                and user["type"] == "static-root"
                and "*" in user["permissions"]
            ):
                user["permissions"] = Permission.ADMIN()
            for claim in ("context_version", "context", "authorized_contexts"):
                value = getattr(principal, claim, None)
                if value is not None:
                    user[claim] = value
            return normalize_entitlements(user)
        except Exception:
            # Denial, malformed provider data and outages all fail closed.
            logger.debug("authenticate failed", extra={"operation": "authenticate"}, exc_info=True)
            return None

    def verify_token(self, token: str) -> dict | None:
        """Bearer and API credentials use the same configured authority."""
        return self.authenticate(token)

    def has_permission(self, user: dict, permission_node: str) -> bool:
        try:
            user = normalize_entitlements(user)
            permissions = user.get("permissions", [])
            roles = user.get("roles", [])
            user_id = user.get("id") or user.get("principal_id") or "user"
            if isinstance(roles, str):
                roles = [roles]
            if (
                not isinstance(user_id, str)
                or not user_id
                or not isinstance(permissions, list)
                or not isinstance(roles, list)
                or any(not isinstance(p, str) or not p for p in permissions)
                or any(not isinstance(r, str) or not r for r in roles)
            ):
                return False
            principal = AuthPrincipal(
                principal_id=user_id,
                roles=roles,
                permissions=permissions,
                metadata=dict(user),
                context_version=user.get("context_version"),
                context=user.get("context"),
                authorized_contexts=user.get("authorized_contexts"),
            )
            return self.backend.check_permission(principal, permission_node, "") is True
        except Exception:
            logger.debug(
                "has_permission failed", extra={"operation": "has_permission"}, exc_info=True
            )
            return False

    def get_service_credential(self) -> str | None:
        try:
            credential = self.backend.get_service_credential()
            return credential if isinstance(credential, str) and credential else None
        except Exception:
            logger.debug(
                "get_service_credential failed",
                extra={"operation": "get_service_credential"},
                exc_info=True,
            )
            return None


_configured_authorization_backend: AuthorizationBackend | None = None
_AUTHORIZATION_BACKEND_FACTORY_ENV = "AGENTV_AUTHORIZATION_BACKEND_FACTORY"


def register_authorization_backend(backend: AuthorizationBackend | None) -> None:
    """Explicit bootstrap seam for a configured non-OIDC authorization backend."""
    global _configured_authorization_backend
    _configured_authorization_backend = backend


def has_configured_authorization_backend() -> bool:
    """Returns True if a non-default authorization backend has been registered or configured."""
    return _configured_authorization_backend is not None or bool(
        os.getenv(_AUTHORIZATION_BACKEND_FACTORY_ENV, "").strip()
    )


def _load_configured_authorization_backend(factory_spec: str) -> AuthorizationBackend:
    """Load a deployment-configured backend factory without accepting request input."""
    module_name, separator, factory_name = factory_spec.rpartition(":")
    if not separator or not module_name or not factory_name:
        raise RuntimeError(f"{_AUTHORIZATION_BACKEND_FACTORY_ENV} must be 'package.module:factory'")
    try:
        module = importlib.import_module(module_name)
        factory = getattr(module, factory_name)
    except (ImportError, AttributeError) as exc:
        raise RuntimeError(
            f"Unable to load {_AUTHORIZATION_BACKEND_FACTORY_ENV}={factory_spec!r}"
        ) from exc
    if not callable(factory):
        raise RuntimeError(
            f"{_AUTHORIZATION_BACKEND_FACTORY_ENV} factory {factory_spec!r} is not callable"
        )
    try:
        backend = factory()
    except TypeError as exc:
        raise RuntimeError(
            f"{_AUTHORIZATION_BACKEND_FACTORY_ENV} factory must be callable with no arguments"
        ) from exc
    if not isinstance(backend, AuthorizationBackend):
        raise RuntimeError(
            f"{_AUTHORIZATION_BACKEND_FACTORY_ENV} factory must return an AuthorizationBackend"
        )
    return backend


def get_auth_provider() -> AuthManager:
    """Factory method to retrieve the active Auth Provider."""
    from .. import config

    # Ensure environment is loaded for the API key
    # Industrial Hardening: Prefer dedicated SERVICE_API_KEY for programmatic access
    backend = _configured_authorization_backend
    if backend is None:
        factory_spec = os.getenv(_AUTHORIZATION_BACKEND_FACTORY_ENV, "").strip()
        backend = _load_configured_authorization_backend(factory_spec) if factory_spec else None
    return StaticKeyProvider(config.SERVICE_API_KEY, backend=backend)


def verified_principal_can(principal, permission, scope, *, provider=None) -> bool:
    """Evaluate a permission against the same scope policy and provider on both transports."""
    policy = get_active_scope_policy()
    allows_permission = getattr(policy, "allows_permission", None)
    decision = (
        allows_permission(principal, permission, scope) if callable(allows_permission) else None
    )
    if decision is not None:
        return decision is True
    return (provider or get_auth_provider()).has_permission(principal, permission) is True


def authenticate_cli_principal(permission):
    """Authenticate an explicitly supplied existing bearer token or API key."""
    import getpass
    import sys
    import warnings

    if not sys.stdin.isatty():
        raise PermissionError("An interactive credential is required for this CLI action")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            credential = getpass.getpass("Bearer token or API key: ")
    except (EOFError, OSError, getpass.GetPassWarning) as exc:
        raise PermissionError("An authenticated principal is required") from exc
    provider = get_auth_provider()
    principal = provider.authenticate(credential)
    if not principal:
        raise PermissionError("An authenticated principal is required")
    policy = get_active_scope_policy()
    scope = policy.resolve_scope(principal)
    if scope is None or (policy.is_scope_mandatory() and not scope.tags):
        raise PermissionError("An authorized execution scope is required")
    if not verified_principal_can(principal, permission, scope, provider=provider):
        raise PermissionError(f"Principal lacks permission '{permission}'")
    return principal, scope


def is_human_reviewer(principal) -> bool:
    """Require a positive user identity signal from the authenticated provider."""
    grant = principal.get("gty") or principal.get("grant_type")
    kind = principal.get("principal_type") or principal.get("type")
    if not isinstance(kind, str) or (grant is not None and not isinstance(grant, str)):
        return False
    if grant in {"client-credentials", "client_credentials"} or kind in {
        "service",
        "service-account",
        "service_account",
        "static-root",
        "machine",
        "api-key",
    }:
        return False
    return kind in {"human", "user"} or (
        principal.get("type") == "oidc-sso" and principal.get("email_verified") is True
    )


def extract_credentials_from_context(headers: dict, args: dict) -> tuple[str | None, str | None]:
    """
    Extracts Bearer token and/or API Key from headers and query parameters.
    Returns (bearer_token, api_key).
    """

    # Case-insensitive header helper
    def get_header(name: str) -> str | None:
        name_lower = name.lower()
        for k, v in headers.items():
            if k.lower() == name_lower:
                return v
        return None

    auth_header = get_header("Authorization")
    bearer_token = None
    if auth_header and auth_header.startswith("Bearer "):
        bearer_token = auth_header[7:].strip()

    api_key = get_header("X-AES-API-KEY") or get_header("X-API-Key") or args.get("apiKey")
    if api_key:
        api_key = api_key.strip()

    return bearer_token, api_key


def require_permission(
    permission_node: str | list[str] | tuple[str, ...] | dict[str, Any],
):
    """
    Unified decorator for Session-based (Browser) and Header-based (CLI) Auth.
    Supports granular permission nodes via Strict PBAC logic.
    """
    from functools import wraps

    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            import os

            from flask import jsonify, request, session

            if os.getenv("AGENTV_TEST_AUTH_BYPASS") == "1":
                from .. import config

                if config.is_production():
                    raise RuntimeError(
                        "AGENTV_TEST_AUTH_BYPASS is strictly prohibited in production environments."
                    )
                from flask import g

                from agentv_runtime.scope import ScopeToken

                if getattr(g, "runtime_scope", None) is None:
                    g.runtime_scope = ScopeToken.from_tags({}, is_system=True)
                if getattr(g, "runtime_context", None) is None:
                    g.runtime_context = {}
                return f(*args, **kwargs)

            # Resolve effective permission nodes (string, sequence, or method-keyed dict)
            if isinstance(permission_node, dict):
                method_node = permission_node.get(request.method, permission_node.get("DEFAULT"))
            else:
                method_node = permission_node

            if isinstance(method_node, str):
                required_nodes = [method_node]
            elif isinstance(method_node, (list, tuple, set)):
                required_nodes = list(method_node)
            else:
                required_nodes = []

            primary_node = required_nodes[0] if required_nodes else ""

            def _req_identity(principal: dict | None) -> str:
                parts = []
                if principal:
                    p_id = (
                        principal.get("id")
                        or principal.get("name")
                        or principal.get("username")
                        or principal.get("principal_id")
                    )
                    if p_id:
                        parts.append(f"principal={p_id}")
                client_ip = (
                    request.headers.get("X-Forwarded-For") or request.remote_addr or "unknown"
                )
                parts.append(f"ip={client_ip}")
                req_id = request.headers.get("X-Request-ID")
                if req_id:
                    parts.append(f"req_id={req_id}")
                return ", ".join(parts)

            # Debug-level diagnostic: respects log level and prevents stdout flooding
            logger.debug(
                "[Auth] Checking permission '%s' for %s %s (%s)",
                primary_node,
                request.method,
                request.path,
                _req_identity(session.get("user")),
            )
            provider = get_auth_provider()
            user = session.get("user")

            def bind_verified_scope(principal: dict) -> bool:
                """Bind the verified context and scope for Console data routes."""
                from flask import g

                policy = get_active_scope_policy()
                has_enterprise_claims = any(
                    k in principal for k in ("context_version", "context", "authorized_contexts")
                ) or any(k in principal for k in CONTEXT_FIELDS)

                if has_enterprise_claims:
                    try:
                        normalized = normalize_entitlements(principal)
                    except ValueError:
                        return False
                else:
                    normalized = dict(principal)

                scope = policy.resolve_scope(normalized)
                if scope is None and policy.is_scope_mandatory():
                    return False

                g.verified_principal = normalized
                g.runtime_scope = scope
                if scope is not None and scope.tags:
                    g.runtime_context = dict(scope.tags)
                elif isinstance(normalized.get("context"), dict) and normalized["context"]:
                    g.runtime_context = dict(normalized["context"])
                else:
                    g.runtime_context = None
                return True

            def check_user_permission(principal: dict) -> bool:
                """Delegate permission checking to active ScopePolicy, deferring to AuthProvider."""
                from flask import g

                scope = getattr(g, "runtime_scope", None)
                return any(
                    verified_principal_can(principal, node, scope, provider=provider)
                    for node in required_nodes
                )

            # NOTE: No implicit localhost trust, even in demo mode.
            # All API access — including local developer setups — requires a valid
            # session or bearer token. Set DASHBOARD_API_KEY for local development.
            # This block intentionally left without a localhost shortcut.

            # 1. Check Session (Browser UI)
            if user:
                if not bind_verified_scope(user):
                    logger.warning(
                        "[Auth] 403 Forbidden - Missing active authorized context for %s %s (%s)",
                        request.method,
                        request.path,
                        _req_identity(user),
                    )
                    return jsonify({"error": "An active authorized context is required."}), 403
                if check_user_permission(user):
                    logger.debug(
                        "[Auth] Permission '%s' authorized for %s %s (%s)",
                        primary_node,
                        request.method,
                        request.path,
                        _req_identity(user),
                    )
                    return f(*args, **kwargs)
                print(
                    f"   [Auth] 403 Forbidden - Permission '{primary_node}' required for "
                    f"{request.method} {request.path} ({_req_identity(user)})",
                    flush=True,
                )
                logger.warning(
                    "[Auth] 403 Forbidden - Permission '%s' required for %s %s (%s)",
                    primary_node,
                    request.method,
                    request.path,
                    _req_identity(user),
                )
                return jsonify({"error": f"Forbidden: Permission '{primary_node}' required"}), 403

            # 2. Check Header or Query (CLI / Debug Support)
            bearer_token, api_key = extract_credentials_from_context(
                dict(request.headers), dict(request.args)
            )

            if bearer_token:
                user = provider.verify_token(bearer_token)
                if user:
                    if not bind_verified_scope(user):
                        logger.warning(
                            "[Auth] 403 Forbidden - Missing active authorized context "
                            "for %s %s (%s)",
                            request.method,
                            request.path,
                            _req_identity(user),
                        )
                        return jsonify({"error": "An active authorized context is required."}), 403
                    if check_user_permission(user):
                        logger.debug(
                            "[Auth] Permission '%s' authorized for %s %s (%s)",
                            primary_node,
                            request.method,
                            request.path,
                            _req_identity(user),
                        )
                        return f(*args, **kwargs)
                    print(
                        f"   [Auth] 403 Forbidden - Permission '{primary_node}' required for "
                        f"{request.method} {request.path} ({_req_identity(user)})",
                        flush=True,
                    )
                    logger.warning(
                        "[Auth] 403 Forbidden - Permission '%s' required for %s %s (%s)",
                        primary_node,
                        request.method,
                        request.path,
                        _req_identity(user),
                    )
                    return jsonify(
                        {"error": f"Forbidden: Permission '{primary_node}' required"}
                    ), 403

            elif api_key:
                user = provider.authenticate(api_key)
                if user:
                    if not bind_verified_scope(user):
                        logger.warning(
                            "[Auth] 403 Forbidden - Missing active authorized "
                            "context for %s %s (%s)",
                            request.method,
                            request.path,
                            _req_identity(user),
                        )
                        return jsonify({"error": "An active authorized context is required."}), 403
                    if check_user_permission(user):
                        logger.debug(
                            "[Auth] Permission '%s' authorized for %s %s (%s)",
                            primary_node,
                            request.method,
                            request.path,
                            _req_identity(user),
                        )
                        return f(*args, **kwargs)
                    print(
                        f"   [Auth] 403 Forbidden - Permission '{primary_node}' required for "
                        f"{request.method} {request.path} ({_req_identity(user)})",
                        flush=True,
                    )
                    logger.warning(
                        "[Auth] 403 Forbidden - Permission '%s' required for %s %s (%s)",
                        primary_node,
                        request.method,
                        request.path,
                        _req_identity(user),
                    )
                    return jsonify(
                        {"error": f"Forbidden: Permission '{primary_node}' required"}
                    ), 403

            req_id_str = _req_identity(None)
            if not bearer_token and not api_key and not user:
                print(
                    f"   [Auth] 401 Unauthorized - No session and no key "
                    f"(Node: {primary_node}, Method: {request.method}, Path: {request.path}, "
                    f"{req_id_str})",
                    flush=True,
                )
            elif api_key and not user:
                # Safe Diagnostic: log the length and a hint of the key (first 4 chars)
                key_hint = f"{api_key[:4]}...{api_key[-4:]}" if len(api_key) > 8 else "***"
                print(
                    f"   [Auth] 401 Unauthorized - Invalid key: {key_hint} "
                    f"(Len: {len(api_key)}, Node: {primary_node}, Method: {request.method}, "
                    f"Path: {request.path}, {req_id_str})",
                    flush=True,
                )
            else:
                print(
                    f"   [Auth] 401 Unauthorized - Invalid Bearer Token for "
                    f"{request.method} {request.path} ({req_id_str})",
                    flush=True,
                )

            return jsonify({"error": "Unauthorized: Invalid or missing API Key"}), 401

        return decorated_function

    return decorator


def active_runtime_context() -> dict[str, str] | None:
    """Return the request-bound verified context, never request presentation data."""
    from flask import g

    context = getattr(g, "runtime_context", None)
    return dict(context) if isinstance(context, dict) else None


def active_runtime_scope() -> ScopeToken | None:
    """Return the request-bound verified ScopeToken, if any."""
    from flask import g

    return getattr(g, "runtime_scope", None)


def context_allows_record(record: dict, context: dict[str, str] | None) -> bool:
    """Non-enumerating scope test for a stored Runtime object."""
    if context is None:
        return True
    if not isinstance(record, dict):
        return False
    if record.get("scope_digest") and context:
        expected_digest = ScopeToken.from_tags(context).digest
        if record["scope_digest"] == expected_digest:
            return True
    source = record.get("context")
    if not isinstance(source, dict) or not source:
        metadata = record.get("metadata")
        metadata_scope = metadata.get("runtime_context") if isinstance(metadata, dict) else None
        source = metadata_scope if isinstance(metadata_scope, dict) else record
    return all(source.get(k) == v for k, v in context.items())


def require_sse_permission(permission_node: str):
    """Authorize an SSE route without accepting credentials or tenant scope in its URL.

    Same-origin ``EventSource`` reconnects authenticate through the HttpOnly
    Console session cookie.  Non-browser clients may use normal headers, but
    URL credentials and presentation tenant context are categorically refused.
    ``Last-Event-ID`` remains the replay authority.
    """

    from functools import wraps

    from flask import jsonify, request

    forbidden_query_keys = {
        "token",
        "access_token",
        "authorization",
        "apiKey",
        "api_key",
        "tenant_id",
        "org_id",
        "workspace_id",
        "active_environment",
        "environment",
    }

    def decorator(f):
        @wraps(f)
        @require_permission(permission_node)
        def decorated_function(*args, **kwargs):
            if forbidden_query_keys.intersection(request.args.keys()):
                return jsonify(
                    {"error": "SSE credentials and tenant context must not be sent in the URL"}
                ), 400
            return f(*args, **kwargs)

        return decorated_function

    return decorator
