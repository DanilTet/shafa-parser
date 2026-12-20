"""
Unit-тесты для цепочки работы с брендом (нормализация, сверка при парсинге и защита выбора в poster.py):
1. Очистка мусорных префиксов ('Design by ', 'Designed by ', 'Бренд:' и др.) без поломки 'ASOS Design' и 'H&M'.
2. Сравнение вариантов автокомплита без учёта регистра, пробелов, апострофов, спецсимволов и диакритики.
3. Защита от выбора первого случайного бренда (например, George вместо KappAhl) и фоллбэк на «Інший бренд».
4. Перекрытие пустого бренда у донора значением «Інший бренд» для защиты от автоподстановки ИИ Шафы.
5. Сверка бренда при парсинге (логирование расхождений между заголовком/описанием и полем «Бренд» карточки)
   и защита резервного DOM-парсера от ссылок '/brands/' из шапки/меню сайта.
"""
import json
import logging
import pytest
from unittest.mock import MagicMock, patch
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.keys import Keys

from src.browser.dom_helpers import extract_combobox_dropdown_options
from src.models import Product
from src.publisher.poster import ShafaPoster
from src.scraper.parser import ShafaParser
from src.utils.brand_utils import (
    build_brand_search_queries,
    check_parsed_brand_consistency,
    clean_brand_name,
    extract_explicit_brands_from_text,
    find_best_brand_option,
    normalize_brand_key,
    score_brand_option,
)


def _make_option_mock(text: str, child_texts: list = None):
    opt = MagicMock()
    opt.text = text
    if child_texts is not None:
        children = []
        for child_text in child_texts:
            child_mock = MagicMock()
            child_mock.text = child_text
            children.append(child_mock)
        opt.find_elements.return_value = children
    else:
        opt.find_elements.return_value = []
    return opt


def _make_dropdown_mock(option_texts: list[str]):
    dropdown = MagicMock()
    option_mocks = []
    for txt in option_texts:
        option_mocks.append(_make_option_mock(txt))
    dropdown.find_elements.return_value = option_mocks
    return dropdown, option_mocks


# =============================================================================
# 1. Нормализация брендов и очистка мусорных префиксов
# =============================================================================

@pytest.mark.parametrize("raw_value,expected_clean", [
    ("Design by KappAhl", "KappAhl"),
    ("DESIGN BY   KappAhl ", "KappAhl"),
    ("Designed by: George", "George"),
    ("Made by Levi’s", "Levi's"),
    ("Бренд: «Design by KappAhl»", "KappAhl"),
    ('бренд " marks& spencer"', "marks & spencer"),
    ("  «H&M»  ", "H&M"),
    ("C&A", "C&A"),
    ("ASOS Design", "ASOS Design"),
    ("Brandili", "Brandili"),
    ("", ""),
    (None, ""),
])
def test_clean_brand_name_strips_garbage_prefixes_and_preserves_valid_names(raw_value, expected_clean):
    assert clean_brand_name(raw_value) == expected_clean


def test_normalize_brand_key_ignores_case_spaces_punctuation_and_accents():
    assert normalize_brand_key("KappAhl") == "kappahl"
    assert normalize_brand_key("Design by Kapp Ahl") == "kappahl"
    assert normalize_brand_key("Levi's") == normalize_brand_key("Levis")
    assert normalize_brand_key("Levi’s") == normalize_brand_key("LEVI'S")
    assert normalize_brand_key("marks& spencer") == normalize_brand_key("Marks & Spencer")
    assert normalize_brand_key("Bonmarché") == normalize_brand_key("bonmarche")


# =============================================================================
# 2. Сравнение вариантов выпадающего списка и фильтрация DOM-контейнеров
# =============================================================================

def test_find_best_brand_option_never_picks_first_unrelated_option():
    opt_george = _make_option_mock("George")
    opt_zara = _make_option_mock("Zara")
    opt_next = _make_option_mock("Next")

    options = [
        (opt_george, "George"),
        (opt_zara, "Zara"),
        (opt_next, "Next"),
    ]

    best_el, best_text, best_score = find_best_brand_option(options, "KappAhl")
    assert best_el is None
    assert best_text == ""
    assert best_score == 0.0


def test_score_and_find_brand_option_handles_special_chars_and_safe_typo_but_blocks_short_collisions():
    # Различия в пробелах, регистре и спецсимволах
    assert score_brand_option("Marks & Spencer", "marks& spencer") >= 95.0
    assert score_brand_option("Levi's", "levis") >= 95.0
    assert score_brand_option("KappAhl", "Design by KappAhl") == 100.0

    # Безопасное близкое совпадение для реальной опечатки донора 'kappahi' -> 'KappAhl'
    assert score_brand_option("KappAhl", "kappahi") >= 85.0
    assert score_brand_option("Bonmarché", "bonmarch") >= 85.0

    # Защита от ложного срабатывания на более короткий бренд 'Kappa' при поиске 'KappAhl'
    assert score_brand_option("Kappa", "KappAhl") == 0.0
    assert score_brand_option("Kappa", "kappahi") == 0.0

    # Защита коротких брендов от похожих слов
    assert score_brand_option("Tara", "Zara") == 0.0
    assert score_brand_option("Text", "Next") == 0.0
    assert score_brand_option("Moss", "Boss") == 0.0

    # Игнорирование служебных строк и заглушек при поиске реального бренда
    assert score_brand_option("Нічого не знайдено", "KappAhl") == 0.0
    assert score_brand_option("Інший бренд", "KappAhl") == 0.0


def test_extract_combobox_dropdown_options_skips_wrapper_containers():
    wrapper_div = _make_option_mock("George\nKappAhl", child_texts=["George", "KappAhl"])
    single_wrapper_div = _make_option_mock("KappAhl", child_texts=["KappAhl"])
    leaf_george = _make_option_mock("George", child_texts=[])
    leaf_kappahl = _make_option_mock("KappAhl", child_texts=[""])  # Пустой иконочный div внутри опции допустим

    dropdown = MagicMock()
    dropdown.find_elements.return_value = [
        wrapper_div,
        single_wrapper_div,
        leaf_george,
        leaf_kappahl,
    ]

    extracted = extract_combobox_dropdown_options(dropdown)
    assert extracted == [
        (leaf_george, "George"),
        (leaf_kappahl, "KappAhl"),
    ]


# =============================================================================
# 3. Тесты ShafaPoster._fill_brand и _fill_keywords
# =============================================================================

def _make_poster_with_mocks():
    poster = ShafaPoster.__new__(ShafaPoster)
    poster.driver = MagicMock()
    poster.wait = MagicMock()
    return poster


def test_poster_fill_brand_cleans_design_by_prefix_and_skips_wrong_first_options():
    poster = _make_poster_with_mocks()
    brand_input = MagicMock()
    dropdown, opt_mocks = _make_dropdown_mock(["George", "Kappa", "KappAhl"])

    # 1-й вызов wait.until -> brand_input, 2-й вызов -> dropdown
    poster.wait.until.side_effect = [brand_input, dropdown]

    product = Product(
        title="Блузка жіноча",
        price="250",
        description="Опис",
        condition="Ідеальний",
        brand="Design by KappAhl",
    )

    with patch("src.publisher.poster.time.sleep"), \
         patch("src.browser.dom_helpers.time.sleep"):
        result = poster._fill_brand(product)

    assert result is True
    # George (индекс 0) и Kappa (индекс 1) НЕ нажаты, нажат именно KappAhl (индекс 2)
    opt_mocks[0].click.assert_not_called()
    opt_mocks[1].click.assert_not_called()
    opt_mocks[2].click.assert_called_once()


def test_poster_fill_brand_selects_inshiy_brend_and_logs_warning_when_no_match(caplog):
    poster = _make_poster_with_mocks()
    brand_input = MagicMock()

    # На запросы неизвестного бренда Шафа показывает случайные популярные бренды,
    # а на фоллбэк-запрос 'Інший бренд' возвращает пункт 'Інший бренд'
    unmatched_dropdown_1, wrong_mocks_1 = _make_dropdown_mock(["George", "Zara", "Next"])
    unmatched_dropdown_2, wrong_mocks_2 = _make_dropdown_mock(["George", "Zara", "Next"])
    fallback_dropdown, fallback_mocks = _make_dropdown_mock(["George", "Інший бренд"])

    queries = build_brand_search_queries("UnknownNordicLabel")
    wait_results = [brand_input]
    for _ in queries:
        wait_results.append(unmatched_dropdown_1)
    wait_results.append(fallback_dropdown)
    poster.wait.until.side_effect = wait_results

    product = Product(
        title="Блузка",
        price="300",
        description="Опис",
        condition="Ідеальний",
        brand="UnknownNordicLabel",
    )

    with caplog.at_level(logging.WARNING, logger="ShafaParser"), \
         patch("src.publisher.poster.time.sleep"), \
         patch("src.browser.dom_helpers.time.sleep"):
        result = poster._fill_brand(product)

    assert result is True
    for mock_opt in wrong_mocks_1:
        mock_opt.click.assert_not_called()
    for mock_opt in wrong_mocks_2:
        mock_opt.click.assert_not_called()

    fallback_mocks[0].click.assert_not_called()
    fallback_mocks[1].click.assert_called_once()

    warning_found = False
    for rec in caplog.records:
        if "не найден" in rec.message and "Інший бренд" in rec.message:
            warning_found = True
            break
    assert warning_found is True


def test_poster_fill_brand_recovers_typo_via_prefix_retry_and_picks_kappahl():
    """
    Реальный кейс из базы elena_tet.json ('kappahi' вместо 'KappAhl'):
    1-й запрос 'kappahi' даёт 'Нічого не знайдено',
    2-й запрос по префиксу 'kapp' раскрывает ['Kappa', 'KappAhl'],
    алгоритм отвергает 'Kappa' и выбирает 'KappAhl'.
    """
    poster = _make_poster_with_mocks()
    brand_input = MagicMock()

    empty_dropdown, empty_mocks = _make_dropdown_mock(["Нічого не знайдено"])
    prefix_dropdown, prefix_mocks = _make_dropdown_mock(["Kappa", "KappAhl"])

    poster.wait.until.side_effect = [brand_input, empty_dropdown, prefix_dropdown]

    product = Product(
        title='Блузка жіноча р 50 бренд "kappahi"',
        price="185",
        description="",
        condition="Ідеальний",
        brand="kappahi",
    )

    with patch("src.publisher.poster.time.sleep"), \
         patch("src.browser.dom_helpers.time.sleep"):
        result = poster._fill_brand(product)

    assert result is True
    empty_mocks[0].click.assert_not_called()
    prefix_mocks[0].click.assert_not_called()  # Kappa отвергнут
    prefix_mocks[1].click.assert_called_once()  # KappAhl выбран


def test_poster_fill_brand_sets_inshiy_brend_when_donor_brand_is_empty_to_override_ai():
    """Если у донора бренд пустой, а поле «Бренд» видно на форме, выбирается 'Інший бренд' (защита от ИИ Шафы)."""
    poster = _make_poster_with_mocks()
    brand_input = MagicMock()
    brand_input.is_displayed.return_value = True
    poster.driver.find_elements.return_value = [brand_input]

    fallback_dropdown, fallback_mocks = _make_dropdown_mock(["George", "Інший бренд"])
    poster.wait.until.return_value = fallback_dropdown

    product = Product(
        title="Блузка жіноча нарядна",
        price="250",
        description="",
        condition="Ідеальний",
        brand="",
    )

    with patch("src.publisher.poster.time.sleep"), \
         patch("src.browser.dom_helpers.time.sleep"):
        result = poster._fill_brand(product)

    assert result is True
    fallback_mocks[0].click.assert_not_called()
    fallback_mocks[1].click.assert_called_once()


def test_poster_fill_keywords_cleans_prefix_and_skips_placeholder_brand():
    poster = _make_poster_with_mocks()
    kw_input = MagicMock()
    poster.wait.until.return_value = kw_input

    entered_keywords = []

    def fake_select_combo(driver, input_el, val, **kwargs):
        entered_keywords.append(val)
        return True

    product_prefixed = Product(
        title="Блузка жіноча нарядна",
        price="250",
        description="",
        condition="Ідеальний",
        brand="Design by KappAhl",
    )
    product_placeholder = Product(
        title="Блузка жіноча нарядна",
        price="250",
        description="",
        condition="Ідеальний",
        brand="Інший бренд",
    )

    with patch("src.publisher.poster.time.sleep"), \
         patch("src.publisher.poster.select_react_combobox_option", side_effect=fake_select_combo):
        poster._fill_keywords(product_prefixed)
        assert entered_keywords == ["Блузка", "KappAhl", "Блузка KappAhl"]

        entered_keywords.clear()
        poster._fill_keywords(product_placeholder)
        assert entered_keywords == ["Блузка"]


# =============================================================================
# 4. Сверка бренда при парсинге (ShafaParser и check_parsed_brand_consistency)
# =============================================================================

def test_extract_explicit_brands_from_text_handles_real_donor_patterns_and_ignores_prose():
    assert extract_explicit_brands_from_text('Блузка р 50 бренд "KappAhl"') == ["KappAhl"]
    assert extract_explicit_brands_from_text('Блузка розмір xl бренд " marks& spencer"') == ["marks & spencer"]
    assert extract_explicit_brands_from_text("* Бренд: Design by KappAhl (Швеція)\n* Стан: новий") == ["KappAhl"]
    assert extract_explicit_brands_from_text("bluzka kotton rozmir xl brend walbusch") == ["walbusch"]

    # Обычный оборот 'відомого шведського бренду одягу' из thing-info.json НЕ должен считаться брендом 'одягу'
    prose = "Стильна класична сорочка від H&M — відомого шведського бренду одягу, який поєднує комфорт."
    assert extract_explicit_brands_from_text(prose) == []


def test_parser_logs_warning_when_title_brand_mismatches_donor_card_brand(caplog):
    apollo_payload = {
        "Brand:55": {"__typename": "Brand", "id": "55", "name": "George"},
        "Condition:2": {"__typename": "Condition", "id": "2", "name": "Ідеальний"},
        "ProductDetails:177791876": {
            "__typename": "ProductDetails",
            "id": "177791876",
            "name": 'Блузка жіноча з віскози р 50 бренд "KappAhl"',
            "description": "Чудовий стан",
            "price": 185,
            "brand": {"__ref": "Brand:55"},
            "condition": {"__ref": "Condition:2"},
            "photos": [],
        },
    }
    html = f"<script>window.__APOLLO_STATE__={json.dumps(apollo_payload, ensure_ascii=False)}</script>"

    mock_session = MagicMock()
    mock_session.get.return_value = MagicMock(status_code=200, text=html)
    mock_downloader = MagicMock()
    mock_downloader.download_product_images.return_value = []

    parser = ShafaParser(image_downloader=mock_downloader, session=mock_session)
    url = "https://shafa.ua/uk/women/bluzy/177791876-bluzka-brend-kappahl"

    with caplog.at_level(logging.WARNING, logger="ShafaParser"):
        product = parser.parse_item(url)

    assert product.brand == "George"

    mismatch_logged = False
    for rec in caplog.records:
        if "Расхождение бренда при парсинге" in rec.message and "KappAhl" in rec.message and "George" in rec.message:
            mismatch_logged = True
            break
    assert mismatch_logged is True


def test_parser_logs_warning_when_description_has_explicit_brand_and_donor_card_brand_empty(caplog):
    discrepancies = []
    with caplog.at_level(logging.WARNING, logger="ShafaParser"):
        discrepancies = check_parsed_brand_consistency(
            title="Блузка жіноча нарядна розмір 50-52",
            description="* Бренд: KappAhl\n* Матеріал: віскоза",
            card_brand="",
            url="https://shafa.ua/uk/women/bluzy/204058000-bluzka",
        )

    assert len(discrepancies) == 1
    assert discrepancies[0]["text_brand"] == "KappAhl"
    assert discrepancies[0]["reason"] == "empty_or_placeholder_card_brand"

    empty_warning_logged = False
    for rec in caplog.records:
        if "Расхождение бренда при парсинге" in rec.message and "пусто" in rec.message:
            empty_warning_logged = True
            break
    assert empty_warning_logged is True


def test_check_parsed_brand_consistency_does_not_warn_when_brands_match_after_normalization(caplog):
    with caplog.at_level(logging.WARNING, logger="ShafaParser"):
        discrepancies = check_parsed_brand_consistency(
            title='Блузка жіноча розмір xl бренд " marks& spencer"',
            description="Бренд — Design by Marks & Spencer",
            card_brand="Marks & Spencer",
            url="https://shafa.ua/uk/women/bluzy/215125962-bluzka",
        )

    assert discrepancies == []
    assert len(caplog.records) == 0


def test_parser_fallback_dom_brand_ignores_header_catalog_link_and_empty_cards():
    parser = ShafaParser(image_downloader=MagicMock(), session=MagicMock())
    mock_driver = MagicMock()

    # Если вне header/nav/footer ссылок '/brands/' нет (карточка без бренда),
    # парсер возвращает пустую строку и НЕ лезет в шапку сайта через общий CSS-селектор
    mock_driver.find_elements.return_value = []
    header_link = MagicMock()
    header_link.text = "George"
    mock_driver.find_element.return_value = header_link

    assert parser._extract_fallback_dom_brand(mock_driver) == ""
    mock_driver.find_element.assert_not_called()

    # Если в карточке есть служебная ссылка 'Бренди' и реальная ссылка 'KappAhl', берёт 'KappAhl'
    nav_catalog_el = MagicMock()
    nav_catalog_el.is_displayed.return_value = True
    nav_catalog_el.text = "Всі бренди"

    product_brand_el = MagicMock()
    product_brand_el.is_displayed.return_value = True
    product_brand_el.text = "Design by KappAhl"

    mock_driver.find_elements.return_value = [nav_catalog_el, product_brand_el]
    assert parser._extract_fallback_dom_brand(mock_driver) == "Design by KappAhl"


# =============================================================================
# 5. Ретраи открытия меню (кейс H&M), асинхронная подгрузка опций и JS-ускорение
# =============================================================================

def test_poster_fill_brand_retries_on_menu_timeout_for_hm_with_send_keys_and_arrow_down(caplog):
    """
    Реальный кейс 2026-12-20 18:38:43 ('H&M'):
    На 1-й попытке после safe_react_input выпадающее меню не открывается (TimeoutException).
    На 2-й попытке выполняется перефокусировка + send_keys('H&M') + Keys.ARROW_DOWN,
    меню открывается и выбирается 'H&M', при этом причина 1-й неудачи попадает в лог.
    """
    poster = _make_poster_with_mocks()
    brand_input = MagicMock()
    hm_dropdown, hm_opts = _make_dropdown_mock(["H&M", "H&M Studio"])

    # 1-й вызов -> brand_input, 2-й -> TimeoutException (1-я попытка), 3-й -> hm_dropdown (2-я попытка)
    poster.wait.until.side_effect = [
        brand_input,
        TimeoutException("Menu did not open"),
        hm_dropdown,
    ]

    product = Product(
        title="Жіноча сорочка h&m біла xl",
        price="350",
        description="Опис",
        condition="Ідеальний",
        brand="H&M",
    )

    with caplog.at_level(logging.WARNING, logger="ShafaParser"), \
         patch("src.publisher.poster.time.sleep"), \
         patch("src.browser.dom_helpers.time.sleep"):
        result = poster._fill_brand(product)

    assert result is True
    hm_opts[0].click.assert_called_once()
    hm_opts[1].click.assert_not_called()

    # Проверяем, что при повторной попытке были отправлены 'H&M' и Keys.ARROW_DOWN
    sent_args = []
    for call_item in brand_input.send_keys.call_args_list:
        for arg in call_item[0]:
            sent_args.append(arg)
    assert "H&M" in sent_args
    assert Keys.ARROW_DOWN in sent_args

    # Проверяем, что причина первой неудачи (TimeoutException) попала в лог
    timeout_logged = False
    for rec in caplog.records:
        if "TimeoutException" in rec.message and "H&M" in rec.message:
            timeout_logged = True
            break
    assert timeout_logged is True


def test_poster_fill_brand_polls_async_loading_dropdown_until_options_arrive():
    """
    Если меню открылось, но сначала пустое, затем показывает 'Завантаження...',
    и только на 3-м опросе появляются реальные опции, метод дожидается подгрузки и выбирает бренд.
    """
    poster = _make_poster_with_mocks()
    brand_input = MagicMock()

    loading_opt = _make_option_mock("Завантаження...")
    hm_opt = _make_option_mock("H&M")
    other_opt = _make_option_mock("H&M Divided")

    async_dropdown = MagicMock()
    async_dropdown.find_elements.side_effect = [
        [],
        [loading_opt],
        [hm_opt, other_opt],
    ]

    poster.wait.until.side_effect = [brand_input, async_dropdown]

    product = Product(
        title="Сорочка H&M",
        price="350",
        description="Опис",
        condition="Ідеальний",
        brand="H&M",
    )

    with patch("src.publisher.poster.time.sleep"), \
         patch("src.browser.dom_helpers.time.sleep"):
        result = poster._fill_brand(product)

    assert result is True
    loading_opt.click.assert_not_called()
    hm_opt.click.assert_called_once()
    other_opt.click.assert_not_called()
    assert async_dropdown.find_elements.call_count == 3


def test_poster_try_select_brand_logs_option_count_and_first_five_on_mismatch(caplog):
    """При несовпадении бренда в лог пишутся количество прочитанных опций и первые 5 текстов."""
    poster = _make_poster_with_mocks()
    brand_input = MagicMock()
    dropdown, _ = _make_dropdown_mock(["Zara", "Mango", "Next", "George", "Bershka", "Stradivarius"])
    poster.wait.until.return_value = dropdown

    with caplog.at_level(logging.WARNING, logger="ShafaParser"), \
         patch("src.publisher.poster.time.sleep"), \
         patch("src.browser.dom_helpers.time.sleep"):
        matched, chosen_text, score = poster._try_select_brand_from_dropdown(
            brand_input,
            query_text="H&M",
            target_brand="H&M",
            type_pause=0.0,
        )

    assert matched is False
    assert chosen_text == ""
    assert score == 0.0

    diagnostic_logged = False
    for rec in caplog.records:
        if "прочитано опций: 6" in rec.message and "Zara" in rec.message and "Bershka" in rec.message:
            if "Stradivarius" not in rec.message:
                diagnostic_logged = True
                break
    assert diagnostic_logged is True


def test_poster_prefers_scoped_brand_container_dropdown_over_global_selector():
    """Меню внутри контейнера поля «Бренд» выбирается приоритетно без обращения к глобальному селектору."""
    poster = _make_poster_with_mocks()
    brand_input = MagicMock()

    scoped_dropdown, scoped_opts = _make_dropdown_mock(["H&M"])
    scoped_dropdown.is_displayed.return_value = True
    brand_input.find_elements.return_value = [scoped_dropdown]

    with patch("src.publisher.poster.time.sleep"), \
         patch("src.browser.dom_helpers.time.sleep"):
        matched, chosen_text, score = poster._try_select_brand_from_dropdown(
            brand_input,
            query_text="H&M",
            target_brand="H&M",
            type_pause=0.0,
        )

    assert matched is True
    assert chosen_text == "H&M"
    assert score == 100.0
    scoped_opts[0].click.assert_called_once()
    poster.wait.until.assert_not_called()


def test_extract_combobox_dropdown_options_uses_fast_js_path_when_driver_returns_list():
    """Если dropdown.parent.execute_script возвращает список пар (el, text), XPath-цикл не запускается."""
    leaf_hm = MagicMock()
    leaf_zara = MagicMock()
    fake_driver = MagicMock()
    fake_driver.execute_script.return_value = [
        [leaf_hm, "H&M"],
        [leaf_zara, "Zara"],
    ]

    dropdown = MagicMock()
    dropdown.parent = fake_driver

    extracted = extract_combobox_dropdown_options(dropdown)
    assert extracted == [
        (leaf_hm, "H&M"),
        (leaf_zara, "Zara"),
    ]
    dropdown.find_elements.assert_not_called()
