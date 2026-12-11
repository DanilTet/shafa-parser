import io
import json
import logging
from unittest.mock import MagicMock, patch

import pytest
import requests
from PIL import Image, ImageDraw

import src.config as app_config
from src.models import Product
from src.sync.matching import (
    compare_items,
    detect_brand,
    detect_gender,
    detect_item_brand,
    detect_item_gender,
    extract_item_sizes,
    is_phash_candidate_compatible,
)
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
    - одиночная пара с dist == 8 (даже если в одной галерее 1 хеш) -> отказ;
    - одиночная пара с dist <= 4 при 1 хеше хотя бы в одной галерее -> strong_phash_match;
    - минимум 2 независимые пары с dist <= 8 -> strong_phash_match;
    - 2 пары с dist=8..12 (min_dist=8 или min_dist=10, пар<=12: 2) -> отказ;
    - 3 пары с dist <= 10, но min_dist > 6 -> отказ;
    - минимум 3 независимые пары с dist <= 10 и min_dist <= 6 -> double_medium_phash_match;
    - далёкие хеши (dist > 12) -> отказ.
    """
    base_a1 = "0000000000000000"
    base_a2 = "ffff0000ffff0000"
    base_a3 = "0f0f0f0f0f0f0f0f"
    distant_hash = "5555aaaa5555aaaa"

    # 1a. Граничный порог dist == 8 (только 1 пара) -> False
    cand_dist_8 = _flip_lowest_bits(base_a1, 8)
    assert hamming_distance(base_a1, cand_dist_8) == 8
    res_single_dist_8 = are_galleries_matching([base_a1, distant_hash], [cand_dist_8])
    assert bool(res_single_dist_8) is False
    assert res_single_dist_8.is_match is False
    assert res_single_dist_8.min_distance == 8
    assert res_single_dist_8.strong_matches == 1
    assert res_single_dist_8.reason == "no_phash_match"

    # 1b. 1 пара с dist == 4, когда в одной из галерей всего 1 хеш -> True (strong_phash_match)
    cand_dist_4 = _flip_lowest_bits(base_a1, 4)
    assert hamming_distance(base_a1, cand_dist_4) == 4
    res_single_photo_strong = are_galleries_matching([base_a1, distant_hash], [cand_dist_4])
    assert bool(res_single_photo_strong) is True
    assert res_single_photo_strong.is_match is True
    assert res_single_photo_strong.min_distance == 4
    assert res_single_photo_strong.strong_matches == 1
    assert res_single_photo_strong.reason == "strong_phash_match"

    # 1c. 2 независимые пары ровно по dist == 8 (min_dist == 8 > 6) -> False (no_phash_match)
    cand_2_dist_8 = _flip_lowest_bits(base_a2, 8)
    assert hamming_distance(base_a2, cand_2_dist_8) == 8
    res_two_dist_8 = are_galleries_matching([base_a1, base_a2], [cand_dist_8, cand_2_dist_8])
    assert bool(res_two_dist_8) is False
    assert res_two_dist_8.is_match is False
    assert res_two_dist_8.min_distance == 8
    assert res_two_dist_8.strong_matches == 2
    assert res_two_dist_8.reason == "no_phash_match"

    # 1d. 2 независимые пары с dist == 6 и dist == 8 (min_dist == 6 <= 6) -> True (strong_phash_match)
    cand_1_dist_6_strong = _flip_lowest_bits(base_a1, 6)
    assert hamming_distance(base_a1, cand_1_dist_6_strong) == 6
    res_two_strong = are_galleries_matching([base_a1, base_a2], [cand_1_dist_6_strong, cand_2_dist_8])
    assert bool(res_two_strong) is True
    assert res_two_strong.is_match is True
    assert res_two_strong.min_distance == 6
    assert res_two_strong.strong_matches == 2
    assert res_two_strong.reason == "strong_phash_match"

    # 2. Только 1 пара с dist == 9 -> False
    cand_dist_9 = _flip_lowest_bits(base_a1, 9)
    assert hamming_distance(base_a1, cand_dist_9) == 9
    res_single_medium = are_galleries_matching([base_a1], [cand_dist_9])
    assert bool(res_single_medium) is False
    assert res_single_medium.is_match is False
    assert res_single_medium.min_distance == 9
    assert res_single_medium.strong_matches == 0
    assert res_single_medium.medium_matches == 1

    # 3a. Ложный кейс L7457: min_dist=8 и всего 2 пары <= 12 (dist=8 и dist=10) -> False
    cand_2_dist_10 = _flip_lowest_bits(base_a2, 10)
    assert hamming_distance(base_a2, cand_2_dist_10) == 10
    res_two_pairs_min8 = are_galleries_matching([base_a1, base_a2], [cand_dist_8, cand_2_dist_10])
    assert res_two_pairs_min8.is_match is False
    assert res_two_pairs_min8.min_distance == 8
    assert res_two_pairs_min8.reason == "no_phash_match"

    # 3b. Ложный кейс L7416: min_dist=10 и 2 пары <= 12 (dist=10 и dist=12) -> False
    cand_1_dist_10 = _flip_lowest_bits(base_a1, 10)
    cand_2_dist_12 = _flip_lowest_bits(base_a2, 12)
    assert hamming_distance(base_a1, cand_1_dist_10) == 10
    assert hamming_distance(base_a2, cand_2_dist_12) == 12
    res_two_pairs_min10 = are_galleries_matching([base_a1, base_a2], [cand_1_dist_10, cand_2_dist_12])
    assert res_two_pairs_min10.is_match is False
    assert res_two_pairs_min10.min_distance == 10
    assert res_two_pairs_min10.reason == "no_phash_match"

    # 3c. 3 пары с dist <= 10, но min_dist == 8 (> 6) -> False
    cand_3_dist_9 = _flip_lowest_bits(base_a3, 9)
    assert hamming_distance(base_a3, cand_3_dist_9) == 9
    res_three_no_close = are_galleries_matching(
        [base_a1, base_a2, base_a3],
        [cand_dist_8, cand_2_dist_10, cand_3_dist_9],
    )
    assert res_three_no_close.is_match is False
    assert res_three_no_close.min_distance == 8
    assert res_three_no_close.medium_matches == 3
    assert res_three_no_close.reason == "no_phash_match"

    # 3d. 3 независимые пары с dist <= 10 и min_dist == 6 (<= 6) -> True (double_medium_phash_match)
    cand_1_dist_6 = _flip_lowest_bits(base_a1, 6)
    assert hamming_distance(base_a1, cand_1_dist_6) == 6
    matched_flag, metrics_dict = are_galleries_matching(
        [base_a1, base_a2, base_a3],
        [cand_1_dist_6, cand_2_dist_10, cand_3_dist_9],
    )
    assert matched_flag is True
    assert metrics_dict["min_distance"] == 6
    assert metrics_dict["strong_matches"] == 1
    assert metrics_dict["medium_matches"] == 3
    assert metrics_dict["reason"] == "double_medium_phash_match"

    # 4. 3 пары, где одна dist == 6, вторая dist == 10, а третья dist == 11 (> 10) -> False
    cand_3_dist_11 = _flip_lowest_bits(base_a3, 11)
    assert hamming_distance(base_a3, cand_3_dist_11) == 11
    res_one_over = are_galleries_matching(
        [base_a1, base_a2, base_a3],
        [cand_1_dist_6, cand_2_dist_10, cand_3_dist_11],
    )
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
    bytes_shared_inner_1 = _make_patterned_jpeg_bytes(400, 500, "circle_target")
    bytes_shared_inner_2 = _make_patterned_jpeg_bytes(400, 500, "triangle_polygon")

    my_html = _make_apollo_html(
        "900",
        [
            "https://image.shafastatic.net/my_old_cover",
            "https://image.shafastatic.net/shared_inner_photo_1",
            "https://image.shafastatic.net/shared_inner_photo_2",
        ],
    )
    relisted_donor_html = _make_apollo_html(
        "203",
        [
            "https://image.shafastatic.net/donor_new_ai_cover",
            "https://image.shafastatic.net/shared_inner_photo_1",
            "https://image.shafastatic.net/shared_inner_photo_2",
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
        if url == "https://image.shafastatic.net/shared_inner_photo_1":
            return _make_mock_http_response(200, content=bytes_shared_inner_1, content_type="image/jpeg")
        if url == "https://image.shafastatic.net/shared_inner_photo_2":
            return _make_mock_http_response(200, content=bytes_shared_inner_2, content_type="image/jpeg")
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
    assert len(relinked.get("my_image_hashes", [])) == 3
    assert len(relinked.get("donor_image_hashes", [])) == 3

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
    strong_dup_hash = _flip_lowest_bits(base_hash_1, 4)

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


def test_spaced_multi_xl_sizes_parsed_without_matching_plain_xl():
    """
    Проверяет парсинг размеров с пробелом ('2 xl', '3 xl', '4 xl', '5 xl') и дефисом в слаге:
    - '3 xl 54' определяется как 3xl ('xxxl'), а НЕ как 'xl';
    - '4 xl' определяется как 4xl ('xxxxl'), а НЕ как 'xl';
    - товары '3 xl 54' / '4 xl' не пересекаются и не совпадают с обычным 'xl'.
    """
    sizes_2xl = extract_item_sizes("Джемпер базовий 2 xl")
    assert sizes_2xl == extract_item_sizes("2xl")
    assert "xl" not in sizes_2xl

    sizes_3xl = extract_item_sizes("Блузка базова 3 xl 54")
    assert sizes_3xl == extract_item_sizes("3xl")
    assert "xl" not in sizes_3xl

    sizes_4xl = extract_item_sizes("Куртка зимова 4 xl")
    assert sizes_4xl == extract_item_sizes("4xl")
    assert "xl" not in sizes_4xl

    sizes_5xl = extract_item_sizes("Пальто вовняне 5 xl")
    assert sizes_5xl == extract_item_sizes("5xl")
    assert "xl" not in sizes_5xl

    item_3xl = {
        "item_id": "701",
        "url": "https://shafa.ua/uk/women/bluzy/701-bluzka-bazova-3-xl-54",
        "title": "Блузка базова 3 xl 54",
        "price": "400",
    }
    item_4xl = {
        "item_id": "702",
        "url": "https://shafa.ua/uk/women/bluzy/702-bluzka-bazova-4-xl",
        "title": "Блузка базова 4 xl",
        "price": "400",
    }
    item_plain_xl = {
        "item_id": "703",
        "url": "https://shafa.ua/uk/women/bluzy/703-bluzka-bazova-xl",
        "title": "Блузка базова XL",
        "price": "400",
    }
    item_compact_3xl = {
        "item_id": "704",
        "url": "https://shafa.ua/uk/women/bluzy/704-bluzka-bazova-3xl",
        "title": "Блузка базова 3XL",
        "price": "420",
    }

    assert is_phash_candidate_compatible(item_3xl, item_plain_xl) is False
    assert is_phash_candidate_compatible(item_4xl, item_plain_xl) is False
    assert is_phash_candidate_compatible(item_3xl, item_4xl) is False
    assert is_phash_candidate_compatible(item_3xl, item_compact_3xl) is True

    matched_xl, _score_xl, reason_xl = compare_items(item_3xl, item_plain_xl, mode="relist")
    assert matched_xl is False
    assert reason_xl == "different_sizes"


def test_pass2_rejects_single_min_dist_8_pair_and_accepts_two_strong_pairs(store):
    """
    Проверяет усиленное правило Прохода 2 (занятые активные дубли донора):
    - одиночная пара на границе min_dist=8 отсеивается (товар уходит в sold_or_deleted);
    - 2+ сильные пары с dist <= 8 проходят проверку (товар остаётся active как подтверждённый дубль).
    """
    username = "elena_tet"
    store.upsert_scanned_items(
        username,
        [
            {
                "item_id": "800",
                "url": "https://shafa.ua/uk/women/platya/800-suknya-shovk-m",
                "title": "Сукня шовк розмір M",
                "price": "700",
            },
            {
                "item_id": "801",
                "url": "https://shafa.ua/uk/women/platya/801-suknya-vechirnya-m",
                "title": "Сукня вечірня люкс M",
                "price": "1200",
            },
        ],
    )
    store.mark_item_status(
        username,
        "800",
        "published",
        my_item_url="https://shafa.ua/uk/women/platya/9800-suknya-shovk-m",
        my_item_id="9800",
    )
    store.mark_item_status(
        username,
        "801",
        "published",
        my_item_url="https://shafa.ua/uk/women/platya/9801-suknya-vechirnya-m",
        my_item_id="9801",
    )

    live_donor_items = [
        {
            "item_id": "801",
            "url": "https://shafa.ua/uk/women/platya/801-suknya-vechirnya-m",
            "title": "Сукня вечірня люкс M",
            "price": "1200",
        },
    ]
    user_cabinet_items = [
        {
            "item_id": "9800",
            "url": "https://shafa.ua/uk/women/platya/9800-suknya-shovk-m",
            "title": "Сукня шовк розмір M",
            "price": "850",
        },
        {
            "item_id": "9801",
            "url": "https://shafa.ua/uk/women/platya/9801-suknya-vechirnya-m",
            "title": "Сукня вечірня люкс M",
            "price": "1400",
        },
    ]

    mock_scanner = MagicMock()
    mock_scanner.scan_profile_items.return_value = live_donor_items
    mock_scanner.scan_target_account_listings.return_value = user_cabinet_items

    my_h1 = "0000000000000000"
    my_h2 = "ffff0000ffff0000"

    # Случай 1: только 1 сильная пара на границе min_dist=8, второе фото далёкое (dist=24) -> ОТСЕВ
    cand_single_dist_8 = _flip_lowest_bits(my_h1, 8)
    cand_far = _flip_lowest_bits(my_h2, 24)
    assert hamming_distance(my_h1, cand_single_dist_8) == 8
    assert hamming_distance(my_h2, cand_far) == 24

    current_cand_hashes = [cand_single_dist_8, cand_far]

    def mock_hash_fetcher(url: str) -> list[str]:
        if "9800" in url:
            return [my_h1, my_h2]
        if "801" in url:
            return list(current_cand_hashes)
        return []

    checker = SoldChecker(
        profile_store=store,
        profile_scanner=mock_scanner,
        gallery_hash_fetcher=mock_hash_fetcher,
    )

    sold_single_pair = checker.audit_donor_profile(username, driver=MagicMock())
    assert len(sold_single_pair) == 1
    assert sold_single_pair[0]["donor_item_id"] == "800"
    assert store.load_profile(username)["800"]["donor_state"] == "sold_or_deleted"

    # Случай 2: 2 сильные пары (dist=6 и dist=8, min_dist <= 6) -> ПРОХОДИТ Проход 2, товар остаётся active
    cand_strong_1 = _flip_lowest_bits(my_h1, 6)
    cand_strong_2 = _flip_lowest_bits(my_h2, 8)
    assert hamming_distance(my_h1, cand_strong_1) == 6
    assert hamming_distance(my_h2, cand_strong_2) == 8
    store.save_donor_image_hashes(username, "801", [cand_strong_1, cand_strong_2])

    mock_scanner.scan_target_account_listings.reset_mock()
    sold_two_strong = checker.audit_donor_profile(username, driver=MagicMock())
    assert sold_two_strong == []
    mock_scanner.scan_target_account_listings.assert_not_called()

    reloaded = store.load_profile(username)
    assert reloaded["800"]["donor_state"] == "active"
    assert reloaded["800"]["my_item_id"] == "9800"
    assert reloaded["801"]["my_item_id"] == "9801"


def test_audit_progress_callback_stages_pulse_logs_and_batch_cache_flush(store, caplog):
    """
    Проверяет:
    - вызов progress_callback по этапам (0–35% скан донора, 35–85% pHash с текстом 'Фото-аудит (pHash): i/total...',
      85–100% скан /my/clothes);
    - INFO-логи старта фото-аудита, пульса каждые 5 товаров и батчевого сброса кэша (по 15 карточек + остаток в finally).
    """
    username = "elena_tet"
    scanned_seed = []
    idx = 1
    while idx <= 6:
        item_id = str(1000 + idx)
        scanned_seed.append(
            {
                "item_id": item_id,
                "url": f"https://shafa.ua/uk/women/platya/{item_id}-suknya-test-{idx}-m",
                "title": f"Сукня тестова модель {idx} розмір M",
                "price": "500",
            }
        )
        idx += 1

    # Ещё один активный товар, чтобы каталог донора не был пустым и не сработал ratio-guard
    scanned_seed.append(
        {
            "item_id": "1999",
            "url": "https://shafa.ua/uk/women/platya/1999-suknya-bazova-aktivna-m",
            "title": "Сукня базова активна M",
            "price": "500",
        }
    )
    store.upsert_scanned_items(username, scanned_seed)

    for entry in scanned_seed:
        e_id = entry["item_id"]
        store.mark_item_status(
            username,
            e_id,
            "published",
            my_item_url=f"https://shafa.ua/uk/women/platya/9{e_id}-my-suknya-m",
            my_item_id=f"9{e_id}",
        )

    # На витрине донора: #1999 активен + 17 новых свободных карточек платьев размера M (для проверки батча 15 + 2)
    live_donor_items = [
        {
            "item_id": "1999",
            "url": "https://shafa.ua/uk/women/platya/1999-suknya-bazova-aktivna-m",
            "title": "Сукня базова активна M",
            "price": "500",
        }
    ]
    cand_idx = 1
    while cand_idx <= 17:
        c_id = str(2000 + cand_idx)
        live_donor_items.append(
            {
                "item_id": c_id,
                "url": f"https://shafa.ua/uk/women/platya/{c_id}-novinka-kolekciya-{cand_idx}-m",
                "title": f"Новинка колекція люкс {cand_idx} розмір M",
                "price": "1100",
            }
        )
        cand_idx += 1

    user_cabinet_items = []
    for entry in scanned_seed:
        e_id = entry["item_id"]
        user_cabinet_items.append(
            {
                "item_id": f"9{e_id}",
                "url": f"https://shafa.ua/uk/women/platya/9{e_id}-my-suknya-m",
                "title": entry["title"],
                "price": "650",
            }
        )

    def fake_scan_profile_items(_user, _driver, progress_callback=None):
        if progress_callback:
            progress_callback(10, 1)
        return live_donor_items

    mock_scanner = MagicMock()
    mock_scanner.scan_profile_items.side_effect = fake_scan_profile_items
    mock_scanner.scan_target_account_listings.return_value = user_cabinet_items

    # Все хеши заведомо далёкие друг от друга (по 16+ бит разницы), чтобы ни одна пара не совпала
    distinct_hashes = [
        "0000000000000000",
        "00000000ffffffff",
        "ffffffff00000000",
        "ffffffffffffffff",
        "0f0f0f0f0f0f0f0f",
        "f0f0f0f0f0f0f0f0",
        "3333333333333333",
        "cccccccccccccccc",
        "5555555555555555",
        "aaaaaaaaaaaaaaaa",
        "00ff00ff00ff00ff",
        "ff00ff00ff00ff00",
        "0f0f0f0ff0f0f0f0",
        "f0f0f0f00f0f0f0f",
        "3333cccc3333cccc",
        "cccc3333cccc3333",
        "5555aaaa5555aaaa",
        "aaaa5555aaaa5555",
        "123456789abcdef0",
        "fedcba9876543210",
        "0000ffff0000ffff",
        "ffff0000ffff0000",
        "3c3c3c3c3c3c3c3c",
        "c3c3c3c3c3c3c3c3",
        "6969696969696969",
        "9696969696969696",
    ]
    url_to_hash = {}
    hash_cursor = 0

    def mock_hash_fetcher(url: str) -> list[str]:
        nonlocal hash_cursor
        if url not in url_to_hash:
            chosen = distinct_hashes[hash_cursor % len(distinct_hashes)]
            hash_cursor += 1
            url_to_hash[url] = chosen
        return [url_to_hash[url]]

    progress_events = []

    def record_progress(msg: str, frac: float):
        progress_events.append((msg, frac))

    checker = SoldChecker(
        profile_store=store,
        profile_scanner=mock_scanner,
        gallery_hash_fetcher=mock_hash_fetcher,
    )

    with caplog.at_level(logging.INFO, logger="shafa_logger"):
        results = checker.audit_donor_profile(
            username,
            driver=MagicMock(),
            progress_callback=record_progress,
        )

    assert len(results) == 6
    assert len(progress_events) > 0

    # Проверяем монотонность прогресса и распределение этапов (0-35%, 35-85%, 85-100%)
    prev_frac = 0.0
    has_donor_stage = False
    has_phash_stage = False
    has_cabinet_stage = False
    seen_phash_steps = []

    for msg, frac in progress_events:
        assert 0.0 <= frac <= 1.0
        assert frac >= prev_frac - 1e-9
        prev_frac = frac

        if 0.0 < frac < 0.35:
            has_donor_stage = True
        if msg.startswith("Фото-аудит (pHash):"):
            has_phash_stage = True
            seen_phash_steps.append(msg)
            assert 0.35 <= frac <= 0.85 + 1e-9
        if "/my/clothes" in msg and frac >= 0.85:
            has_cabinet_stage = True

    assert has_donor_stage is True
    assert has_phash_stage is True
    assert has_cabinet_stage is True
    assert "Фото-аудит (pHash): 1/6..." in seen_phash_steps
    assert "Фото-аудит (pHash): 6/6..." in seen_phash_steps
    assert progress_events[-1][1] == 1.0

    # Проверяем живые INFO-логи: старт, пульс 5/6 и батчевую запись кэша (+15 и остаток +3 в finally, с учётом #1999)
    has_start_log = False
    has_pulse_log = False
    has_batch_15_log = False
    has_remainder_log = False

    for rec in caplog.records:
        if "🖼️ Старт фото-аудиту (pHash): 6 товарів..." in rec.message:
            has_start_log = True
        if "🖼️ Фото-аудит (pHash): перевірено 5/6..." in rec.message:
            has_pulse_log = True
        if "💾 Закешовано фото донора: +15 карток" in rec.message:
            has_batch_15_log = True
        if "💾 Закешовано фото донора: +3 карток" in rec.message:
            has_remainder_log = True

    assert has_start_log is True
    assert has_pulse_log is True
    assert has_batch_15_log is True
    assert has_remainder_log is True

    # Убеждаемся, что все 17 новых карточек и #1999 реально сохранены в JSON на диске
    assert store.get_donor_image_hashes(username, "2001") is not None
    assert store.get_donor_image_hashes(username, "2017") is not None
    assert store.get_donor_image_hashes(username, "1999") is not None


def test_real_jeans_pair_south_vs_simply_be_rejected_in_pass1_and_pass2(store):
    """
    Регресійний тест на реальних pHash-галереях із data/sync_profiles/lybuch.json:
    - Моя картка #216931865 (старий ID донора #216649350, South темно-сині XXXL/4XL):
      https://shafa.ua/uk/women/shtany/dzhinsy/216931865-dzhinsi-zhinochi-south-temno-sini-rozmir-xxxl-4xl-bavovna-z
    - Чужа картка донора #225956651 (Simply Be сині XXXL):
      https://shafa.ua/uk/item/225956651-dzhinsi-zhinochi-simply-be-sini-xxxl-bavovna-stryaych-koriguyuchi

    Ці дві різні пари джинсів дають рівно 1 випадкову пару з min_dist=8 (пар<=8: 1, пар<=12: 1).
    Перевіряємо, що:
    1) are_galleries_matching відхиляє цю пару (is_match is False);
    2) Прохід 1 (вільний кандидат) НЕ переприв'язує #216649350 на #225956651;
    3) Прохід 2 (зайнятий кандидат) НЕ зараховує #225956651 як дубль;
    4) кейс із >= 2 сильними парами (dist <= 8) продовжує успішно спрацьовувати в Проході 1 і Проході 2.
    """
    my_south_hashes = [
        "e443b41f4be2e2e1",
        "bcf3cb98928b9a88",
        "bcb2c3c8c25bc3ca",
        "bb00db9699c2cbc5",
        "978ae990e8ed92c9",
        "8aab9d79951a918e",
        "a0cdcf7c3ef007c0",
        "d56a0ab515d44f6a",
    ]
    donor_simply_be_hashes = [
        "b93687e8c8e492cb",
        "bc32c3cdd2cb83c8",
        "e96696c996ca86d8",
        "f98e91a691e699a4",
        "cc93d1cccc8cb3cc",
        "eacdd4c801b91b1f",
        "8e0d3b30c2ccde79",
        "a148d7d6f4f3200f",
    ]

    # 1. Пряма перевірка are_galleries_matching
    direct_res = are_galleries_matching(my_south_hashes, donor_simply_be_hashes)
    assert direct_res.is_match is False
    assert direct_res.min_distance == 8
    assert direct_res.strong_matches == 1
    assert direct_res.medium_matches == 1
    assert direct_res.reason == "no_phash_match"

    username = "lybuch"
    tracked_south = {
        "item_id": "216649350",
        "url": "https://shafa.ua/uk/item/216649350-dzhinsi-zhinochi-south-temno-sini-rozmir-xxxl-4xl-bavovna-z",
        "title": "dzhinsi zhinochi south temno sini rozmir xxxl 4xl bavovna z",
        "price": "650",
        "status": "published",
        "my_item_id": "216931865",
        "my_item_url": "https://shafa.ua/uk/women/shtany/dzhinsy/216931865-dzhinsi-zhinochi-south-temno-sini-rozmir-xxxl-4xl-bavovna-z",
        "my_image_hashes": list(my_south_hashes),
    }
    donor_simply_be = {
        "item_id": "225956651",
        "url": "https://shafa.ua/uk/item/225956651-dzhinsi-zhinochi-simply-be-sini-xxxl-bavovna-stryaych-koriguyuchi",
        "title": "Джинси жіночі simply be сині xxxl бавовна стрейч коригуючі",
        "price": "650",
        "donor_image_hashes": list(donor_simply_be_hashes),
    }

    checker = SoldChecker(
        profile_store=store,
        profile_scanner=MagicMock(),
        gallery_hash_fetcher=lambda _url: [],
    )

    # 2. Прохід 1: вільний кандидат #225956651 НЕ переприв'язується
    pass1_candidate, pass1_metrics = checker.find_relisted_donor_item_by_phash(
        username=username,
        tracked_item=dict(tracked_south),
        live_donor_items=[dict(donor_simply_be)],
        claimed_ids=set(),
        prehydrated=True,
    )
    assert pass1_candidate is None
    assert pass1_metrics is None

    # 3. Прохід 2: зайнятий кандидат #225956651 НЕ зараховується як дубль
    pass2_candidate, pass2_metrics = checker.find_relisted_donor_item_by_phash(
        username=username,
        tracked_item=dict(tracked_south),
        live_donor_items=[dict(donor_simply_be)],
        claimed_ids={"225956651"},
        prehydrated=True,
    )
    assert pass2_candidate is None
    assert pass2_metrics is None

    # 4. Позитивний контроль: >= 2 сильні пари (dist <= 8) успішно спрацьовують у Проході 1 та Проході 2
    true_relist_hashes = [
        _flip_lowest_bits(my_south_hashes[0], 6),
        _flip_lowest_bits(my_south_hashes[1], 8),
        "0000000000000000",
    ]
    donor_true_relist = {
        "item_id": "229999999",
        "url": "https://shafa.ua/uk/item/229999999-dzhinsi-zhinochi-south-xxxl-4xl",
        "title": "Джинси жіночі south темно-сині xxxl 4xl",
        "price": "680",
        "donor_image_hashes": true_relist_hashes,
    }

    pass1_ok_cand, pass1_ok_metrics = checker.find_relisted_donor_item_by_phash(
        username=username,
        tracked_item=dict(tracked_south),
        live_donor_items=[dict(donor_simply_be), dict(donor_true_relist)],
        claimed_ids=set(),
        prehydrated=True,
    )
    assert pass1_ok_cand is not None
    assert pass1_ok_cand["item_id"] == "229999999"
    assert pass1_ok_cand["is_claimed_duplicate"] is False
    assert pass1_ok_metrics.is_match is True
    assert pass1_ok_metrics.strong_matches == 2
    assert pass1_ok_metrics.reason == "strong_phash_match"

    pass2_ok_cand, pass2_ok_metrics = checker.find_relisted_donor_item_by_phash(
        username=username,
        tracked_item=dict(tracked_south),
        live_donor_items=[dict(donor_simply_be), dict(donor_true_relist)],
        claimed_ids={"225956651", "229999999"},
        prehydrated=True,
    )
    assert pass2_ok_cand is not None
    assert pass2_ok_cand["item_id"] == "229999999"
    assert pass2_ok_cand["is_claimed_duplicate"] is True
    assert pass2_ok_metrics.is_match is True
    assert pass2_ok_metrics.strong_matches == 2
    assert pass2_ok_metrics.reason == "strong_phash_match"


def test_gender_conflict_prefilter_blocks_male_vs_female_before_phash(store):
    """
    Проверяет фильтр конфликта пола в matching.py / SoldChecker:
    - чоловічі джинси vs жіночі джинси блокируются ещё на этапе предфильтра (до скачивания фото и pHash);
    - унісекс / unisex и неуказанный пол не блокируют сопоставление;
    - одинаковый пол (male vs male, female vs female) разрешён.
    """
    assert detect_gender("Джинси чоловічі H&M сині XL") == "male"
    assert detect_gender("https://shafa.ua/uk/men/shtany-i-shorty/dzhinsy/123-dzhinsi-cholovichi") == "male"
    assert detect_gender("Мужские брюки черные 2XL") == "male"
    assert detect_gender("https://shafa.ua/uk/item/123-muzhskie-shtany") == "male"

    assert detect_gender("Жіночі джинси River Island сині XL") == "female"
    assert detect_gender("https://shafa.ua/uk/women/shtany/dzhinsy/456-dzhinsi-zhinochi") == "female"
    assert detect_gender("Женские брюки серые XXL") == "female"
    assert detect_gender("https://shafa.ua/uk/item/456-zhenskie-shtany") == "female"

    assert detect_gender("Джинси унісекс сині XL") is None
    assert detect_gender("https://shafa.ua/uk/item/789-dzhinsi-unisex-xl") is None
    assert detect_gender("Джинси базові сині XL") is None

    male_jeans = {
        "item_id": "213992295",
        "url": "https://shafa.ua/uk/item/213992295-dzhinsi-cholovichi-hm-sini-xl-bavovna",
        "title": "Джинси чоловічі H&M сині XL бавовна",
        "my_item_url": "https://shafa.ua/uk/men/shtany-i-shorty/dzhinsy/214049400-dzhinsi-cholovichi-hm-sini-xl",
        "my_item_id": "214049400",
    }
    female_jeans = {
        "item_id": "224050466",
        "url": "https://shafa.ua/uk/item/224050466-zhinochi-dzhinsi-river-island-sini-xl-koton",
        "title": "Жіночі джинси River Island сині XL котон",
    }
    unisex_jeans = {
        "item_id": "224050467",
        "url": "https://shafa.ua/uk/item/224050467-dzhinsi-unisex-sini-xl",
        "title": "Джинси унісекс сині XL",
    }
    unspecified_jeans = {
        "item_id": "224050468",
        "url": "https://shafa.ua/uk/item/224050468-dzhinsi-sini-xl-denim",
        "title": "Джинси сині XL denim",
    }
    male_jeans_candidate = {
        "item_id": "224050469",
        "url": "https://shafa.ua/uk/item/224050469-dzhinsi-cholovichi-sini-xl",
        "title": "Джинси чоловічі сині XL",
    }

    assert detect_item_gender(male_jeans) == "male"
    assert detect_item_gender(female_jeans) == "female"
    assert detect_item_gender(unisex_jeans) is None
    assert detect_item_gender(unspecified_jeans) is None

    # Конфликт male vs female и female vs male -> блокировка
    assert is_phash_candidate_compatible(male_jeans, female_jeans) is False
    assert is_phash_candidate_compatible(female_jeans, male_jeans) is False

    # Разрешённые комбинации: unisex, неуказанный пол, одинаковый пол
    assert is_phash_candidate_compatible(male_jeans, unisex_jeans) is True
    assert is_phash_candidate_compatible(female_jeans, unisex_jeans) is True
    assert is_phash_candidate_compatible(male_jeans, unspecified_jeans) is True
    assert is_phash_candidate_compatible(female_jeans, unspecified_jeans) is True
    assert is_phash_candidate_compatible(male_jeans, male_jeans_candidate) is True

    # Убеждаемся, что SoldChecker отсекает конфликт пола ДО скачивания фото и pHash
    fetch_calls = []

    def spy_hash_fetcher(url: str) -> list[str]:
        fetch_calls.append(url)
        return ["0000000000000000", "ffff0000ffff0000"]

    checker = SoldChecker(
        profile_store=store,
        profile_scanner=MagicMock(),
        gallery_hash_fetcher=spy_hash_fetcher,
    )

    matched_cand, matched_metrics = checker.find_relisted_donor_item_by_phash(
        username="lybuch",
        tracked_item=dict(male_jeans),
        live_donor_items=[dict(female_jeans)],
        claimed_ids=set(),
        prehydrated=True,
    )
    assert matched_cand is None
    assert matched_metrics is None
    assert fetch_calls == []


def test_audit_ignored_item_is_skipped_without_sold_or_phash(store, caplog):
    """
    Проверяет флаг audit_ignored=True в SoldChecker.audit_donor_profile:
    - запись с audit_ignored=True, даже если её ID отсутствует на витрине донора,
      полностью пропускается аудитом;
    - не запускается текстовый поиск перевыставлений и pHash (0 обращений к gallery_hash_fetcher);
    - запись не попадает в список sold и её текущий статус/donor_state не изменяются;
    - в логах аудита выводится количество записей, пропущенных по audit_ignored.
    """
    username = "lybuch"
    store.upsert_scanned_items(
        username,
        [
            {
                "item_id": "8001",
                "url": "https://shafa.ua/uk/women/platya/8001-suknya-aktivna-m",
                "title": "Сукня активна розмір M",
                "price": "500",
            },
            {
                "item_id": "8002",
                "url": "https://shafa.ua/uk/women/platya/8002-suknya-zamorozhena-m",
                "title": "Сукня заморожена розмір M",
                "price": "450",
            },
        ],
    )
    store.mark_item_status(
        username,
        "8001",
        "published",
        my_item_url="https://shafa.ua/uk/women/platya/98001-suknya-aktivna-m",
        my_item_id="98001",
    )
    store.mark_item_status(
        username,
        "8002",
        "published",
        my_item_url="https://shafa.ua/uk/women/platya/98002-suknya-zamorozhena-m",
        my_item_id="98002",
    )

    # Выставляем audit_ignored=True и исходный donor_state="sold_or_deleted" на записи #8002
    profile_data = store.load_profile(username)
    profile_data["8002"]["donor_state"] = "sold_or_deleted"
    profile_data["8002"]["audit_ignored"] = True
    store.save_profile(username, profile_data)

    # На витрине донора активна только #8001 и посторонняя #8099 (а #8002 отсутствует)
    live_donor_items = [
        {
            "item_id": "8001",
            "url": "https://shafa.ua/uk/women/platya/8001-suknya-aktivna-m",
            "title": "Сукня активна розмір M",
            "price": "500",
        },
        {
            "item_id": "8099",
            "url": "https://shafa.ua/uk/women/platya/8099-suknya-nova-m",
            "title": "Сукня нова розмір M",
            "price": "650",
        },
    ]

    mock_scanner = MagicMock()
    mock_scanner.scan_profile_items.return_value = live_donor_items

    fetch_calls = []

    def spy_hash_fetcher(url: str) -> list[str]:
        fetch_calls.append(url)
        return ["0000000000000000", "ffff0000ffff0000"]

    checker = SoldChecker(
        profile_store=store,
        profile_scanner=mock_scanner,
        gallery_hash_fetcher=spy_hash_fetcher,
    )

    with caplog.at_level(logging.INFO, logger="shafa_logger"), \
         patch.object(checker, "find_relisted_donor_item", wraps=checker.find_relisted_donor_item) as spy_text_search:
        sold_results = checker.audit_donor_profile(username, driver=MagicMock())

    assert sold_results == []
    assert fetch_calls == []
    spy_text_search.assert_not_called()
    mock_scanner.scan_target_account_listings.assert_not_called()

    updated_profile = store.load_profile(username)
    assert updated_profile["8002"]["status"] == "published"
    assert updated_profile["8002"]["donor_state"] == "sold_or_deleted"
    assert updated_profile["8002"]["audit_ignored"] is True
    assert updated_profile["8001"]["donor_state"] == "active"

    found_ignored_log = False
    for record in caplog.records:
        if "audit_ignored" in record.message and "1" in record.message:
            found_ignored_log = True
            break
    assert found_ignored_log is True


def test_audit_ignored_my_item_id_is_protected_in_match_missing_items(store):
    """
    Проверяет, что в SoldChecker.match_missing_items my_item_id записи с audit_ignored=True
    (даже если её donor_state='sold_or_deleted') попадает в claimed_user_ids
    и не может быть захвачен другим пропавшим товаром без my_item_id при текстовом сопоставлении.
    """
    username = "lybuch"
    store.upsert_scanned_items(
        username,
        [
            {
                "item_id": "9101",
                "url": "https://shafa.ua/uk/women/shtany/dzhinsy/9101-dzhinsi-zhinochi-south-sini-xl",
                "title": "Джинси жіночі South сині XL",
                "price": "550",
            },
            {
                "item_id": "9102",
                "url": "https://shafa.ua/uk/women/shtany/dzhinsy/9102-dzhinsi-zhinochi-south-sini-xl",
                "title": "Джинси жіночі South сині XL",
                "price": "550",
            },
        ],
    )
    store.mark_item_status(
        username,
        "9101",
        "published",
        my_item_url="https://shafa.ua/uk/women/shtany/dzhinsy/777101-dzhinsi-zhinochi-south-sini-xl",
        my_item_id="777101",
    )
    store.mark_item_status(
        username,
        "9102",
        "published",
    )

    profile_data = store.load_profile(username)
    profile_data["9101"]["audit_ignored"] = True
    profile_data["9101"]["donor_state"] = "sold_or_deleted"
    store.save_profile(username, profile_data)

    missing_items = [store.load_profile(username)["9102"]]
    user_listings = [
        {
            "item_id": "777101",
            "url": "https://shafa.ua/uk/women/shtany/dzhinsy/777101-dzhinsi-zhinochi-south-sini-xl",
            "title": "Джинси жіночі South сині XL",
            "price": "550",
        }
    ]

    checker = SoldChecker(profile_store=store, profile_scanner=MagicMock())
    results = checker.match_missing_items(username, missing_items, user_listings)

    assert len(results) == 1
    assert results[0]["donor_item_id"] == "9102"
    assert results[0]["is_active_on_my_account"] is False
    assert results[0]["match_type"] == "not_in_cabinet"
    assert results[0]["my_item_id"] != "777101"

    updated_profile = store.load_profile(username)
    assert updated_profile["9101"]["my_item_id"] == "777101"
    assert updated_profile["9102"]["my_item_id"] is None


def test_upsert_scanned_items_does_not_relink_audit_ignored_entry(store):
    """
    Проверяет, что ProfileStore.upsert_scanned_items не включает записи с audit_ignored=True
    в disappeared_published и не перепривязывает их на похожую новинку донора.
    """
    username = "lybuch"
    store.upsert_scanned_items(
        username,
        [
            {
                "item_id": "9201",
                "url": "https://shafa.ua/uk/women/shtany/dzhinsy/9201-dzhinsi-zhinochi-papaya-4xl",
                "title": "Джинси жіночі Papaya 4XL",
                "price": "550",
            }
        ],
    )
    store.mark_item_status(
        username,
        "9201",
        "published",
        my_item_url="https://shafa.ua/uk/women/shtany/dzhinsy/888201-dzhinsi-zhinochi-papaya-4xl",
        my_item_id="888201",
    )

    profile_data = store.load_profile(username)
    profile_data["9201"]["audit_ignored"] = True
    profile_data["9201"]["donor_state"] = "sold_or_deleted"
    store.save_profile(username, profile_data)

    new_count, total_count = store.upsert_scanned_items(
        username,
        [
            {
                "item_id": "9299",
                "url": "https://shafa.ua/uk/women/shtany/dzhinsy/9299-dzhinsi-zhinochi-papaya-4xl",
                "title": "Джинси жіночі Papaya 4XL",
                "price": "550",
            }
        ],
    )

    assert new_count == 1
    assert total_count == 2

    updated_profile = store.load_profile(username)
    assert "9201" in updated_profile
    assert updated_profile["9201"]["audit_ignored"] is True
    assert updated_profile["9201"]["donor_state"] == "sold_or_deleted"
    assert updated_profile["9201"]["my_item_id"] == "888201"
    assert "9299" in updated_profile
    assert updated_profile["9299"]["status"] == "pending"


def test_strong_phash_match_requires_min_distance_le_6():
    """
    Проверяет порог PHASH_STRONG_MAX_MIN_DISTANCE = 6 для многофотового strong_phash_match:
    - две пары ровно по dist=8 (min_dist=8) больше не дают strong_phash_match;
    - две пары с min_dist=6 и dist=8 дают strong_phash_match.
    """
    base_h1 = "0000000000000000"
    base_h2 = "ffff0000ffff0000"

    cand_h1_dist_8 = _flip_lowest_bits(base_h1, 8)
    cand_h2_dist_8 = _flip_lowest_bits(base_h2, 8)
    assert hamming_distance(base_h1, cand_h1_dist_8) == 8
    assert hamming_distance(base_h2, cand_h2_dist_8) == 8

    res_both_8 = are_galleries_matching([base_h1, base_h2], [cand_h1_dist_8, cand_h2_dist_8])
    assert res_both_8.is_match is False
    assert res_both_8.min_distance == 8
    assert res_both_8.strong_matches == 2
    assert res_both_8.reason == "no_phash_match"

    cand_h1_dist_6 = _flip_lowest_bits(base_h1, 6)
    assert hamming_distance(base_h1, cand_h1_dist_6) == 6

    res_6_and_8 = are_galleries_matching([base_h1, base_h2], [cand_h1_dist_6, cand_h2_dist_8])
    assert res_6_and_8.is_match is True
    assert res_6_and_8.min_distance == 6
    assert res_6_and_8.strong_matches == 2
    assert res_6_and_8.reason == "strong_phash_match"


def test_phash_candidate_compatible_soft_brand_conflict_filter():
    """
    Проверяет мягкий фильтр конфликта брендов в detect_item_brand и is_phash_candidate_compatible:
    - режет Twisted Tailor vs Burton и Moss vs French Connection;
    - пропускает tailoring by ff <-> f&f, marks spencer <-> m&s и sasha fabian <-> без бренда;
    - при 0 или >1 разном бренде в тексте detect_brand возвращает None.
    """
    twisted_shirt = {
        "title": "Чоловіча сорочка Twisted Tailor M чорна 100% бавовна",
        "url": "https://shafa.ua/uk/men/rubashki/rubashki/208467563-cholovicha-sorochka-twisted-tailor-m-chorna-100-bavovna",
    }
    burton_shirt = {
        "title": "Сорочка чоловіча Burton Menswear London чорна M 100% бавовна",
        "url": "https://shafa.ua/uk/item/220627397-sorochka-_-cholovicha-_-burton-menswear-london-_-chorna-_-m-_-100",
    }
    assert detect_item_brand(twisted_shirt) == "twisted_tailor"
    assert detect_item_brand(burton_shirt) == "burton"
    assert is_phash_candidate_compatible(twisted_shirt, burton_shirt) is False

    moss_shirt = {
        "title": "Чоловіча сорочка Moss біла XS-S 100% бавовна",
        "url": "https://shafa.ua/uk/item/217217005-cholovicha-sorochka-moss-bila-xs-s-100-bavovna",
    }
    fc_shirt = {
        "title": "Сорочка чоловіча French Connection біла S 100% бавовна",
        "url": "https://shafa.ua/uk/item/220920977-sorochka-cholovicha-french-connection-bila-s-100-bavovna",
    }
    assert detect_item_brand(moss_shirt) == "moss"
    assert detect_item_brand(fc_shirt) == "french_connection"
    assert is_phash_candidate_compatible(moss_shirt, fc_shirt) is False

    tailoring_ff = {
        "title": "Чоловіча сорочка Tailoring by FF біла L",
        "url": "https://shafa.ua/uk/men/rubashki/1001-cholovicha-sorochka-tailoring-by-ff-bila-l",
    }
    ff_shirt = {
        "title": "Сорочка чоловіча F&F біла L",
        "url": "https://shafa.ua/uk/men/rubashki/1002-sorochka-cholovicha-ff-bila-l",
    }
    assert detect_item_brand(tailoring_ff) == "ff"
    assert detect_item_brand(ff_shirt) == "ff"
    assert is_phash_candidate_compatible(tailoring_ff, ff_shirt) is True

    marks_spencer_shirt = {
        "title": "Чоловіча сорочка Marks Spencer біла M",
        "url": "https://shafa.ua/uk/men/rubashki/213720179-cholovicha-sorochka-marks-spencer-bila-m-bavovna",
    }
    ms_shirt = {
        "title": "Чоловіча сорочка M&S біла S - M бавовна поліестер",
        "url": "https://shafa.ua/uk/item/220920725-cholovicha-sorochka-ms-bila-s-m-bavovna-poliester",
    }
    assert detect_item_brand(marks_spencer_shirt) == "marks_spencer"
    assert detect_item_brand(ms_shirt) == "marks_spencer"
    assert is_phash_candidate_compatible(marks_spencer_shirt, ms_shirt) is True

    sasha_fabian_card = {
        "title": "Сукня жіноча Sasha Fabian синя M",
        "url": "https://shafa.ua/uk/women/platya/3001-suknya-zhinocha-sasha-fabian-sinya-m",
    }
    no_brand_card = {
        "title": "Сукня жіноча вечірня синя M",
        "url": "https://shafa.ua/uk/women/platya/3002-suknya-zhinocha-vechirnya-sinya-m",
    }
    assert detect_item_brand(sasha_fabian_card) is None
    assert detect_item_brand(no_brand_card) is None
    assert is_phash_candidate_compatible(sasha_fabian_card, no_brand_card) is True

    # Несколько разных брендов в одном тексте -> None (не режем)
    assert detect_brand("Сорочка Zara Mango біла M") is None
    # Фоллбек на my_item_url, если в title/url бренда нет
    fallback_item = {
        "title": "Чоловіча сорочка біла M",
        "url": "https://shafa.ua/uk/p/555111",
        "my_item_url": "https://shafa.ua/uk/men/rubashki/555222-sorochka-burton-bila-m",
    }
    assert detect_item_brand(fallback_item) == "burton"
