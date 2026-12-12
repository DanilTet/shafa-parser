"""
Unit-тесты Этапа 6:
1. src/sync/matching.py:
   - парсинг цен с разделителями тысяч ('1.200 грн', '1 200', '1,200') и копейками ('350.50');
   - фильтрация служебных слов ('РЕЗЕРВ', 'ПРОДАНО', 'ТОП', 'Заповнено на 96%') из заголовков и слагов;
   - распознавание типа одежды (GARMENT_TYPES), защита от составных папок URL (/rubashki-i-bluzy/bluzy/);
   - автосверка ProfileStore.reconcile_listings (запрет склейки блузки и джинсов при заголовке 'РЕЗЕРВ', 1-к-1).
2. src/sync/sold_checker.py:
   - отличие реально проданных у донора товаров от перевыставленных с новым ID (с ценой '1.200 грн' и плашками);
   - защита живых опубликованных товаров от захвата проданным дублем;
   - отклонение поврежденной старой привязки my_item_id при несовпадении типа одежды.
3. src/utils/state_manager.py и src/sync/pipeline_runner.py:
   - сохранение прогресса Вкладки 1 и возобновление без дублирования уже выставленных ссылок;
   - разбивка на пачки по MANUAL_BATCH_SIZE при auto_publish=False (продолжение и остановка);
   - случайная антибан-пауза между товарами в диапазоне из config.py;
   - пауза конвейера при слёте авторизации или появлении капчи/блока внутри цикла (без сброса очереди в failed);
   - модальные диалоги пачки и капчи в main.py (включая закрытие крестиком WM_DELETE_WINDOW).
"""
import pytest
from unittest.mock import MagicMock, patch

from main import ShafaApp
from src.config import MANUAL_BATCH_SIZE, PAUSE_BETWEEN_ITEMS_MAX, PAUSE_BETWEEN_ITEMS_MIN
from src.models import Product
from src.sync.matching import (
    check_price_proximity,
    clean_item_title,
    compare_items,
    detect_garment_type,
    detect_item_garment_type,
    extract_raw_slug,
    normalize_slug,
    normalize_title,
    parse_price_value,
)
from src.sync.pipeline_runner import PipelineRunner
from src.sync.profile_store import ProfileStore
from src.sync.sold_checker import SoldChecker
from src.utils.state_manager import load_state, prepare_manual_state, update_item_status


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr("src.sync.profile_store.SYNC_PROFILES_DIR", str(tmp_path))
    return ProfileStore()


def _build_product(url: str, title: str = "Тестова річ", price: str = "500") -> Product:
    return Product(
        title=title,
        price=price,
        description="Опис товару",
        condition="Ідеальний",
        brand="Zara",
        original_url=url,
        downloaded_images=["photo1.jpg"],
    )


# =============================================================================
# 1. Тесты src/sync/matching.py (цены, плашки 'РЕЗЕРВ', типы одежды, сверка)
# =============================================================================

@pytest.mark.parametrize("raw_price,expected", [
    ("1.200 грн", 1200.0),
    ("1 200 грн", 1200.0),
    ("1\u00a0200 грн.", 1200.0),
    ("1,200 UAH", 1200.0),
    ("12.500 грн", 12500.0),
    ("350.50 грн", 350.5),
    ("350,50 грн", 350.5),
    ("1.200,50 грн", 1200.5),
    ("1,200.50 грн", 1200.5),
    ("450", 450.0),
    (1200, 1200.0),
    ("", None),
    (None, None),
    ("безкоштовно", None),
])
def test_parse_price_value_handles_thousand_separators_and_decimals(raw_price, expected):
    parsed = parse_price_value(raw_price)
    if expected is None:
        assert parsed is None
    else:
        assert parsed == pytest.approx(expected)


def test_check_price_proximity_matches_formatted_thousand_prices():
    # Раньше '1.200 грн' превращалось в 1.2 и блокировало совпадение с '1200'
    assert check_price_proximity("1.200 грн", "1200") is True
    assert check_price_proximity("1.200 грн", "1 150 грн") is True
    assert check_price_proximity("1.200 грн", "300 грн") is False


def test_clean_and_normalize_title_filters_service_badges():
    assert clean_item_title("РЕЗЕРВ") == ""
    assert clean_item_title("ПРОДАНО") == ""
    assert clean_item_title("ТОП") == ""
    assert clean_item_title("Заповнено на 96%") == ""
    assert normalize_title("РЕЗЕРВ") == ""
    assert normalize_title("Бронь") == ""

    # Служебное слово рядом с реальным названием удаляется, а название сохраняется
    cleaned = clean_item_title("РЕЗЕРВ\nБлузка жіноча Zara біла XL")
    assert cleaned == "Блузка жіноча Zara біла XL"
    assert normalize_title("РЕЗЕРВ! Блузка Zara XL") == normalize_title("Блузка Zara XL")

    # Слово 'Топ' как вид женской одежды сохраняется
    assert clean_item_title("Топ жіночий Zara чорний S") == "Топ жіночий Zara чорний S"


def test_extract_raw_slug_ignores_short_urls_without_product_slug():
    assert extract_raw_slug("https://shafa.ua/uk/p/217094977") == ""
    assert extract_raw_slug("https://shafa.ua/my/901") == ""
    assert extract_raw_slug("https://shafa.ua/uk/men/polo/100500-polo-ralph-lauren") == "polo-ralph-lauren"
    assert normalize_slug("https://shafa.ua/uk/women/100-rezerv-bluzka-zara") == "bluzkazara"


def test_detect_garment_type_handles_compound_categories_and_brand_polo():
    blouse_item = {
        "url": "https://shafa.ua/uk/women/rubashki-i-bluzy/bluzy/216876875-zara-rozmir-xl",
        "title": "РЕЗЕРВ",
    }
    assert detect_item_garment_type(blouse_item) == "bluza"

    # Бренд 'Polo Ralph Lauren' на куртке или джинсах не должен превращать вещь в футболку-поло
    assert detect_garment_type("Куртка чоловіча Polo Ralph Lauren синя L") == "kurtka"
    assert detect_garment_type("Джинси Polo Ralph Lauren W32") == "dzhinsi"
    assert detect_garment_type("Футболка поло Charles Tyrwhitt XL") == "polo"
    assert detect_garment_type("T-shirt Nike чорна M") == "futbolka"


def test_compare_items_blocks_conflicting_genders_across_all_modes():
    """
    Мужские и женские джинсы Levi's одного размера L не должны матчиться
    ни в reconcile, ни в audit, ни в relist; при этом unisex / неопределённый пол не блокируются.
    """
    womens_jeans = {
        "item_id": "219142181",
        "url": "https://shafa.ua/uk/item/219142181-dzhinsi-zhinochi-levis-temno-sini-l-bavovna-denim",
        "title": "Джинси жіночі levi's темно-сині l бавовна (денім",
        "price": "500",
    }
    mens_jeans = {
        "item_id": "222255205",
        "url": "https://shafa.ua/uk/item/222255205-dzhinsi-cholovichi-levis-sini-rozmir-l-bavovna-elastan",
        "title": "Джинси чоловічі levi's сині розмір l бавовна еластан",
        "price": "500",
    }
    unisex_jeans = {
        "item_id": "222255206",
        "url": "https://shafa.ua/uk/item/222255206-dzhinsi-unisex-levis-sini-rozmir-l-bavovna-elastan",
        "title": "Джинси унісекс levi's сині розмір l бавовна еластан",
        "price": "500",
    }

    for mode in ("reconcile", "audit", "relist"):
        matched, score, reason = compare_items(
            womens_jeans,
            mens_jeans,
            mode=mode,
            allow_cached_my_id=False,
        )
        assert matched is False
        assert score == 0.0
        assert reason == "different_genders"

    unisex_matched, _unisex_score, unisex_reason = compare_items(
        mens_jeans,
        unisex_jeans,
        mode="relist",
        allow_cached_my_id=False,
    )
    assert unisex_matched is True
    assert unisex_reason != "different_genders"


def test_reconcile_listings_blocks_blouse_and_jeans_with_reserve_titles(store):
    """
    Регрессионный тест реального бага из базы elena_tet.json:
    блузка донора и джинсы в кабинете с заголовками 'РЕЗЕРВ' НЕ должны склеиваться,
    а реальная пара блузок должна успешно сопоставиться.
    """
    username = "elena_tet_test"
    store.save_profile(username, {
        "216875864": {
            "item_id": "216875864",
            "url": "https://shafa.ua/uk/women/rubashki-i-bluzy/bluzy/216875864-bluzka-zara-rozmir-xl",
            "title": "РЕЗЕРВ",
            "price": "450",
            "status": "pending",
            "donor_state": "active",
            "my_item_url": None,
            "my_item_id": None,
        },
        "216826358": {
            "item_id": "216826358",
            "url": "https://shafa.ua/uk/women/kofty/vodolazki/216826358-vodolazka-z-viskozi-rozmir-2xl",
            "title": "Водолазка з віскози розмір 2XL",
            "price": "320",
            "status": "pending",
            "donor_state": "active",
            "my_item_url": None,
            "my_item_id": None,
        },
    })

    cabinet_listings = [
        # Чужие джинсы с плашкой РЕЗЕРВ — склейка должна быть заблокирована!
        {
            "item_id": "216925742",
            "url": "https://shafa.ua/uk/women/dzhinsy/216925742-dzhinsi-levis-rozmir-xl",
            "slug": "dzhinsi-levis-rozmir-xl",
            "title": "РЕЗЕРВ",
        },
        # Блузка с похожим описанием 'з віскози 2XL', но другой тип одежды (блузка != водолазка)
        {
            "item_id": "217163294",
            "url": "https://shafa.ua/uk/women/rubashki-i-bluzy/bluzy/217163294-bluzka-z-viskozi-rozmir-2xl",
            "slug": "bluzka-z-viskozi-rozmir-2xl",
            "title": "Блузка з віскози розмір 2XL",
        },
        # Настоящая копия блузки #216875864 в нашем кабинете
        {
            "item_id": "216999111",
            "url": "https://shafa.ua/uk/women/rubashki-i-bluzy/bluzy/216999111-bluzka-zara-rozmir-xl",
            "slug": "bluzka-zara-rozmir-xl",
            "title": "Блузка Zara розмір XL",
        },
    ]

    matched_count = store.reconcile_listings(username, cabinet_listings)
    assert matched_count == 1

    saved = store.load_profile(username)
    assert saved["216875864"]["status"] == "published"
    assert saved["216875864"]["my_item_id"] == "216999111"
    assert saved["216826358"]["status"] == "pending"
    assert saved["216826358"]["my_item_id"] is None


def test_reconcile_listings_does_not_steal_or_duplicate_claimed_my_item_id(store):
    """
    Автосверка не должна перехватывать my_item_id у уже привязанной published-записи
    (даже если pending-запись стоит раньше в словаре профиля) и не должна
    перезаписывать существующие привязки published-записей.
    """
    username = "donor_reconcile_no_dups"
    store.save_profile(username, {
        # Стоит РАНЬШЕ в словаре профиля и подходит под то же объявление кабинета #990001
        "300001": {
            "item_id": "300001",
            "url": "https://shafa.ua/uk/men/rubashki/rubashki/300001-sorochka-cholovicha-gap-bila-rozmir-m-bavovna",
            "title": "Сорочка чоловіча gap, біла, розмір m, 100% бавовна",
            "price": "350",
            "status": "pending",
            "donor_state": "active",
            "my_item_url": None,
            "my_item_id": None,
        },
        # Уже привязанная published-запись, владеющая my_item_id="990001"
        "300002": {
            "item_id": "300002",
            "url": "https://shafa.ua/uk/men/rubashki/rubashki/300002-sorochka-cholovicha-gap-bila-rozmir-m-bavovna",
            "title": "Сорочка чоловіча gap, біла, розмір m, 100% бавовна",
            "price": "350",
            "status": "published",
            "donor_state": "active",
            "my_item_url": "https://shafa.ua/uk/men/rubashki/rubashki/990001-sorochka-cholovicha-gap-bila-rozmir-m-bavovna",
            "my_item_id": "990001",
            "published_at": "2026-08-31 00:38:53",
        },
        # Свободная pending-запись для проверки, что обычная привязка свободного ID работает
        "300003": {
            "item_id": "300003",
            "url": "https://shafa.ua/uk/men/kurtki/300003-kurtka-zara-chorna-rozmir-l",
            "title": "Куртка Zara чорна розмір L",
            "price": "1200",
            "status": "pending",
            "donor_state": "active",
            "my_item_url": None,
            "my_item_id": None,
        },
    })

    cabinet_listings = [
        # Уже занято записью #300002
        {
            "item_id": "990001",
            "url": "https://shafa.ua/uk/men/rubashki/rubashki/990001-sorochka-cholovicha-gap-bila-rozmir-m-bavovna",
            "slug": "sorochka-cholovicha-gap-bila-rozmir-m-bavovna",
            "title": "Сорочка чоловіча gap, біла, розмір m, 100% бавовна",
        },
        # Свободное объявление для #300003
        {
            "item_id": "990002",
            "url": "https://shafa.ua/uk/men/kurtki/990002-kurtka-zara-chorna-rozmir-l",
            "slug": "kurtka-zara-chorna-rozmir-l",
            "title": "Куртка Zara чорна розмір L",
        },
    ]

    matched_count = store.reconcile_listings(username, cabinet_listings)
    assert matched_count == 1

    saved = store.load_profile(username)
    assert saved["300001"]["status"] == "pending"
    assert saved["300001"]["my_item_id"] is None
    assert saved["300002"]["status"] == "published"
    assert saved["300002"]["my_item_id"] == "990001"
    assert saved["300003"]["status"] == "published"
    assert saved["300003"]["my_item_id"] == "990002"

    # Гарантия отсутствия дублей my_item_id в профиле
    seen_my_ids = set()
    for _donor_id, entry in saved.items():
        raw_my_id = entry.get("my_item_id")
        if raw_my_id is not None:
            my_id_str = str(raw_my_id).strip()
            if my_id_str:
                assert my_id_str not in seen_my_ids
                seen_my_ids.add(my_id_str)


# =============================================================================
# 2. Тесты src/sync/sold_checker.py (починка аудита проданных vs перевыставленных)
# =============================================================================

def test_sold_checker_distinguishes_relisted_with_formatted_price_from_truly_sold(store):
    """
    У донора было 2 опубликованных товара:
    1) Куртка #1001 за '1200' — донор перевыставил её под новым ID #2001 с ценой '1.200 грн' и плашкой 'РЕЗЕРВ'.
       Ожидание: НЕ попадает в проданные, в базе обновляется donor_id 1001 -> 2001.
    2) Джинсы #1002 за '800' — реально проданы (на витрине у донора есть лишь другие джинсы размера S за 800).
       Ожидание: попадает в список проданных и сопоставляется с нашим объявлением #9002.
    """
    username = "donor_audit_fix"
    store.save_profile(username, {
        "1001": {
            "item_id": "1001",
            "url": "https://shafa.ua/uk/men/kurtki/1001-kurtka-zara-chorna-xl",
            "title": "Куртка Zara чорна XL",
            "price": "1200",
            "status": "published",
            "donor_state": "active",
            "my_item_id": "9001",
            "my_item_url": "https://shafa.ua/uk/men/kurtki/9001-kurtka-zara-chorna-xl",
        },
        "1002": {
            "item_id": "1002",
            "url": "https://shafa.ua/uk/men/dzhinsy/1002-dzhinsi-levis-sini-w34",
            "title": "Джинси Levi's сині W34",
            "price": "800",
            "status": "published",
            "donor_state": "active",
            "my_item_id": "9002",
            "my_item_url": "https://shafa.ua/uk/men/dzhinsy/9002-dzhinsi-levis-sini-w34",
        },
    })

    mock_scanner = MagicMock()
    mock_scanner.scan_profile_items.return_value = [
        # Перевыставленная куртка с новым ID, форматированной ценой '1.200 грн' и плашкой 'РЕЗЕРВ'
        {
            "item_id": "2001",
            "url": "https://shafa.ua/uk/men/kurtki/2001-kurtka-zara-chorna-xl",
            "title": "РЕЗЕРВ\nКуртка Zara чорна XL",
            "price": "1.200 грн",
        },
        # Другие джинсы Levi's у донора (размер W28 вместо W34) — не должны склеиться с #1002!
        {
            "item_id": "2099",
            "url": "https://shafa.ua/uk/men/dzhinsy/2099-dzhinsi-levis-sini-w28",
            "title": "Джинси Levi's сині W28",
            "price": "800 грн",
        },
    ]
    mock_scanner.scan_target_account_listings.return_value = [
        {
            "item_id": "9001",
            "url": "https://shafa.ua/uk/men/kurtki/9001-kurtka-zara-chorna-xl",
            "slug": "kurtka-zara-chorna-xl",
            "title": "Куртка Zara чорна XL",
        },
        {
            "item_id": "9002",
            "url": "https://shafa.ua/uk/men/dzhinsy/9002-dzhinsi-levis-sini-w34",
            "slug": "dzhinsi-levis-sini-w34",
            "title": "Джинси Levi's сині W34",
        },
    ]

    checker = SoldChecker(profile_store=store, profile_scanner=mock_scanner)
    results = checker.audit_donor_profile(username, driver=MagicMock())

    # В проданные попали ТОЛЬКО джинсы #1002
    assert len(results) == 1
    assert results[0]["donor_item_id"] == "1002"
    assert results[0]["my_item_id"] == "9002"
    assert results[0]["is_active_on_my_account"] is True

    # В базе куртка #1001 перепривязана на #2001, а джинсы #1002 помечены sold_or_deleted
    profile_data = store.load_profile(username)
    assert "1001" not in profile_data
    assert "2001" in profile_data
    assert profile_data["2001"]["my_item_id"] == "9001"
    assert profile_data["2001"]["donor_state"] == "active"
    assert profile_data["1002"]["donor_state"] == "sold_or_deleted"


def test_sold_checker_does_not_steal_already_active_published_twin(store):
    """
    Если у донора было две похожие белые рубашки (#101 и #102), обе перенесены нами,
    и рубашка #101 продана, а #102 всё ещё висит у донора под своим же ID #102 —
    аудит обязан показать #101 как ПРОДАННУЮ, а не склеивать её с живой #102.
    """
    username = "donor_twins"
    store.save_profile(username, {
        "101": {
            "item_id": "101",
            "url": "https://shafa.ua/uk/men/rubashki/101-sorochka-boss-bila-xl",
            "title": "Сорочка Boss біла XL",
            "price": "500",
            "status": "published",
            "donor_state": "active",
            "my_item_id": "801",
            "my_item_url": "https://shafa.ua/uk/men/rubashki/801-sorochka-boss-bila-xl",
        },
        "102": {
            "item_id": "102",
            "url": "https://shafa.ua/uk/men/rubashki/102-sorochka-boss-bila-xl",
            "title": "Сорочка Boss біла XL",
            "price": "500",
            "status": "published",
            "donor_state": "active",
            "my_item_id": "802",
            "my_item_url": "https://shafa.ua/uk/men/rubashki/802-sorochka-boss-bila-xl",
        },
    })

    mock_scanner = MagicMock()
    # На витрине донора осталась только #102
    mock_scanner.scan_profile_items.return_value = [
        {
            "item_id": "102",
            "url": "https://shafa.ua/uk/men/rubashki/102-sorochka-boss-bila-xl",
            "title": "Сорочка Boss біла XL",
            "price": "500",
        }
    ]
    mock_scanner.scan_target_account_listings.return_value = [
        {
            "item_id": "801",
            "url": "https://shafa.ua/uk/men/rubashki/801-sorochka-boss-bila-xl",
            "slug": "sorochka-boss-bila-xl",
            "title": "Сорочка Boss біла XL",
        },
        {
            "item_id": "802",
            "url": "https://shafa.ua/uk/men/rubashki/802-sorochka-boss-bila-xl",
            "slug": "sorochka-boss-bila-xl",
            "title": "Сорочка Boss біла XL",
        },
    ]

    checker = SoldChecker(profile_store=store, profile_scanner=mock_scanner)
    results = checker.audit_donor_profile(username, driver=MagicMock())

    assert len(results) == 1
    assert results[0]["donor_item_id"] == "101"
    assert results[0]["my_item_id"] == "801"

    saved = store.load_profile(username)
    assert "101" in saved
    assert "102" in saved
    assert saved["101"]["donor_state"] == "sold_or_deleted"
    assert saved["102"]["donor_state"] == "active"
    assert saved["102"]["my_item_id"] == "802"


def test_sold_checker_rejects_corrupted_cached_my_item_id_with_wrong_garment_type(store):
    """Если в старой базе блузка ошибочно ссылалась на my_item_id джинсов, аудит отклоняет ложную связку."""
    username = "donor_corrupt_link"
    missing = [
        {
            "item_id": "301",
            "url": "https://shafa.ua/uk/women/bluzy/301-bluzka-hm-bila-m",
            "title": "Блузка H&M біла M",
            "price": "300",
            "status": "published",
            "my_item_id": "999",  # Ошибочный ID джинсов!
            "my_item_url": "https://shafa.ua/uk/women/dzhinsy/999-dzhinsi-levis-m",
        }
    ]
    user_listings = [
        {
            "item_id": "999",
            "url": "https://shafa.ua/uk/women/dzhinsy/999-dzhinsi-levis-m",
            "slug": "dzhinsi-levis-m",
            "title": "Джинси Levi's сині M",
        }
    ]

    checker = SoldChecker(profile_store=store)
    matched = checker.match_missing_items(username, missing, user_listings)
    assert len(matched) == 1
    assert matched[0]["is_active_on_my_account"] is False
    assert matched[0]["match_type"] == "not_in_cabinet"


# =============================================================================
# 3. Тесты сохранения прогресса Вкладки 1 (state_manager + PipelineRunner)
# =============================================================================

def test_tab1_progress_saved_and_resumed_without_duplicating_completed_urls(tmp_path):
    state_file = str(tmp_path / "state.json")
    url_1 = "https://shafa.ua/uk/men/futbolki/101-futbolka-nike-m"
    url_2 = "https://shafa.ua/uk/men/futbolki/102-futbolka-adidas-l"
    url_3 = "https://shafa.ua/uk/men/futbolki/103-futbolka-puma-xl"
    urls = [url_1, url_2, url_3]

    mock_browser = MagicMock()
    mock_browser.is_authorized.return_value = True
    mock_browser.driver = MagicMock()

    mock_parser = MagicMock()
    mock_parser.parse_item.side_effect = lambda u, fallback_driver=None: _build_product(u)

    # Первый запуск: url_1 успешен, на url_2 имитируем ошибку товара, после чего пользователь жмёт Стоп
    stop_flag = {"stop": False}

    def publish_first_run(product, images, deactivate_original=False, auto_publish=False):
        if product.original_url == url_1:
            return "https://shafa.ua/uk/men/futbolki/901-new"
        if product.original_url == url_2:
            stop_flag["stop"] = True
            raise ValueError("Поврежденные данные карточки")
        return "https://shafa.ua/uk/men/futbolki/903-new"

    mock_poster_1 = MagicMock()
    mock_poster_1.publish.side_effect = publish_first_run

    runner_1 = PipelineRunner(
        browser=mock_browser,
        poster=mock_poster_1,
        parser=mock_parser,
        prepare_images_fn=lambda imgs, folder: ["crop.jpg"],
        pause_min=0.0,
        pause_max=0.0,
        state_path=state_file,
    )

    with patch("src.sync.pipeline_runner.save_product_to_txt"), \
         patch("src.sync.pipeline_runner.save_product_to_json"):
        summary_1 = runner_1.run_manual_urls(
            urls=urls,
            auto_publish=True,
            should_stop_fn=lambda: stop_flag["stop"],
        )

    assert summary_1["success"] == 1
    assert summary_1["failed"] == 1
    assert summary_1["stopped"] is True

    saved_state_1 = load_state(state_path=state_file)
    status_by_url_1 = {}
    for entry in saved_state_1["urls"]:
        status_by_url_1[entry["url"]] = entry["status"]

    assert status_by_url_1[url_1] == "success"
    assert status_by_url_1[url_2] == "failed"
    assert status_by_url_1[url_3] == "pending"

    # Второй запуск с тем же списком ссылок: url_1 НЕ должен публиковаться повторно!
    published_in_second_run = []

    def publish_second_run(product, images, deactivate_original=False, auto_publish=False):
        published_in_second_run.append(product.original_url)
        return "https://shafa.ua/uk/men/futbolki/999-resumed"

    mock_poster_2 = MagicMock()
    mock_poster_2.publish.side_effect = publish_second_run

    runner_2 = PipelineRunner(
        browser=mock_browser,
        poster=mock_poster_2,
        parser=mock_parser,
        prepare_images_fn=lambda imgs, folder: ["crop.jpg"],
        pause_min=0.0,
        pause_max=0.0,
        state_path=state_file,
    )

    with patch("src.sync.pipeline_runner.save_product_to_txt"), \
         patch("src.sync.pipeline_runner.save_product_to_json"):
        summary_2 = runner_2.run_manual_urls(urls=urls, auto_publish=True)

    assert published_in_second_run == [url_2, url_3]
    assert summary_2["skipped"] == 1
    assert summary_2["success"] == 3
    assert summary_2["failed"] == 0


# =============================================================================
# 4. Тесты разбивки на пачки по MANUAL_BATCH_SIZE и антибан-паузы
# =============================================================================

def test_pipeline_manual_batch_pauses_every_batch_size_and_continues(tmp_path):
    """
    При auto_publish=False и 25 товарах с MANUAL_BATCH_SIZE=10:
    диалог паузы вызывается ровно 2 раза (после 10-го и после 20-го товара),
    а после финального 25-го НЕ вызывается.
    """
    assert MANUAL_BATCH_SIZE == 10
    state_file = str(tmp_path / "batch_state.json")

    urls = []
    for i in range(1, 26):
        urls.append(f"https://shafa.ua/uk/men/futbolki/{1000 + i}-item-{i}")

    mock_browser = MagicMock()
    mock_browser.is_authorized.return_value = True
    mock_browser.driver = MagicMock()
    mock_browser.driver.window_handles = ["tab_1"]

    mock_poster = MagicMock()
    mock_poster.publish.return_value = None  # В ручном режиме publish возвращает None

    mock_parser = MagicMock()
    mock_parser.parse_item.side_effect = lambda u, fallback_driver=None: _build_product(u)

    batch_calls = []

    def on_batch_pause(processed, total, batch_size):
        batch_calls.append((processed, total, batch_size))
        return True  # Пользователь нажимает «Продолжить»

    runner = PipelineRunner(
        browser=mock_browser,
        poster=mock_poster,
        parser=mock_parser,
        prepare_images_fn=lambda imgs, folder: ["crop.jpg"],
        manual_batch_size=MANUAL_BATCH_SIZE,
        pause_min=0.0,
        pause_max=0.0,
        state_path=state_file,
    )

    with patch("src.sync.pipeline_runner.save_product_to_txt"), \
         patch("src.sync.pipeline_runner.save_product_to_json"):
        summary = runner.run_manual_urls(
            urls=urls,
            auto_publish=False,
            on_batch_pause_fn=on_batch_pause,
        )

    assert summary["processed"] == 25
    assert summary["success"] == 25
    assert summary["stopped"] is False
    assert batch_calls == [
        (10, 25, 10),
        (20, 25, 10),
    ]


def test_pipeline_manual_batch_stop_leaves_remaining_items_pending(store):
    """Если пользователь нажал «Остановить» в диалоге после 1-й пачки, хвост очереди остаётся pending."""
    username = "donor_batch_stop"
    scanned = []
    for i in range(1, 7):
        scanned.append({
            "item_id": str(i),
            "url": f"https://shafa.ua/uk/men/kurtki/{i}-kurtka-zara",
            "title": f"Куртка Zara {i}",
            "price": "900",
        })
    store.upsert_scanned_items(username, scanned)

    mock_browser = MagicMock()
    mock_browser.is_authorized.return_value = True
    mock_browser.driver = MagicMock()

    mock_poster = MagicMock()
    mock_poster.publish.return_value = None

    mock_parser = MagicMock()
    mock_parser.parse_item.side_effect = lambda u, fallback_driver=None: _build_product(u)

    runner = PipelineRunner(
        browser=mock_browser,
        poster=mock_poster,
        parser=mock_parser,
        profile_store=store,
        prepare_images_fn=lambda imgs, folder: ["crop.jpg"],
        manual_batch_size=3,
        pause_min=0.0,
        pause_max=0.0,
    )

    summary = runner.run_profile_migration(
        username=username,
        auto_publish=False,
        on_batch_pause_fn=lambda processed, total, bsize: False,  # «Остановить» после первых 3 шт.
    )

    assert summary["processed"] == 3
    assert summary["success"] == 3
    assert summary["failed"] == 0
    assert summary["stopped"] is True

    stats = store.get_stats(username)
    assert stats["published"] == 3
    assert stats["pending"] == 3
    assert stats["failed"] == 0


def test_pipeline_antiban_sleep_uses_configured_range(tmp_path):
    """Между товарами выполняется случайная антибан-пауза в диапазоне PAUSE_BETWEEN_ITEMS_MIN..MAX."""
    state_file = str(tmp_path / "antiban_state.json")
    urls = [
        "https://shafa.ua/uk/men/1-shirt",
        "https://shafa.ua/uk/men/2-shirt",
        "https://shafa.ua/uk/men/3-shirt",
    ]

    mock_browser = MagicMock()
    mock_browser.is_authorized.return_value = True
    mock_browser.driver = MagicMock()

    mock_poster = MagicMock()
    mock_poster.publish.return_value = "https://shafa.ua/uk/men/999-published"

    mock_parser = MagicMock()
    mock_parser.parse_item.side_effect = lambda u, fallback_driver=None: _build_product(u)

    runner = PipelineRunner(
        browser=mock_browser,
        poster=mock_poster,
        parser=mock_parser,
        prepare_images_fn=lambda imgs, folder: ["crop.jpg"],
        pause_min=PAUSE_BETWEEN_ITEMS_MIN,
        pause_max=PAUSE_BETWEEN_ITEMS_MAX,
        state_path=state_file,
    )

    with patch("src.sync.pipeline_runner.save_product_to_txt"), \
         patch("src.sync.pipeline_runner.save_product_to_json"), \
         patch("src.sync.pipeline_runner.time.sleep") as mock_sleep:
        runner.run_manual_urls(urls=urls, auto_publish=True)

    # Для 3 товаров пауза вызывается ровно 2 раза (между 1->2 и 2->3)
    assert mock_sleep.call_count == 2
    for call_args in mock_sleep.call_args_list:
        delay_val = call_args[0][0]
        assert PAUSE_BETWEEN_ITEMS_MIN <= delay_val <= PAUSE_BETWEEN_ITEMS_MAX


# =============================================================================
# 5. Тесты паузы при слёте авторизации и появлении капчи/блока внутри цикла
# =============================================================================

def test_pipeline_pauses_on_mid_loop_captcha_and_resumes_current_item(store):
    """
    Если на 2-м товаре вылезла страница капчи Cloudflare:
    конвейер ставится на паузу, зовёт пользователя, после прохождения капчи
    повторяет 2-й товар и успешно завершает всю очередь (0 ошибок failed).
    """
    username = "donor_captcha_resume"
    store.upsert_scanned_items(username, [
        {"item_id": "1", "url": "https://shafa.ua/uk/men/1-kurtka", "title": "Куртка 1", "price": "500"},
        {"item_id": "2", "url": "https://shafa.ua/uk/men/2-kurtka", "title": "Куртка 2", "price": "600"},
        {"item_id": "3", "url": "https://shafa.ua/uk/men/3-kurtka", "title": "Куртка 3", "price": "700"},
    ])

    mock_driver = MagicMock()
    mock_driver.current_url = "https://shafa.ua/uk/new"
    mock_driver.title = "Shafa.ua"
    mock_driver.find_elements.return_value = []
    mock_driver.window_handles = ["tab_main"]

    mock_browser = MagicMock()
    mock_browser.driver = mock_driver
    mock_browser.is_authorized.return_value = True

    mock_parser = MagicMock()
    mock_parser.parse_item.side_effect = lambda u, fallback_driver=None: _build_product(u)

    publish_attempts_on_item_2 = {"count": 0}

    def fake_publish(product, images, deactivate_original=False, auto_publish=False):
        if product.original_url.endswith("/2-kurtka") and publish_attempts_on_item_2["count"] == 0:
            publish_attempts_on_item_2["count"] += 1
            # Имитируем появление Cloudflare Turnstile на 2-м товаре
            mock_driver.current_url = "https://shafa.ua/cdn-cgi/challenge-platform/h/g"
            mock_driver.title = "Just a moment..."
            return None
        return "https://shafa.ua/uk/men/999002-kurtka-new"

    mock_poster = MagicMock()
    mock_poster.publish.side_effect = fake_publish

    observed_issues = []

    def user_solves_captcha(issue_type):
        observed_issues.append(issue_type)
        # Пользователь прошёл проверку в браузере и нажал «Продолжить»
        mock_driver.current_url = "https://shafa.ua/uk/new"
        mock_driver.title = "Shafa.ua"
        return True

    runner = PipelineRunner(
        browser=mock_browser,
        poster=mock_poster,
        parser=mock_parser,
        profile_store=store,
        prepare_images_fn=lambda imgs, folder: ["crop.jpg"],
        pause_min=0.0,
        pause_max=0.0,
    )

    summary = runner.run_profile_migration(
        username=username,
        auto_publish=True,
        hidden_mode=True,
        on_session_issue_fn=user_solves_captcha,
    )

    assert observed_issues == ["captcha"]
    mock_browser.reveal_window.assert_called()
    assert summary["success"] == 3
    assert summary["failed"] == 0
    assert store.get_stats(username)["published"] == 3


def test_pipeline_stops_without_failing_remaining_queue_when_auth_lost_and_user_cancels(store):
    """
    Если на 2-м из 4 товаров слетела сессия (редирект на /login), а пользователь нажал «Отмена» —
    товары #2, #3, #4 остаются в статусе 'pending' (очередь НЕ валится в 'failed').
    """
    username = "donor_auth_lost_cancel"
    store.upsert_scanned_items(username, [
        {"item_id": "10", "url": "https://shafa.ua/uk/men/10-polo", "title": "Поло 10", "price": "300"},
        {"item_id": "20", "url": "https://shafa.ua/uk/men/20-polo", "title": "Поло 20", "price": "300"},
        {"item_id": "30", "url": "https://shafa.ua/uk/men/30-polo", "title": "Поло 30", "price": "300"},
        {"item_id": "40", "url": "https://shafa.ua/uk/men/40-polo", "title": "Поло 40", "price": "300"},
    ])

    mock_driver = MagicMock()
    mock_driver.current_url = "https://shafa.ua/uk/new"
    mock_driver.title = "Shafa"
    mock_driver.find_elements.return_value = []

    mock_browser = MagicMock()
    mock_browser.driver = mock_driver
    mock_browser.is_authorized.return_value = True

    mock_parser = MagicMock()
    mock_parser.parse_item.side_effect = lambda u, fallback_driver=None: _build_product(u)

    def fake_publish(product, images, deactivate_original=False, auto_publish=False):
        if product.original_url.endswith("/20-polo"):
            mock_driver.current_url = "https://shafa.ua/uk/login"
            return None
        return "https://shafa.ua/uk/men/888010-polo"

    mock_poster = MagicMock()
    mock_poster.publish.side_effect = fake_publish

    observed_issues = []

    def user_cancels_login(issue_type):
        observed_issues.append(issue_type)
        return False

    runner = PipelineRunner(
        browser=mock_browser,
        poster=mock_poster,
        parser=mock_parser,
        profile_store=store,
        prepare_images_fn=lambda imgs, folder: ["crop.jpg"],
        pause_min=0.0,
        pause_max=0.0,
    )

    summary = runner.run_profile_migration(
        username=username,
        auto_publish=True,
        on_session_issue_fn=user_cancels_login,
    )

    assert observed_issues == ["auth"]
    assert summary["success"] == 1
    assert summary["failed"] == 0
    assert summary["stopped"] is True

    stats = store.get_stats(username)
    assert stats["published"] == 1
    assert stats["pending"] == 3
    assert stats["failed"] == 0


# =============================================================================
# 6. Тесты модальных диалогов паузы пачки и капчи в GUI (main.py)
# =============================================================================

def test_gui_batch_and_captcha_dialogs_handle_wm_delete_window_cleanly():
    app = ShafaApp.__new__(ShafaApp)
    protocols = {}
    mock_dialog = MagicMock()
    mock_dialog.winfo_exists.return_value = True

    def capture_protocol(name, fn):
        protocols[name] = fn

    mock_dialog.protocol.side_effect = capture_protocol

    def run_and_close_with_cross(ms, callback):
        protocols.clear()
        callback()
        assert "WM_DELETE_WINDOW" in protocols
        protocols["WM_DELETE_WINDOW"]()

    app.after = run_and_close_with_cross

    with patch("main.ctk.CTkToplevel", return_value=mock_dialog), \
         patch("main.ctk.CTkLabel"), \
         patch("main.ctk.CTkFrame"), \
         patch("main.ctk.CTkButton"):
        batch_res = app.request_batch_pause_dialog(10, 25, 10)
        captcha_res = app.request_session_issue_dialog("captcha")

    assert batch_res is False
    assert captcha_res is False


def test_inspect_page_for_session_issue_ignores_hidden_recaptcha_and_product_slug():
    """
    Проверяет, что детектор капчи не даёт ложного срабатывания на обычной странице товара:
    - селектор не цепляет фоновый iframe[src*='recaptcha'] (grecaptcha-badge/anchor);
    - скрытые (is_displayed=False) или 0x0 iframe капчи игнорируются;
    - слово 'challenge' внутри слага товара (/uk/item/226793076-futbolka-challenge-m) не триггерит капчу;
    - реально видимый виджет капчи (is_displayed=True и нормальный размер) детектируется как 'captcha'.
    """
    from src.sync.pipeline_runner import (
        CAPTCHA_DOM_CSS_SELECTOR,
        inspect_page_for_session_issue,
    )

    assert "iframe[src*='recaptcha']," not in CAPTCHA_DOM_CSS_SELECTOR
    assert "iframe[src*='recaptcha/api2/bframe']" in CAPTCHA_DOM_CSS_SELECTOR

    hidden_node = MagicMock()
    hidden_node.is_displayed.return_value = False
    hidden_node.size = {"width": 300, "height": 400}

    zero_size_node = MagicMock()
    zero_size_node.is_displayed.return_value = True
    zero_size_node.size = {"width": 0, "height": 0}

    mock_driver = MagicMock()
    mock_driver.current_url = "https://shafa.ua/uk/item/226793076-futbolka-challenge-m"
    mock_driver.title = "Футболка Challenge M — купити на Shafa.ua"
    mock_driver.find_elements.return_value = [hidden_node, zero_size_node]

    assert inspect_page_for_session_issue(mock_driver) is None

    visible_challenge = MagicMock()
    visible_challenge.is_displayed.return_value = True
    visible_challenge.size = {"width": 320, "height": 420}
    mock_driver.find_elements.return_value = [hidden_node, visible_challenge]

    assert inspect_page_for_session_issue(mock_driver) == "captcha"
