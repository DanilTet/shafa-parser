import re
import json
import time

from src.models import Product
from src.config import (
    BROWSER_FALLBACK_WAIT_TIMEOUT,
    HTTP_PAGE_TIMEOUT,
    SAVE_FOLDER,
    SELECTOR_FALLBACK_BRAND_CSS,
    SELECTOR_FALLBACK_CHARS_XPATH,
    SELECTOR_FALLBACK_CONDITION_CSS,
    SELECTOR_FALLBACK_DESC_CSS,
    SELECTOR_FALLBACK_GALLERY_CURRENT_CSS,
    SELECTOR_FALLBACK_GALLERY_NEXT_CSS,
    SELECTOR_FALLBACK_MAIN_PHOTO_CSS,
    SELECTOR_FALLBACK_PRICE_CSS,
    SELECTOR_FALLBACK_READ_MORE_XPATH,
)
from src.dictionaries import FALLBACK_DOM_IGNORED_BRAND_TEXTS
from src.scraper.image_downloader import ImageDownloader, create_retry_session
from src.utils.brand_utils import check_parsed_brand_consistency, clean_brand_name
from src.utils.logger import logger


class DonorItemUnavailableError(RuntimeError):
    """Исключение, когда карточка товара донора уже продана, снята с публикации или возвращает 404/410."""


UNAVAILABLE_PRODUCT_STATUSES = (
    "sold",
    "deleted",
    "deactivated",
    "inactive",
    "archived",
    "removed",
    "unavailable",
    "not_available",
    "blocked",
)

UNAVAILABLE_PAGE_TITLE_MARKERS = (
    "404",
    "сторінку не знайдено",
    "страница не найдена",
    "товар продано",
    "товар продан",
    "товар видалено",
    "товар удален",
    "оголошення неактивне",
    "объявление неактивно",
)


def _check_apollo_product_available(prod: dict, url: str):
    """Проверяет по данным ProductDetails из Apollo, что товар донора ещё активен и не продан/удален."""
    if not isinstance(prod, dict):
        return

    if prod.get("isSold") is True:
        raise DonorItemUnavailableError(f"Товар продан у донора (isSold=True): {url}")
    if prod.get("isDeleted") is True:
        raise DonorItemUnavailableError(f"Товар удален у донора (isDeleted=True): {url}")
    if prod.get("isArchived") is True:
        raise DonorItemUnavailableError(f"Товар в архиве у донора (isArchived=True): {url}")
    if prod.get("isActive") is False:
        raise DonorItemUnavailableError(f"Товар неактивен у донора (isActive=False): {url}")
    if prod.get("isAvailable") is False:
        raise DonorItemUnavailableError(f"Товар недоступен у донора (isAvailable=False): {url}")

    for field_name in ("status", "state"):
        raw_status = prod.get(field_name)
        if isinstance(raw_status, str):
            norm_status = raw_status.strip().lower()
            if norm_status in UNAVAILABLE_PRODUCT_STATUSES:
                raise DonorItemUnavailableError(
                    f"Товар недоступен у донора ({field_name}={raw_status}): {url}"
                )


def extract_apollo_state_from_html(html: str) -> dict:
    """
    Надёжно извлекает объект JSON window.__APOLLO_STATE__ из HTML-страницы
    через json.JSONDecoder().raw_decode() без обрыва на символах '};' внутри описания товара.
    """
    if not html:
        raise ValueError("Пустой HTML-код страницы")

    marker_match = re.search(r"window\.__APOLLO_STATE__\s*=\s*", html)
    if not marker_match:
        raise ValueError("Не найден __APOLLO_STATE__ в HTML-коде")

    brace_index = html.find("{", marker_match.end())
    if brace_index == -1:
        raise ValueError("Не найдено начало JSON-объекта __APOLLO_STATE__")

    decoder = json.JSONDecoder()
    try:
        apollo_data, _ = decoder.raw_decode(html, brace_index)
    except json.JSONDecodeError as err:
        raise ValueError(f"Ошибка декодирования JSON __APOLLO_STATE__: {err}") from err

    if not isinstance(apollo_data, dict):
        raise ValueError("__APOLLO_STATE__ не является JSON-объектом (dict)")

    return apollo_data


class ShafaParser:
    """Быстрый парсер карточек товаров Shafa.ua.

    1. Основной режим: прямой HTTP-запрос + разбор JSON-состояния Apollo State через raw_decode.
    2. Резервный режим (Fallback): сбор во вкладке открытого браузера:
       сначала чтение window.__APOLLO_STATE__ через execute_script, а при отсутствии — DOM-селекторы.
    """

    def __init__(self, image_downloader: ImageDownloader = None, session=None):
        if session is not None:
            self.session = session
            self._owns_session = False
        else:
            self.session = create_retry_session()
            self._owns_session = True

        if image_downloader is not None:
            self.image_downloader = image_downloader
            self._owns_downloader = False
        else:
            self.image_downloader = ImageDownloader(
                base_folder=SAVE_FOLDER,
                session=self.session,
            )
            self._owns_downloader = True

    def parse_item(self, url: str, fallback_driver=None) -> Product:
        logger.info(f"Сбор данных товара: {url}")
        try:
            return self._parse_via_http(url)
        except DonorItemUnavailableError:
            raise
        except Exception as err:
            logger.warning(f"Прямой парсинг через HTTP не удался ({err}).")
            if fallback_driver is not None:
                logger.info("Запуск резервного сбора через вкладку браузера...")
                return self._parse_via_browser(url, fallback_driver)
            raise

    def _parse_via_http(self, url: str) -> Product:
        resp = self.session.get(url, timeout=HTTP_PAGE_TIMEOUT)
        if resp.status_code in (404, 410):
            raise DonorItemUnavailableError(f"Товар недоступен у донора (HTTP-статус {resp.status_code}): {url}")
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP-статус {resp.status_code}")

        resp_url = str(getattr(resp, "url", "") or "").lower()
        if "/404" in resp_url:
            raise DonorItemUnavailableError(f"Товар недоступен у донора (редирект на 404): {url}")

        apollo = extract_apollo_state_from_html(resp.text)
        return self._build_product_from_apollo_state(apollo, url)

    def _build_product_from_apollo_state(self, apollo: dict, url: str) -> Product:
        """Разбирает словарь состояния Apollo и скачивает фотографии товара."""
        if not isinstance(apollo, dict):
            raise ValueError("Передано некорректное состояние Apollo")

        prod_key = None
        for key in apollo:
            if str(key).startswith("ProductDetails:"):
                prod_key = key
                break

        if not prod_key:
            raise ValueError("ProductDetails не найден в состоянии Apollo")

        prod = apollo[prod_key]
        if not isinstance(prod, dict):
            raise ValueError("Объект ProductDetails имеет неверный формат")

        _check_apollo_product_available(prod, url)

        raw_id = prod.get("id")
        item_id = None
        if raw_id is not None:
            item_id = str(raw_id)
        else:
            key_parts = str(prod_key).split(":", 1)
            if len(key_parts) == 2 and key_parts[1]:
                item_id = key_parts[1]

        title = prod.get("name") or prod.get("title") or ""
        description = prod.get("description") or ""
        raw_price = prod.get("price")
        if raw_price is not None:
            price = str(raw_price)
        else:
            price = ""

        # 1. Бренд + сверка с явно указанным брендом в заголовке/описании
        raw_brand = ""
        brand_field = prod.get("brand")
        if isinstance(brand_field, dict):
            brand_ref = brand_field.get("__ref")
            if brand_ref and isinstance(apollo.get(brand_ref), dict):
                raw_brand = apollo[brand_ref].get("name") or ""
            elif brand_field.get("name"):
                raw_brand = brand_field.get("name") or ""
        elif isinstance(brand_field, str):
            raw_brand = brand_field

        check_parsed_brand_consistency(
            title=title,
            description=description,
            card_brand=raw_brand,
            url=url,
        )
        brand = clean_brand_name(raw_brand)

        # 2. Состояние
        condition = ""
        cond_field = prod.get("condition")
        if isinstance(cond_field, dict):
            cond_ref = cond_field.get("__ref")
            if cond_ref and isinstance(apollo.get(cond_ref), dict):
                condition = apollo[cond_ref].get("name") or ""
            elif cond_field.get("name"):
                condition = cond_field.get("name") or ""

        # 3. Фотографии
        photo_urls = []
        raw_photos = prod.get("photos")
        if isinstance(raw_photos, list):
            for photo_entry in raw_photos:
                if not isinstance(photo_entry, dict):
                    continue
                p_obj = None
                p_ref = photo_entry.get("__ref")
                if p_ref and isinstance(apollo.get(p_ref), dict):
                    p_obj = apollo[p_ref]
                else:
                    p_obj = photo_entry

                img_url = (
                    p_obj.get("originalUrl")
                    or p_obj.get("url")
                    or p_obj.get("thumbnailUrl")
                )
                if img_url:
                    photo_urls.append(img_url)

        # 4. Характеристики
        characteristics = {}

        # Категория
        categories_list = []
        cat_field = prod.get("category")
        if isinstance(cat_field, dict):
            cat_obj = None
            cat_ref = cat_field.get("__ref")
            if cat_ref and isinstance(apollo.get(cat_ref), dict):
                cat_obj = apollo[cat_ref]
            else:
                cat_obj = cat_field

            if cat_obj.get("name"):
                categories_list.append(cat_obj["name"])

            raw_breadcrumbs = cat_obj.get("breadcrumbs")
            if isinstance(raw_breadcrumbs, list):
                for crumb in raw_breadcrumbs:
                    if not isinstance(crumb, dict):
                        continue
                    crumb_obj = None
                    b_ref = crumb.get("__ref")
                    if b_ref and isinstance(apollo.get(b_ref), dict):
                        crumb_obj = apollo[b_ref]
                    else:
                        crumb_obj = crumb

                    b_name = crumb_obj.get("name")
                    if b_name and b_name not in categories_list:
                        categories_list.append(b_name)

        if not categories_list:
            catalog_field = prod.get("catalog")
            if isinstance(catalog_field, dict):
                catalog_obj = None
                catalog_ref = catalog_field.get("__ref")
                if catalog_ref and isinstance(apollo.get(catalog_ref), dict):
                    catalog_obj = apollo[catalog_ref]
                else:
                    catalog_obj = catalog_field

                cat_id = catalog_obj.get("id")
                if cat_id:
                    for root_prefix in (f"RootCatalog:{cat_id}", f"CatalogType:{cat_id}"):
                        root_obj = apollo.get(root_prefix)
                        if isinstance(root_obj, dict) and root_obj.get("name"):
                            categories_list.append(root_obj["name"])
                            break

        if categories_list:
            characteristics["категорії:"] = categories_list

        # Размеры
        sizes = []
        raw_sizes = prod.get("sizes")
        if isinstance(raw_sizes, list):
            for size_entry in raw_sizes:
                if not isinstance(size_entry, dict):
                    continue
                size_obj = None
                s_ref = size_entry.get("__ref")
                if s_ref and isinstance(apollo.get(s_ref), dict):
                    size_obj = apollo[s_ref]
                else:
                    size_obj = size_entry

                s_name = size_obj.get("name")
                if s_name:
                    sizes.append(s_name)
        if sizes:
            characteristics["розмір:"] = sizes

        # Цвета
        colors = []
        raw_colors = prod.get("colors")
        if isinstance(raw_colors, list):
            for color_entry in raw_colors:
                if not isinstance(color_entry, dict):
                    continue
                color_obj = None
                c_ref = color_entry.get("__ref")
                if c_ref and isinstance(apollo.get(c_ref), dict):
                    color_obj = apollo[c_ref]
                else:
                    color_obj = color_entry

                c_name = color_obj.get("name")
                if c_name:
                    colors.append(c_name)
        if colors:
            characteristics["колір:"] = colors

        # Дополнительные свойства (материал, фасон, крой, сезон и т.д.)
        raw_chars = prod.get("characteristics")
        if isinstance(raw_chars, list):
            for char in raw_chars:
                if not isinstance(char, dict):
                    continue
                c_title = (char.get("title") or "").strip().lower().replace(" ", "_")
                c_vals = []
                raw_choices = char.get("choices")
                if isinstance(raw_choices, list):
                    for choice in raw_choices:
                        if not isinstance(choice, dict):
                            continue
                        choice_obj = None
                        ch_ref = choice.get("__ref")
                        if ch_ref and isinstance(apollo.get(ch_ref), dict):
                            choice_obj = apollo[ch_ref]
                        else:
                            choice_obj = choice

                        val_name = choice_obj.get("title") or choice_obj.get("name")
                        if val_name:
                            c_vals.append(val_name)
                if c_title and c_vals:
                    characteristics[c_title] = c_vals

        # Скачивание фотографий в отдельную подпапку товара с проверкой Pillow
        downloaded_images = self.image_downloader.download_product_images(
            photo_urls,
            item_url=url,
            item_id=item_id,
        )

        logger.info(f"Товар '{title}' успешно собран (фото: {len(downloaded_images)}).")
        return Product(
            title=title,
            price=price,
            description=description,
            condition=condition,
            brand=brand,
            original_url=url,
            characteristics=characteristics,
            downloaded_images=downloaded_images,
        )

    def _parse_via_browser(self, url: str, driver) -> Product:
        """
        Резервный метод сбора во временной вкладке уже открытого браузера:
        1) Сначала пробует прочитать window.__APOLLO_STATE__ через execute_script.
        2) Если состояние недоступно или не содержит ProductDetails — использует DOM-селекторы из конфига.
        """
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait

        current_tab = driver.current_window_handle
        driver.execute_script("window.open(arguments[0], '_blank');", url)
        driver.switch_to.window(driver.window_handles[-1])
        wait = WebDriverWait(driver, BROWSER_FALLBACK_WAIT_TIMEOUT)

        try:
            try:
                wait.until(EC.presence_of_element_located((By.TAG_NAME, "h1")))
            except Exception:
                pass

            # Попытка 1: забрать структурированный window.__APOLLO_STATE__ напрямую из JS
            try:
                js_apollo = driver.execute_script("return window.__APOLLO_STATE__ || null;")
                if isinstance(js_apollo, str) and js_apollo.strip():
                    js_apollo = json.loads(js_apollo)
                if isinstance(js_apollo, dict) and len(js_apollo) > 0:
                    logger.info("Браузерный fallback: получен window.__APOLLO_STATE__ через execute_script.")
                    return self._build_product_from_apollo_state(js_apollo, url)
            except DonorItemUnavailableError:
                raise
            except Exception as apollo_err:
                logger.warning(
                    f"Браузерный fallback через __APOLLO_STATE__ не сработал ({apollo_err}). "
                    f"Переход к резервным DOM-селекторам..."
                )

            # Попытка 2: запасной сбор через DOM-селекторы из конфига
            return self._parse_via_browser_dom_selectors(url, driver, wait)
        finally:
            try:
                driver.close()
            except Exception:
                pass
            try:
                driver.switch_to.window(current_tab)
            except Exception:
                pass

    def _parse_via_browser_dom_selectors(self, url: str, driver, wait) -> Product:
        """Запасной разбор карточки товара по DOM-селекторам."""
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support import expected_conditions as EC

        title_el = wait.until(EC.presence_of_element_located((By.TAG_NAME, "h1")))
        title = title_el.text.strip()

        current_url = ""
        try:
            raw_current_url = getattr(driver, "current_url", "")
            if isinstance(raw_current_url, str):
                current_url = raw_current_url.strip().lower()
        except Exception:
            current_url = ""

        if "/404" in current_url:
            raise DonorItemUnavailableError(f"Страница товара не найдена (404): {url}")

        low_title = title.lower()
        for marker in UNAVAILABLE_PAGE_TITLE_MARKERS:
            if marker in low_title:
                raise DonorItemUnavailableError(f"Товар недоступен у донора ('{title}'): {url}")

        try:
            read_more = driver.find_element(By.XPATH, SELECTOR_FALLBACK_READ_MORE_XPATH)
            driver.execute_script("arguments[0].click();", read_more)
            time.sleep(0.3)
        except Exception:
            pass

        description = ""
        try:
            desc_el = driver.find_element(By.CSS_SELECTOR, SELECTOR_FALLBACK_DESC_CSS)
            description = desc_el.text.strip()
        except Exception:
            description = ""

        price = ""
        try:
            price_el = driver.find_element(By.CSS_SELECTOR, SELECTOR_FALLBACK_PRICE_CSS)
            price_parts = price_el.text.strip().split()
            if price_parts:
                price = price_parts[0]
        except Exception:
            price = ""

        condition = ""
        try:
            cond_el = driver.find_element(By.CSS_SELECTOR, SELECTOR_FALLBACK_CONDITION_CSS)
            condition = cond_el.text.strip()
        except Exception:
            condition = ""

        raw_brand = self._extract_fallback_dom_brand(driver)
        check_parsed_brand_consistency(
            title=title,
            description=description,
            card_brand=raw_brand,
            url=url,
        )
        brand = clean_brand_name(raw_brand)

        characteristics = {}
        try:
            blocks = driver.find_elements(By.XPATH, SELECTOR_FALLBACK_CHARS_XPATH)
            for block in blocks:
                key_text = block.find_element(By.TAG_NAME, "p").text.strip().lower().replace(" ", "_")
                values = []
                li_elements = block.find_elements(By.TAG_NAME, "li")
                for li_el in li_elements:
                    li_text = li_el.text.strip()
                    if li_text:
                        values.append(li_text)
                if key_text and values:
                    characteristics[key_text] = values
        except Exception:
            pass

        gallery_urls = []
        try:
            main_photo = wait.until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, SELECTOR_FALLBACK_MAIN_PHOTO_CSS))
            )
            main_photo.click()
            time.sleep(0.5)

            seen_urls = set()
            while True:
                try:
                    cur_photo = wait.until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, SELECTOR_FALLBACK_GALLERY_CURRENT_CSS))
                    )
                    src = cur_photo.get_attribute("src")
                    if src and src not in seen_urls:
                        seen_urls.add(src)
                        gallery_urls.append(src)
                    else:
                        break
                    next_btn = driver.find_element(By.CSS_SELECTOR, SELECTOR_FALLBACK_GALLERY_NEXT_CSS)
                    next_btn.click()
                    time.sleep(0.3)
                except Exception:
                    break
        except Exception:
            pass

        downloaded_images = self.image_downloader.download_product_images(
            gallery_urls,
            item_url=url,
        )

        return Product(
            title=title,
            price=price,
            description=description,
            condition=condition,
            brand=brand,
            original_url=url,
            characteristics=characteristics,
            downloaded_images=downloaded_images,
        )

    def _extract_fallback_dom_brand(self, driver) -> str:
        """
        Безопасно извлекает бренд карточки в резервном DOM-режиме,
        исключая ссылки на каталог брендов в шапке (<header>), навигации (<nav>) и подвале (<footer>).
        """
        from selenium.webdriver.common.by import By

        scoped_xpath = (
            "//a[contains(@href, '/brands/') "
            "and not(ancestor::header) "
            "and not(ancestor::nav) "
            "and not(ancestor::footer)]"
        )
        try:
            candidates = driver.find_elements(By.XPATH, scoped_xpath)
            if isinstance(candidates, (list, tuple)):
                for el in candidates:
                    try:
                        if not el.is_displayed():
                            continue
                        candidate_text = el.text.strip()
                        if not candidate_text:
                            continue
                        if candidate_text.lower() in FALLBACK_DOM_IGNORED_BRAND_TEXTS:
                            continue
                        return candidate_text
                    except Exception:
                        continue
                return ""
        except Exception:
            pass

        try:
            brand_el = driver.find_element(By.CSS_SELECTOR, SELECTOR_FALLBACK_BRAND_CSS)
            fallback_text = brand_el.text.strip()
            if fallback_text and fallback_text.lower() not in FALLBACK_DOM_IGNORED_BRAND_TEXTS:
                return fallback_text
        except Exception:
            pass

        return ""

    def close(self):
        """Закрытие ресурсов парсера."""
        if self._owns_downloader and self.image_downloader is not None:
            self.image_downloader.close()
        if self._owns_session and self.session is not None:
            try:
                self.session.close()
            except Exception:
                pass
