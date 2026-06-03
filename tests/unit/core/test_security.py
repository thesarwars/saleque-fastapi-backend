import pytest
from app.core.security import (
    AccessClaims,
    create_access_token,
    decode_access_token,
    generate_opaque_token,
    hash_password,
    hash_token,
    sign_oauth_state,
    verify_oauth_state,
    verify_password,
)


def test_password_hash_roundtrip() -> None:
    hashed = hash_password("correct-horse-battery")
    assert verify_password("correct-horse-battery", hashed)
    assert not verify_password("wrong-password", hashed)


def test_opaque_token_and_hash() -> None:
    token = generate_opaque_token()
    assert len(token) > 20
    assert hash_token(token) == hash_token(token)
    assert hash_token(token) != hash_token(generate_opaque_token())


def test_jwt_roundtrip() -> None:
    claims = AccessClaims(
        sub="user-1",
        org_id="org-1",
        workspace_id="ws-1",
        roles=["owner"],
        jti="jti-1",
    )
    token = create_access_token(claims, secret="test-secret", ttl_minutes=15)
    decoded = decode_access_token(token, secret="test-secret")
    assert decoded == claims


def test_jwt_invalid_secret() -> None:
    claims = AccessClaims(
        sub="user-1",
        org_id="org-1",
        workspace_id="ws-1",
        roles=["owner"],
        jti="jti-1",
    )
    token = create_access_token(claims, secret="test-secret")
    with pytest.raises(ValueError):
        decode_access_token(token, secret="other-secret")


def test_oauth_state_roundtrip() -> None:
    payload = {"provider": "google", "nonce": "abc"}
    state = sign_oauth_state(payload, secret="state-secret")
    assert verify_oauth_state(state, secret="state-secret") == payload


def test_oauth_state_tamper() -> None:
    state = sign_oauth_state({"a": 1}, secret="state-secret")
    with pytest.raises(ValueError):
        verify_oauth_state(state + "x", secret="state-secret")
