import io
import json
import logging
from unittest.mock import MagicMock, patch

import pytest
import requests
from PIL import Image, ImageDraw

import src.config as app_config
from src.models import Product
from src.sync.pipeline_runner import PipelineRunner
from src.sync.profile_store import ProfileStore
from src.sync.sold_checker import SoldChecker
from src.utils.image_hash_utils import (
    are_galleries_matching,
    compute_image_phash_from_bytes,
    deduplicate_gallery_image_urls,
    get_gallery_phashes,
    hamming_distance,
)


def _make_patterned_jpeg_bytes(width: int, height: int, pattern_kind: str) -> bytes:
    """Создаёт синтетическое контрастное JPEG-изображение с уникальным геометрическим рисунком для pHash."""
    img = Image.new("RGB", (width, height), color=(240, 240, 240))
    draw = ImageDraw.Draw(img)

    if pattern_kind == "diagonal_stripes":
        step = 0
        while step < width:
            draw.line([(step, 0), (0, step)], fill=(20, 30, 180), width=14)
            step += 45
        draw.rectangle([width // 4, height // 4, width // 2, height // 2], fill=(200, 40, 40))
    elif pattern_kind == "circle_target":
        draw.ellipse([20, 20, width - 20, height - 20], fill=(30, 150, 60))
        draw.ellipse([80, 80, width - 80, height - 80], fill=(250, 220, 30))
        draw.rectangle([width // 2 - 25, 0, width // 2 + 25, height], fill=(15, 15, 15))
    elif pattern_kind == "checker_blocks":
        cell_w = max(20, width // 4)
        cell_h = max(20, height // 4)
        row = 0
        while row < 4:
            col = 0
            while col < 4:
                if (row + col) % 2 == 0:
                    x0 = col * cell_w
                    y0 = row * cell_h
                    draw.rectangle([x0, y0, x0 + cell_w, y0 + cell_h], fill=(25, 25, 25))
                col += 1
            row += 1
    else:
        draw.polygon([(0, height), (width // 2, 10), (width, height)], fill=(140, 20, 160))
        draw.rectangle([10, 10, width // 3, height // 3], fill=(250, 180, 20))

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _make_apollo_html(item_id: str, photo_urls: list[str]) -> str:
    """Формирует минимальный HTML карточки Shafa с window.__APOLLO_STATE__ и списком фото."""
    photo_refs = []
    apollo_state = {}

    for idx, url in enumerate(photo_urls, start=1):
        ref_key = f"Photo:{item_id}_{idx}"
        photo_refs.append({"__ref": ref_key})
        apollo_state[ref_key] = {
            "__typename": "Photo",
            "id": f"{item_id}_{idx}",
            "originalUrl": url,
            "thumbnailUrl": f"{url}_100_100",
        }

    apollo_state[f"ProductDetails:{item_id}"] = {
        "__typename": "ProductDetails",
        "id": str(item_id),
        "name": f"Item {item_id}",
        "photos": photo_refs,
    }
    serialized = json.dumps(apollo_state, ensure_ascii=False)
    return f"<html><head></head><body><script>window.__APOLLO_STATE__ = {serialized};</script></body></html>"


def _make_mock_http_response(status_code: int = 200, text: str = "", content: bytes = b"", content_type: str = ""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.content = content
    headers = {}
    if content_type:
        headers["Content-Type"] = content_type
    resp.headers = headers
    return resp


def _flip_lowest_bits(hex_hash: str, bits_to_flip: int) -> str:
    """Инвертирует ровно bits_to_flip младших бит 64-битного hex pHash."""
    value = int(hex_hash, 16)
    mask = 0
    bit_index = 0
    while bit_index < bits_to_flip:
        mask = mask | (1 << bit_index)
        bit_index += 1
    flipped = value ^ mask
    return f"{flipped:016x}"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr("src.sync.profile_store.SYNC_PROFILES_DIR", str(tmp_path))
    return ProfileStore()


def test_hash_images_on_publish_disabled_by_default_in_config_and_pipeline(tmp_path, store):
    """По умолчанию HASH_IMAGES_ON_PUBLISH строго False и публикация не считает хеши галереи."""
    assert app_config.HASH_IMAGES_ON_PUBLISH is False

    img_path = tmp_path / "photo_1.jpg"
    img_path.write_bytes(_make_patterned_jpeg_bytes(320, 320, "diagonal_stripes"))

    store.upsert_scanned_items(
        "elena_tet",
        [
            {
                "item_id": "1001",
                "url": "https://shafa.ua/uk/women/platya/1001-plate-letnee",
                "title": "Платье летнее M",
                "price": "400",
            }
        ],
    )

    mock_browser = MagicMock()
    mock_browser.is_authorized.return_value = True
    mock_browser.driver = None

    mock_parser = MagicMock()
    mock_parser.parse_item.return_value = Product(
        title="Платье летнее M",
        price="400",
        description="Описание",
        condition="Нове",
        brand="",
        original_url="https://shafa.ua/uk/women/platya/1001-plate-letnee",
        downloaded_images=[str(img_path)],
    )

    mock_poster = MagicMock()
    mock_poster.publish.return_value = "https://shafa.ua/uk/women/platya/9001-plate-letnee"

    runner = PipelineRunner(
        browser=mock_browser,
        poster=mock_poster,
        parser=mock_parser,
        profile_store=store,
        prepare_images_fn=lambda paths, _folder: list(paths),
        pause_min=0.0,
        pause_max=0.0,
    )

    with patch("src.sync.pipeline_runner.compute_gallery_phashes_from_files") as mock_local_hash, \
         patch("src.sync.pipeline_runner.get_gallery_phashes") as mock_remote_hash:
        summary = runner.run_profile_migration("elena_tet", auto_publish=True)

    assert summary["success"] == 1
    mock_local_hash.assert_not_called()
    mock_remote_hash.assert_not_called()

    profile_data = store.load_profile("elena_tet")
    assert profile_data["1001"]["status"] == "published"
    assert profile_data["1001"]["my_item_id"] == "9001"
    assert "my_image_hashes" not in profile_data["1001"]


def test_hash_images_on_publish_enabled_saves_my_image_hashes(tmp_path, monkeypatch, store):
    """При включении HASH_IMAGES_ON_PUBLISH = True хеши галереи своего товара сохраняются в запись профиля."""
    monkeypatch.setattr("src.config.HASH_IMAGES_ON_PUBLISH", True)

    img_1 = tmp_path / "up_1.jpg"
    img_2 = tmp_path / "up_2.jpg"
    small_icon = tmp_path / "icon_small.jpg"
    img_1.write_bytes(_make_patterned_jpeg_bytes(360, 420, "diagonal_stripes"))
    img_2.write_bytes(_make_patterned_jpeg_bytes(360, 420, "circle_target"))
    small_icon.write_bytes(_make_patterned_jpeg_bytes(120, 120, "checker_blocks"))

    store.upsert_scanned_items(
        "elena_tet",
        [
            {
                "item_id": "1002",
                "url": "https://shafa.ua/uk/women/bluzy/1002-bluzka-shovkova",
                "title": "Блузка шовкова XL",
                "price": "350",
            }
        ],
    )

    mock_browser = MagicMock()
    mock_browser.is_authorized.return_value = True
    mock_browser.driver = None

    mock_parser = MagicMock()
    mock_parser.parse_item.return_value = Product(
        title="Блузка шовкова XL",
        price="350",
        description="Описание",
        condition="Ідеальний",
        brand="",
        original_url="https://shafa.ua/uk/women/bluzy/1002-bluzka-shovkova",
        downloaded_images=[str(img_1), str(img_2), str(small_icon)],
    )

    mock_poster = MagicMock()
    mock_poster.publish.return_value = "https://shafa.ua/uk/women/bluzy/9002-bluzka-shovkova"

    runner = PipelineRunner(
        browser=mock_browser,
        poster=mock_poster,
        parser=mock_parser,
        profile_store=store,
        prepare_images_fn=lambda paths, _folder: list(paths),
        pause_min=0.0,
        pause_max=0.0,
    )

    summary = runner.run_profile_migration("elena_tet", auto_publish=True)
    assert summary["success"] == 1

    saved_profile = store.load_profile("elena_tet")
    saved_hashes = saved_profile["1002"].get("my_image_hashes")
    assert isinstance(saved_hashes, list)
    # Мелкая иконка 120x120 (< 200px) должна быть отброшена, остаются ровно 2 фото
    assert len(saved_hashes) == 2
    for h_val in saved_hashes:
        assert isinstance(h_val, str)
        assert len(h_val) == 16


def test_gallery_url_deduplication_small_icons_and_network_errors():
    """
    Проверяет:
    - фильтрацию иконок < 200px (по URL и по фактическому размеру картинки),
    - дедупликацию разных размеров одного и того же изображения с выбором лучшего разрешения,
    - устойчивость к HTTP 404 и сетевым ошибкам без падения процесса.
    """
    raw_urls = [
        "https://image-thumbs.shafastatic.net/777111_90_90",
        "https://image-thumbs.shafastatic.net/555001_310_430",
        "https://image.shafastatic.net/555001",
        "https://cdn.example.com/items/coat_300x400.jpg",
        "https://cdn.example.com/items/coat_900x1200.jpg",
        "https://cdn.example.com/items/missing_photo.jpg",
        "https://cdn.example.com/items/network_timeout.jpg",
        "https://cdn.example.com/items/actual_tiny_image.jpg",
    ]

    deduped = deduplicate_gallery_image_urls(raw_urls)
    assert "https://image-thumbs.shafastatic.net/777111_90_90" not in deduped
    assert "https://image-thumbs.shafastatic.net/555001_310_430" not in deduped
    assert "https://image.shafastatic.net/555001" in deduped
    assert "https://cdn.example.com/items/coat_300x400.jpg" not in deduped
    assert "https://cdn.example.com/items/coat_900x1200.jpg" in deduped

    bytes_photo_1 = _make_patterned_jpeg_bytes(400, 500, "diagonal_stripes")
    bytes_photo_2 = _make_patterned_jpeg_bytes(450, 550, "circle_target")
    bytes_tiny = _make_patterned_jpeg_bytes(140, 180, "checker_blocks")

    mock_session = MagicMock()

    def fake_get(url, timeout=10):
        if url == "https://image.shafastatic.net/555001":
            return _make_mock_http_response(200, content=bytes_photo_1, content_type="image/jpeg")
        if url == "https://cdn.example.com/items/coat_900x1200.jpg":
            return _make_mock_http_response(200, content=bytes_photo_2, content_type="image/jpeg")
        if url == "https://cdn.example.com/items/missing_photo.jpg":
            return _make_mock_http_response(404, text="Not Found")
        if url == "https://cdn.example.com/items/network_timeout.jpg":
            raise requests.ConnectionError("Simulated connection reset")
        if url == "https://cdn.example.com/items/actual_tiny_image.jpg":
            return _make_mock_http_response(200, content=bytes_tiny, content_type="image/jpeg")
        return _make_mock_http_response(404)

    mock_session.get.side_effect = fake_get

    hashes = get_gallery_phashes(raw_urls, session=mock_session)
    assert len(hashes) == 2
    assert hashes[0] == compute_image_phash_from_bytes(bytes_photo_1)
    assert hashes[1] == compute_image_phash_from_bytes(bytes_photo_2)

    # Полный 404 карточки товара тоже возвращает пустой список без исключений
    broken_page_session = MagicMock()
    broken_page_session.get.return_value = _make_mock_http_response(404, text="404")
    assert get_gallery_phashes("https://shafa.ua/uk/p/404404", session=broken_page_session) == []


def test_are_galleries_matching_thresholds_and_distant_rejection():
    """
    Проверяет правила are_galleries_matching:
    - хотя бы 1 пара с dist <= 8 -> совпадение;
    - ровно 1 пара с dist = 9..12 -> отказ;
    - хотя бы 2 независимые пары с dist <= 12 -> совпадение;
    - далёкие хеши (dist > 12) -> отказ.
    """
    base_a1 = "0000000000000000"
    base_a2 = "ffff0000ffff0000"
    distant_hash = "5555aaaa5555aaaa"

    # 1. Граничный порог dist == 8 (1 пара) -> True
    cand_dist_8 = _flip_lowest_bits(base_a1, 8)
    assert hamming_distance(base_a1, cand_dist_8) == 8
    res_strong = are_galleries_matching([base_a1, distant_hash], [cand_dist_8])
    assert bool(res_strong) is True
    assert res_strong.is_match is True
    assert res_strong.min_distance == 8
    assert res_strong.strong_matches == 1
    assert res_strong.reason == "strong_phash_match"

    # 2. Только 1 пара с dist == 9 (> 8, но <= 12) -> False
    cand_dist_9 = _flip_lowest_bits(base_a1, 9)
    assert hamming_distance(base_a1, cand_dist_9) == 9
    res_single_medium = are_galleries_matching([base_a1], [cand_dist_9])
    assert bool(res_single_medium) is False
    assert res_single_medium.is_match is False
    assert res_single_medium.min_distance == 9
    assert res_single_medium.strong_matches == 0
    assert res_single_medium.medium_matches == 1

    # 3. Две разные пары с dist == 10 и dist == 12 -> True (правило 2x <= 12)
    cand_1_dist_10 = _flip_lowest_bits(base_a1, 10)
    cand_2_dist_12 = _flip_lowest_bits(base_a2, 12)
    assert hamming_distance(base_a1, cand_1_dist_10) == 10
    assert hamming_distance(base_a2, cand_2_dist_12) == 12

    matched_flag, metrics_dict = are_galleries_matching(
        [base_a1, base_a2],
        [cand_1_dist_10, cand_2_dist_12],
    )
    assert matched_flag is True
    assert metrics_dict["min_distance"] == 10
    assert metrics_dict["strong_matches"] == 0
    assert metrics_dict["medium_matches"] == 2
    assert metrics_dict["reason"] == "double_medium_phash_match"

    # 4. Две пары, где одна dist == 12, а вторая dist == 13 -> False
    cand_2_dist_13 = _flip_lowest_bits(base_a2, 13)
    res_one_over = are_galleries_matching([base_a1, base_a2], [cand_1_dist_10, cand_2_dist_13])
    assert res_one_over.is_match is False

    # 5. Далёкие хеши -> False
    cand_far_1 = _flip_lowest_bits(base_a1, 24)
    cand_far_2 = _flip_lowest_bits(base_a2, 28)
    res_far = are_galleries_matching([base_a1, base_a2], [cand_far_1, cand_far_2])
    assert bool(res_far) is False
    assert res_far.is_match is False
    assert res_far.strong_matches == 0
    assert res_far.medium_matches == 0
    assert res_far.reason == "no_phash_match"


def test_audit_lazy_phash_fallback_relinks_item_and_logs_info(store, caplog):
    """
    Проверяет fallback фото-аудита с моками сети:
    - старый ID донора пропал;
    - донор перевыставил вещь с совершенно новым заголовком, новой ценой (+140%) и ИИ-обложкой,
      но оставил внутреннее фото галереи;
    - текстовый матчинг не находит пару;
    - фото-аудит отсеивает чужие типы одежды/размеры, скачивает галереи только нужных URL,
      находит совпадение по pHash, перепривязывает товар на новый ID вместо sold_or_deleted и пишет INFO.
    """
    username = "elena_tet"
    store.upsert_scanned_items(
        username,
        [
            {
                "item_id": "100",
                "url": "https://shafa.ua/uk/women/rubashki-i-bluzy/bluzy/100-bluzka-bazova-xl",
                "title": "Блузка базова розмір XL",
                "price": "250",
            },
            {
                "item_id": "101",
                "url": "https://shafa.ua/uk/women/rubashki-i-bluzy/bluzy/101-bluzka-aktivna-xl",
                "title": "Блузка активна розмір XL",
                "price": "300",
            },
        ],
    )
    store.mark_item_status(
        username,
        "100",
        "published",
        my_item_url="https://shafa.ua/uk/women/rubashki-i-bluzy/bluzy/900-bluzka-bazova-xl",
        my_item_id="900",
    )
    store.mark_item_status(
        username,
        "101",
        "published",
        my_item_url="https://shafa.ua/uk/women/rubashki-i-bluzy/bluzy/901-bluzka-aktivna-xl",
        my_item_id="901",
    )

    # Витрина донора: #100 пропал, #101 активен (привязан),
    # #201 — джинсы XL (другой тип одежды), #202 — блузка S (несовместимый размер),
    # #203 — перевыставленная блузка XL с новым названием и ценой 600 грн (вместо 250 грн)
    live_donor_items = [
        {
            "item_id": "101",
            "url": "https://shafa.ua/uk/women/rubashki-i-bluzy/bluzy/101-bluzka-aktivna-xl",
            "title": "Блузка активна розмір XL",
            "price": "300",
        },
        {
            "item_id": "201",
            "url": "https://shafa.ua/uk/women/dzhinsy/201-dzhinsi-mom-xl",
            "title": "Джинси мом розмір XL",
            "price": "500",
        },
        {
            "item_id": "202",
            "url": "https://shafa.ua/uk/women/rubashki-i-bluzy/bluzy/202-bluzka-shovk-rozmir-s",
            "title": "Блузка шовк розмір S",
            "price": "550",
        },
        {
            "item_id": "203",
            "url": "https://shafa.ua/uk/women/rubashki-i-bluzy/bluzy/203-eksklyuzivna-italiyska-krasa-xl",
            "title": "Ексклюзивна італійська краса люкс XL",
            "price": "600",
        },
    ]

    mock_scanner = MagicMock()
    mock_scanner.scan_profile_items.return_value = live_donor_items

    bytes_old_cover = _make_patterned_jpeg_bytes(400, 500, "diagonal_stripes")
    bytes_ai_cover = _make_patterned_jpeg_bytes(400, 500, "checker_blocks")
    bytes_shared_inner = _make_patterned_jpeg_bytes(400, 500, "circle_target")

    my_html = _make_apollo_html(
        "900",
        [
            "https://image.shafastatic.net/my_old_cover",
            "https://image.shafastatic.net/shared_inner_photo",
        ],
    )
    relisted_donor_html = _make_apollo_html(
        "203",
        [
            "https://image.shafastatic.net/donor_new_ai_cover",
            "https://image.shafastatic.net/shared_inner_photo",
        ],
    )

    requested_urls = []

    def fake_http_get(url, timeout=10):
        requested_urls.append(url)
        if url == "https://shafa.ua/uk/women/rubashki-i-bluzy/bluzy/900-bluzka-bazova-xl":
            return _make_mock_http_response(200, text=my_html, content_type="text/html")
        if url == "https://shafa.ua/uk/women/rubashki-i-bluzy/bluzy/203-eksklyuzivna-italiyska-krasa-xl":
            return _make_mock_http_response(200, text=relisted_donor_html, content_type="text/html")
        if url == "https://image.shafastatic.net/my_old_cover":
            return _make_mock_http_response(200, content=bytes_old_cover, content_type="image/jpeg")
        if url == "https://image.shafastatic.net/donor_new_ai_cover":
            return _make_mock_http_response(200, content=bytes_ai_cover, content_type="image/jpeg")
        if url == "https://image.shafastatic.net/shared_inner_photo":
            return _make_mock_http_response(200, content=bytes_shared_inner, content_type="image/jpeg")
        raise AssertionError(f"Неожиданный сетевой запрос к отфильтрованному товару: {url}")

    checker = SoldChecker(profile_store=store, profile_scanner=mock_scanner)

    with caplog.at_level(logging.INFO, logger="shafa_logger"), \
         patch("requests.Session.get", side_effect=fake_http_get):
        sold_results = checker.audit_donor_profile(username, driver=MagicMock())

    assert sold_results == []
    # Личный кабинет даже не должен сканироваться, так как все товары оказались активны
    mock_scanner.scan_target_account_listings.assert_not_called()

    # Чужие типы одежды (#201 джинсы), чужие размеры (#202 S) и уже привязанный (#101) не скачивались
    for req_url in requested_urls:
        assert "201-dzhinsi" not in req_url
        assert "202-bluzka" not in req_url
        assert "101-bluzka" not in req_url

    updated_profile = store.load_profile(username)
    assert "100" not in updated_profile
    assert "203" in updated_profile
    relinked = updated_profile["203"]
    assert relinked["donor_state"] == "active"
    assert relinked["my_item_id"] == "900"
    assert len(relinked.get("my_image_hashes", [])) == 2
    assert len(relinked.get("donor_image_hashes", [])) == 2

    found_phash_log = False
    for record in caplog.records:
        if "Фото-аудит (pHash)" in record.message and "#100" in record.message and "#203" in record.message:
            found_phash_log = True
            break
    assert found_phash_log is True


def test_json_hash_cache_saved_and_reused_without_redownloading_on_next_audit(store):
    """
    Проверяет сохранение и повторное использование кэша my_image_hashes и donor_image_hashes в JSON:
    - при первом аудите хеши нашего товара и непривязанного кандидата донора скачиваются и пишутся в JSON;
    - при далёких хешах товар помечается sold_or_deleted;
    - при повторном аудите хеши берутся из JSON профиля без единого повторного HTTP-запроса.
    """
    username = "elena_tet"
    store.upsert_scanned_items(
        username,
        [
            {
                "item_id": "300",
                "url": "https://shafa.ua/uk/women/platya/300-suknya-chorna-l",
                "title": "Сукня чорна розмір L",
                "price": "420",
            },
            {
                "item_id": "301",
                "url": "https://shafa.ua/uk/women/platya/301-suknya-aktivna-l",
                "title": "Сукня активна розмір L",
                "price": "450",
            },
        ],
    )
    store.mark_item_status(
        username,
        "300",
        "published",
        my_item_url="https://shafa.ua/uk/women/platya/9300-suknya-chorna-l",
        my_item_id="9300",
    )
    store.mark_item_status(
        username,
        "301",
        "published",
        my_item_url="https://shafa.ua/uk/women/platya/9301-suknya-aktivna-l",
        my_item_id="9301",
    )

    # #300 продан, #301 активен, #405 — совсем другая новая сукня L у донора (ещё даже не была в upsert_scanned_items)
    live_donor_items = [
        {
            "item_id": "301",
            "url": "https://shafa.ua/uk/women/platya/301-suknya-aktivna-l",
            "title": "Сукня активна розмір L",
            "price": "450",
        },
        {
            "item_id": "405",
            "url": "https://shafa.ua/uk/women/platya/405-novinka-suknya-vechirnya-l",
            "title": "Новинка сукня вечірня L",
            "price": "900",
        },
    ]
    user_cabinet_items = [
        {
            "item_id": "9300",
            "url": "https://shafa.ua/uk/women/platya/9300-suknya-chorna-l",
            "title": "Сукня чорна розмір L",
            "price": "500",
        },
        {
            "item_id": "9301",
            "url": "https://shafa.ua/uk/women/platya/9301-suknya-aktivna-l",
            "title": "Сукня активна розмір L",
            "price": "550",
        },
    ]

    mock_scanner = MagicMock()
    mock_scanner.scan_profile_items.return_value = live_donor_items
    mock_scanner.scan_target_account_listings.return_value = user_cabinet_items

    # Заведомо далёкие по Хэммингу хеши (разные вещи)
    hash_map = {
        "https://shafa.ua/uk/women/platya/9300-suknya-chorna-l": ["0000000000000000"],
        "https://shafa.ua/uk/women/platya/405-novinka-suknya-vechirnya-l": ["0f0f0f0f0f0f0f0f"],
        "https://shafa.ua/uk/women/platya/301-suknya-aktivna-l": ["f0f0f0f0f0f0f0f0"],
    }
    fetch_calls = []

    def mock_hash_fetcher(url: str) -> list[str]:
        fetch_calls.append(url)
        return list(hash_map.get(url, []))

    checker = SoldChecker(
        profile_store=store,
        profile_scanner=mock_scanner,
        gallery_hash_fetcher=mock_hash_fetcher,
    )

    # Аудит №1: хешей ещё нет -> скачиваются и кэшируются в JSON профиля (включая занятого кандидата #301 во 2-м проходе)
    first_results = checker.audit_donor_profile(username, driver=MagicMock())
    assert len(first_results) == 1
    assert first_results[0]["donor_item_id"] == "300"
    assert len(fetch_calls) == 3

    profile_after_first = store.load_profile(username)
    assert profile_after_first["300"]["donor_state"] == "sold_or_deleted"
    assert profile_after_first["300"]["my_image_hashes"] == ["0000000000000000"]
    assert store.get_donor_image_hashes(username, "405") == ["0f0f0f0f0f0f0f0f"]
    assert store.get_donor_image_hashes(username, "301") == ["f0f0f0f0f0f0f0f0"]

    # Проверяем, что кэш реально записан на диск в JSON-файл профиля
    raw_json_on_disk = json.loads(
        open(store.get_profile_path(username), "r", encoding="utf-8").read()
    )
    assert raw_json_on_disk["300"]["my_image_hashes"] == ["0000000000000000"]
    assert raw_json_on_disk["301"]["donor_image_hashes"] == ["f0f0f0f0f0f0f0f0"]
    assert raw_json_on_disk["_donor_image_hashes"]["405"] == ["0f0f0f0f0f0f0f0f"]

    # Аудит №2 (даже с новым экземпляром ProfileStore и SoldChecker): 0 сетевых обращений за хешами
    fetch_calls.clear()
    reloaded_store = ProfileStore()
    second_checker = SoldChecker(
        profile_store=reloaded_store,
        profile_scanner=mock_scanner,
        gallery_hash_fetcher=mock_hash_fetcher,
    )
    second_results = second_checker.audit_donor_profile(username, driver=MagicMock())
    assert len(second_results) == 1
    assert fetch_calls == []


def test_published_donor_card_with_null_my_item_id_is_not_claimed_and_relinks(store):
    """
    Активная карточка донора в профиле со status == 'published' и my_item_id = None
    не должна попадать в claimed_relisted_ids и должна быть доступна для перепривязки.
    """
    username = "elena_tet"
    store.upsert_scanned_items(
        username,
        [
            {
                "item_id": "500",
                "url": "https://shafa.ua/uk/women/platya/500-suknya-shovkova-m",
                "title": "Сукня шовкова розмір M",
                "price": "400",
            },
            {
                "item_id": "501",
                "url": "https://shafa.ua/uk/women/platya/501-eksklyuziv-italiya-m",
                "title": "Ексклюзив Італія люкс M",
                "price": "920",
            },
        ],
    )
    # Карточка #500 реально привязана к нашему объявлению #9500, но её старый ID у донора пропал
    store.mark_item_status(
        username,
        "500",
        "published",
        my_item_url="https://shafa.ua/uk/women/platya/9500-suknya-shovkova-m",
        my_item_id="9500",
    )
    # Карточка #501 имеет статус published, но пустую привязку my_item_id = None
    store.mark_item_status(
        username,
        "501",
        "published",
        my_item_url=None,
        my_item_id=None,
    )

    profile_before = store.load_profile(username)
    assert profile_before["501"]["status"] == "published"
    assert profile_before["501"]["my_item_id"] is None

    live_donor_items = [
        {
            "item_id": "501",
            "url": "https://shafa.ua/uk/women/platya/501-eksklyuziv-italiya-m",
            "title": "Ексклюзив Італія люкс M",
            "price": "920",
        },
    ]

    mock_scanner = MagicMock()
    mock_scanner.scan_profile_items.return_value = live_donor_items

    base_hash = "123456789abcdef0"
    close_hash = _flip_lowest_bits(base_hash, 4)
    hash_map = {
        "https://shafa.ua/uk/women/platya/9500-suknya-shovkova-m": [base_hash],
        "https://shafa.ua/uk/women/platya/501-eksklyuziv-italiya-m": [close_hash],
    }

    def mock_hash_fetcher(url: str) -> list[str]:
        return list(hash_map.get(url, []))

    checker = SoldChecker(
        profile_store=store,
        profile_scanner=mock_scanner,
        gallery_hash_fetcher=mock_hash_fetcher,
    )

    sold_results = checker.audit_donor_profile(username, driver=MagicMock())
    assert sold_results == []
    mock_scanner.scan_target_account_listings.assert_not_called()

    updated_profile = store.load_profile(username)
    assert "500" not in updated_profile
    assert "501" in updated_profile
    assert updated_profile["501"]["my_item_id"] == "9500"
    assert updated_profile["501"]["my_item_url"] == "https://shafa.ua/uk/women/platya/9500-suknya-shovkova-m"
    assert updated_profile["501"]["donor_state"] == "active"


def test_claimed_donor_duplicate_strong_phash_match_prevents_sold_without_overwriting_foreign_binding(
    store,
    caplog,
):
    """
    Если все активные дубли товара у донора уже привязаны к другому my_item_id:
    - при strong_phash_match (min_distance <= 8) наш товар НЕ попадает в sold_or_deleted,
      его donor_state обновляется в 'active', а чужая привязка занятого дубля НЕ перезаписывается;
    - при слабом/среднем совпадении (2x <= 12, но min_distance > 8) занятый дубль не спасает от sold_or_deleted.
    """
    username = "elena_tet"
    store.upsert_scanned_items(
        username,
        [
            {
                "item_id": "600",
                "url": "https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/600-kurtka-zimova-l",
                "title": "Куртка зимова тепла розмір L",
                "price": "1100",
            },
            {
                "item_id": "601",
                "url": "https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/601-kurtka-puhovik-l",
                "title": "Куртка пуховик оригінал розмір L",
                "price": "1650",
            },
        ],
    )
    store.mark_item_status(
        username,
        "600",
        "published",
        my_item_url="https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/9600-kurtka-zimova-l",
        my_item_id="9600",
    )
    store.mark_item_status(
        username,
        "601",
        "published",
        my_item_url="https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/9601-kurtka-puhovik-l",
        my_item_id="9601",
    )
    # Имитируем устаревший статус sold_or_deleted, чтобы убедиться, что он сбросится в active
    store.mark_donor_sold(username, "600")

    # На витрине донора остался только #601 (уже привязанный к нашему другому объявлению #9601)
    live_donor_items = [
        {
            "item_id": "601",
            "url": "https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/601-kurtka-puhovik-l",
            "title": "Куртка пуховик оригінал розмір L",
            "price": "1650",
        },
    ]

    mock_scanner = MagicMock()
    mock_scanner.scan_profile_items.return_value = live_donor_items

    base_hash_1 = "abcdef0123456789"
    base_hash_2 = "fedcba9876543210"
    strong_dup_hash = _flip_lowest_bits(base_hash_1, 6)

    hash_map = {
        "https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/9600-kurtka-zimova-l": [
            base_hash_1,
            base_hash_2,
        ],
        "https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/601-kurtka-puhovik-l": [
            strong_dup_hash,
        ],
    }

    def mock_hash_fetcher(url: str) -> list[str]:
        return list(hash_map.get(url, []))

    checker = SoldChecker(
        profile_store=store,
        profile_scanner=mock_scanner,
        gallery_hash_fetcher=mock_hash_fetcher,
    )

    with caplog.at_level(logging.INFO, logger="shafa_logger"):
        sold_results = checker.audit_donor_profile(username, driver=MagicMock())

    assert sold_results == []
    mock_scanner.scan_target_account_listings.assert_not_called()

    updated_profile = store.load_profile(username)
    # Наша запись #600 осталась на своём ключе, активна и сохранила свою привязку #9600
    assert "600" in updated_profile
    assert updated_profile["600"]["my_item_id"] == "9600"
    assert updated_profile["600"]["donor_state"] == "active"

    # Чужая привязка у занятого дубля #601 НЕ перезаписана
    assert "601" in updated_profile
    assert updated_profile["601"]["my_item_id"] == "9601"
    assert updated_profile["601"]["my_item_url"] == "https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/9601-kurtka-puhovik-l"
    assert updated_profile["601"]["donor_state"] == "active"
    assert updated_profile["601"]["donor_image_hashes"] == [strong_dup_hash]

    found_dup_info_log = False
    for record in caplog.records:
        if (
            "#600" in record.message
            and "#601" in record.message
            and "strong_phash_match" in record.message
        ):
            found_dup_info_log = True
            break
    assert found_dup_info_log is True

    # Дополнительно проверяем, что при double_medium_phash_match (dist 10 и 11 > 8) занятый дубль НЕ срабатывает
    medium_hash_1 = _flip_lowest_bits(base_hash_1, 10)
    medium_hash_2 = _flip_lowest_bits(base_hash_2, 11)
    store.save_donor_image_hashes(username, "601", [medium_hash_1, medium_hash_2])

    mock_scanner.scan_target_account_listings.return_value = [
        {
            "item_id": "9600",
            "url": "https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/9600-kurtka-zimova-l",
            "title": "Куртка зимова тепла розмір L",
            "price": "1300",
        },
        {
            "item_id": "9601",
            "url": "https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/9601-kurtka-puhovik-l",
            "title": "Куртка пуховик оригінал розмір L",
            "price": "1850",
        },
    ]

    sold_after_medium = checker.audit_donor_profile(username, driver=MagicMock())
    assert len(sold_after_medium) == 1
    assert sold_after_medium[0]["donor_item_id"] == "600"
    assert store.load_profile(username)["600"]["donor_state"] == "sold_or_deleted"
