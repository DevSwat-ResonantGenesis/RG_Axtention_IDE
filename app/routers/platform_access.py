"""Platform API access for the IDE agent (same module as RG_Chat app/assistant/platform.py): any user-facing endpoint of the deployed services, as the user.

The catalog is read live from each service's OpenAPI document (cached), so it never goes stale.
Safety:
  - only allowlisted services; admin/owner/internal/debug, payment/checkout, credit-ledger and auth-secret
    routes are never callable; billing and auth are read-only;
  - the path must match a catalogued operation for that method;
  - the caller's identity is forced: identity headers come from the verified request, user_id/org_id in the
    query or body are overwritten, and the gateway marker is set so identity-binding services (memory) bind it;
  - changing calls (non-GET) need the user's confirmation (enforced in tools.execute).
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

SERVICES = {
    "agents": "http://agent_engine_service:8000",
    "memory": "http://memory_service:8000",
    "notifications": "http://notification_service:8000",
    "user": "http://user_service:8000",
    "chat": "http://chat_service:8000",
    "billing": "http://billing_service:8000",
    "auth": "http://auth_service:8000",
}
READ_ONLY = {"billing", "auth"}
BLOCKED = re.compile(
    r"/(admin|owner|internal|debug|metrics/prometheus|openapi|docs|redoc)(/|$)"
    r"|/billing/(checkout|portal|stripe|webhook|credits/(reserve|settle|release|deduct|bonus|refund|quote|grant))"
    r"|/(checkout|stripe|payment|payments|webhooks/stripe)(/|$)"
    r"|password|passwd|secret|token|mfa|totp|oauth|sso|verify|reset|session-key|private-key|seed|login|logout|register"
    r"|/memory/chain/seal|/resonant-chat/(message|voice)",
    re.I)
IDENTITY_KEYS = {"user_id", "userId", "owner_id", "ownerId", "org_id", "orgId", "owner_user_id"}
CACHE_SECONDS = 600
_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}


async def _ops(service: str) -> List[Dict[str, Any]]:
    hit = _cache.get(service)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    ops: List[Dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            spec = (await c.get(f"{SERVICES[service]}/openapi.json")).json()
    except Exception:
        return hit[1] if hit else []
    for path, item in (spec.get("paths") or {}).items():
        for method, op in item.items():
            m = method.upper()
            if m not in ("GET", "POST", "PUT", "PATCH", "DELETE") or BLOCKED.search(path):
                continue
            if service in READ_ONLY and m != "GET":
                continue
            ops.append({"service": service, "method": m, "path": path,
                        "summary": (op.get("summary") or op.get("description") or "").strip().split("\n")[0][:140],
                        "rx": re.compile("^" + re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(path)) + "$")})
    _cache[service] = (time.time(), ops)
    return ops


async def search(query: str, service: Optional[str] = None) -> Any:
    words = [w for w in re.findall(r"[a-z0-9]+", (query or "").lower()) if len(w) > 1]
    services = [service] if service in SERVICES else list(SERVICES)
    rows = []
    for s in services:
        for op in await _ops(s):
            hay = f"{op['service']} {op['method']} {op['path']} {op['summary']}".lower()
            score = sum(w in hay for w in words)
            if score or not words:
                rows.append((score, op))
    rows.sort(key=lambda r: (-r[0], len(r[1]["path"])))
    out = [{"service": o["service"], "method": o["method"], "path": o["path"], "what": o["summary"]} for _, o in rows[:40]]
    return out or "no matching endpoints"


def _force_identity(obj: Any, user_id: str, org_id: str) -> Any:
    if isinstance(obj, dict):
        return {k: (user_id if k in IDENTITY_KEYS - {"org_id", "orgId"} else org_id if k in ("org_id", "orgId") else
                    _force_identity(v, user_id, org_id)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_force_identity(v, user_id, org_id) for v in obj]
    return obj


class ToolError(Exception):
    pass


async def call(ctx, service: str, method: str, path: str, query: Dict[str, Any], body: Any) -> Any:
    method = (method or "GET").upper()
    if service not in SERVICES:
        raise ToolError(f"unknown service; use one of {list(SERVICES)}")
    path = "/" + path.lstrip("/").split("?")[0]
    if BLOCKED.search(path) or ".." in path:
        raise ToolError("that endpoint is not available to the assistant")
    if not any(op["method"] == method and op["rx"].match(path) for op in await _ops(service)):
        raise ToolError(f"{method} {path} is not a catalogued {service} endpoint; find it with platform_api first")
    headers = {"x-user-id": ctx.user_id, "x-org-id": ctx.org_id, "x-user-role": ctx.role,
               "Content-Type": "application/json", "x-rg-via-gateway": "1"}
    params = _force_identity(dict(query or {}), ctx.user_id, ctx.org_id)
    payload = _force_identity(body, ctx.user_id, ctx.org_id) if body is not None else None
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.request(method, f"{SERVICES[service]}{path}", headers=headers, params=params,
                            json=payload if method != "GET" else None)
    try:
        data = r.json()
    except Exception:
        data = r.text[:2000]
    if r.status_code >= 400:
        raise ToolError(f"{r.status_code}: {str(data)[:400]}")
    return {"status": r.status_code, "result": data}
