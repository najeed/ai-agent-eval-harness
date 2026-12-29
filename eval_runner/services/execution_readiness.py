"""Transport-independent execution prerequisites evaluated at launch."""

import http.client
import ipaddress
import logging
import os
import shlex
import shutil
import socket
import time as _time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_PRIVATE_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Treat redirects as failed readiness probes rather than following them."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        return None


class UnsafeProbeDestination(ValueError):
    """The probe cannot establish an approved network destination."""


def _assert_safe_probe_destination(url: str) -> tuple[str, ...]:
    """Block SSRF probe targets unless the host is explicitly allowlisted."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise UnsafeProbeDestination("readiness probe requires an absolute HTTP(S) URL")
    if parsed.username or parsed.password:
        raise UnsafeProbeDestination("readiness probe URLs must not include credentials")
    host = parsed.hostname.lower()
    allowed_hosts = {
        candidate.strip().lower()
        for candidate in os.getenv("AGENTV_AGENT_PROBE_ALLOWED_HOSTS", "").split(",")
        if candidate.strip()
    }
    if host in allowed_hosts:
        return ()
    try:
        addresses = socket.getaddrinfo(
            host,
            parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except (OSError, ValueError) as exc:
        raise UnsafeProbeDestination(
            f"readiness probe DNS resolution failed for '{host}': {exc}"
        ) from exc
    resolved = tuple(dict.fromkeys(result[4][0] for result in addresses))
    if not resolved:
        raise UnsafeProbeDestination(f"readiness probe has no approved address for '{host}'")
    for address in resolved:
        ip = ipaddress.ip_address(address)
        if (
            not ip.is_global
            or ip.is_multicast
            or any(ip in network for network in _PRIVATE_NETWORKS)
        ):
            raise UnsafeProbeDestination(
                f"readiness probe target '{host}' resolves to blocked address '{address}'; "
                "set AGENTV_AGENT_PROBE_ALLOWED_HOSTS for an approved private target"
            )
    return resolved


def _open_readiness_probe(request_obj: urllib.request.Request, timeout: float):
    """Pin checked addresses while retaining the configured Host and TLS identity."""
    addresses = _assert_safe_probe_destination(request_obj.full_url)

    def connect(address, connect_timeout, source_address=None):
        hostname, port = address
        if not addresses:
            return socket.create_connection((hostname, port), connect_timeout, source_address)
        deadline = _time.monotonic() + timeout
        last_error = TimeoutError("Readiness connection timed out")
        for ip in addresses:
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                break
            try:
                return socket.create_connection((ip, port), remaining, source_address)
            except OSError as exc:
                last_error = exc
        raise last_error

    def connection_factory(connection_class):
        def factory(host, **kwargs):
            connection = connection_class(host, **kwargs)
            connection._create_connection = connect
            return connection

        return factory

    class DirectHTTP(urllib.request.HTTPHandler):
        def http_open(self, request):
            return self.do_open(connection_factory(http.client.HTTPConnection), request)

    class DirectHTTPS(urllib.request.HTTPSHandler):
        def https_open(self, request):
            return self.do_open(connection_factory(http.client.HTTPSConnection), request)

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect, DirectHTTP, DirectHTTPS
    )
    return opener.open(request_obj, timeout=timeout)


def _is_custom_injected_adapter(
    proto_base: str, injected_adapters: Mapping[str, Any] | None
) -> bool:
    """Return True when the runner injects a non-native in-process adapter for proto_base."""
    if not isinstance(injected_adapters, Mapping):
        return False
    adapter = injected_adapters.get(proto_base)
    if not callable(adapter):
        return False
    module = getattr(adapter, "__module__", "")
    name = getattr(adapter, "__name__", "")
    return not (
        module == "eval_runner.adapters"
        and name in {"http_adapter", "sse_http_adapter", "socket_adapter"}
    )


def evaluate_execution_checks(
    agent_config: dict[str, Any],
    scenario: dict[str, Any] | None,
    *,
    injected_adapters: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Check executable agent configuration and available simulator infrastructure."""
    from eval_runner import config
    from eval_runner.simulators import get_simulator_registry, scenario_relevant_shims

    checks: list[dict[str, Any]] = []
    # 2. Agent Endpoint Probe
    endpoint = agent_config.get("endpoint") or agent_config.get("url") or ""
    proto = str(agent_config.get("protocol", "http_rest")).lower()
    proto_base = proto.split(":")[0]

    agent_check = {"name": "Agent Endpoint", "protocol": proto, "endpoint": endpoint}

    _network_protocols = {
        "http",
        "http_rest",
        "openapi",
        "custom",
        "openai_assistants",
        "crewai",
        "langgraph",
        "langchain",
        "autogen",
        "ag2",
        "ollama",
        "sse",
        "socket",
    }

    if not endpoint:
        if proto_base in ("stdio", "in_process", "local"):
            agent_check.update(
                {
                    "status": "WARNING",
                    "tier": "CONFIGURED",
                    "message": (
                        f"Agent protocol '{proto}' uses local execution "
                        "and is unverified by a preflight probe."
                    ),
                }
            )
        else:
            agent_check.update(
                {
                    "status": "FAILED",
                    "tier": "CONFIGURED",
                    "message": "No endpoint configured for network agent. Execution blocked.",
                }
            )
    elif proto_base in ("stdio", "in_process", "local"):
        if proto_base == "in_process":
            agent_check.update(
                {
                    "status": "WARNING",
                    "tier": "CONFIGURED",
                    "message": (
                        f"Agent protocol '{proto}' uses in-process execution "
                        "and is unverified by a preflight probe."
                    ),
                }
            )
        else:
            raw_ep = str(endpoint).strip()
            parts = shlex.split(raw_ep, posix=os.name != "nt") if raw_ep else []
            exe = parts[0].strip(chr(34)) if parts else ""
            if exe and (shutil.which(exe) or Path(exe).exists()):
                agent_check.update(
                    {
                        "status": "PASSED",
                        "tier": "EXECUTABLE",
                        "message": f"Local/stdio executable '{exe}' resolved on host.",
                    }
                )
            else:
                agent_check.update(
                    {
                        "status": "FAILED",
                        "tier": "CONFIGURED",
                        "message": f"Configured local/stdio executable '{exe}' not found.",
                    }
                )
    elif proto_base in (
        "gemini",
        "google",
        "openai",
        "anthropic",
        "claude",
        "azure_openai",
        "mistral",
        "bedrock",
        "groq",
        "grok",
    ):
        key_env_vars = {
            "gemini": ["GOOGLE_API_KEY", "GEMINI_API_KEY"],
            "google": ["GOOGLE_API_KEY", "GEMINI_API_KEY"],
            "openai": ["OPENAI_API_KEY"],
            "anthropic": ["ANTHROPIC_API_KEY"],
            "claude": ["ANTHROPIC_API_KEY"],
            "azure_openai": ["AZURE_OPENAI_API_KEY"],
            "mistral": ["MISTRAL_API_KEY"],
            "bedrock": ["AWS_ACCESS_KEY_ID"],
            "groq": ["GROQ_API_KEY"],
            "grok": ["GROQ_API_KEY", "XAI_API_KEY"],
        }
        needed_vars = key_env_vars.get(proto_base, [])
        has_key = any(os.getenv(v) for v in needed_vars) if needed_vars else True
        if has_key:
            agent_check.update(
                {
                    "status": "PASSED",
                    "tier": "CONFIGURED",
                    "message": (
                        f"Agent provider '{proto}' credentials are configured; "
                        "authentication has not been verified by a provider probe."
                    ),
                }
            )
        else:
            agent_check.update(
                {
                    "status": "FAILED",
                    "tier": "CONFIGURED",
                    "message": (
                        f"Provider '{proto}' missing required environment variable "
                        f"({'/'.join(needed_vars)})."
                    ),
                }
            )
    elif _is_custom_injected_adapter(proto_base, injected_adapters):
        agent_check.update(
            {
                "status": "WARNING",
                "tier": "CONFIGURED",
                "message": (
                    f"Agent protocol '{proto}' uses an injected in-process adapter "
                    "and is unverified by a network preflight probe."
                ),
            }
        )
    elif proto_base in _network_protocols:
        # Attempt real HTTP HEAD probe with strict status code tiering
        t0 = _time.monotonic()
        probe_status = "FAILED"
        probe_tier = "CONFIGURED"
        probe_msg = ""
        try:
            parsed_ep = urllib.parse.urlparse(str(endpoint))
            endpoint_scheme = parsed_ep.scheme.lower()
            if endpoint_scheme not in ("http", "https"):
                agent_check["non_bypassable"] = True
                raise urllib.error.URLError(
                    f"Refused non-HTTP scheme '{endpoint_scheme or '(none)'}' "
                    "for connectivity probe"
                )
            # Resolve health probe URL: explicit configuration takes precedence over origin /health
            declared_health = agent_config.get("health_url")
            if not declared_health and agent_config.get("health_endpoint"):
                declared_health = urllib.parse.urljoin(endpoint, agent_config["health_endpoint"])

            health_url = declared_health or f"{parsed_ep.scheme}://{parsed_ep.netloc}/health"
            try:
                _assert_safe_probe_destination(str(endpoint))
                _assert_safe_probe_destination(str(health_url))
            except ValueError as exc:
                agent_check["non_bypassable"] = True
                raise ValueError(str(exc)) from exc
            req = urllib.request.Request(health_url, method="HEAD")
            req.add_header("User-Agent", "AgentV-Preflight/2.0")
            with _open_readiness_probe(req, timeout=3) as resp:
                if 200 <= resp.status < 300:
                    probe_status = "PASSED"
                    probe_tier = "HEALTHY"
                    probe_msg = f"HTTP {resp.status} (Healthy)"
                elif 300 <= resp.status < 400:
                    probe_status = "PASSED"
                    probe_tier = "REACHABLE"
                    probe_msg = f"HTTP {resp.status} (Redirect)"
                else:
                    probe_status = "FAILED"
                    probe_tier = "CONFIGURED"
                    probe_msg = f"HTTP {resp.status} (Unhealthy Response)"
        except urllib.error.HTTPError as he:
            if he.code in (401, 403):
                probe_status = "FAILED"
                probe_tier = "REACHABLE"
                probe_msg = f"HTTP {he.code} (Authentication Required)"
            elif he.code in (404, 405):
                # Origin /health does not exist; probe the declared endpoint directly if distinct
                if not declared_health and health_url != endpoint:
                    try:
                        ep_req = urllib.request.Request(endpoint, method="HEAD")
                        ep_req.add_header("User-Agent", "AgentV-Preflight/2.0")
                        with _open_readiness_probe(ep_req, timeout=3) as ep_resp:
                            if 200 <= ep_resp.status < 400:
                                probe_status = "PASSED"
                                probe_tier = "REACHABLE"
                                probe_msg = (
                                    f"HTTP {ep_resp.status} (Endpoint Reachable, No Health Handler)"
                                )
                            else:
                                probe_status = "FAILED"
                                probe_tier = "CONFIGURED"
                                probe_msg = f"HTTP {ep_resp.status} (Unhealthy Response)"
                    except urllib.error.HTTPError as ep_he:
                        if ep_he.code in (401, 403):
                            probe_status = "FAILED"
                            probe_tier = "REACHABLE"
                            probe_msg = f"HTTP {ep_he.code} (Authentication Required)"
                        elif ep_he.code == 405:
                            # 405 Method Not Allowed on HEAD confirms endpoint is
                            # reachable and responsive (POST only)
                            probe_status = "PASSED"
                            probe_tier = "REACHABLE"
                            probe_msg = f"HTTP {ep_he.code} "
                            "(Endpoint Reachable, Method Not Allowed for HEAD)"
                        else:
                            probe_status = "FAILED"
                            probe_tier = "CONFIGURED"
                            probe_msg = f"HTTP {ep_he.code} (Endpoint Error)"
                    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as ep_ue:
                        if isinstance(ep_ue, UnsafeProbeDestination):
                            agent_check["non_bypassable"] = True
                        probe_status = "FAILED"
                        probe_tier = "CONFIGURED"
                        probe_msg = f"Unreachable: {ep_ue}"
                else:
                    probe_status = "FAILED"
                    probe_tier = "CONFIGURED"
                    probe_msg = (
                        f"HTTP {he.code} (Endpoint Reachable, No Health Handler)"
                        if declared_health
                        else f"HTTP {he.code} (Not Found)"
                    )
            else:
                # Negative endpoint health fails closed!
                probe_status = "FAILED"
                probe_tier = "CONFIGURED"
                probe_msg = f"HTTP {he.code} (Server Error / Unhealthy)"
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as ue:
            if isinstance(ue, UnsafeProbeDestination):
                agent_check["non_bypassable"] = True
            probe_status = "FAILED"
            probe_tier = "CONFIGURED"
            probe_msg = f"Unreachable: {ue}"
        latency_ms = int((_time.monotonic() - t0) * 1000)

        if probe_status == "PASSED":
            agent_check.update(
                {
                    "status": "PASSED",
                    "tier": probe_tier,
                    "message": (
                        f"Endpoint '{endpoint}' reachable and responsive ({probe_msg}). "
                        f"Protocol: {proto}."
                    ),
                    "latency_ms": latency_ms,
                }
            )
        elif probe_status == "WARNING":
            agent_check.update(
                {
                    "status": "WARNING",
                    "tier": probe_tier,
                    "message": (
                        f"Endpoint '{endpoint}' responded with warning ({probe_msg}). "
                        "Protocol configured; verify agent server health before execution."
                    ),
                    "latency_ms": latency_ms,
                }
            )
        else:
            agent_check.update(
                {
                    "status": "FAILED",
                    "tier": probe_tier,
                    "message": (
                        f"Endpoint '{endpoint}' failed readiness check ({probe_msg}). "
                        "Protocol configured; start the agent server to enable execution."
                    ),
                    "latency_ms": latency_ms,
                }
            )
    else:
        agent_check.update(
            {
                "status": "WARNING",
                "tier": "CONFIGURED",
                "message": (
                    f"Custom protocol '{proto}' specified. "
                    "Ensure the custom adapter handler is installed."
                ),
            }
        )

    if (
        agent_check["status"] == "WARNING"
        and not endpoint
        and proto_base not in ("stdio", "in_process", "local")
    ):
        agent_check["status"] = "FAILED"
    checks.append(agent_check)

    # 3. Simulator Registry — truthful per-simulator health
    scenario = scenario if isinstance(scenario, dict) else {}
    sim_registry = get_simulator_registry()
    shims = config.RegistryManager.get_resolved_registry().get("shims", {})
    selected = scenario.get("enabled_shims")
    if selected is None:
        selected = scenario_relevant_shims(scenario, set(sim_registry) | set(shims))
    elif not isinstance(selected, list) or any(not isinstance(name, str) for name in selected):
        checks.append(
            {
                "name": "Simulator Environment",
                "status": "FAILED",
                "tier": "CONFIGURED",
                "message": "enabled_shims must be a list of registered simulator names",
                "non_bypassable": True,
            }
        )
        return checks
    if "*" in selected:
        selected = set(sim_registry) | set(shims)
    sim_count = len(selected)
    sim_healthy = 0
    sim_failed_names: list[str] = []
    blocked_by_policy = False
    for sim_name in sorted(selected):
        if "*" not in config.GLOBAL_ENABLED_SHIMS and sim_name not in config.GLOBAL_ENABLED_SHIMS:
            sim_failed_names.append(f"{sim_name}: disabled by deployment policy")
            blocked_by_policy = True
            continue
        provider = shims.get(sim_name, {}).get("type", sim_name)
        sim_obj = sim_registry.get(provider) or sim_registry.get(sim_name)
        if sim_obj is None:
            sim_failed_names.append(f"{sim_name}: simulator is unregistered")
            continue
        try:
            ping = getattr(sim_obj, "health_check", None) or getattr(sim_obj, "ping", None)
            # A registry entry can be a factory. Its instances are initialized
            # by the runtime inside the selected sandbox.
            if callable(ping) and not isinstance(sim_obj, type):
                ping()
            sim_healthy += 1
        except Exception as sim_err:
            logger.debug(
                "check_execution_readiness failed",
                extra={"operation": "check_execution_readiness"},
                exc_info=True,
            )
            sim_failed_names.append(f"{sim_name}: {sim_err}")
    if sim_failed_names:
        checks.append(
            {
                "name": "Simulator Environment",
                "status": "FAILED",
                "tier": "CONFIGURED",
                "non_bypassable": blocked_by_policy,
                "message": (
                    f"{sim_healthy}/{sim_count} simulators healthy. "
                    f"Failed: {'; '.join(sim_failed_names[:3])}"
                ),
            }
        )
    elif sim_count == 0:
        checks.append(
            {
                "name": "Simulator Environment",
                "status": "PASSED",
                "tier": "EXECUTABLE",
                "message": "No domain simulators registered. Stateless evaluation.",
            }
        )
    else:
        checks.append(
            {
                "name": "Simulator Environment",
                "status": "PASSED",
                "tier": "EXECUTABLE",
                "message": f"{sim_count} domain simulators registered and healthy.",
            }
        )

    return checks
