"""
Unit-тесты для исправлений критических багов Этапа 3:
1. ProfileScanner: фикс UnboundLocalError (last_count = 0), парсинг цены, фильтрация плашек ('РЕЗЕРВ' и др.).
2. ProfileStore: защита заголовков от затирания служебными словами/пустотой и атомарный os.replace с повторами.
3. ShafaPoster: проверка SingletonLock, отказ от taskkill всех окон Chrome, безопасный close().
4. Публикация: резервный селектор confirm_publish, вызов deactivate_original строго после публикации,
   статус failed при отсутствии URL в auto_publish=True, изоляция миграции от чекбокса деактивации Вкладки 1.
5. Диалог авторизации: обработка закрытия окна крестиком (WM_DELETE_WINDOW) без зависания потока.
"""
import os
import pytest
from unittest.mock import MagicMock, PropertyMock, patch
from selenium.common.exceptions import TimeoutException

from main import ShafaApp
from src.models import Product
from src.publisher.poster import ShafaPoster, check_chrome_profile_lock
from src.scraper.profile_scanner import ProfileScanner
from src.sync.profile_store import ProfileStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr("src.sync.profile_store.SYNC_PROFILES_DIR", str(tmp_path))
    return ProfileStore()


# =============================================================================
# 1. ProfileScanner: last_count = 0, цена и фильтрация служебных плашек
# =============================================================================

def test_scan_profile_items_empty_catalog_does_not_raise_unbound_local_error():
    scanner = ProfileScanner()
    mock_driver = MagicMock()
    mock_driver.current_window_handle = "tab_main"
    mock_driver.window_handles = ["tab_main", "tab_scan"]

    def fake_execute_script(script, *args):
        if "window.open" in script or "window.scrollTo" in script:
            return None
        if "innerText.match" in script:
            return 0
        return []

    mock_driver.execute_script.side_effect = fake_execute_script

    with patch("src.scraper.profile_scanner.time.sleep"):
        result = scanner.scan_profile_items("empty_seller", mock_driver)

    assert result == []


def test_scan_profile_items_filters_badges_and_extracts_price():
    scanner = ProfileScanner()
    mock_driver = MagicMock()
    mock_driver.current_window_handle = "tab_main"
    mock_driver.window_handles = ["tab_main", "tab_scan"]

    raw_dom_items = [
        {
            "item_id": "216875864",
            "url": "https://shafa.ua/uk/women/bluzy/216875864-bluzka-koftinka-rozmir-2xl",
            "slug": "bluzka-koftinka-rozmir-2xl",
            "title": "РЕЗЕРВ\n450 грн",
            "price": "",
        },
        {
            "item_id": "216875999",
            "url": "https://shafa.ua/uk/men/sorochki/216875999-sorochka-zara-xl",
            "slug": "sorochka-zara-xl",
            "title": "ТОП\nСорочка чоловіча Zara біла XL\n42 / XL / 50",
            "price": "1 250 грн",
        },
    ]

    def fake_execute_script(script, *args):
        if "window.open" in script or "window.scrollTo" in script:
            return None
        if "innerText.match" in script:
            return 2
        return raw_dom_items

    mock_driver.execute_script.side_effect = fake_execute_script

    with patch("src.scraper.profile_scanner.time.sleep"):
        items = scanner.scan_profile_items("elena_tet", mock_driver)

    assert len(items) == 2

    first = items[0]
    assert first["title"] == "bluzka koftinka rozmir 2xl"
    assert first["price"] == "450"

    second = items[1]
    assert second["title"] == "Сорочка чоловіча Zara біла XL"
    assert second["price"] == "1250"


# =============================================================================
# 2. ProfileStore: защита заголовка от затирания и атомарный os.replace
# =============================================================================

def test_upsert_does_not_overwrite_valid_title_with_service_badges_or_empty(store):
    username = "elena_tet"
    item_url = "https://shafa.ua/uk/women/bluzy/216875864-bluzka-koftinka-rozmir-2xl"

    store.upsert_scanned_items(username, [
        {
            "item_id": "216875864",
            "url": item_url,
            "title": "Блузка кофтинка довгий рукав 2XL",
            "price": "420",
        }
    ])

    bad_titles = ["РЕЗЕРВ", "продано", "Бронь", "Чернетка", "Заповнено на 96%", "", "   "]
    for bad_title in bad_titles:
        store.upsert_scanned_items(username, [
            {
                "item_id": "216875864",
                "url": item_url,
                "title": bad_title,
                "price": "",
            }
        ])
        saved = store.load_profile(username)["216875864"]
        assert saved["title"] == "Блузка кофтинка довгий рукав 2XL"
        assert saved["price"] == "420"

    # Нормальный новый заголовок и новая цена корректно обновляются
    store.upsert_scanned_items(username, [
        {
            "item_id": "216875864",
            "url": item_url,
            "title": "Блузка кофтинка нарядна 2XL",
            "price": "490",
        }
    ])
    updated = store.load_profile(username)["216875864"]
    assert updated["title"] == "Блузка кофтинка нарядна 2XL"
    assert updated["price"] == "490"


def test_upsert_new_item_with_reserve_badge_falls_back_to_url_slug(store):
    store.upsert_scanned_items("donor_new", [
        {
            "item_id": "300100",
            "url": "https://shafa.ua/uk/men/hudi/300100-choloviche-hudi-nike-chorne-l",
            "title": "РЕЗЕРВ",
            "price": "700",
        }
    ])
    saved = store.load_profile("donor_new")["300100"]
    assert saved["title"] == "choloviche hudi nike chorne l"
    assert saved["price"] == "700"


def test_save_profile_retries_os_replace_on_windows_permission_error(store):
    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src, dst):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError("WinError 32: файл занят антивирусом")
        return real_replace(src, dst)

    payload = {
        "101": {
            "item_id": "101",
            "url": "https://shafa.ua/uk/men/101-shirt",
            "title": "Shirt",
            "price": "300",
            "status": "pending",
        }
    }

    with patch("src.sync.profile_store.os.replace", side_effect=flaky_replace), \
         patch("src.sync.profile_store.time.sleep"):
        store.save_profile("retry_user", payload)

    assert attempts["count"] == 3
    loaded = store.load_profile("retry_user")
    assert loaded["101"]["title"] == "Shirt"
    assert not os.path.exists(store.get_profile_path("retry_user") + ".tmp")


def test_save_profile_removes_temp_file_when_all_retries_fail(store):
    payload = {"101": {"item_id": "101", "title": "Shirt"}}

    with patch("src.sync.profile_store.os.replace", side_effect=PermissionError("Locked")), \
         patch("src.sync.profile_store.time.sleep"):
        store.save_profile("locked_user", payload)

    assert not os.path.exists(store.get_profile_path("locked_user") + ".tmp")


# =============================================================================
# 3. ShafaPoster: проверка SingletonLock, отсутствие taskkill, безопасный close
# =============================================================================

def test_check_chrome_profile_lock_raises_when_singleton_lock_exists(tmp_path):
    lock_file = tmp_path / "SingletonLock"
    lock_file.write_text("locked", encoding="utf-8")

    with pytest.raises(RuntimeError) as exc_info:
        check_chrome_profile_lock(str(tmp_path))

    assert "SingletonLock" in str(exc_info.value)


def test_poster_init_does_not_run_taskkill_on_profile_conflict(tmp_path, monkeypatch):
    monkeypatch.setattr("src.browser.manager.CHROME_PROFILE_PATH", str(tmp_path))

    with patch("src.browser.manager.webdriver.Chrome", side_effect=Exception("DevToolsActivePort file doesn't exist")), \
         patch("subprocess.run") as mock_subproc:
        with pytest.raises(RuntimeError) as exc_info:
            ShafaPoster(use_secondary_monitor=False, hidden_mode=True)

    assert "занят" in str(exc_info.value)
    mock_subproc.assert_not_called()


def test_poster_close_is_safe_and_idempotent():
    poster = ShafaPoster.__new__(ShafaPoster)
    mock_driver = MagicMock()
    poster.driver = mock_driver

    poster.close()
    poster.close()

    mock_driver.quit.assert_called_once()
    assert poster.driver is None


# =============================================================================
# 4. confirm_publish, порядок deactivate_original и статус failed без URL
# =============================================================================

def test_confirm_publish_uses_fallback_hash_selector_when_primary_times_out():
    poster = ShafaPoster.__new__(ShafaPoster)
    mock_driver = MagicMock()
    type(mock_driver).current_url = PropertyMock(
        return_value="https://shafa.ua/uk/men/futbolki/217094977-polo-charles"
    )
    poster.driver = mock_driver

    mock_btn = MagicMock()
    poster.wait = MagicMock()
    poster.wait.until.side_effect = [TimeoutException("Primary not found"), mock_btn]

    mock_no_ads = MagicMock()
    mock_no_ads.get_attribute.return_value = "https://shafa.ua/uk/new/217094977/thanks"

    mock_prod_link = MagicMock()
    mock_prod_link.get_attribute.return_value = "https://shafa.ua/uk/p/217094977"

    with patch("src.publisher.poster.time.sleep"), \
         patch("selenium.webdriver.support.ui.WebDriverWait") as mock_wdw_cls:
        wdw_instance = MagicMock()
        wdw_instance.until.side_effect = [mock_no_ads, mock_prod_link, True, True]
        mock_wdw_cls.return_value = wdw_instance

        final_url = poster.confirm_publish()

    assert final_url == "https://shafa.ua/uk/men/futbolki/217094977-polo-charles"
    assert poster.wait.until.call_count == 2


def _make_stubbed_poster_for_publish():
    poster = ShafaPoster.__new__(ShafaPoster)
    mock_driver = MagicMock()
    mock_driver.current_url = "https://shafa.ua/uk/new"
    poster.driver = mock_driver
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
    return poster


def test_publish_deactivates_original_strictly_after_confirm_publish():
    poster = _make_stubbed_poster_for_publish()
    call_order = []

    def fake_confirm():
        call_order.append("confirm_publish")
        return "https://shafa.ua/uk/men/217094977-new-item"

    def fake_deactivate(orig_url):
        call_order.append(f"deactivate:{orig_url}")

    poster.confirm_publish = fake_confirm
    poster.deactivate_original = fake_deactivate

    product = Product(
        title="Test Shirt",
        price="500",
        description="Desc",
        condition="Ідеальний",
        brand="Zara",
        original_url="https://shafa.ua/uk/men/100001-old-item",
    )

    result_url = poster.publish(product, ["img1.jpg"], deactivate_original=True, auto_publish=True)

    assert result_url == "https://shafa.ua/uk/men/217094977-new-item"
    assert call_order == [
        "confirm_publish",
        "deactivate:https://shafa.ua/uk/men/100001-old-item",
    ]


def test_publish_does_not_deactivate_original_when_confirm_returns_none_or_manual():
    poster = _make_stubbed_poster_for_publish()
    poster.confirm_publish = MagicMock(return_value=None)
    poster.deactivate_original = MagicMock()

    product = Product(
        title="Test Shirt",
        price="500",
        description="Desc",
        condition="Ідеальний",
        brand="Zara",
        original_url="https://shafa.ua/uk/men/100001-old-item",
    )

    res_failed_auto = poster.publish(product, ["img1.jpg"], deactivate_original=True, auto_publish=True)
    assert res_failed_auto is None
    poster.deactivate_original.assert_not_called()

    res_manual = poster.publish(product, ["img1.jpg"], deactivate_original=True, auto_publish=False)
    assert res_manual is None
    poster.deactivate_original.assert_not_called()


def test_migration_marks_item_failed_when_autopublish_returns_none_and_never_deactivates(store):
    store.upsert_scanned_items("donor_mig", [
        {
            "item_id": "7001",
            "url": "https://shafa.ua/uk/men/7001-donor-shirt",
            "title": "Donor Shirt",
            "price": "400",
        }
    ])

    app = ShafaApp.__new__(ShafaApp)
    app.profile_store = store
    app.should_stop = False
    app.is_running = True
    app.active_poster = None
    app.sync_status_label = MagicMock()
    app.sync_progress_bar = MagicMock()
    app.sync_start_button = MagicMock()
    app.sync_stop_button = MagicMock()
    app.start_button = MagicMock()
    app.update_profile_stats_display = MagicMock()
    app.after = lambda ms, fn: fn()

    fake_product = Product(
        title="Donor Shirt",
        price="400",
        description="Desc",
        condition="Ідеальний",
        brand="Zara",
        original_url="https://shafa.ua/uk/men/7001-donor-shirt",
        downloaded_images=["a.jpg"],
    )

    mock_browser = MagicMock()
    mock_browser.is_authorized.return_value = True
    mock_browser.is_alive.return_value = True

    mock_poster = MagicMock()
    mock_poster.is_authorized.return_value = True
    mock_poster.publish.return_value = None  # Сбой подтверждения публикации

    mock_parser = MagicMock()
    mock_parser.parse_item.return_value = fake_product

    with patch("main.prevent_sleep"), \
         patch("main.allow_sleep"), \
         patch("main.prepare_image_folder"), \
         patch("main.prepare_images_for_upload", return_value=["cropped_a.jpg"]), \
         patch("main.BrowserManager", return_value=mock_browser), \
         patch("main.ShafaPoster", return_value=mock_poster), \
         patch("main.ShafaParser", return_value=mock_parser):
        app._run_migration_thread(
            username="donor_mig",
            batch_limit=10,
            autopublish_flag=True,
            use_secondary_flag=False,
            hidden_flag=True,
        )

    # Проверяем, что деактивация оригинала жестко отключена в миграции Вкладки 2
    mock_poster.publish.assert_called_once_with(
        fake_product,
        ["cropped_a.jpg"],
        deactivate_original=False,
        auto_publish=True,
    )

    # Проверяем, что товар НЕ помечен как published, а получил статус failed с причиной
    saved_item = store.load_profile("donor_mig")["7001"]
    assert saved_item["status"] == "failed"
    assert saved_item["error"] is not None
    assert "URL" in saved_item["error"]


# =============================================================================
# 5. Диалог авторизации: закрытие крестиком (WM_DELETE_WINDOW)
# =============================================================================

def test_request_login_dialog_wm_delete_window_cancels_cleanly():
    app = ShafaApp.__new__(ShafaApp)
    registered_protocols = {}
    mock_dialog = MagicMock()
    mock_dialog.winfo_exists.return_value = True

    def capture_protocol(name, callback):
        registered_protocols[name] = callback

    mock_dialog.protocol.side_effect = capture_protocol

    def run_immediately(ms, callback):
        callback()
        # Имитируем нажатие пользователем системного крестика окна
        assert "WM_DELETE_WINDOW" in registered_protocols
        registered_protocols["WM_DELETE_WINDOW"]()

    app.after = run_immediately

    with patch("main.ctk.CTkToplevel", return_value=mock_dialog), \
         patch("main.ctk.CTkLabel"), \
         patch("main.ctk.CTkFrame"), \
         patch("main.ctk.CTkButton"):
        agreed = app.request_login_dialog()

    assert agreed is False
    mock_dialog.destroy.assert_called_once()
