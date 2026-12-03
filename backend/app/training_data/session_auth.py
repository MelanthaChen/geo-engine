"""Short-lived browser sessions minted from a trusted identity-proxy assertion.

The proxy signs ``timestamp.user_id.email.groups`` with the dedicated server-only
GEO_IDENTITY_PROXY_SECRET using HMAC-SHA256. It must strip these headers from
untrusted requests and attach them only after authenticating the user.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Any

from fastapi import HTTPException, Request

ASSERTION_HEADERS = {
    "timestamp": "X-GEO-Identity-Timestamp",
    "user_id": "X-GEO-Identity-User",
    "email": "X-GEO-Identity-Email",
    "groups": "X-GEO-Identity-Groups",
    "signature": "X-GEO-Identity-Signature",
}
COOKIE = "geo_research_session"
MAX_ASSERTION_AGE_SECONDS = 60
SESSION_TTL_SECONDS = 15 * 60


def _secret() -> bytes:
    value = os.environ.get("GEO_IDENTITY_PROXY_SECRET", "")
    if len(value) < 32:
        raise HTTPException(503, "Trusted identity bridge is not configured")
    return value.encode()


def assertion_message(timestamp: str, user_id: str, email: str, groups: str) -> bytes:
    return "\n".join((timestamp, user_id, email, groups)).encode("utf-8")


def verify_proxy_assertion(request: Request, *, now: int | None = None) -> dict[str, Any]:
    values = {key: request.headers.get(header, "") for key, header in ASSERTION_HEADERS.items()}
    if not all(values.values()):
        raise HTTPException(401, "Authenticated GEO research session required")
    try:
        timestamp = int(values["timestamp"])
    except ValueError as exc:
        raise HTTPException(401, "Invalid identity proxy assertion") from exc
    current = int(time.time() if now is None else now)
    if abs(current - timestamp) > MAX_ASSERTION_AGE_SECONDS:
        raise HTTPException(401, "Expired identity proxy assertion")
    expected = hmac.new(_secret(), assertion_message(values["timestamp"], values["user_id"],
        values["email"], values["groups"]), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(values["signature"], expected):
        raise HTTPException(401, "Invalid identity proxy assertion")
    groups = {item.strip() for item in values["groups"].split(",") if item.strip()}
    if "geo-research" not in groups:
        raise HTTPException(403, "GEO research access is not authorized")
    if len(values["user_id"]) > 200 or len(values["email"]) > 320:
        raise HTTPException(401, "Invalid identity proxy assertion")
    return {"sub": values["user_id"], "email": values["email"], "groups": sorted(groups),
            "exp": current + SESSION_TTL_SECONDS, "csrf": secrets.token_urlsafe(24)}


def _encode(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    signature = hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{signature}"


def _decode(token: str, *, now: int | None = None) -> dict[str, Any]:
    try:
        body, signature = token.rsplit(".", 1)
        expected = hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("signature")
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        payload = json.loads(raw)
        if int(payload["exp"]) < int(time.time() if now is None else now):
            raise ValueError("expired")
        if "geo-research" not in payload.get("groups", []):
            raise ValueError("group")
        return payload
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(401, "Authenticated GEO research session required") from exc


def mint_session(request: Request) -> tuple[str, dict[str, Any]]:
    payload = verify_proxy_assertion(request)
    return _encode(payload), {key: value for key, value in payload.items() if key != "csrf"} | {"csrf_token": payload["csrf"]}


def require_session(request: Request) -> dict[str, Any]:
    token = request.cookies.get(COOKIE, "")
    payload = _decode(token)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        supplied = request.headers.get("X-CSRF-Token", "")
        if not supplied or not hmac.compare_digest(supplied, payload["csrf"]):
            raise HTTPException(403, "Valid CSRF token required")
    return payload
