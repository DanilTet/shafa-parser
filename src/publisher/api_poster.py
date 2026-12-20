"""
Публикация и управление товарами на Shafa.ua напрямую через GraphQL API.
Используется как быстрый движок в ShafaPoster с автоматическим fallback на Selenium.
"""
import concurrent.futures
import re
from urllib.parse import urlparse

import src.config as app_config

from src.api.shafa_graphql import (
    ShafaApiError,
    ShafaAuthError,
    ShafaGraphQLClient,
    ShafaGraphQLError,
    ShafaRateLimitError,
)
from src.models import Product
from src.utils.brand_utils import (
    build_brand_search_queries,
    clean_brand_name,
    is_placeholder_brand,
)
from src.utils.logger import logger

VALID_CONDITION_ENUMS = {"NEW", "IDEAL", "VERY_GOOD", "GOOD", "ALRIGHT"}

CONDITION_TEXT_TO_ENUM = {
    "новий": "NEW",
    "новый": "NEW",
    "new": "NEW",
    "ідеальний": "IDEAL",
    "идеальный": "IDEAL",
    "ideal": "IDEAL",
    "дуже хороший": "VERY_GOOD",
    "очень хорошее": "VERY_GOOD",
    "очень хороший": "VERY_GOOD",
    "very_good": "VERY_GOOD",
    "very good": "VERY_GOOD",
    "хороший": "GOOD",
    "хорошее": "GOOD",
    "добрий": "GOOD",
    "good": "GOOD",
    "задовільний": "ALRIGHT",
    "удовлетворительное": "ALRIGHT",
    "удовлетворительный": "ALRIGHT",
    "alright": "ALRIGHT",
}

COLOR_RU_UK_TO_ENUM = {
    "білий": "WHITE",
    "белый": "WHITE",
    "чорний": "BLACK",
    "черный": "BLACK",
    "сірий": "GRAY",
    "серый": "GRAY",
    "бежевий": "BEIGE",
    "бежевый": "BEIGE",
    "синій": "BLUE",
    "синий": "BLUE",
    "блакитний": "CYAN",
    "голубой": "CYAN",
    "коричневий": "BROWN",
    "коричневый": "BROWN",
    "зелений": "GREEN",
    "зеленый": "GREEN",
    "салатовий": "LIGHT_GREEN",
    "салатовый": "LIGHT_GREEN",
    "червоний": "RED",
    "красный": "RED",
    "рожевий": "PINK",
    "розовый": "PINK",
    "фіолетовий": "PURPLE",
    "фиолетовый": "PURPLE",
    "бузковий": "LILAC",
    "сиреневый": "LILAC",
    "жовтий": "YELLOW",
    "желтый": "YELLOW",
    "помаранчевий": "ORANGE",
    "оранжевый": "ORANGE",
    "бордовий": "BURGUNDY",
    "бордовый": "BURGUNDY",
    "хакі": "KHAKI",
    "хаки": "KHAKI",
    "оливковий": "OLIVE",
    "оливковый": "OLIVE",
    "м'ятний": "MINT",
    "мятный": "MINT",
    "бірюзовий": "TURQUOISE",
    "бирюзовый": "TURQUOISE",
    "кораловий": "CORAL",
    "коралловый": "CORAL",
    "персиковий": "PEACH",
    "персиковый": "PEACH",
    "гірчичний": "MUSTARD",
    "горчичный": "MUSTARD",
    "молочний": "MILK",
    "молочный": "MILK",
    "нюдовий": "NUDE",
    "нюдовый": "NUDE",
    "графітовий": "GRAPHITE",
    "графитовый": "GRAPHITE",
    "сріблястий": "SILVER",
    "серебристый": "SILVER",
    "золотистий": "GOLDEN",
    "золотистый": "GOLDEN",
    "фуксія": "FUCHSIA",
    "фуксия": "FUCHSIA",
    "малиновий": "RASPBERRY",
    "малиновый": "RASPBERRY",
    "прозорий": "TRANSPARENT",
    "прозрачный": "TRANSPARENT",
    "різнокольоровий": "MULTICOLOR",
    "разноцветный": "MULTICOLOR",
}

MAX_UPLOAD_PHOTOS = 10
MAX_PRODUCT_COLORS = 2


def extract_catalog_slug_from_url(url: str | None) -> str | None:
    """
    Пытается извлечь slug категории из URL товара Shafa.ua.
    Пример: https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/217094977-kurtka -> 'kurtki'
    """
    if not url:
        return None
    try:
        parsed = urlparse(str(url).strip())
        segments = [seg for seg in parsed.path.split("/") if seg]
    except Exception:
        return None

    if not segments:
        return None

    # Ищем сегмент с ID товара вида '123456-slug' и берём предыдущий сегмент
    for idx, seg in enumerate(segments):
        if re.match(r"^\d+-.+", seg):
            if idx >= 1:
                candidate = segments[idx - 1].strip().lower()
                if candidate and candidate not in ("uk", "ru", "p", "new"):
                    return candidate
            return None
    return None


def parse_price_int(price_raw) -> int | None:
    """Извлекает целое положительное значение цены из строки/числа."""
    if price_raw is None:
        return None
    digits = re.sub(r"[^\d]", "", str(price_raw))
    if not digits:
        return None
    try:
        val = int(digits)
        return val if val > 0 else None
    except ValueError:
        return None


class ShafaApiPoster:
    """Публикатор товаров через GraphQL API Shafa.ua."""

    def __init__(self, client: ShafaGraphQLClient | None = None):
        self.client = client or ShafaGraphQLClient()

    def sync_cookies_from_driver(self, driver, save_to_file: bool = True) -> int:
        return self.client.sync_cookies_from_driver(driver, save_to_file=save_to_file)

    def ensure_session_ready(self, driver=None) -> bool:
        """
        Убеждается, что у API-клиента есть рабочие cookies.
        Если передан driver — синхронизирует cookies из него.
        """
        if driver is not None:
            self.client.sync_cookies_from_driver(driver, save_to_file=True)
        else:
            self.client.load_cookies_from_file()

        viewer = self.client.check_auth()
        return viewer is not None

    def _resolve_catalog_slug(self, product: Product) -> str:
        if getattr(product, "catalog_slug", None):
            return str(product.catalog_slug).strip()

        url_slug = extract_catalog_slug_from_url(product.original_url)
        if url_slug:
            try:
                info = self.client.get_catalog_info(url_slug)
                if info and info.get("id"):
                    return url_slug
            except (ShafaAuthError, ShafaRateLimitError):
                raise
            except Exception as e:
                logger.debug(f"Проверка catalog slug '{url_slug}' из URL не прошла: {e}")

        if product.title:
            try:
                recs = self.client.get_recommended_categories(product.title)
                if recs and recs[0].get("slug"):
                    return str(recs[0]["slug"]).strip()
            except (ShafaAuthError, ShafaRateLimitError):
                raise
            except Exception as e:
                logger.debug(f"Поиск рекомендованной категории через API не удался: {e}")

        raise ShafaApiError("Не удалось определить catalog slug для GraphQL API.")

    def _resolve_condition_enum(self, product: Product) -> str:
        cond_enum = getattr(product, "condition_enum", None)
        if cond_enum and str(cond_enum).upper() in VALID_CONDITION_ENUMS:
            return str(cond_enum).upper()

        raw_cond = (product.condition or "").strip().lower()
        if raw_cond in CONDITION_TEXT_TO_ENUM:
            return CONDITION_TEXT_TO_ENUM[raw_cond]

        for key, enum_val in CONDITION_TEXT_TO_ENUM.items():
            if key and key in raw_cond:
                return enum_val

        try:
            conditions = self.client.get_conditions()
            for c in conditions:
                c_name = str(c.get("name", "")).strip().lower()
                if c_name and (c_name == raw_cond or c_name in raw_cond):
                    c_enum = str(c.get("enum", "")).upper()
                    if c_enum in VALID_CONDITION_ENUMS:
                        return c_enum
        except Exception as e:
            logger.debug(f"Не удалось получить справочник состояний из API: {e}")

        return "VERY_GOOD"

    def _resolve_colors(self, product: Product) -> list[str]:
        color_enums: list[str] = []
        api_colors: list[dict] = []
        try:
            api_colors = self.client.get_colors()
        except Exception as e:
            logger.debug(f"Не удалось загрузить справочник цветов из API: {e}")

        id_to_enum = {
            int(c["id"]): str(c["enum"]).upper()
            for c in api_colors
            if c.get("id") is not None and c.get("enum")
        }
        name_to_enum = {
            str(c["name"]).strip().lower(): str(c["enum"]).upper()
            for c in api_colors
            if c.get("name") and c.get("enum")
        }

        for cid in getattr(product, "color_ids", None) or []:
            try:
                enum_val = id_to_enum.get(int(cid))
                if enum_val and enum_val not in color_enums:
                    color_enums.append(enum_val)
            except (TypeError, ValueError):
                continue

        if not color_enums and isinstance(product.characteristics, dict):
            raw_colors = (
                product.characteristics.get("колір:")
                or product.characteristics.get("цвет:")
                or product.characteristics.get("колір")
                or []
            )
            if isinstance(raw_colors, str):
                raw_colors = [raw_colors]
            for rc in raw_colors:
                key = str(rc).strip().lower()
                enum_val = name_to_enum.get(key) or COLOR_RU_UK_TO_ENUM.get(key)
                if enum_val and enum_val not in color_enums:
                    color_enums.append(enum_val)

        return color_enums[:MAX_PRODUCT_COLORS]

    def _resolve_brand(self, product: Product) -> tuple[int | None, int | None]:
        """Возвращает (brand_id, user_brand_id)."""
        brand_id = getattr(product, "brand_id", None)
        if brand_id is not None:
            try:
                bid = int(brand_id)
                if bid > 0:
                    return bid, None
            except (TypeError, ValueError):
                pass

        raw_brand = clean_brand_name(product.brand or "")
        if not raw_brand or is_placeholder_brand(raw_brand):
            return None, None

        queries = build_brand_search_queries(raw_brand) or [raw_brand]
        raw_lower = raw_brand.lower()

        for query in queries[:3]:
            try:
                matches = self.client.search_brands(query)
            except (ShafaAuthError, ShafaRateLimitError):
                raise
            except Exception as e:
                logger.debug(f"Поиск бренда '{query}' через API не удался: {e}")
                continue

            if not matches:
                continue

            # Сначала ищем точное совпадение (без учёта регистра)
            exact = None
            for item in matches:
                if str(item.get("name", "")).strip().lower() == raw_lower:
                    exact = item
                    break
            chosen = exact or matches[0]
            try:
                chosen_id = int(chosen["id"])
            except (KeyError, TypeError, ValueError):
                continue

            # UserBrandType имеет поле onModeration, BrandType — isUkrainian
            if "onModeration" in chosen and "isUkrainian" not in chosen:
                return None, chosen_id
            return chosen_id, None

        return None, None

    def _resolve_sizes(self, product: Product, catalog_slug: str) -> tuple[int | None, list[int] | None]:
        """Возвращает (primary_size_id, additional_size_ids)."""
        raw_ids = getattr(product, "size_ids", None) or []
        valid_ids: list[int] = []
        for sid in raw_ids:
            try:
                val = int(sid)
                if val > 0 and val not in valid_ids:
                    valid_ids.append(val)
            except (TypeError, ValueError):
                continue

        if valid_ids:
            return valid_ids[0], (valid_ids[1:] or None)

        raw_sizes = []
        if isinstance(product.characteristics, dict):
            raw_sizes = (
                product.characteristics.get("розмір:")
                or product.characteristics.get("размер:")
                or product.characteristics.get("розмір")
                or []
            )
            if isinstance(raw_sizes, str):
                raw_sizes = [raw_sizes]

        if not raw_sizes:
            return None, None

        try:
            api_sizes = self.client.get_sizes(catalog_slug)
        except (ShafaAuthError, ShafaRateLimitError):
            raise
        except Exception as e:
            logger.debug(f"Не удалось получить размеры для '{catalog_slug}': {e}")
            return None, None

        matched_ids: list[int] = []
        for raw_sz in raw_sizes:
            target = str(raw_sz).strip().lower()
            if not target:
                continue
            for item in api_sizes:
                p_name = str(item.get("primarySizeName") or "").strip().lower()
                s_name = str(item.get("secondarySizeName") or "").strip().lower()
                if target in (p_name, s_name) or (p_name and target.startswith(p_name + " ")):
                    try:
                        sid = int(item["id"])
                        if sid not in matched_ids:
                            matched_ids.append(sid)
                        break
                    except (KeyError, TypeError, ValueError):
                        continue

        if matched_ids:
            return matched_ids[0], (matched_ids[1:] or None)
        return None, None

    def _upload_all_photos(self, image_paths: list[str]) -> list[str]:
        if not image_paths:
            raise ShafaApiError("Список фотографий пуст — публикация через API невозможна.")

        selected_paths = list(image_paths[:MAX_UPLOAD_PHOTOS])
        total = len(selected_paths)
        workers = max(1, min(int(getattr(app_config, "API_PHOTO_UPLOAD_WORKERS", 3)), total))

        if workers == 1 or total == 1:
            photo_ids: list[str] = []
            for idx, path in enumerate(selected_paths, start=1):
                logger.info(f"[API] Загрузка фото {idx}/{total}...")
                res = self.client.upload_photo(path)
                id_str = res.get("idStr")
                if id_str:
                    photo_ids.append(str(id_str))
            if not photo_ids:
                raise ShafaApiError("Ни одно фото не было загружено через GraphQL API.")
            return photo_ids

        logger.info(f"[API] Параллельная загрузка {total} фото в {workers} потока...")
        ordered_ids: list[str | None] = [None] * total

        def _upload_one(pos: int, file_path: str) -> tuple[int, str | None]:
            res = self.client.upload_photo(file_path)
            id_str = res.get("idStr")
            return pos, (str(id_str) if id_str else None)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(_upload_one, idx, path)
                for idx, path in enumerate(selected_paths)
            ]
            for future in concurrent.futures.as_completed(futures):
                pos, id_str = future.result()
                ordered_ids[pos] = id_str

        photo_ids = [pid for pid in ordered_ids if pid]
        if not photo_ids:
            raise ShafaApiError("Ни одно фото не было загружено через GraphQL API.")
        logger.info(f"[API] Загружено фото: {len(photo_ids)}/{total} (порядок сохранён).")
        return photo_ids

    def publish(
        self,
        product: Product,
        image_paths: list[str],
        deactivate_original: bool = False,
        auto_publish: bool = True,
    ) -> str | None:
        """
        Публикует товар напрямую через GraphQL API Shafa.ua.
        Возвращает канонический URL созданного товара.
        """
        if not auto_publish:
            logger.info("[API] auto_publish=False — требуется браузерный режим для ручной проверки.")
            return None

        logger.info(f"⚡ [API] Начинаю публикацию через GraphQL API: '{product.title}'")

        catalog_slug = self._resolve_catalog_slug(product)
        condition_enum = self._resolve_condition_enum(product)
        colors = self._resolve_colors(product)
        brand_id, user_brand_id = self._resolve_brand(product)
        primary_size_id, additional_size_ids = self._resolve_sizes(product, catalog_slug)
        price_int = parse_price_int(product.price)

        characteristics_ids = []
        for cid in getattr(product, "characteristic_choice_ids", None) or []:
            try:
                val = int(cid)
                if val > 0 and val not in characteristics_ids:
                    characteristics_ids.append(val)
            except (TypeError, ValueError):
                continue

        photos_str = self._upload_all_photos(image_paths)

        variables: dict = {
            "photosStr": photos_str,
            "nameUk": (product.title or "").strip(),
            "nameRu": None,
            "descriptionUk": (product.description or "").strip(),
            "descriptionRu": None,
            "isUkToRuTranslationEnabled": True,
            "videoOverview": None,
            "catalog": catalog_slug,
            "condition": condition_enum,
            "colors": colors,
            "count": 1,
            "sellingCondition": "SALE",
        }
        if brand_id is not None:
            variables["brand"] = brand_id
        if user_brand_id is not None:
            variables["userBrand"] = user_brand_id
        if primary_size_id is not None:
            variables["size"] = primary_size_id
        if additional_size_ids:
            variables["additionalSizes"] = additional_size_ids
        if characteristics_ids:
            variables["characteristics"] = characteristics_ids
        if price_int is not None:
            variables["price"] = price_int

        logger.info(
            f"[API] Отправка CreateProduct (catalog={catalog_slug}, condition={condition_enum}, "
            f"brand={brand_id or user_brand_id}, size={primary_size_id}, colors={colors}, "
            f"photos={len(photos_str)}, price={price_int})..."
        )
        created = self.client.create_product(variables)
        created_id = created.get("id")
        if not created_id:
            raise ShafaGraphQLError("CreateProduct не вернул createdProduct.id")

        new_url = self.client.resolve_canonical_product_url(created_id)
        logger.info(f"⚡ [API] Товар успешно опубликован! ID={created_id}, URL={new_url}")

        if deactivate_original and product.original_url:
            try:
                deactivated = self.deactivate_by_url(product.original_url)
                if deactivated:
                    logger.info(f"⚡ [API] Оригинальное объявление деактивировано: {product.original_url}")
            except Exception as e:
                logger.warning(f"[API] Не удалось деактивировать оригинал через API: {e}")

        return new_url

    def deactivate_by_url(self, original_url: str) -> bool:
        """Деактивирует объявление по его URL через GraphQL API."""
        if not original_url:
            return False
        m = re.search(r"/(?:p/)?(\d+)(?:-[a-zA-Z0-9_-]+|/?$|\?)", str(original_url).strip())
        item_id = m.group(1) if m else None
        if not item_id:
            logger.warning(f"[API] Не удалось извлечь ID товара из URL для деактивации: {original_url}")
            return False
        return self.client.deactivate_products([int(item_id)])
