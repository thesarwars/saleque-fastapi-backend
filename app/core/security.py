"""JWT issue/verify, password hash, and OAuth token helpers."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import uuid
from dataclasses import dataclass

from app.db.uuid import generate_uuid7
from datetime import UTC, datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from jwt.exceptions import InvalidTokenError

_password_hasher = PasswordHasher()

# Used for constant-time login failure when the email is unknown (STORY-007).
DUMMY_PASSWORD_HASH: str = _password_hasher.hash("__saleque_timing_sentinel__")


@dataclass(frozen=True)
class AccessClaims:
    sub: str
    org_id: str
    workspace_id: str
    roles: list[str]
    jti: str


def hash_password(plain: str) -> str:
    return _password_hasher.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    try:
        _password_hasher.verify(hashed, plain)
        return True
    except VerifyMismatchError:
        return False


def create_access_token(
    claims: AccessClaims,
    *,
    secret: str,
    algorithm: str = "HS256",
    ttl_minutes: int = 15,
) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": claims.sub,
        "org_id": claims.org_id,
        "workspace_id": claims.workspace_id,
        "roles": claims.roles,
        "jti": claims.jti,
        "iat": now,
        "exp": now + timedelta(minutes=ttl_minutes),
    }
    return jwt.encode(payload, secret, algorithm=algorithm)


def decode_access_token(token: str, *, secret: str, algorithm: str = "HS256") -> AccessClaims:
    try:
        payload = jwt.decode(token, secret, algorithms=[algorithm])
    except InvalidTokenError as exc:
        raise ValueError("Invalid access token") from exc
    return AccessClaims(
        sub=str(payload["sub"]),
        org_id=str(payload["org_id"]),
        workspace_id=str(payload["workspace_id"]),
        roles=list(payload["roles"]),
        jti=str(payload["jti"]),
    )


def generate_opaque_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_jti() -> str:
    return str(generate_uuid7())


def sign_oauth_state(payload: dict[str, object], *, secret: str) -> str:
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    sig = hmac.new(secret.encode(), data.encode(), hashlib.sha256).hexdigest()
    return f"{data}.{sig}"


def verify_oauth_state(state: str, *, secret: str) -> dict[str, object]:
    if "." not in state:
        raise ValueError("Invalid OAuth state")
    data, sig = state.rsplit(".", 1)
    expected = hmac.new(secret.encode(), data.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise ValueError("Invalid OAuth state signature")
    parsed = json.loads(data)
    if not isinstance(parsed, dict):
        raise ValueError("Invalid OAuth state payload")
    return parsed
