import uuid

from app.modules.auth.models import User
from app.modules.auth.profile import build_user_profile


def test_build_user_profile_maps_user_fields() -> None:
    user_id = uuid.uuid4()
    user = User(
        id=user_id,
        email="user@example.com",
        full_name="Test User",
        password_hash="hash",
        status="active",
    )

    profile = build_user_profile(user)

    assert profile.id == user_id
    assert profile.email == "user@example.com"
    assert profile.full_name == "Test User"
    assert profile.status == "active"
