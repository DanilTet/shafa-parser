from unittest.mock import MagicMock, patch

from src.models import Product
from src.publisher.poster import (
    ShafaPoster,
    prepare_keyword_tags,
    sanitize_keyword_tag,
)


def _make_poster_with_mocks() -> ShafaPoster:
    poster = ShafaPoster.__new__(ShafaPoster)
    poster.driver = MagicMock()
    poster.wait = MagicMock()
    return poster


def test_prepare_keyword_tags_removes_commas_and_empty_items():
    raw_tags = [
        "Поло,",
        "polo ralph lauren",
        "Поло, Polo Ralph Lauren",
        " , ",
        "#",
        "Поло",
    ]
    cleaned = prepare_keyword_tags(raw_tags)

    assert cleaned == [
        "Поло",
        "polo ralph lauren",
        "Поло Polo Ralph Lauren",
    ]
    seen_lower = set()
    for tag in cleaned:
        assert tag != ""
        assert "," not in tag
        tag_lower = tag.lower()
        assert tag_lower not in seen_lower
        seen_lower.add(tag_lower)


def test_sanitize_keyword_tag_strips_junk_punctuation_and_normalizes_spaces():
    assert sanitize_keyword_tag("Поло,") == "Поло"
    assert sanitize_keyword_tag("Поло; : # · • | / \\ \"бренд\"") == "Поло бренд"
    assert sanitize_keyword_tag("(Поло) [Ralph] {Lauren} «оригінал»") == "Поло Ralph Lauren оригінал"
    assert sanitize_keyword_tag("... - Поло - ...") == "Поло"
    assert sanitize_keyword_tag("  T-shirt   Ralph   Lauren  ") == "T-shirt Ralph Lauren"
    assert sanitize_keyword_tag(" , ") == ""
    assert sanitize_keyword_tag("#") == ""
    assert sanitize_keyword_tag("() [] {}") == ""
    assert sanitize_keyword_tag("--- ... ---") == ""
    assert sanitize_keyword_tag("") == ""
    assert sanitize_keyword_tag(None) == ""


def test_prepare_keyword_tags_deduplicates_case_insensitively():
    raw_tags = [
        "Поло,",
        "поло",
        "ПОЛО.",
        "Polo Ralph Lauren",
        "polo ralph lauren",
        "Поло, Polo Ralph Lauren",
        "поло   polo ralph lauren",
    ]
    cleaned = prepare_keyword_tags(raw_tags)

    assert cleaned == [
        "Поло",
        "Polo Ralph Lauren",
        "Поло Polo Ralph Lauren",
    ]


def test_poster_fill_keywords_sanitizes_donor_title_and_uses_enter():
    poster = _make_poster_with_mocks()
    kw_input = MagicMock()
    poster.wait.until.return_value = kw_input

    entered_keywords = []
    fallback_enter_flags = []

    def fake_select_combo(driver, input_el, val, **kwargs):
        entered_keywords.append(val)
        fallback_enter_flags.append(kwargs.get("fallback_enter"))
        return True

    product = Product(
        title="Поло, Polo Ralph Lauren чоловіче",
        price="1200",
        description="",
        condition="Ідеальний",
        brand="Polo Ralph Lauren,",
    )

    with patch("src.publisher.poster.time.sleep"), \
         patch("src.publisher.poster.select_react_combobox_option", side_effect=fake_select_combo):
        poster._fill_keywords(product)

    assert entered_keywords == [
        "Поло",
        "Polo Ralph Lauren",
        "Поло Polo Ralph Lauren",
    ]
    for tag in entered_keywords:
        assert "," not in tag
    for flag in fallback_enter_flags:
        assert flag is True
