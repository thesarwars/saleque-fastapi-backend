from app.core.name_utils import compose_full_name, split_full_name


def test_compose_full_name_with_middle() -> None:
    assert compose_full_name("Jane", "Q", "Doe") == "Jane Q Doe"


def test_compose_full_name_without_middle() -> None:
    assert compose_full_name("Jane", None, "Doe") == "Jane Doe"
    assert compose_full_name("Jane", "", "Doe") == "Jane Doe"
    assert compose_full_name("Jane", "   ", "Doe") == "Jane Doe"


def test_compose_full_name_strips_parts() -> None:
    assert compose_full_name("  Jane  ", " Q ", " Doe ") == "Jane Q Doe"


def test_compose_full_name_all_blank() -> None:
    assert compose_full_name(None, None, None) == ""
    assert compose_full_name("", "", "") == ""


def test_split_full_name_zero_tokens() -> None:
    assert split_full_name("") == ("", None, "")
    assert split_full_name(None) == ("", None, "")
    assert split_full_name("   ") == ("", None, "")


def test_split_full_name_one_token() -> None:
    assert split_full_name("Madonna") == ("Madonna", None, "")


def test_split_full_name_two_tokens() -> None:
    assert split_full_name("Jane Doe") == ("Jane", None, "Doe")


def test_split_full_name_three_or_more_tokens() -> None:
    assert split_full_name("Jane Q Doe") == ("Jane", "Q", "Doe")
    assert split_full_name("Mary Jane Watson Parker") == ("Mary", "Jane Watson", "Parker")


def test_split_full_name_collapses_extra_whitespace() -> None:
    assert split_full_name("  Jane   Q   Doe  ") == ("Jane", "Q", "Doe")


def test_split_compose_roundtrip() -> None:
    for full_name in ("Madonna", "Jane Doe", "Jane Q Doe", "Mary Jane Watson Parker"):
        first, middle, last = split_full_name(full_name)
        assert compose_full_name(first, middle, last) == full_name
