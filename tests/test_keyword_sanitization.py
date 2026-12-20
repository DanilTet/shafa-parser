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


def test_publish_skips_fill_keywords_by_default():
    poster = ShafaPoster.__new__(ShafaPoster)
    poster.driver = MagicMock()
    poster.driver.current_url = "https://shafa.ua/uk/new"
    poster.wait = MagicMock()
    poster._initial_tab_consumed = False

    poster._upload_photos = MagicMock()
    poster._fill_basic_text_fields = MagicMock()
    poster._fill_category = MagicMock()
    poster._fill_condition = MagicMock()
    poster._fill_brand = MagicMock()
    poster._fill_size = MagicMock()
    poster._fill_color = MagicMock()
    poster._fill_additional_characteristics = MagicMock()
    poster._fill_keywords = MagicMock()
    poster._fill_price = MagicMock()

    product = Product(
        title="Поло Ralph Lauren",
        price="1200",
        description="Опис",
        condition="Ідеальний",
        brand="Ralph Lauren",
    )

    poster.publish(product, [], deactivate_original=False, auto_publish=False)

    poster._fill_keywords.assert_not_called()
    poster._fill_price.assert_called_once_with(product)
    poster.wait.until.assert_not_called()


def test_publish_calls_fill_keywords_when_enabled():
    poster = ShafaPoster.__new__(ShafaPoster)
    poster.driver = MagicMock()
    poster.driver.current_url = "https://shafa.ua/uk/new"
    poster.wait = MagicMock()
    poster._initial_tab_consumed = False

    poster._upload_photos = MagicMock()
    poster._fill_basic_text_fields = MagicMock()
    poster._fill_category = MagicMock()
    poster._fill_condition = MagicMock()
    poster._fill_brand = MagicMock()
    poster._fill_size = MagicMock()
    poster._fill_color = MagicMock()
    poster._fill_additional_characteristics = MagicMock()
    poster._fill_keywords = MagicMock()
    poster._fill_price = MagicMock()

    product = Product(
        title="Поло Ralph Lauren",
        price="1200",
        description="Опис",
        condition="Ідеальний",
        brand="Ralph Lauren",
    )

    with patch("src.publisher.poster.ENABLE_KEYWORDS", True):
        poster.publish(product, [], deactivate_original=False, auto_publish=False)

    poster._fill_keywords.assert_called_once_with(product)
    poster._fill_price.assert_called_once_with(product)
