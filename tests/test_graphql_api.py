"""
Юнит-тесты для GraphQL API клиента Shafa.ua, ShafaApiPoster,
извлечения Apollo State ID в парсере и гибридного fallback в ShafaPoster.
"""
import json
import os
from unittest.mock import MagicMock, patch

import pytest

from src.api.shafa_graphql import (
    ShafaApiError,
    ShafaAuthError,
    ShafaGraphQLClient,
    ShafaGraphQLError,
    ShafaRateLimitError,
)
from src.models import Product
from src.publisher.api_poster import (
    ShafaApiPoster,
    extract_catalog_slug_from_url,
    parse_price_int,
)
from src.publisher.poster import ShafaPoster
from src.scraper.parser import ShafaParser


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None, text="", url="https://shafa.ua/uk/women/kurtki/999-test"):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
        self.url = url
        self.headers = {"Content-Type": "application/json" if json_data is not None else "text/html"}

    def json(self):
        if self._json_data is None:
            raise ValueError("No JSON")
        return self._json_data


# ---------------------------------------------------------------------------
# 1. Тесты извлечения ID/slug/enum из Apollo State в ShafaParser
# ---------------------------------------------------------------------------
def test_parser_extracts_graphql_ids_from_apollo_state():
    apollo_state = {
        "ProductDetails:123456": {
            "id": "123456",
            "name": "Куртка Zara чорна",
            "description": "Стан ідеальний",
            "price": 1200,
            "isActive": True,
            "brand": {"__ref": "Brand:42"},
            "condition": {"__ref": "Condition:2"},
            "catalog": {"__ref": "CatalogType:77"},
            "sizes": [{"__ref": "Size:15"}, {"__ref": "Size:16"}],
            "colors": [{"__ref": "Color:12"}],
            "characteristics": [
                {
                    "title": "Склад",
                    "choices": [{"__ref": "Choice:501"}, {"__ref": "Choice:502"}],
                }
            ],
            "photos": [],
        },
        "Brand:42": {"id": 42, "name": "Zara"},
        "Condition:2": {"id": 2, "name": "Ідеальний", "enum": "IDEAL"},
        "CatalogType:77": {"id": 77, "name": "Куртки", "slug": "kurtki"},
        "Size:15": {"id": 15, "name": "38 / M"},
        "Size:16": {"id": 16, "name": "40 / L"},
        "Color:12": {"id": 12, "name": "Чорний"},
        "Choice:501": {"id": 501, "title": "Бавовна"},
        "Choice:502": {"id": 502, "title": "Поліестер"},
    }

    parser = ShafaParser()
    product = parser._build_product_from_apollo_state(
        apollo_state,
        url="https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/123456-kurtka-zara",
    )

    assert product.product_id == "123456"
    assert product.brand_id == 42
    assert product.condition_enum == "IDEAL"
    assert product.catalog_id == 77
    assert product.catalog_slug == "kurtki"
    assert product.size_ids == [15, 16]
    assert product.color_ids == [12]
    assert product.characteristic_choice_ids == [501, 502]


# ---------------------------------------------------------------------------
# 2. Тесты ShafaGraphQLClient (cookies, CSRF, ошибки, мутации)
# ---------------------------------------------------------------------------
def test_graphql_client_sync_and_persist_cookies(tmp_path):
    cookie_file = tmp_path / "cookies.json"
    client = ShafaGraphQLClient(cookies_path=str(cookie_file))

    fake_driver = MagicMock()
    fake_driver.execute_cdp_cmd.return_value = {
        "cookies": [
            {"name": "sessionid", "value": "sess_abc", "domain": ".shafa.ua", "path": "/"},
            {"name": "csrftoken", "value": "csrf_xyz", "domain": "shafa.ua", "path": "/"},
            {"name": "other", "value": "ignore", "domain": "google.com", "path": "/"},
        ]
    }

    count = client.sync_cookies_from_driver(fake_driver, save_to_file=True)
    assert count == 2
    assert client.get_csrf_token() == "csrf_xyz"
    assert cookie_file.exists()

    # Проверяем загрузку из файла в новый экземпляр клиента
    client2 = ShafaGraphQLClient(cookies_path=str(cookie_file))
    assert client2.load_cookies_from_file() is True
    assert client2.get_csrf_token() == "csrf_xyz"


def test_graphql_client_auth_and_rate_limit_errors():
    client = ShafaGraphQLClient(auto_load_cookies=False)

    client.session.post = MagicMock(return_value=_FakeResponse(status_code=401, text="Unauthorized"))
    with pytest.raises(ShafaAuthError, match="401"):
        client.create_product({"catalog": "kurtki"})

    client.session.post = MagicMock(return_value=_FakeResponse(status_code=429, text="Too Many Requests"))
    with pytest.raises(ShafaRateLimitError, match="429"):
        client.create_product({"catalog": "kurtki"})

    client.session.post = MagicMock(
        return_value=_FakeResponse(
            status_code=200,
            text="<html><title>Just a moment... Cloudflare</title></html>",
        )
    )
    with pytest.raises(ShafaRateLimitError, match="(?i)cloudflare"):
        client.create_product({"catalog": "kurtki"})


def test_graphql_client_upload_photo_and_create_product(tmp_path):
    img_path = tmp_path / "photo1.jpg"
    img_path.write_bytes(b"\xff\xd8\xff\xe0FAKEJPEG")

    client = ShafaGraphQLClient(auto_load_cookies=False)
    client.session.cookies.set("shafa_csrftoken", "csrf_123", domain="shafa.ua")

    def fake_post(url, **kwargs):
        if "files" in kwargs:
            assert kwargs["data"]["operationName"] == "UploadPhoto"
            assert json.loads(kwargs["data"]["variables"]) == {"file": "file"}
            assert kwargs["headers"]["X-CSRFToken"] == "csrf_123"
            return _FakeResponse(
                200,
                {
                    "data": {
                        "uploadPhoto": {
                            "idStr": "photo_id_001",
                            "thumbnailUrl": "https://img/thumb.jpg",
                            "originalUrl": "https://img/orig.jpg",
                            "errors": None,
                        }
                    }
                },
            )
        payload = kwargs["json"]
        if payload["operationName"] == "CreateProduct":
            return _FakeResponse(
                200,
                {
                    "data": {
                        "createProduct": {
                            "createdProduct": {"id": 987654},
                            "errors": None,
                        }
                    }
                },
            )
        raise AssertionError(f"Unexpected call: {payload}")

    client.session.post = MagicMock(side_effect=fake_post)

    uploaded = client.upload_photo(str(img_path))
    assert uploaded["idStr"] == "photo_id_001"

    created = client.create_product({"catalog": "kurtki", "photosStr": ["photo_id_001"]})
    assert created["id"] == 987654


def test_graphql_client_deactivate_and_change_price():
    client = ShafaGraphQLClient(auto_load_cookies=False)
    client.session.post = MagicMock(
        return_value=_FakeResponse(
            200,
            {"data": {"deactivateProducts": {"isSuccess": True, "errors": None}}},
        )
    )
    assert client.deactivate_products([111, 222]) is True

    client.session.post = MagicMock(
        return_value=_FakeResponse(
            200,
            {"data": {"changeProductPrice": {"isSuccess": True, "errors": None}}},
        )
    )
    assert client.change_product_price([111], method="INCREASE", price_type="ABSOLUTE", value=50) is True


# ---------------------------------------------------------------------------
# 3. Тесты ShafaApiPoster
# ---------------------------------------------------------------------------
def test_helpers_slug_and_price():
    assert extract_catalog_slug_from_url("https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/217094977-kurtka") == "kurtki"
    assert extract_catalog_slug_from_url("https://shafa.ua/uk/p/217094977") is None
    assert parse_price_int("1 450 грн") == 1450
    assert parse_price_int("0") is None


def test_api_poster_publish_full_flow(tmp_path):
    img_path = tmp_path / "p1.jpg"
    img_path.write_bytes(b"\xff\xd8\xff\xe0DATA")

    mock_client = MagicMock(spec=ShafaGraphQLClient)
    mock_client.get_colors.return_value = [{"id": 12, "name": "Чорний", "enum": "BLACK"}]
    mock_client.upload_photo.return_value = {"idStr": "ph_1"}
    mock_client.create_product.return_value = {"id": 555777}
    mock_client.resolve_canonical_product_url.return_value = "https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/555777-kurtka-zara"
    mock_client.deactivate_products.return_value = True

    product = Product(
        title="Куртка Zara",
        price="1500",
        description="Відмінний стан",
        condition="Ідеальний",
        brand="Zara",
        original_url="https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/111222-old-kurtka",
        catalog_slug="kurtki",
        brand_id=42,
        condition_enum="IDEAL",
        size_ids=[15, 16],
        color_ids=[12],
        characteristic_choice_ids=[501],
    )

    poster = ShafaApiPoster(client=mock_client)
    new_url = poster.publish(product, [str(img_path)], deactivate_original=True, auto_publish=True)

    assert new_url == "https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/555777-kurtka-zara"
    mock_client.create_product.assert_called_once()
    sent_vars = mock_client.create_product.call_args[0][0]
    assert sent_vars["catalog"] == "kurtki"
    assert sent_vars["condition"] == "IDEAL"
    assert sent_vars["brand"] == 42
    assert sent_vars["size"] == 15
    assert sent_vars["additionalSizes"] == [16]
    assert sent_vars["colors"] == ["BLACK"]
    assert sent_vars["characteristics"] == [501]
    assert sent_vars["price"] == 1500
    assert sent_vars["photosStr"] == ["ph_1"]
    mock_client.deactivate_products.assert_called_once_with([111222])


# ---------------------------------------------------------------------------
# 4. Тесты гибридного ShafaPoster (API + fallback на Selenium)
# ---------------------------------------------------------------------------
def _make_hybrid_poster(api_poster, mode="api"):
    fake_browser = MagicMock()
    fake_browser.driver = MagicMock()
    fake_browser.wait = MagicMock()
    fake_browser._initial_tab_consumed = False
    return ShafaPoster(
        browser_manager=fake_browser,
        publisher_mode=mode,
        api_poster=api_poster,
    )


def test_hybrid_poster_uses_api_when_auto_publish_true():
    mock_api = MagicMock()
    mock_api.sync_cookies_from_driver.return_value = 2
    mock_api.publish.return_value = "https://shafa.ua/uk/women/kurtki/999000-test"

    poster = _make_hybrid_poster(mock_api, mode="api")
    poster._upload_photos = MagicMock()

    product = Product("Title", "500", "Desc", "Новий", "Zara")
    result = poster.publish(product, ["img1.jpg"], auto_publish=True)

    assert result == "https://shafa.ua/uk/women/kurtki/999000-test"
    mock_api.publish.assert_called_once()
    # Selenium-методы не должны вызываться при успешном API!
    poster._upload_photos.assert_not_called()


def test_hybrid_poster_falls_back_to_selenium_on_api_error():
    mock_api = MagicMock()
    mock_api.sync_cookies_from_driver.return_value = 2
    mock_api.publish.side_effect = ShafaGraphQLError("Validation failed on size")

    poster = _make_hybrid_poster(mock_api, mode="api")
    poster._upload_photos = MagicMock()
    poster._fill_basic_text_fields = MagicMock()
    poster._fill_category = MagicMock()
    poster._fill_condition = MagicMock()
    poster._fill_brand = MagicMock()
    poster._fill_size = MagicMock()
    poster._fill_color = MagicMock()
    poster._fill_additional_characteristics = MagicMock()
    poster._fill_price = MagicMock()
    poster.confirm_publish = MagicMock(return_value="https://shafa.ua/uk/women/kurtki/777-fallback")

    product = Product("Title", "500", "Desc", "Новий", "Zara")
    result = poster.publish(product, ["img1.jpg"], auto_publish=True)

    assert result == "https://shafa.ua/uk/women/kurtki/777-fallback"
    poster._upload_photos.assert_called_once()
    poster.confirm_publish.assert_called_once()


def test_hybrid_poster_propagates_auth_error_after_cookie_resync():
    mock_api = MagicMock()
    mock_api.sync_cookies_from_driver.return_value = 2
    mock_api.publish.side_effect = ShafaAuthError("401 unauthorized: User not authenticated")

    poster = _make_hybrid_poster(mock_api, mode="api")
    product = Product("Title", "500", "Desc", "Новий", "Zara")

    with pytest.raises(ShafaAuthError):
        poster.publish(product, ["img1.jpg"], auto_publish=True)

    # Должен был попытаться 2 раза (первый раз + 1 ретрай после форс-синхронизации cookies)
    assert mock_api.publish.call_count == 2


# ---------------------------------------------------------------------------
# 5. Тесты ускорения: 3-поточный UploadPhoto и prefetch следующего товара
# ---------------------------------------------------------------------------
def test_api_poster_parallel_upload_preserves_exact_photo_order(tmp_path):
    import time

    paths = []
    for i in range(4):
        p = tmp_path / f"img_{i}.jpg"
        p.write_bytes(b"\xff\xd8\xff\xe0DATA")
        paths.append(str(p))

    mock_client = MagicMock(spec=ShafaGraphQLClient)

    def slow_first_upload(file_path):
        idx = int(os.path.basename(file_path).split("_")[1].split(".")[0])
        # Первое фото специально грузится дольше остальных
        time.sleep((3 - idx) * 0.02)
        return {"idStr": f"photo_{idx}"}

    mock_client.upload_photo.side_effect = slow_first_upload

    poster = ShafaApiPoster(client=mock_client)
    ids = poster._upload_all_photos(paths)
    assert ids == ["photo_0", "photo_1", "photo_2", "photo_3"]


def test_pipeline_runner_prefetches_next_item_during_antiban_pause(tmp_path):
    import time
    from src.sync.pipeline_runner import PipelineRunner

    fake_browser = MagicMock()
    fake_browser.driver = None
    fake_browser.is_authorized.return_value = True

    fake_poster = MagicMock()
    fake_poster.is_api_authorized.return_value = True
    fake_poster.publish.side_effect = [
        "https://shafa.ua/uk/women/kurtki/1001-first",
        "https://shafa.ua/uk/women/kurtki/1002-second",
    ]

    parse_calls = []

    def fake_parse(url, fallback_driver=None):
        parse_calls.append(url)
        return Product(
            title=f"Item {len(parse_calls)}",
            price="500",
            description="Desc",
            condition="Новий",
            brand="Zara",
            original_url=url,
            downloaded_images=[f"img_{len(parse_calls)}.jpg"],
        )

    fake_parser = MagicMock()
    fake_parser.parse_item.side_effect = fake_parse

    runner = PipelineRunner(
        browser=fake_browser,
        poster=fake_poster,
        parser=fake_parser,
        prepare_images_fn=lambda imgs, folder: imgs,
        pause_min=0.05,
        pause_max=0.05,
        state_path=str(tmp_path / "state.json"),
    )

    urls = [
        "https://shafa.ua/uk/item/111-first",
        "https://shafa.ua/uk/item/222-second",
    ]
    summary = runner.run_manual_urls(urls=urls, auto_publish=True)

    assert summary["success"] == 2
    assert summary["failed"] == 0
    # Второй товар был предзагружен ровно 1 раз (не парсился повторно!)
    assert parse_calls == urls


def test_graphql_client_retries_on_transient_520_and_rewinds_file(tmp_path):
    img_path = tmp_path / "retry_photo.jpg"
    img_path.write_bytes(b"\xff\xd8\xff\xe0RETRYDATA")

    client = ShafaGraphQLClient(auto_load_cookies=False)
    client.session.cookies.set("shafa_csrftoken", "csrf_ok", domain="shafa.ua")

    attempts = []

    def flaky_post(url, **kwargs):
        file_obj = kwargs["files"]["file"][1]
        content = file_obj.read()
        attempts.append(content)
        if len(attempts) == 1:
            return _FakeResponse(status_code=520, text="Cloudflare 520 Error")
        return _FakeResponse(
            200,
            {
                "data": {
                    "uploadPhoto": {
                        "idStr": "recovered_id_520",
                        "thumbnailUrl": "https://img/t.jpg",
                        "originalUrl": "https://img/o.jpg",
                        "errors": None,
                    }
                }
            },
        )

    client.session.post = MagicMock(side_effect=flaky_post)
    with patch("src.api.shafa_graphql.time.sleep", return_value=None):
        res = client.upload_photo(str(img_path))

    assert res["idStr"] == "recovered_id_520"
    assert len(attempts) == 2
    assert attempts[0] == attempts[1] == b"\xff\xd8\xff\xe0RETRYDATA"
