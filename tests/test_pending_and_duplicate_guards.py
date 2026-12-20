from unittest.mock import MagicMock

import pytest

import src.sync.profile_store as profile_store_module
from src.models import Product
from src.scraper.parser import DonorItemUnavailableError, ShafaParser
from src.sync.pipeline_runner import PipelineRunner
from src.sync.profile_store import ProfileStore


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(tmp_path))
    return ProfileStore()


def _make_dummy_product(url: str, title: str = "Test item") -> Product:
    return Product(
        title=title,
        price="550",
        description="Test description",
        condition="Ідеальний",
        brand="Levi's",
        original_url=url,
        characteristics={},
        downloaded_images=["img1.jpg"],
    )


def _make_dummy_browser():
    browser = MagicMock()
    browser.is_authorized.return_value = True
    browser.driver = MagicMock()
    browser.driver.current_url = "https://shafa.ua/uk/new"
    browser.driver.title = "Shafa"
    browser.driver.find_elements.return_value = []
    browser.driver.window_handles = ["tab-1"]
    return browser


# =============================================================================
# 1. Очистка мёртвых pending-товаров при полном сканировании витрины донора
# =============================================================================


def test_upsert_marks_missing_pending_items_as_skipped_and_sold(isolated_store):
    username = "donor_scan_cleanup"
    initial_items = [
        {
            "item_id": "101",
            "url": "https://shafa.ua/uk/item/101-kurtka-cholovicha-zara-l",
            "title": "Куртка чоловіча Zara L",
            "price": "800",
        },
        {
            "item_id": "102",
            "url": "https://shafa.ua/uk/item/102-dzhinsi-levis-s",
            "title": "Джинси Levi's S",
            "price": "550",
        },
        {
            "item_id": "103",
            "url": "https://shafa.ua/uk/item/103-sorochka-next-m",
            "title": "Сорочка Next M",
            "price": "400",
        },
        {
            "item_id": "104",
            "url": "https://shafa.ua/uk/item/104-svetr-hm-xl",
            "title": "Светр H&M XL",
            "price": "450",
        },
    ]
    isolated_store.upsert_scanned_items(username, initial_items)

    # #103 уже опубликован, #104 заморожен флагом audit_ignored
    isolated_store.mark_item_status(
        username,
        "103",
        "published",
        my_item_url="https://shafa.ua/uk/item/999103-sorochka-next-m",
        my_item_id="999103",
    )
    data = isolated_store.load_profile(username)
    data["104"]["audit_ignored"] = True
    isolated_store.save_profile(username, data)

    # Повторное полное сканирование: #102 пропал с витрины, #101 остался, #105 новый
    rescan_items = [
        {
            "item_id": "101",
            "url": "https://shafa.ua/uk/item/101-kurtka-cholovicha-zara-l",
            "title": "Куртка чоловіча Zara L",
            "price": "800",
        },
        {
            "item_id": "105",
            "url": "https://shafa.ua/uk/item/105-futbolka-nike-m",
            "title": "Футболка Nike M",
            "price": "300",
        },
    ]
    new_cnt, total_cnt = isolated_store.upsert_scanned_items(username, rescan_items)
    assert new_cnt == 1
    assert total_cnt == 5

    updated = isolated_store.load_profile(username)
    assert updated["101"]["status"] == "pending"
    assert updated["101"]["donor_state"] == "active"

    assert updated["102"]["status"] == "skipped"
    assert updated["102"]["donor_state"] == "sold_or_deleted"

    # Опубликованный #103 и замороженный #104 не должны переводиться в skipped
    assert updated["103"]["status"] == "published"
    assert updated["104"]["status"] == "pending"

    assert updated["105"]["status"] == "pending"
    assert updated["105"]["donor_state"] == "active"


def test_upsert_empty_scan_does_not_wipe_pending_items(isolated_store):
    username = "donor_empty_scan"
    isolated_store.upsert_scanned_items(
        username,
        [
            {
                "item_id": "201",
                "url": "https://shafa.ua/uk/item/201-shtany-nike-m",
                "title": "Штани Nike M",
                "price": "600",
            }
        ],
    )

    isolated_store.upsert_scanned_items(username, [])
    updated = isolated_store.load_profile(username)
    assert updated["201"]["status"] == "pending"
    assert updated["201"]["donor_state"] == "active"


# =============================================================================
# 2. Проверка перед публикацией: снят / продан / 404 -> skipped + sold_or_deleted
# =============================================================================


def test_parser_raises_unavailable_on_http_404_without_browser_fallback():
    mock_session = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 404
    mock_resp.url = "https://shafa.ua/uk/item/217119026-dzhinsi-cholovichi-levis-sini-s-bavovna"
    mock_session.get.return_value = mock_resp

    mock_downloader = MagicMock()
    parser = ShafaParser(image_downloader=mock_downloader, session=mock_session)
    fallback_driver = MagicMock()

    with pytest.raises(DonorItemUnavailableError):
        parser.parse_item(
            "https://shafa.ua/uk/item/217119026-dzhinsi-cholovichi-levis-sini-s-bavovna",
            fallback_driver=fallback_driver,
        )

    fallback_driver.execute_script.assert_not_called()
    mock_downloader.download_product_images.assert_not_called()


def test_parser_raises_unavailable_on_sold_apollo_state():
    mock_downloader = MagicMock()
    parser = ShafaParser(image_downloader=mock_downloader, session=MagicMock())

    sold_variants = [
        {"id": "1", "name": "Джинси", "isSold": True},
        {"id": "2", "name": "Джинси", "isActive": False},
        {"id": "3", "name": "Джинси", "status": "SOLD"},
        {"id": "4", "name": "Джинси", "isDeleted": True},
    ]
    for prod_payload in sold_variants:
        apollo = {f"ProductDetails:{prod_payload['id']}": prod_payload}
        with pytest.raises(DonorItemUnavailableError):
            parser._build_product_from_apollo_state(apollo, "https://shafa.ua/uk/item/1-dzhinsi")

    mock_downloader.download_product_images.assert_not_called()


def test_pipeline_runner_skips_sold_or_404_donor_item_without_publishing(isolated_store):
    username = "donor_sold_before_publish"
    isolated_store.upsert_scanned_items(
        username,
        [
            {
                "item_id": "301",
                "url": "https://shafa.ua/uk/item/301-prodaniy-tovar-levis-s",
                "title": "Проданий товар Levi's S",
                "price": "500",
            },
            {
                "item_id": "302",
                "url": "https://shafa.ua/uk/item/302-zhyviy-tovar-zara-m",
                "title": "Живий товар Zara M",
                "price": "700",
            },
        ],
    )

    browser = _make_dummy_browser()
    parser = MagicMock()

    def fake_parse_item(url, fallback_driver=None):
        if "301" in url:
            raise DonorItemUnavailableError("Товар недоступен у донора (HTTP-статус 404)")
        return _make_dummy_product(url, title="Живий товар Zara M")

    parser.parse_item.side_effect = fake_parse_item

    poster = MagicMock()
    poster.publish.return_value = "https://shafa.ua/uk/item/888302-zhyviy-tovar-zara-m"

    runner = PipelineRunner(
        browser=browser,
        poster=poster,
        parser=parser,
        profile_store=isolated_store,
        prepare_images_fn=lambda imgs, folder: imgs,
        pause_min=0,
        pause_max=0,
        hash_images_on_publish=False,
    )

    summary = runner.run_profile_migration(username, auto_publish=True)

    assert summary["skipped"] == 1
    assert summary["success"] == 1
    assert summary["failed"] == 0
    assert poster.publish.call_count == 1

    saved = isolated_store.load_profile(username)
    assert saved["301"]["status"] == "skipped"
    assert saved["301"]["donor_state"] == "sold_or_deleted"
    assert saved["301"]["my_item_id"] is None

    assert saved["302"]["status"] == "published"
    assert saved["302"]["my_item_id"] == "888302"


# =============================================================================
# 3. Защита от дубля по слагу (exact_slug) с активным опубликованным товаром
# =============================================================================


def test_pipeline_runner_skips_pending_duplicate_of_active_published_slug(isolated_store):
    username = "lybuch_dup_test"
    isolated_store.upsert_scanned_items(
        username,
        [
            {
                "item_id": "225957171",
                "url": "https://shafa.ua/uk/item/225957171-dzhinsi-cholovichi-levis-sini-s-bavovna",
                "title": "Джинси чоловічі levi's сині s бавовна",
                "price": "550",
            },
            {
                "item_id": "217119026",
                "url": "https://shafa.ua/uk/men/shtany-i-shorty/dzhinsy/217119026-dzhinsi-cholovichi-levis-sini-s-bavovna",
                "title": "dzhinsi cholovichi levis sini s bavovna",
                "price": "",
            },
            {
                "item_id": "333333333",
                "url": "https://shafa.ua/uk/item/333333333-kurtka-cholovicha-zara-chorna-l",
                "title": "Куртка чоловіча Zara чорна L",
                "price": "900",
            },
        ],
    )
    isolated_store.mark_item_status(
        username,
        "225957171",
        "published",
        my_item_url="https://shafa.ua/uk/men/shtany-i-shorty/dzhinsy/217025497-dzhinsi-cholovichi-levis-sini-s-bavovna",
        my_item_id="217025497",
    )

    browser = _make_dummy_browser()
    parser = MagicMock()
    parser.parse_item.side_effect = lambda url, fallback_driver=None: _make_dummy_product(url)

    poster = MagicMock()
    poster.publish.return_value = "https://shafa.ua/uk/item/999333-kurtka-cholovicha-zara-chorna-l"

    runner = PipelineRunner(
        browser=browser,
        poster=poster,
        parser=parser,
        profile_store=isolated_store,
        prepare_images_fn=lambda imgs, folder: imgs,
        pause_min=0,
        pause_max=0,
        hash_images_on_publish=False,
    )

    summary = runner.run_profile_migration(username, auto_publish=True)

    assert summary["skipped"] == 1
    assert summary["success"] == 1
    assert summary["failed"] == 0

    # Парсер и постер не вызывались для дубля #217119026
    assert parser.parse_item.call_count == 1
    called_url = parser.parse_item.call_args[0][0]
    assert "333333333" in called_url
    assert poster.publish.call_count == 1

    saved = isolated_store.load_profile(username)
    assert saved["217119026"]["status"] == "skipped"
    assert "225957171" in saved["217119026"]["error"]

    # Живая связка #225957171 -> #217025497 не затронута
    assert saved["225957171"]["status"] == "published"
    assert saved["225957171"]["donor_state"] == "active"
    assert saved["225957171"]["my_item_id"] == "217025497"

    assert saved["333333333"]["status"] == "published"
    assert saved["333333333"]["my_item_id"] == "999333"


def test_pipeline_runner_allows_pending_if_same_slug_published_is_not_active(isolated_store):
    username = "donor_sold_published_slug"
    isolated_store.upsert_scanned_items(
        username,
        [
            {
                "item_id": "400",
                "url": "https://shafa.ua/uk/item/400-dzhinsi-cholovichi-levis-sini-s-bavovna",
                "title": "Джинси чоловічі levi's сині s бавовна",
                "price": "550",
            },
            {
                "item_id": "401",
                "url": "https://shafa.ua/uk/item/401-dzhinsi-cholovichi-levis-sini-s-bavovna",
                "title": "Джинси чоловічі levi's сині s бавовна",
                "price": "550",
            },
        ],
    )
    isolated_store.mark_item_status(
        username,
        "400",
        "published",
        my_item_url="https://shafa.ua/uk/item/900400-dzhinsi-cholovichi-levis-sini-s-bavovna",
        my_item_id="900400",
        donor_state="sold_or_deleted",
    )

    browser = _make_dummy_browser()
    parser = MagicMock()
    parser.parse_item.side_effect = lambda url, fallback_driver=None: _make_dummy_product(url)

    poster = MagicMock()
    poster.publish.return_value = "https://shafa.ua/uk/item/900401-dzhinsi-cholovichi-levis-sini-s-bavovna"

    runner = PipelineRunner(
        browser=browser,
        poster=poster,
        parser=parser,
        profile_store=isolated_store,
        prepare_images_fn=lambda imgs, folder: imgs,
        pause_min=0,
        pause_max=0,
        hash_images_on_publish=False,
    )

    summary = runner.run_profile_migration(username, auto_publish=True)

    assert summary["skipped"] == 0
    assert summary["success"] == 1
    assert summary["failed"] == 0

    saved = isolated_store.load_profile(username)
    assert saved["401"]["status"] == "published"
    assert saved["401"]["my_item_id"] == "900401"
