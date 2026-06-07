from app.db.uuid import generate_uuid7


def test_generate_uuid7_is_version_7() -> None:
    value = generate_uuid7()
    assert value.version == 7
