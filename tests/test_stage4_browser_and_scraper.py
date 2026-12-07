"""
Unit-тесты Этапа 4:
1. src/browser/dom_helpers.py: экранирование XPath, React-ввод, закрытие попапов/модалок, выбор из combobox.
2. src/browser/manager.py: BrowserManager, автозакрытие лишних вкладок при auto_publish=True,
   использование BrowserManager без ShafaPoster при сканировании, сверке и аудите в main.py.
3. src/scraper/image_downloader.py: настройка Retry (429/500/502/503/504), отдельные подпапки товаров,
   проверка Pillow (verify + минимальный размер) и отбраковка битых/мелких файлов.
4. src/scraper/parser.py: декодирование __APOLLO_STATE__ через raw_decode (включая '};' в описании)
   и браузерный fallback (сначала execute_script window.__APOLLO_STATE__, затем DOM-селекторы).
"""
import io
import json
import os
import pytest
from PIL import Image
from unittest.mock import MagicMock, patch
from selenium.webdriver.common.keys import Keys

from main import ShafaApp
from src.browser.dom_helpers import (
    close_escape_popup,
    close_modal_by_xpath,
    escape_xpath_literal,
    safe_react_input,
    select_react_combobox_option,
)
from src.browser.manager import BrowserManager
from src.models import Product
from src.publisher.poster import ShafaPoster
from src.scraper.image_downloader import (
    ImageDownloader,
    build_item_subfolder_name,
    create_retry_session,
    verify_downloaded_image,
)
from src.scraper.parser import ShafaParser, extract_apollo_state_from_html
from src.sync.profile_store import ProfileStore


def _create_jpeg_bytes(width: int = 120, height: int = 120, color: tuple = (40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (width, height), color=color)
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


# =============================================================================
# 1. Тесты src/browser/dom_helpers.py
# =============================================================================

def test_escape_xpath_literal_handles_single_double_and_mixed_quotes():
    assert escape_xpath_literal("Zara") == "'Zara'"
    assert escape_xpath_literal("Levi's") == '"Levi\'s"'
    assert escape_xpath_literal('Size "L"') == "'Size \"L\"'"

    mixed = "Levi's \"501\" Jeans"
    escaped = escape_xpath_literal(mixed)
    assert escaped.startswith("concat(")
    assert escaped == "concat('Levi', \"'\", 's \"501\" Jeans')"


def test_safe_react_input_uses_js_and_falls_back_to_send_keys():
    driver = MagicMock()
    element = MagicMock()

    with patch("src.browser.dom_helpers.time.sleep"):
        ok_js = safe_react_input(driver, element, "Куртка Zara")

    assert ok_js is True
    driver.execute_script.assert_called_once()
    element.send_keys.assert_not_called()

    # Если execute_script выбросил ошибку — срабатывает fallback clear + send_keys
    driver.execute_script.side_effect = RuntimeError("JS error")
    ok_fallback = safe_react_input(driver, element, "Fallback text")
    assert ok_fallback is True
    element.clear.assert_called_once()
    element.send_keys.assert_called_once_with("Fallback text")


def test_select_react_combobox_option_clicks_matching_option():
    driver = MagicMock()
    combo_input = MagicMock()
    wait = MagicMock()

    opt_wrong = MagicMock()
    opt_wrong.text = "Adidas"
    opt_target = MagicMock()
    opt_target.text = "Levi's"

    dropdown = MagicMock()
    dropdown.find_elements.return_value = [opt_wrong, opt_target]
    wait.until.return_value = dropdown

    with patch("src.browser.dom_helpers.time.sleep"):
        selected = select_react_combobox_option(
            driver,
            combo_input,
            "levi's",
            wait=wait,
            use_safe_input=False,
            fallback_enter=False,
            type_pause=0.0,
        )

    assert selected is True
    combo_input.click.assert_called_once()
    combo_input.send_keys.assert_called_once_with("levi's")
    opt_target.click.assert_called_once()
    opt_wrong.click.assert_not_called()


def test_select_react_combobox_option_sends_enter_on_timeout_when_fallback_enabled():
    driver = MagicMock()
    combo_input = MagicMock()
    wait = MagicMock()
    wait.until.side_effect = TimeoutError("Dropdown did not open")

    with patch("src.browser.dom_helpers.time.sleep"):
        selected = select_react_combobox_option(
            driver,
            combo_input,
            "віскоза",
            wait=wait,
            use_safe_input=False,
            fallback_enter=True,
            type_pause=0.0,
        )

    assert selected is True
    assert combo_input.send_keys.call_args_list[-1][0][0] == Keys.ENTER


def test_close_escape_popup_and_close_modal_by_xpath():
    driver = MagicMock()
    body = MagicMock()
    hidden_modal = MagicMock()
    hidden_modal.is_displayed.return_value = False
    visible_modal = MagicMock()
    visible_modal.is_displayed.return_value = True

    driver.find_element.return_value = body
    driver.find_elements.return_value = [hidden_modal, visible_modal]

    with patch("src.browser.dom_helpers.time.sleep"):
        close_escape_popup(driver, pre_wait_seconds=0.0)
        closed = close_modal_by_xpath(driver, "//div[@class='modal']")

    assert closed is True
    assert body.send_keys.call_count == 3


# =============================================================================
# 2. Тесты BrowserManager, очистки вкладок и независимости сканера/аудита от ShafaPoster
# =============================================================================

def test_browser_manager_cleanup_extra_tabs_keeps_only_active_tab():
    manager = BrowserManager(auto_start=False)

    open_tabs = ["tab_1", "tab_2", "tab_3"]
    state = {"active": "tab_3"}

    mock_driver = MagicMock()
    type(mock_driver).window_handles = property(lambda self: list(open_tabs))
    type(mock_driver).current_window_handle = property(lambda self: state["active"])

    def fake_switch(handle):
        state["active"] = handle

    def fake_close():
        if state["active"] in open_tabs:
            open_tabs.remove(state["active"])

    mock_driver.switch_to.window.side_effect = fake_switch
    mock_driver.close.side_effect = fake_close
    manager.driver = mock_driver

    manager.cleanup_extra_tabs(keep_current=True)

    assert open_tabs == ["tab_3"]
    assert state["active"] == "tab_3"


def test_poster_publish_auto_publish_cleans_up_extra_tabs():
    mock_browser = MagicMock()
    mock_browser.driver = MagicMock()
    mock_browser.wait = MagicMock()
    mock_browser._initial_tab_consumed = True

    poster = ShafaPoster(browser_manager=mock_browser)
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
    poster.confirm_publish = MagicMock(return_value="https://shafa.ua/uk/men/217000111-new-shirt")

    product = Product(
        title="Shirt",
        price="450",
        description="Desc",
        condition="Новий",
        brand="Zara",
        original_url="https://shafa.ua/uk/men/100001-old-shirt",
    )

    poster.publish(product, ["img.jpg"], deactivate_original=False, auto_publish=True)
    mock_browser.cleanup_extra_tabs.assert_called_once_with(keep_current=True)

    # При ручном режиме (auto_publish=False) вкладки НЕ закрываются, чтобы пользователь мог их проверить
    mock_browser.cleanup_extra_tabs.reset_mock()
    poster.publish(product, ["img.jpg"], deactivate_original=False, auto_publish=False)
    mock_browser.cleanup_extra_tabs.assert_not_called()


def test_scan_reconcile_and_audit_use_browser_manager_without_shafa_poster(tmp_path, monkeypatch):
    monkeypatch.setattr("src.sync.profile_store.SYNC_PROFILES_DIR", str(tmp_path))
    store = ProfileStore()

    app = ShafaApp.__new__(ShafaApp)
    app.profile_store = store
    app.profile_scanner = MagicMock()
    app.profile_scanner.scan_profile_items.return_value = [
        {
            "item_id": "501",
            "url": "https://shafa.ua/uk/men/501-kurtka",
            "title": "Куртка",
            "price": "900",
        }
    ]
    app.profile_scanner.scan_target_account_listings.return_value = []
    app.sold_checker = MagicMock()
    app.sold_checker.audit_donor_profile.return_value = []

    app.active_browser = None
    app.is_running = True
    app.secondary_monitor_var = MagicMock(get=MagicMock(return_value=False))
    app.sync_scan_hidden_var = MagicMock(get=MagicMock(return_value=True))
    app.sync_status_label = MagicMock()
    app.sync_scan_button = MagicMock()
    app.reconcile_button = MagicMock()
    app.audit_status_label = MagicMock()
    app.audit_progress_bar = MagicMock()
    app.audit_start_button = MagicMock()
    app.update_profile_stats_display = MagicMock()
    app.refresh_saved_profiles_dropdown = MagicMock()
    app.render_audit_results = MagicMock()
    app.after = lambda ms, fn: fn()

    mock_browser = MagicMock()
    mock_browser.is_authorized.return_value = True
    mock_browser.is_alive.return_value = False

    with patch("main.prevent_sleep"), \
         patch("main.allow_sleep"), \
         patch("main.BrowserManager", return_value=mock_browser) as mock_bm_cls, \
         patch("main.ShafaPoster") as mock_poster_cls:
        app._run_profile_scan_thread("donor_user")
        app._run_reconciliation_thread("donor_user")
        app._run_sold_audit_thread("donor_user", hidden_mode=True)

    assert mock_bm_cls.call_count == 3
    mock_poster_cls.assert_not_called()


# =============================================================================
# 3. Тесты src/scraper/image_downloader.py
# =============================================================================

def test_create_retry_session_mounts_retry_adapter():
    session = create_retry_session()
    try:
        https_adapter = session.get_adapter("https://shafa.ua")
        retry_cfg = https_adapter.max_retries
        assert retry_cfg.total == 3
        for code in (429, 500, 502, 503, 504):
            assert code in retry_cfg.status_forcelist
    finally:
        session.close()


def test_verify_downloaded_image_valid_corrupted_and_too_small(tmp_path):
    valid_path = str(tmp_path / "valid.jpg")
    with open(valid_path, "wb") as f_valid:
        f_valid.write(_create_jpeg_bytes(200, 200))

    corrupt_path = str(tmp_path / "corrupt.jpg")
    with open(corrupt_path, "wb") as f_corrupt:
        f_corrupt.write(b"<html>502 Bad Gateway</html>")

    tiny_path = str(tmp_path / "tiny.jpg")
    with open(tiny_path, "wb") as f_tiny:
        f_tiny.write(_create_jpeg_bytes(10, 10))

    assert verify_downloaded_image(valid_path, min_width=50, min_height=50) is True
    assert verify_downloaded_image(corrupt_path, min_width=50, min_height=50) is False
    assert verify_downloaded_image(tiny_path, min_width=50, min_height=50) is False


def test_image_downloader_saves_per_item_subfolder_and_filters_broken_images(tmp_path):
    valid_bytes = _create_jpeg_bytes(150, 180)
    broken_bytes = b"not-an-image-binary-payload"
    tiny_bytes = _create_jpeg_bytes(8, 8)

    resp_valid_1 = MagicMock(status_code=200, content=valid_bytes)
    resp_broken = MagicMock(status_code=200, content=broken_bytes)
    resp_tiny = MagicMock(status_code=200, content=tiny_bytes)
    resp_valid_2 = MagicMock(status_code=200, content=valid_bytes)

    mock_session = MagicMock()
    mock_session.get.side_effect = [resp_valid_1, resp_broken, resp_tiny, resp_valid_2]

    downloader = ImageDownloader(
        base_folder=str(tmp_path),
        min_width=50,
        min_height=50,
        session=mock_session,
    )

    paths_item_1 = downloader.download_product_images(
        [
            "https://image-thumbs.shafastatic.net/1_valid.jpg",
            "https://image-thumbs.shafastatic.net/2_broken.jpg",
            "https://image-thumbs.shafastatic.net/3_tiny.jpg",
        ],
        item_url="https://shafa.ua/uk/men/futbolki/217094977-polo-charles",
    )

    paths_item_2 = downloader.download_product_images(
        ["https://image-thumbs.shafastatic.net/4_valid.jpg"],
        item_url="https://shafa.ua/uk/women/sukni/217095555-suknya-zara",
    )

    assert len(paths_item_1) == 1
    assert len(paths_item_2) == 1

    dir_item_1 = os.path.dirname(paths_item_1[0])
    dir_item_2 = os.path.dirname(paths_item_2[0])

    assert dir_item_1 != str(tmp_path)
    assert dir_item_2 != str(tmp_path)
    assert dir_item_1 != dir_item_2
    assert "item_217094977_" in os.path.basename(dir_item_1)
    assert "item_217095555_" in os.path.basename(dir_item_2)
    assert os.path.exists(paths_item_1[0])
    assert os.path.exists(paths_item_2[0])

    # Убеждаемся, что отбракованные файлы были удалены из подпапки первого товара
    assert os.listdir(dir_item_1) == ["photo_1.jpg"]


def test_build_item_subfolder_name_extracts_id_from_urls():
    name_from_slug = build_item_subfolder_name(
        item_url="https://shafa.ua/uk/men/217094977-polo"
    )
    name_from_short = build_item_subfolder_name(
        item_url="https://shafa.ua/uk/p/333444555"
    )
    assert name_from_slug.startswith("item_217094977_")
    assert name_from_short.startswith("item_333444555_")


# =============================================================================
# 4. Тесты src/scraper/parser.py (raw_decode и браузерный fallback __APOLLO_STATE__)
# =============================================================================

def _make_sample_apollo_state(description_text: str = "Відмінний стан") -> dict:
    return {
        "Brand:10": {"__typename": "Brand", "id": "10", "name": "Levi's"},
        "Condition:2": {"__typename": "Condition", "id": "2", "name": "Ідеальний"},
        "Photo:100": {
            "__typename": "Photo",
            "originalUrl": "https://img.shafa.ua/photo_orig_1.jpg",
        },
        "RootCatalog:55": {
            "__typename": "RootCatalog",
            "name": "Джинси",
            "breadcrumbs": [{"__ref": "Breadcrumb:1"}],
        },
        "Breadcrumb:1": {"__typename": "Breadcrumb", "name": "Чоловічий одяг"},
        "Size:7": {"__typename": "Size", "name": "32 / L"},
        "Color:3": {"__typename": "Color", "name": "Синій"},
        "Choice:99": {"__typename": "Choice", "title": "Денім"},
        "ProductDetails:217094977": {
            "__typename": "ProductDetails",
            "id": "217094977",
            "name": "Джинси чоловічі Levi's 501",
            "description": description_text,
            "price": 850,
            "brand": {"__ref": "Brand:10"},
            "condition": {"__ref": "Condition:2"},
            "photos": [{"__ref": "Photo:100"}],
            "category": {"__ref": "RootCatalog:55"},
            "sizes": [{"__ref": "Size:7"}],
            "colors": [{"__ref": "Color:3"}],
            "characteristics": [
                {"title": "Склад тканини", "choices": [{"__ref": "Choice:99"}]}
            ],
        },
    }


def test_extract_apollo_state_raw_decode_handles_tricky_closing_braces_in_description():
    tricky_desc = "Заміри: {пояс: 44 см}; довжина 105 см}; стан супер!"
    apollo_payload = _make_sample_apollo_state(description_text=tricky_desc)
    apollo_json = json.dumps(apollo_payload, ensure_ascii=False)

    html = (
        "<html><head></head><body>"
        f"<script>window.__APOLLO_STATE__ = {apollo_json}; window.__ OTHER__ = {{a: 1}};</script>"
        "</body></html>"
    )

    extracted = extract_apollo_state_from_html(html)
    assert extracted["ProductDetails:217094977"]["description"] == tricky_desc


def test_parser_http_mode_parses_apollo_and_uses_image_downloader():
    apollo_payload = _make_sample_apollo_state(description_text="Текст з фігурними дужками }; ок")
    html = f"<script>window.__APOLLO_STATE__={json.dumps(apollo_payload)}</script>"

    mock_session = MagicMock()
    mock_session.get.return_value = MagicMock(status_code=200, text=html)

    mock_downloader = MagicMock()
    mock_downloader.download_product_images.return_value = ["C:/tmp/item_217094977/photo_1.jpg"]

    parser = ShafaParser(image_downloader=mock_downloader, session=mock_session)
    url = "https://shafa.ua/uk/men/dzhinsi/217094977-dzhinsi-levis"
    product = parser.parse_item(url)

    assert product.title == "Джинси чоловічі Levi's 501"
    assert product.price == "850"
    assert product.brand == "Levi's"
    assert product.condition == "Ідеальний"
    assert product.description == "Текст з фігурними дужками }; ок"
    assert product.characteristics["категорії:"] == ["Джинси", "Чоловічий одяг"]
    assert product.characteristics["розмір:"] == ["32 / L"]
    assert product.characteristics["колір:"] == ["Синій"]
    assert product.characteristics["склад_тканини"] == ["Денім"]
    assert product.downloaded_images == ["C:/tmp/item_217094977/photo_1.jpg"]

    mock_downloader.download_product_images.assert_called_once_with(
        ["https://img.shafa.ua/photo_orig_1.jpg"],
        item_url=url,
        item_id="217094977",
    )


def test_parser_browser_fallback_prefers_window_apollo_state_before_dom_selectors():
    apollo_payload = _make_sample_apollo_state()

    mock_session = MagicMock()
    mock_session.get.return_value = MagicMock(status_code=403, text="Cloudflare challenge")

    mock_downloader = MagicMock()
    mock_downloader.download_product_images.return_value = ["C:/tmp/photo_1.jpg"]

    mock_driver = MagicMock()
    mock_driver.current_window_handle = "main_tab"
    mock_driver.window_handles = ["main_tab", "temp_tab"]
    mock_driver.find_element.return_value = MagicMock()

    def fake_execute_script(script, *args):
        if "window.__APOLLO_STATE__" in script:
            return apollo_payload
        return None

    mock_driver.execute_script.side_effect = fake_execute_script

    parser = ShafaParser(image_downloader=mock_downloader, session=mock_session)
    parser._parse_via_browser_dom_selectors = MagicMock()

    product = parser.parse_item(
        "https://shafa.ua/uk/men/dzhinsi/217094977-dzhinsi-levis",
        fallback_driver=mock_driver,
    )

    assert product.title == "Джинси чоловічі Levi's 501"
    assert product.brand == "Levi's"
    parser._parse_via_browser_dom_selectors.assert_not_called()
    mock_driver.close.assert_called_once()
    mock_driver.switch_to.window.assert_called_with("main_tab")


def test_parser_browser_fallback_uses_dom_selectors_when_apollo_state_missing():
    mock_session = MagicMock()
    mock_session.get.return_value = MagicMock(status_code=503, text="Unavailable")

    mock_downloader = MagicMock()
    mock_driver = MagicMock()
    mock_driver.current_window_handle = "main_tab"
    mock_driver.window_handles = ["main_tab", "temp_tab"]
    mock_driver.find_element.return_value = MagicMock()
    mock_driver.execute_script.return_value = None  # window.__APOLLO_STATE__ отсутствует

    parser = ShafaParser(image_downloader=mock_downloader, session=mock_session)
    expected_fallback_product = Product(
        title="Fallback DOM Product",
        price="500",
        description="DOM Desc",
        condition="Добрий",
        brand="H&M",
        original_url="https://shafa.ua/uk/women/123-item",
    )
    parser._parse_via_browser_dom_selectors = MagicMock(return_value=expected_fallback_product)

    product = parser.parse_item(
        "https://shafa.ua/uk/women/123-item",
        fallback_driver=mock_driver,
    )

    assert product.title == "Fallback DOM Product"
    parser._parse_via_browser_dom_selectors.assert_called_once()
    mock_driver.close.assert_called_once()
