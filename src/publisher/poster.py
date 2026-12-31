import time
import re
import requests
from selenium.common.exceptions import StaleElementReferenceException, TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.common.keys import Keys

import src.config as app_config
from src.models import Product
from src.config import (
    CONFIRM_FINAL_URL_TIMEOUT,
    CONFIRM_NO_ADS_TIMEOUT,
    CONFIRM_PRODUCT_PAGE_TIMEOUT,
    CONFIRM_TRANSITION_TIMEOUT,
    ENABLE_KEYWORDS,
    HTTP_HEADERS,
    PAUSE_BETWEEN_PHOTOS,
    PHOTO_UPLOAD_TIMEOUT,
    SELECTOR_BRAND_INPUT_XPATH,
    SELECTOR_CATEGORY_LIST_XPATH,
    SELECTOR_CATEGORY_MODAL_BUTTONS_XPATH,
    SELECTOR_CATEGORY_MODAL_XPATH,
    SELECTOR_CATEGORY_RECOMMENDED_XPATH,
    SELECTOR_CHAR_LABELS_XPATH,
    SELECTOR_CONFIRM_PUBLISH_FALLBACK_XPATH,
    SELECTOR_CONFIRM_PUBLISH_XPATH,
    SELECTOR_DEACTIVATE_BTN_XPATH,
    SELECTOR_DROPDOWN_MENU_CSS,
    SELECTOR_KEYWORDS_INPUT_XPATH,
    SELECTOR_NO_ADS_XPATH,
    SELECTOR_PRICE_INPUT_XPATH,
    SELECTOR_PRODUCT_PAGE_XPATH,
    SELECTOR_TITLE_INPUT_XPATH,
    SELECTOR_UPLOAD_INPUT_CSS,
    SELENIUM_WAIT_TIMEOUT,
    SHAFA_NEW_ITEM_URL,
    SHAFA_PRODUCT_SHORT_URL_TEMPLATE,
)
from src.dictionaries import (
    CONDITION_SYNONYMS,
    SIZE_GRID_TABS,
    SIZE_TABS_ALPHA,
    SIZE_TABS_KIDS_HEIGHT,
    SIZE_TABS_RANGE,
)
from src.browser.manager import BrowserManager, check_chrome_profile_lock
from src.browser.dom_helpers import (
    close_escape_popup,
    close_modal_by_xpath,
    escape_xpath_literal,
    extract_combobox_dropdown_options,
    safe_react_input,
    select_react_combobox_option,
)
from src.utils.brand_utils import (
    build_brand_search_queries,
    clean_brand_name,
    find_best_brand_option,
    get_fallback_other_brands,
    is_placeholder_brand,
)
from src.utils.logger import logger
from src.publisher.category_matcher import (
    detect_gender_profile,
    get_category_synonyms,
    is_valid_category_candidate,
    score_category_candidate,
)


SHAFA_MY_CLOTHES_URL = "https://shafa.ua/uk/my/clothes"

_ALREADY_INACTIVE_MARKERS = (
    "сторінку не знайдено",
    "страница не найдена",
    "товар видалено",
    "товар удален",
    "товар неактивний",
    "товар неактивен",
    "знято з продажу",
    "снято с продажи",
    "оголошення неактивне",
    "объявление неактивно",
    "товар продано",
    "товар продан",
    "деактивовано",
    "деактивировано",
    "відхилено",
    "отклонено",
    "товар відхилено",
    "товар отклонен",
    "оголошення відхилено",
    "объявление отклонено",
    "404",
)

_REJECTED_STATUS_MARKERS = (
    "відхилено",
    "отклонено",
)

_MODERATION_STATUS_MARKERS = (
    "на модерації",
    "на проверке",
)


def check_published_item_status(url: str, cookies=None, timeout: float = 8.0) -> str:
    """
    Проверяет статус только что опубликованной карточки Shafa по её HTML.
    Возвращает:
    - "rejected", если на странице найдено Відхилено / Отклонено;
    - "moderation", если найдено На модерації / На проверке;
    - "active" во всех остальных случаях (или при сетевой ошибке).
    """
    if not url:
        return "active"
    target_url = str(url).strip()
    if not target_url:
        return "active"

    try:
        resp = requests.get(
            target_url,
            headers=HTTP_HEADERS,
            cookies=cookies,
            timeout=timeout,
            allow_redirects=True,
        )
        raw_html = getattr(resp, "text", "")
        if not isinstance(raw_html, str) or not raw_html:
            return "active"
        html_low = raw_html.lower()
    except Exception as err:
        logger.debug(f"check_published_item_status: ошибка проверки {target_url}: {err}")
        return "active"

    for marker in _REJECTED_STATUS_MARKERS:
        if marker in html_low:
            return "rejected"

    for marker in _MODERATION_STATUS_MARKERS:
        if marker in html_low:
            return "moderation"

    return "active"

_ACTIVATE_BUTTON_XPATH = (
    "//button[contains(., 'Активувати') or contains(., 'Активировать') "
    "or contains(., 'Опублікувати знову') or contains(., 'Опубликовать снова')]"
)

_DEACTIVATE_BUTTON_XPATHS = (
    SELECTOR_DEACTIVATE_BTN_XPATH,
    "//button[contains(., 'Деактивувати') or contains(., 'Деактивировать') "
    "or contains(., 'Зняти з продажу') or contains(., 'Снять с продажи') "
    "or contains(., 'Видалити') or contains(., 'Удалить')]",
    "//a[contains(., 'Деактивувати') or contains(., 'Деактивировать') "
    "or contains(., 'Зняти з продажу') or contains(., 'Снять с продажи')]",
)

_CONFIRM_MODAL_BUTTON_XPATH = (
    "//*[@role='dialog' or contains(@class, 'modal') or contains(@class, 'popup')]"
    "//button[contains(., 'Так') or contains(., 'Да') "
    "or contains(., 'Підтвердити') or contains(., 'Подтвердить') "
    "or contains(., 'Деактивувати') or contains(., 'Деактивировать') "
    "or contains(., 'Видалити') or contains(., 'Удалить') "
    "or contains(., 'Зняти') or contains(., 'Снять')]"
)


def _is_my_item_already_inactive(driver) -> bool:
    """Проверяет, является ли открытое объявление уже снятым, проданным или удалённым (404)."""
    if driver is None:
        return False

    try:
        raw_title = driver.title
        if isinstance(raw_title, str) and raw_title.strip():
            low_title = raw_title.strip().lower()
            for marker in _ALREADY_INACTIVE_MARKERS:
                if marker in low_title:
                    return True
    except Exception:
        pass

    try:
        activate_btns = driver.find_elements(By.XPATH, _ACTIVATE_BUTTON_XPATH)
        if isinstance(activate_btns, (list, tuple)):
            for btn in activate_btns:
                try:
                    if btn.is_displayed():
                        return True
                except Exception:
                    continue
    except Exception:
        pass

    try:
        body_nodes = driver.find_elements(By.TAG_NAME, "body")
        if isinstance(body_nodes, (list, tuple)) and len(body_nodes) > 0:
            body_text = str(body_nodes[0].text or "").lower()
            for marker in _ALREADY_INACTIVE_MARKERS:
                if marker == "404":
                    continue
                if marker in body_text:
                    return True
    except Exception:
        pass

    return False


def _find_visible_deactivate_button(search_root):
    """Ищет видимую кнопку снятия/деактивации/удаления объявления в указанном корне DOM."""
    for xpath in _DEACTIVATE_BUTTON_XPATHS:
        try:
            candidates = search_root.find_elements(By.XPATH, xpath)
            if isinstance(candidates, (list, tuple)):
                for btn in candidates:
                    try:
                        if btn.is_displayed():
                            return btn
                    except Exception:
                        continue
        except Exception:
            continue
    return None


def _click_deactivate_confirmation(driver, timeout: float = 3.0) -> bool:
    """Если после нажатия «Деактивувати» открылась модалка подтверждения — нажимает кнопку подтверждения."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            confirm_btns = driver.find_elements(By.XPATH, _CONFIRM_MODAL_BUTTON_XPATH)
            if isinstance(confirm_btns, (list, tuple)):
                for btn in confirm_btns:
                    try:
                        if btn.is_displayed():
                            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn)
                            time.sleep(0.2)
                            driver.execute_script("arguments[0].click();", btn)
                            return True
                    except Exception:
                        continue
        except Exception:
            pass
        time.sleep(0.3)
    return False


def _wait_for_deactivation_confirmed(driver, initial_url: str, timeout: float = 6.0) -> bool:
    """Аккуратно ожидает подтверждения снятия/удаления объявления на Shafa.ua."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _is_my_item_already_inactive(driver):
            return True

        try:
            cur_url = str(driver.current_url or "").strip().lower()
            if cur_url and "/my/clothes" in cur_url and "/my/clothes" not in str(initial_url or "").lower():
                return True
        except Exception:
            pass

        still_btn = _find_visible_deactivate_button(driver)
        if still_btn is None:
            return True

        time.sleep(0.4)

    return False


def deactivate_my_item(driver, my_item_id: str = None, my_item_url: str = None) -> bool:
    """
    Открывает своё объявление (или кабинет /uk/my/clothes) и снимает/удаляет товар
    с аккуратным ожиданием подтверждения и обработкой случая, если товар уже снят/удалён.
    Возвращает True при успешном снятии (или если товар уже снят/удалён), иначе False.
    """
    if driver is None:
        logger.warning("deactivate_my_item: driver отсутствует, снятие невозможно.")
        return False

    item_id_str = ""
    if my_item_id is not None:
        item_id_str = str(my_item_id).strip()

    target_url = ""
    if my_item_url is not None:
        target_url = str(my_item_url).strip()

    if not target_url and item_id_str:
        target_url = SHAFA_PRODUCT_SHORT_URL_TEMPLATE.format(item_id=item_id_str)

    if not target_url and not item_id_str:
        logger.warning("deactivate_my_item: не указаны ни my_item_id, ни my_item_url.")
        return False

    original_handle = None
    opened_new_tab = False
    try:
        handles_before = driver.window_handles
        if isinstance(handles_before, (list, tuple)) and len(handles_before) > 0:
            original_handle = driver.current_window_handle
            driver.execute_script("window.open('about:blank', '_blank');")
            handles_after = driver.window_handles
            if isinstance(handles_after, (list, tuple)) and len(handles_after) > len(handles_before):
                driver.switch_to.window(handles_after[-1])
                opened_new_tab = True
    except Exception:
        opened_new_tab = False

    try:
        # 1. Пробуем открыть карточку своего объявления напрямую
        if target_url:
            logger.info(f"Переход на своё объявление для снятия: {target_url}")
            driver.get(target_url)
            time.sleep(2.0)

            cur_url_low = str(getattr(driver, "current_url", "") or "").lower()
            if "/login" in cur_url_low or "/signup" in cur_url_low:
                logger.error("deactivate_my_item: потеряна авторизация (редирект на страницу входа).")
                return False

            if _is_my_item_already_inactive(driver):
                logger.info(f"ℹ️ Объявление #{item_id_str or target_url} уже снято или удалено.")
                return True

            deactivate_btn = _find_visible_deactivate_button(driver)
            if deactivate_btn is not None:
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", deactivate_btn)
                time.sleep(0.3)
                driver.execute_script("arguments[0].click();", deactivate_btn)
                _click_deactivate_confirmation(driver, timeout=3.0)
                confirmed = _wait_for_deactivation_confirmed(driver, target_url, timeout=6.0)
                if confirmed:
                    logger.info(f"✅ Своё объявление #{item_id_str or target_url} успешно снято с продажи.")
                else:
                    logger.info(f"✅ Команда снятия для #{item_id_str or target_url} отправлена.")
                return True

        # 2. Резервный путь через личный кабинет /uk/my/clothes
        logger.info(f"Поиск объявления #{item_id_str} в личном кабинете {SHAFA_MY_CLOTHES_URL}...")
        driver.get(SHAFA_MY_CLOTHES_URL)
        time.sleep(2.5)

        cabinet_url_low = str(getattr(driver, "current_url", "") or "").lower()
        if "/login" in cabinet_url_low or "/signup" in cabinet_url_low:
            logger.error("deactivate_my_item: требуется авторизация для доступа к /uk/my/clothes.")
            return False

        card_link = None
        if item_id_str:
            link_xpath = (
                f"//a[contains(@href, '/{item_id_str}-') or contains(@href, '/p/{item_id_str}')]"
            )
            found_links = driver.find_elements(By.XPATH, link_xpath)
            if isinstance(found_links, (list, tuple)) and len(found_links) > 0:
                card_link = found_links[0]

        if card_link is None:
            logger.info(
                f"ℹ️ Объявление #{item_id_str or target_url} не найдено среди активных в /uk/my/clothes "
                "(вероятно, уже снято или удалено)."
            )
            return True

        card_btn = None
        for ancestor_level in (2, 3, 4, 5):
            try:
                container = card_link.find_element(By.XPATH, f"./ancestor::div[{ancestor_level}]")
                card_btn = _find_visible_deactivate_button(container)
                if card_btn is not None:
                    break
            except Exception:
                continue

        if card_btn is not None:
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", card_btn)
            time.sleep(0.3)
            driver.execute_script("arguments[0].click();", card_btn)
            _click_deactivate_confirmation(driver, timeout=3.0)
            _wait_for_deactivation_confirmed(driver, SHAFA_MY_CLOTHES_URL, timeout=6.0)
            logger.info(f"✅ Объявление #{item_id_str} снято через личный кабинет /uk/my/clothes.")
            return True

        logger.warning(f"⚠️ Не найдена кнопка снятия для объявления #{item_id_str} ни на карточке, ни в кабинете.")
        return False

    except Exception as err:
        logger.error(f"❌ Ошибка при снятии своего объявления ({my_item_id or my_item_url}): {err}")
        return False
    finally:
        if opened_new_tab:
            try:
                driver.close()
            except Exception:
                pass
            if original_handle is not None:
                try:
                    driver.switch_to.window(original_handle)
                except Exception:
                    pass


def is_valid_published_product_url(url: str | None) -> bool:
    """Проверяет, что URL является финальной страницей созданного товара на Shafa."""
    if not url:
        return False
    url_text = str(url).strip()
    url_lower = url_text.lower()
    if "shafa.ua" not in url_lower:
        return False
    if "/new" in url_lower or "/thanks" in url_lower or "/p/" in url_lower:
        return False
    match = re.search(r"/(\d+)-[a-zA-Z0-9_-]+", url_text)
    if match is None:
        return False
    return True


_KEYWORD_JUNK_PUNCT_RE = re.compile(r'[,;:#·•|/\\"()\[\]{}«»<>]+')
_KEYWORD_MULTI_SPACE_RE = re.compile(r"\s+")
_KEYWORD_EDGE_STRIP_CHARS = " .-–—"


def sanitize_keyword_tag(raw_tag) -> str:
    """
    Очищает один тег (user_tags) от запятых и мусорной пунктуации перед вводом на Shafa.ua.
    Возвращает пустую строку, если после очистки тег пустой или не содержит букв/цифр.
    """
    if raw_tag is None:
        return ""

    text = str(raw_tag)
    text = _KEYWORD_JUNK_PUNCT_RE.sub(" ", text)
    text = _KEYWORD_MULTI_SPACE_RE.sub(" ", text).strip()
    text = text.strip(_KEYWORD_EDGE_STRIP_CHARS)
    text = _KEYWORD_MULTI_SPACE_RE.sub(" ", text).strip()

    if not text:
        return ""

    has_alnum = False
    for ch in text:
        if ch.isalnum():
            has_alnum = True
            break

    if not has_alnum:
        return ""

    return text


def prepare_keyword_tags(raw_tags) -> list:
    """
    Санитизирует список тегов и удаляет дубликаты без учёта регистра.
    """
    if not raw_tags:
        return []

    cleaned_tags = []
    seen_lower = set()

    for raw_tag in raw_tags:
        cleaned = sanitize_keyword_tag(raw_tag)
        if not cleaned:
            continue

        cleaned_lower = cleaned.lower()
        if cleaned_lower in seen_lower:
            continue

        seen_lower.add(cleaned_lower)
        cleaned_tags.append(cleaned)

    return cleaned_tags


class ShafaPoster:
    def __init__(
        self,
        use_secondary_monitor: bool = True,
        hidden_mode: bool = False,
        browser_manager: BrowserManager = None,
        headless: bool = False,
        publisher_mode: str | None = None,
        api_poster=None,
    ):
        self.headless = bool(headless)
        self.hidden_mode = hidden_mode
        self.use_secondary_monitor = use_secondary_monitor
        self._owns_browser = False
        self.publisher_mode = (
            publisher_mode
            if publisher_mode is not None
            else getattr(app_config, "PUBLISHER_MODE", "api")
        ).strip().lower()
        self._api_poster = api_poster
        self._api_cookies_synced = False

        if browser_manager is not None:
            self.browser = browser_manager
            if self.browser.driver is None and self.publisher_mode != "api":
                self.browser.start()
        else:
            logger.info("Запуск браузера для публикации...")
            self.browser = BrowserManager(
                use_secondary_monitor=use_secondary_monitor,
                hidden_mode=hidden_mode,
                headless=headless,
                auto_start=(self.publisher_mode != "api"),
            )
            self._owns_browser = True

        self.driver = self.browser.driver
        if self.browser.wait is not None:
            self.wait = self.browser.wait
        elif self.driver is not None:
            self.wait = WebDriverWait(self.driver, SELENIUM_WAIT_TIMEOUT)
        else:
            self.wait = None
        self._initial_tab_consumed = self.browser._initial_tab_consumed

    def _ensure_browser_started(self):
        """Лениво запускает Chrome, если он ещё не был запущен (для Selenium-режима или fallback)."""
        browser = getattr(self, "browser", None)
        was_stopped = browser is not None and getattr(browser, "driver", None) is None
        if was_stopped:
            browser.start()
        if browser is not None:
            self.driver = browser.driver
            if browser.wait is not None:
                self.wait = browser.wait
            elif self.driver is not None:
                self.wait = WebDriverWait(self.driver, SELENIUM_WAIT_TIMEOUT)
            if was_stopped and self.driver is not None:
                try:
                    self.driver.get(SHAFA_NEW_ITEM_URL)
                    time.sleep(2.0)
                except Exception:
                    pass

    def is_api_authorized(self) -> bool:
        """Проверяет авторизацию напрямую через GraphQL API по сохранённым cookies без запуска Chrome."""
        if getattr(self, "publisher_mode", "selenium") != "api":
            return False
        try:
            api_poster = self._get_api_poster()
            if self.driver is not None and not self._api_cookies_synced:
                self._sync_api_cookies_if_needed(force=False)
            else:
                api_poster.client.load_cookies_from_file()
            viewer = api_poster.client.check_auth()
            if viewer is not None:
                account = viewer.get("username") or viewer.get("id")
                logger.info(f"[API] Авторизация OK ({account})")
                return True
        except Exception as e:
            logger.debug(f"[API] Проверка авторизации по cookies не прошла: {e}")
        return False

    def reveal_window(self, use_secondary_monitor: bool = True):
        """Мгновенно перемещает и разворачивает скрытый браузер на целевой монитор."""
        browser = getattr(self, "browser", None)
        if browser is not None:
            browser.reveal_window(use_secondary_monitor=use_secondary_monitor)

    def is_authorized(self) -> bool:
        """Проверяет, авторизован ли пользователь на Shafa.ua."""
        browser = getattr(self, "browser", None)
        if browser is not None:
            return browser.is_authorized()
        return False

    def _get_api_poster(self):
        if self._api_poster is None:
            from src.publisher.api_poster import ShafaApiPoster
            self._api_poster = ShafaApiPoster()
        return self._api_poster

    def _sync_api_cookies_if_needed(self, force: bool = False):
        api_poster = self._get_api_poster()
        if self.driver is not None and (force or not self._api_cookies_synced):
            try:
                count = api_poster.sync_cookies_from_driver(self.driver, save_to_file=True)
                if count > 0:
                    self._api_cookies_synced = True
            except Exception as e:
                logger.warning(f"[API] Не удалось синхронизировать cookies из Chrome: {e}")

    def _publish_via_api(self, product: Product, image_paths: list, deactivate_original: bool = False):
        from src.api.shafa_graphql import ShafaAuthError, ShafaRateLimitError

        api_poster = self._get_api_poster()
        self._sync_api_cookies_if_needed(force=False)

        try:
            return api_poster.publish(
                product=product,
                image_paths=image_paths,
                deactivate_original=deactivate_original,
                auto_publish=True,
            )
        except ShafaAuthError:
            # Пробуем один раз обновить cookies из активного браузера
            if self.driver is not None:
                logger.info("[API] Получена ошибка авторизации — обновляю cookies из Chrome и повторяю...")
                self._sync_api_cookies_if_needed(force=True)
                return api_poster.publish(
                    product=product,
                    image_paths=image_paths,
                    deactivate_original=deactivate_original,
                    auto_publish=True,
                )
            raise
        except ShafaRateLimitError:
            raise

    def publish(self, product: Product, image_paths: list, deactivate_original: bool = False, auto_publish: bool = False):
        if auto_publish and getattr(self, "publisher_mode", "selenium") == "api":
            from src.api.shafa_graphql import ShafaAuthError, ShafaRateLimitError

            try:
                api_url = self._publish_via_api(
                    product=product,
                    image_paths=image_paths,
                    deactivate_original=deactivate_original,
                )
                if api_url:
                    return api_url
            except (ShafaAuthError, ShafaRateLimitError):
                raise
            except Exception as api_err:
                fallback_enabled = getattr(app_config, "API_FALLBACK_TO_SELENIUM", True)
                if not fallback_enabled:
                    raise
                logger.warning(
                    f"⚠️ [API] Не удалось опубликовать через GraphQL API ({api_err}). "
                    "Переключаюсь на Selenium fallback..."
                )

        self._ensure_browser_started()
        browser = getattr(self, "browser", None)
        if browser is not None:
            browser._initial_tab_consumed = getattr(self, "_initial_tab_consumed", False)
            browser.prepare_work_tab(SHAFA_NEW_ITEM_URL)
            self._initial_tab_consumed = browser._initial_tab_consumed
        else:
            if not self._initial_tab_consumed:
                logger.info("Использование текущей вкладки для создания объявления...")
                if "/new" not in self.driver.current_url.lower():
                    self.driver.get(SHAFA_NEW_ITEM_URL)
                self._initial_tab_consumed = True
            else:
                logger.info("Открытие новой вкладки для создания следующего объявления...")
                self.driver.execute_script(f"window.open('{SHAFA_NEW_ITEM_URL}', '_blank');")
                self.driver.switch_to.window(self.driver.window_handles[-1])

        self._upload_photos(image_paths)
        
        # 1. Базовый текст (БЕЗ ЦЕНЫ)
        self._fill_basic_text_fields(product)
        
        # 2. Основные выпадающие списки
        self._fill_category(product)
        self._fill_condition(product)
        self._fill_brand(product)
        
        # 3. Размеры и цвета
        self._fill_size(product)
        self._fill_color(product)
        
        # 4. Доп. характеристики
        self._fill_additional_characteristics(product)
        
        # 5. КЛЮЧЕВЫЕ СЛОВА
        if ENABLE_KEYWORDS:
            self._fill_keywords(product)
        
        # 6. ЦЕНА ВВОДИТСЯ В САМОМ КОНЦЕ
        self._fill_price(product)
        
        logger.info("=== ВСЕ ДОСТУПНЫЕ ПОЛЯ ЗАПОЛНЕНЫ ===")

        # 7. Подтверждение публикации нового товара
        new_url = None
        if auto_publish:
            new_url = self.confirm_publish()
            if new_url:
                # 8. Деактивация старого объявления СТРОГО ПОСЛЕ успешной публикации нового
                if deactivate_original:
                    logger.info("Запуск процесса деактивации старого товара после подтвержденной публикации...")
                    self.deactivate_original(product.original_url)
            else:
                if deactivate_original:
                    logger.warning(
                        "⚠️ Публикация нового товара не подтверждена (URL не получен). "
                        "Деактивация оригинала отменена."
                    )

            # Закрываем отработанные вкладки в режиме автопубликации, чтобы они не копились в памяти
            if browser is not None:
                browser.cleanup_extra_tabs(keep_current=True)
        else:
            logger.info("Автопубликация отключена. Товар готов к ручной проверке.")
            if deactivate_original:
                logger.warning(
                    "⚠️ Деактивация оригинала пропущена, так как автопубликация отключена "
                    "и новый товар еще не опубликован."
                )

        return new_url

    def _safe_input(self, element, text):
        """Универсальный и надежный ввод текста напрямую в React-компонент без использования буфера обмена ОС."""
        safe_react_input(self.driver, element, text)

    def _close_popup(self):
        """Жесткое закрытие ИИ-всплывашки Шафы."""
        close_escape_popup(self.driver)

    def _wait_for_photos_uploaded(self, expected_count: int, timeout: int = PHOTO_UPLOAD_TIMEOUT):
        """Динамически ожидает полной загрузки и рендера всех фото сервером Шафы."""
        logger.info(f"Ожидание полной обработки всех {expected_count} фото сервером Шафы...")
        start_time = time.time()
        
        js_check = """
        const spinners = document.querySelectorAll(
            "[class*='spinner'], [class*='loading'], [class*='loader'], [class*='progress'], [role='progressbar']"
        );
        const visibleSpinners = Array.from(spinners).filter(s => s.offsetParent !== null);
        
        return {
            has_spinners: visibleSpinners.length > 0
        };
        """
        
        time.sleep(3)
        while time.time() - start_time < timeout:
            try:
                res = self.driver.execute_script(js_check)
                has_spinners = res.get("has_spinners", False) if isinstance(res, dict) else False
                
                if not has_spinners and (time.time() - start_time >= 4):
                    logger.info("✅ Все фотографии успешно загружены и обработаны сервером!")
                    time.sleep(1.5)
                    return True
            except Exception:
                pass
            time.sleep(1)
            
        logger.warning("Таймаут ожидания рендера фото. Продолжаем заполнение...")
        return False

    def _upload_photos(self, image_paths: list):
        if not image_paths:
            return
            
        logger.info(f"Загрузка {len(image_paths)} фотографий...")
        try:
            upload_input = self.wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, SELECTOR_UPLOAD_INPUT_CSS)))
            
            for i, path in enumerate(image_paths, 1):
                upload_input.send_keys(path)
                logger.info(f"Фото {i}/{len(image_paths)} отправлено.")
                time.sleep(PAUSE_BETWEEN_PHOTOS)
                
            self._wait_for_photos_uploaded(len(image_paths))
            
        except Exception as e:
            logger.error(f"Ошибка при загрузке фото: {e}")

    def _fill_basic_text_fields(self, product: Product):
        logger.info("Заполнение названия и описания...")
        try:
            title_field = self.wait.until(EC.visibility_of_element_located((By.XPATH, SELECTOR_TITLE_INPUT_XPATH)))
            self._safe_input(title_field, product.title)
            logger.info("Название вставлено.")

            self._close_popup()

            if product.description:
                desc_field = self.wait.until(EC.visibility_of_element_located((By.TAG_NAME, "textarea")))
                self._safe_input(desc_field, product.description)
                logger.info("Описание вставлено.")

        except Exception as e:
            logger.error(f"Ошибка при заполнении базовых полей: {e}")

    def _close_category_modal_if_open(self):
        """Закрывает всплывающее модальное окно выбора категории, если оно открыто."""
        close_modal_by_xpath(self.driver, SELECTOR_CATEGORY_MODAL_XPATH)

    def _fill_category(self, product: Product):
        target_categories = product.characteristics.get('категорії:', [])
        if not target_categories:
            logger.warning("Категории не указаны в характеристиках товара.")
            return

        logger.info(f"Выбор категории из списка: {target_categories}...")
        gender = detect_gender_profile(product.title, target_categories)
        logger.info(f"Определен гендерный профиль товара: '{gender}'")

        # -------------------------------------------------------------
        # ЭТАП 1: Выбор из блока «Рекомендовані категорії» (приоритет)
        # -------------------------------------------------------------
        rec_buttons = []
        rec_xpath = SELECTOR_CATEGORY_RECOMMENDED_XPATH

        # Ожидаем подгрузку блока рекомендаций сервером Shafa (до 4 сек)
        for _ in range(8):
            try:
                raw_buttons = self.driver.find_elements(By.XPATH, rec_xpath)
                visible_buttons = []
                for btn in raw_buttons:
                    if btn.is_displayed():
                        visible_buttons.append(btn)
                rec_buttons = visible_buttons
                if rec_buttons:
                    break
            except Exception:
                pass
            time.sleep(0.5)

        if rec_buttons:
            logger.info(f"Найдено {len(rec_buttons)} рекомендованных категорий от Shafa. Оценка релевантности...")
            candidates = []
            for btn in rec_buttons:
                try:
                    p_tags = btn.find_elements(By.TAG_NAME, "p")
                    btn_title = ""
                    btn_path = ""
                    if p_tags:
                        btn_title = p_tags[0].text.strip()
                        if len(p_tags) > 1:
                            btn_path = p_tags[1].text.strip()
                    else:
                        lines = []
                        for raw_line in btn.text.split("\n"):
                            clean_line = raw_line.strip()
                            if clean_line:
                                lines.append(clean_line)
                        if lines:
                            btn_title = lines[0]
                        if len(lines) > 1:
                            btn_path = lines[1]

                    if not is_valid_category_candidate(btn_title, btn_path):
                        continue

                    score = score_category_candidate(btn_title, btn_path, target_categories, gender)
                    candidates.append((score, btn, btn_title, btn_path))
                    logger.info(f"  Кандидат: '{btn_title}' [{btn_path}] -> Оценка: {score}")
                except Exception:
                    continue

            # Сортируем по убыванию оценки
            candidates.sort(key=lambda x: x[0], reverse=True)

            if candidates and candidates[0][0] > 0:
                best_score, best_btn, best_title, best_path = candidates[0]
                logger.info(f"🎯 Выбрана лучшая рекомендация: '{best_title}' ({best_path}) с баллом {best_score}")
                try:
                    self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", best_btn)
                    time.sleep(0.3)
                    self.driver.execute_script("arguments[0].click();", best_btn)
                    time.sleep(1.5)

                    # Защита: если вдруг открылась модалка — закрываем через Escape
                    self._close_category_modal_if_open()

                    logger.info(f"✅ Категория '{best_title}' успешно зафиксирована из рекомендаций!")
                    return
                except Exception as e_click:
                    logger.warning(f"Не удалось кликнуть по рекомендованной категории: {e_click}")

        # -------------------------------------------------------------
        # ЭТАП 2: Резервный выбор через каталог (Fallback)
        # -------------------------------------------------------------
        logger.info("ℹ️ Рекомендации не подошли или отсутствуют. Попытка навигации по общему списку категорий...")
        try:
            list_xpath = SELECTOR_CATEGORY_LIST_XPATH
            list_buttons = self.driver.find_elements(By.XPATH, list_xpath)

            # Определяем корневую категорию для клика
            root_cat = target_categories[1] if len(target_categories) > 1 else target_categories[0]
            root_synonyms = get_category_synonyms(root_cat)

            target_btn = None
            for b in list_buttons:
                try:
                    b_text = b.text.strip().lower()
                    if any(syn in b_text or b_text in syn for syn in root_synonyms):
                        target_btn = b
                        break
                except Exception:
                    continue

            if target_btn:
                logger.info(f"Открытие модального окна категорий через раздел '{root_cat}'...")
                self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", target_btn)
                time.sleep(0.3)
                self.driver.execute_script("arguments[0].click();", target_btn)
                time.sleep(1.2)

                # Ищем внутри открытого модального окна кнопку конечной категории
                leaf_cat = target_categories[0]
                leaf_synonyms = get_category_synonyms(leaf_cat)

                modal_btns = self.driver.find_elements(
                    By.XPATH,
                    SELECTOR_CATEGORY_MODAL_BUTTONS_XPATH
                )

                leaf_clicked = False
                for mb in modal_btns:
                    try:
                        mb_text = mb.text.strip().lower()
                        if any(syn == mb_text for syn in leaf_synonyms):
                            self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", mb)
                            time.sleep(0.2)
                            self.driver.execute_script("arguments[0].click();", mb)
                            logger.info(f"✅ В модальном окне выбрана конечная категория '{leaf_cat}'!")
                            leaf_clicked = True
                            time.sleep(1.5)
                            break
                    except Exception:
                        continue

                # Закрываем модалку если она осталась висеть
                self._close_category_modal_if_open()
                if leaf_clicked:
                    return

        except Exception as e_list:
            logger.warning(f"Ошибка резервного выбора категории через список: {e_list}")
            self._close_category_modal_if_open()

        logger.warning(f"⚠️ Категория из списка {target_categories} не выбрана автоматически. Оберіть вручну.")

    def _fill_condition(self, product: Product):
        if not product.condition:
            return
        logger.info(f"Выбор состояния: {product.condition}...")

        # Синонимы состояний на случай несовпадения локалей (UK <-> RU)
        condition_synonyms = [product.condition]
        cond_lower = product.condition.strip().lower()
        if cond_lower in CONDITION_SYNONYMS:
            condition_synonyms = CONDITION_SYNONYMS[cond_lower]

        try:
            for cond_candidate in condition_synonyms:
                escaped_cond = escape_xpath_literal(cond_candidate)
                xpath = f"//button[normalize-space(text())={escaped_cond}]"
                condition_btns = self.driver.find_elements(By.XPATH, xpath)
                for btn in condition_btns:
                    if btn.is_displayed():
                        self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn)
                        time.sleep(0.2)
                        btn.click()
                        logger.info(f"Состояние '{cond_candidate}' успешно выбрано.")
                        return

            escaped_default_cond = escape_xpath_literal(product.condition)
            xpath = f"//button[normalize-space(text())={escaped_default_cond}]"
            condition_btn = self.wait.until(EC.visibility_of_element_located((By.XPATH, xpath)))
            self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", condition_btn)
            condition_btn.click()
            logger.info("Состояние успешно выбрано.")
        except Exception as e:
            logger.error(f"Не удалось выбрать состояние '{product.condition}': {e}")

    _BRAND_MENU_OPEN_TIMEOUT = 4.5
    _BRAND_MENU_POLL_TIMEOUT = 2.5
    _BRAND_MENU_POLL_INTERVAL = 0.25
    _BRAND_LOADING_MARKERS = ("завантаження", "загрузка", "loading")

    @classmethod
    def _is_loading_brand_dropdown(cls, options_with_text: list[tuple]) -> bool:
        """
        Возвращает True, если меню ещё пустое или содержит только индикаторы загрузки
        (например, 'Завантаження...' / 'Loading...').
        """
        if not options_with_text:
            return True

        for item in options_with_text:
            raw_text = ""
            if len(item) >= 2 and item[1] is not None:
                raw_text = str(item[1]).strip().lower()
            if not raw_text:
                continue
            if raw_text == "...":
                continue

            is_marker = False
            for marker in cls._BRAND_LOADING_MARKERS:
                if marker in raw_text:
                    is_marker = True
                    break
            if not is_marker:
                return False

        return True

    @staticmethod
    def _format_dropdown_preview(options_with_text: list[tuple], limit: int = 5) -> list[str]:
        """Возвращает первые limit текстов опций из меню для диагностического логирования."""
        preview = []
        for item in options_with_text:
            if len(preview) >= limit:
                break
            if len(item) >= 2 and item[1] is not None:
                text = str(item[1]).strip()
                if text:
                    preview.append(text)
        return preview

    def _find_visible_brand_dropdown(self, brand_input, allow_global_fallback: bool = True):
        """
        Ищет видимое выпадающее меню React-Select сначала относительно контейнера поля «Бренд»,
        а затем (если allow_global_fallback=True) через общий SELECTOR_DROPDOWN_MENU_CSS.
        """
        scoped_xpaths = (
            "./ancestor::div[position() <= 4]/div[contains(@class, 'menu')]",
            "./ancestor::div[position() <= 4]//div[contains(@class, 'menu')]",
        )
        if brand_input is not None:
            for xpath in scoped_xpaths:
                try:
                    candidates = brand_input.find_elements(By.XPATH, xpath)
                    if isinstance(candidates, (list, tuple)):
                        for candidate in candidates:
                            try:
                                if candidate.is_displayed():
                                    return candidate
                            except Exception:
                                continue
                except Exception:
                    continue

        if allow_global_fallback:
            try:
                global_candidates = self.driver.find_elements(
                    By.CSS_SELECTOR,
                    SELECTOR_DROPDOWN_MENU_CSS,
                )
                if isinstance(global_candidates, (list, tuple)):
                    for candidate in global_candidates:
                        try:
                            if candidate.is_displayed():
                                return candidate
                        except Exception:
                            continue
            except Exception:
                pass

        return None

    def _wait_for_brand_dropdown(self, brand_input, timeout: float = _BRAND_MENU_OPEN_TIMEOUT):
        """
        Ожидает открытия выпадающего меню поля «Бренд» за короткий таймаут.
        Предпочитает контейнер самого поля «Бренд» с фоллбэком на SELECTOR_DROPDOWN_MENU_CSS.
        """
        if isinstance(self.wait, WebDriverWait):
            short_wait = WebDriverWait(self.driver, timeout)
            return short_wait.until(
                lambda _drv: self._find_visible_brand_dropdown(
                    brand_input,
                    allow_global_fallback=True,
                )
            )

        scoped_dropdown = self._find_visible_brand_dropdown(
            brand_input,
            allow_global_fallback=False,
        )
        if scoped_dropdown is not None:
            return scoped_dropdown

        return self.wait.until(
            EC.visibility_of_element_located((By.CSS_SELECTOR, SELECTOR_DROPDOWN_MENU_CSS))
        )

    def _poll_brand_dropdown_options(
        self,
        brand_input,
        dropdown,
        poll_timeout: float = _BRAND_MENU_POLL_TIMEOUT,
        poll_interval: float = _BRAND_MENU_POLL_INTERVAL,
    ) -> list[tuple]:
        """
        Опрашивает открытое выпадающее меню до ~2.5 сек, если оно пустое или в нём ещё
        отображается индикатор загрузки ('Завантаження' / 'Loading').
        """
        deadline = time.monotonic() + poll_timeout
        max_polls = int(poll_timeout / poll_interval) + 1
        if max_polls < 1:
            max_polls = 1

        active_dropdown = dropdown
        options_with_text = []
        poll_index = 0

        while poll_index < max_polls:
            poll_index += 1
            try:
                if active_dropdown is not None:
                    options_with_text = extract_combobox_dropdown_options(active_dropdown)
                else:
                    options_with_text = []
            except StaleElementReferenceException:
                active_dropdown = self._find_visible_brand_dropdown(
                    brand_input,
                    allow_global_fallback=isinstance(self.wait, WebDriverWait),
                )
                options_with_text = []
                if active_dropdown is not None:
                    try:
                        options_with_text = extract_combobox_dropdown_options(active_dropdown)
                    except Exception:
                        options_with_text = []
            except Exception as err:
                logger.warning(f"Ошибка при чтении опций выпадающего меню бренда: {type(err).__name__}: {err}")
                options_with_text = []

            if not self._is_loading_brand_dropdown(options_with_text):
                return options_with_text

            if poll_index >= max_polls or time.monotonic() >= deadline:
                break

            time.sleep(poll_interval)
            if active_dropdown is None:
                active_dropdown = self._find_visible_brand_dropdown(
                    brand_input,
                    allow_global_fallback=isinstance(self.wait, WebDriverWait),
                )

        return options_with_text

    def _focus_and_type_brand_query(
        self,
        brand_input,
        query_text: str,
        type_pause: float = 0.8,
        use_send_keys: bool = False,
    ):
        """
        Фокусирует поле бренда, очищает предыдущий запрос и вводит строку поиска в React-Select.
        При use_send_keys=True перефокусирует поле и использует реальный ввод send_keys + Keys.ARROW_DOWN.
        """
        try:
            self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", brand_input)
            time.sleep(0.2)
        except Exception:
            pass

        try:
            brand_input.click()
        except Exception:
            try:
                self.driver.execute_script("arguments[0].click();", brand_input)
            except Exception:
                pass

        if use_send_keys:
            self._safe_input(brand_input, "")
            try:
                brand_input.send_keys(Keys.CONTROL, "a")
                brand_input.send_keys(Keys.BACKSPACE)
            except Exception:
                pass
            try:
                brand_input.send_keys(query_text)
                time.sleep(0.25)
                brand_input.send_keys(Keys.ARROW_DOWN)
            except Exception as err:
                logger.warning(
                    f"Ошибка send_keys при повторном вводе бренда '{query_text}': "
                    f"{type(err).__name__}: {err}"
                )
                self._safe_input(brand_input, query_text)
        else:
            self._safe_input(brand_input, "")
            self._safe_input(brand_input, query_text)

        if type_pause > 0:
            time.sleep(type_pause)

    def _try_select_brand_from_dropdown(
        self,
        brand_input,
        query_text: str,
        target_brand: str,
        type_pause: float = 0.8,
        menu_timeout: float = _BRAND_MENU_OPEN_TIMEOUT,
    ) -> tuple[bool, str, float]:
        """
        Вводит query_text в поле бренда, ожидает открытия меню (с повторной попыткой через
        перефокусировку и send_keys + ARROW_DOWN при таймауте/пустом меню), опрашивает подгрузку
        опций и кликает ТОЛЬКО по варианту, прошедшему проверку совпадения с target_brand.
        """
        max_attempts = 2
        for attempt in range(1, max_attempts + 1):
            use_send_keys = False
            if attempt > 1:
                use_send_keys = True

            self._focus_and_type_brand_query(
                brand_input,
                query_text,
                type_pause=type_pause,
                use_send_keys=use_send_keys,
            )

            try:
                dropdown = self._wait_for_brand_dropdown(brand_input, timeout=menu_timeout)
            except TimeoutException:
                if attempt < max_attempts:
                    logger.warning(
                        f"Меню бренда не открылось за {menu_timeout:.1f}с по запросу '{query_text}' "
                        f"(попытка {attempt}/{max_attempts}, TimeoutException). "
                        f"Повторяем с перефокусировкой и send_keys..."
                    )
                    continue
                logger.warning(
                    f"Меню бренда не открылось за {menu_timeout:.1f}с по запросу '{query_text}' "
                    f"для '{target_brand}' после {max_attempts} попыток (TimeoutException)."
                )
                return False, "", 0.0
            except Exception as err:
                if attempt < max_attempts:
                    logger.warning(
                        f"Ошибка ожидания меню бренда по запросу '{query_text}' "
                        f"(попытка {attempt}/{max_attempts}): {type(err).__name__}: {err}. Повторяем..."
                    )
                    continue
                logger.warning(
                    f"Ошибка ожидания меню бренда по запросу '{query_text}' "
                    f"для '{target_brand}': {type(err).__name__}: {err}"
                )
                return False, "", 0.0

            options_with_text = self._poll_brand_dropdown_options(brand_input, dropdown)
            if self._is_loading_brand_dropdown(options_with_text):
                preview = self._format_dropdown_preview(options_with_text, limit=5)
                if attempt < max_attempts:
                    logger.warning(
                        f"Меню бренда по запросу '{query_text}' пустое или не завершило загрузку "
                        f"(попытка {attempt}/{max_attempts}, опций: {len(options_with_text)}, "
                        f"первые 5: {preview}). Повторяем..."
                    )
                    continue
                logger.warning(
                    f"Меню бренда по запросу '{query_text}' для '{target_brand}' пустое или "
                    f"зависло на загрузке после {max_attempts} попыток "
                    f"(опций: {len(options_with_text)}, первые 5: {preview})."
                )
                return False, "", 0.0

            best_option, best_text, best_score = find_best_brand_option(
                options_with_text,
                target_brand,
            )
            if best_option is not None and best_score > 0.0:
                try:
                    self.driver.execute_script(
                        "arguments[0].scrollIntoView({block: 'center'});",
                        best_option,
                    )
                    time.sleep(0.2)
                    try:
                        best_option.click()
                    except Exception:
                        self.driver.execute_script("arguments[0].click();", best_option)
                    return True, best_text, best_score
                except Exception as err:
                    if attempt < max_attempts:
                        logger.warning(
                            f"Ошибка клика по бренду '{best_text}' по запросу '{query_text}' "
                            f"(попытка {attempt}/{max_attempts}): {type(err).__name__}: {err}. Повторяем..."
                        )
                        continue
                    logger.warning(
                        f"Не удалось кликнуть по бренду '{best_text}' для '{target_brand}': "
                        f"{type(err).__name__}: {err}"
                    )
                    return False, "", 0.0

            preview = self._format_dropdown_preview(options_with_text, limit=5)
            logger.warning(
                f"Бренд '{target_brand}' не сматчился по запросу '{query_text}' "
                f"(прочитано опций: {len(options_with_text)}, первые 5: {preview})."
            )
            return False, "", 0.0

        return False, "", 0.0

    def _select_fallback_other_brand(self, brand_input) -> bool:
        """
        Выбирает безопасный вариант 'Інший бренд' (или 'Другой бренд'), чтобы не оставлять
        случайный бренд от автоподстановки ИИ Шафы или неотфильтрованного автокомплита.
        """
        for fallback_name in get_fallback_other_brands():
            matched, chosen_text, _ = self._try_select_brand_from_dropdown(
                brand_input,
                query_text=fallback_name,
                target_brand=fallback_name,
                type_pause=0.8,
            )
            if matched:
                logger.info(f"✅ Установлен резервный бренд '{chosen_text}'.")
                return True

        try:
            self._safe_input(brand_input, "")
            brand_input.send_keys(Keys.ESCAPE)
        except Exception:
            pass
        logger.warning(
            "⚠️ Не удалось выбрать 'Інший бренд' из выпадающего списка — "
            "меню закрыто без выбора случайного варианта."
        )
        return False

    def _fill_brand(self, product: Product) -> bool:
        raw_brand = ""
        if product.brand is not None:
            raw_brand = str(product.brand).strip()

        cleaned_brand = clean_brand_name(raw_brand)
        if raw_brand and cleaned_brand and cleaned_brand != raw_brand:
            logger.info(f"Нормализация названия бренда: '{raw_brand}' -> '{cleaned_brand}'")

        try:
            # 1. Если у донора бренд не указан, проверяем наличие поля «Бренд» и ставим «Інший бренд»,
            #    чтобы перебить возможную ошибочную автоподстановку от ИИ Шафы.
            if not cleaned_brand:
                found_inputs = self.driver.find_elements(By.XPATH, SELECTOR_BRAND_INPUT_XPATH)
                visible_brand_input = None
                if isinstance(found_inputs, (list, tuple)):
                    for candidate_input in found_inputs:
                        try:
                            if candidate_input.is_displayed():
                                visible_brand_input = candidate_input
                                break
                        except Exception:
                            continue
                if visible_brand_input is None:
                    return False

                logger.info(
                    "Бренд у донора не указан. Устанавливаем 'Інший бренд' "
                    "для защиты от автоподстановки ИИ..."
                )
                return self._select_fallback_other_brand(visible_brand_input)

            brand_input = self.wait.until(
                EC.visibility_of_element_located((By.XPATH, SELECTOR_BRAND_INPUT_XPATH))
            )

            # 2. Если у донора уже стоит заглушка ('Інший бренд', 'Не вказано' и т.д.)
            if is_placeholder_brand(cleaned_brand):
                logger.info(f"У донора указан общий бренд '{raw_brand}'. Выбираем 'Інший бренд'...")
                return self._select_fallback_other_brand(brand_input)

            # 3. Поиск целевого бренда с верификацией текста варианта перед кликом
            logger.info(f"Выбор бренда: {cleaned_brand}...")
            search_queries = build_brand_search_queries(cleaned_brand)
            for query in search_queries:
                matched, chosen_text, score = self._try_select_brand_from_dropdown(
                    brand_input,
                    query_text=query,
                    target_brand=cleaned_brand,
                    type_pause=0.8,
                )
                if matched:
                    if score >= 95.0:
                        logger.info(f"Бренд '{chosen_text}' успешно выбран.")
                    else:
                        logger.info(
                            f"Выбрано близкое совпадение бренда '{chosen_text}' "
                            f"(целевой: '{cleaned_brand}', оценка: {score})."
                        )
                    return True

            # 4. Точного или близкого совпадения нет — не выбираем случайный бренд, ставим «Інший бренд»
            logger.warning(
                f"⚠️ Бренд '{raw_brand}' (после очистки: '{cleaned_brand}') не найден "
                f"в выпадающем списке Шафы. Ставим 'Інший бренд'."
            )
            return self._select_fallback_other_brand(brand_input)
        except Exception as e:
            logger.error(f"Ошибка при выборе бренда: {e}")
            return False

    def _fill_size(self, product: Product):
        target_sizes = product.characteristics.get('розмір:', []) or product.characteristics.get('розмір', [])
        if isinstance(target_sizes, str):
            target_sizes = [target_sizes]
        if not target_sizes:
            return

        # 1. Формируем список кандидатов для каждого запрошенного размера (с учетом регистров)
        parsed_size_candidates = []
        has_range = False
        has_alpha = False
        has_kids_height = False

        for raw_size in target_sizes:
            raw_clean = str(raw_size).strip()
            candidates = []

            # Добавляем базовые формы и регистры (например: 95f, 95F, 100D, 100d)
            for s in [raw_clean, raw_clean.upper(), raw_clean.lower()]:
                if s and s not in candidates:
                    candidates.append(s)

            # Обработка 'см' (например: 110см -> 110 см, 110 см -> 110)
            if "см" in raw_clean.lower():
                without_cm = re.sub(r'(?i)\s*см', '', raw_clean).strip()
                if without_cm:
                    for s in [without_cm, without_cm.upper(), without_cm.lower(), f"{without_cm} см", f"{without_cm} СМ"]:
                        if s and s not in candidates:
                            candidates.append(s)
            elif raw_clean.isdigit():
                for s in [f"{raw_clean} см", f"{raw_clean} СМ"]:
                    if s and s not in candidates:
                        candidates.append(s)

            # Составной формат со слэшами (L / 40 / 48)
            if "/" in raw_clean:
                parts = [p.strip() for p in raw_clean.split("/")]
                for p in parts:
                    for s in [p, p.upper(), p.lower()]:
                        if s and s not in candidates:
                            candidates.append(s)
                alpha_parts = [p for p in parts if any(c.isalpha() for c in p)]
                if alpha_parts:
                    alpha_upper = [p.upper() for p in alpha_parts]
                    candidates = alpha_upper + [c for c in candidates if c not in alpha_upper]

            # Проверяем специфику размеров
            for c in candidates:
                if "-" in c and any(ch.isdigit() for ch in c):
                    has_range = True
                if any(ch.isalpha() for ch in c):
                    has_alpha = True
                if c.isdigit() and 50 <= int(c) <= 176:
                    has_kids_height = True

            parsed_size_candidates.append(candidates)

        logger.info(f"Подбор размерной сетки для: {parsed_size_candidates}")

        # 2. Проверяем, есть ли на странице вкладки переключения сеток (Міжнародний, Європейський, etc.)
        all_possible_tabs = SIZE_GRID_TABS

        # Ищем любые отображаемые кнопки вкладок на форме
        visible_tab_elements = []
        for tab_name in all_possible_tabs:
            try:
                escaped_tab = escape_xpath_literal(tab_name)
                btns = self.driver.find_elements(By.XPATH, f"//button[contains(., {escaped_tab})]")
                for b in btns:
                    if b.is_displayed():
                        visible_tab_elements.append((tab_name, b))
                        break
            except Exception:
                pass

        try:
            # === СЦЕНАРИЙ А: НА СТРАНИЦЕ НЕТ ВКЛАДОК (Бюстгальтеры / Белье / Ремни / Аксессуары) ===
            if not visible_tab_elements:
                logger.info("ℹ️ Вкладки размерных сеток не обнаружены. Поиск в плоской сетке (белье/аксессуары)...")
                selected_count = 0
                for candidate_group in parsed_size_candidates:
                    size_selected = False
                    for candidate in candidate_group:
                        try:
                            escaped_cand = escape_xpath_literal(candidate)
                            xpath = f"//button[.//p[normalize-space(text())={escaped_cand}] or normalize-space(text())={escaped_cand}]"
                            btns = self.driver.find_elements(By.XPATH, xpath)
                            for btn in btns:
                                if btn.is_displayed():
                                    self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn)
                                    time.sleep(0.2)
                                    self.driver.execute_script("arguments[0].click();", btn)
                                    logger.info(f"✅ Выбран размер '{candidate}' (прямой выбор без вкладок).")
                                    size_selected = True
                                    selected_count += 1
                                    break
                        except Exception:
                            pass
                        if size_selected:
                            break
                if selected_count == 0:
                    logger.warning(f"⚠️ Не удалось найти размеры {target_sizes} в плоской сетке.")
                return

            # === СЦЕНАРИЙ Б: НА СТРАНИЦЕ ЕСТЬ ВКЛАДКИ (Взрослая, детская одежда, обувь) ===
            tabs_to_check = all_possible_tabs
            if has_range:
                # Диапазонные размеры (например: 60-62, 42-44, 48-50, 52-54) есть ТОЛЬКО в Украинской сетке!
                tabs_to_check = SIZE_TABS_RANGE
            elif has_kids_height and not has_alpha:
                tabs_to_check = SIZE_TABS_KIDS_HEIGHT
            elif has_alpha:
                tabs_to_check = SIZE_TABS_ALPHA

            best_tab = None
            best_buttons = []

            # Ищем вкладку, в которой поместится МАКСИМАЛЬНОЕ количество запрошенных размеров
            for tab_name in tabs_to_check:
                try:
                    escaped_tab = escape_xpath_literal(tab_name)
                    tab_btns = self.driver.find_elements(By.XPATH, f"//button[contains(., {escaped_tab})]")
                    found_tab_el = None
                    for tb in tab_btns:
                        if tb.is_displayed():
                            found_tab_el = tb
                            break

                    if not found_tab_el:
                        continue

                    # Переключаемся на вкладку
                    self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", found_tab_el)
                    self.driver.execute_script("arguments[0].click();", found_tab_el)
                    time.sleep(0.3)

                    # Ищем кнопки для каждого кандидата внутри этой вкладки
                    current_tab_matching_btns = []
                    for candidate_group in parsed_size_candidates:
                        btn_found_for_group = None
                        for candidate in candidate_group:
                            escaped_cand = escape_xpath_literal(candidate)
                            xpath = f"//button[.//p[normalize-space(text())={escaped_cand}] or normalize-space(text())={escaped_cand}]"
                            btns = self.driver.find_elements(By.XPATH, xpath)
                            for btn in btns:
                                if btn.is_displayed():
                                    btn_found_for_group = (btn, candidate)
                                    break
                            if btn_found_for_group:
                                break
                        if btn_found_for_group:
                            current_tab_matching_btns.append(btn_found_for_group)

                    # Если все размеры (или больше, чем в других вкладках) найдены в этой сетке
                    if len(current_tab_matching_btns) > len(best_buttons):
                        best_tab = (tab_name, found_tab_el)
                        best_buttons = current_tab_matching_btns

                    if len(best_buttons) == len(parsed_size_candidates):
                        # 100% совпадение всех размеров в одной вкладке!
                        break
                except Exception:
                    continue

            # 4. Выбираем все найденные размеры в единой лучшей сетке
            if best_tab and best_buttons:
                tab_name, tab_el = best_tab
                self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", tab_el)
                self.driver.execute_script("arguments[0].click();", tab_el)
                time.sleep(0.3)

                for btn, candidate_name in best_buttons:
                    self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn)
                    time.sleep(0.2)
                    self.driver.execute_script("arguments[0].click();", btn)
                    logger.info(f"✅ Выбран размер '{candidate_name}' (единая сетка '{tab_name}').")
            else:
                logger.warning(f"⚠️ Не удалось подобрать единую размерную сетку для: {target_sizes}")

        except Exception as e:
            logger.error(f"Ошибка при выборе размеров {target_sizes}: {e}")

    def _fill_color(self, product: Product):
        colors = product.characteristics.get('колір:', [])
        if not colors:
            return
        for color in colors:
            logger.info(f"Поиск цвета: {color}...")
            try:
                escaped_color = escape_xpath_literal(color)
                color_xpath = f"//button[.//span[normalize-space(text())={escaped_color}]]"
                color_btn = self.driver.find_element(By.XPATH, color_xpath)
                self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", color_btn)
                time.sleep(0.3)
                self.driver.execute_script("arguments[0].click();", color_btn)
                logger.info(f"Цвет '{color}' успешно выбран.")
            except Exception:
                logger.warning(f"Не удалось найти цвет '{color}'.")

    def _fill_additional_characteristics(self, product: Product):
        logger.info("Заполнение дополнительных характеристик...")
        ignore_keys = ["категорії:", "розмір:", "колір:", "стан"]
        processed_keys = set() 
        time.sleep(3)
        
        try:
            labels = self.driver.find_elements(By.XPATH, SELECTOR_CHAR_LABELS_XPATH)
            for label_el in labels:
                try:
                    full_text = label_el.text.strip()
                    if not full_text:
                        continue
                        
                    clean_key = full_text.split('(')[0].replace('\xa0', ' ').strip().lower().replace(" ", "_")
                    
                    if clean_key in ignore_keys or clean_key not in product.characteristics or clean_key in processed_keys:
                        continue
                        
                    values_to_select = product.characteristics[clean_key]
                    if not values_to_select:
                        continue
                        
                    parent_div = label_el.find_element(By.XPATH, "..")
                    success = False 
                    
                    # === 1. ОБРАБОТКА КНОПОК ===
                    buttons = parent_div.find_elements(By.XPATH, ".//ul/li/button")
                    if buttons:
                        btn_classes = [b.get_attribute("class") or "" for b in buttons]
                        base_class_len = min([len(c) for c in btn_classes]) if btn_classes else 0
                        
                        for btn in buttons:
                            btn_text = btn.text.strip() or btn.get_attribute("textContent").strip()
                            if btn_text in values_to_select:
                                btn_class = btn.get_attribute("class") or ""
                                if len(btn_class) > base_class_len + 2:
                                    logger.info(f"✅ ИИ Шафы уже выбрал [{clean_key}]: {btn_text}. Пропускаем.")
                                else:
                                    self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn)
                                    time.sleep(0.3)
                                    self.driver.execute_script("arguments[0].click();", btn)
                                    logger.info(f"🔘 Бот выбрал [{clean_key}]: {btn_text}")
                                success = True
                                
                    # === 2. ОБРАБОТКА ПОЛЕЙ ВВОДА (Материал, Принт и т.д.) ===
                    combobox = parent_div.find_elements(By.XPATH, ".//input[@role='combobox']")
                    if combobox:
                        combo_input = combobox[0]
                        
                        # 2.1 Очистка ошибочных тегов, которые ИИ Шафы мог подставить сам
                        existing_valid_tags = set()
                        try:
                            # Ищем элементы тегов (в них есть <span> с текстом и <div> с <svg> для удаления)
                            existing_tags = parent_div.find_elements(By.XPATH, ".//div[span and .//*[local-name()='svg']]")
                            for tag_el in existing_tags:
                                try:
                                    tag_text = tag_el.find_element(By.TAG_NAME, "span").text.strip()
                                    if tag_text:
                                        # Если этого тега нет в оригинальных характеристиках товара — удаляем
                                        if not any(tag_text.lower() == v.lower() for v in values_to_select):
                                            logger.info(f"🗑️ Удаление ошибочного тега от ИИ: '{tag_text}' в поле [{clean_key}]")
                                            remove_btn = tag_el.find_element(By.XPATH, ".//*[local-name()='svg']/..")
                                            self.driver.execute_script("arguments[0].click();", remove_btn)
                                            time.sleep(0.3)
                                        else:
                                            existing_valid_tags.add(tag_text.lower())
                                except Exception:
                                    pass
                        except Exception as e:
                            logger.warning(f"Ошибка при фильтрации тегов ИИ: {e}")

                        # 2.2 Ввод новых тегов
                        for val in values_to_select:
                            if val.lower() in existing_valid_tags or val.lower() in parent_div.text.lower():
                                logger.info(f"✅ ИИ Шафы уже вписал [{clean_key}]: {val}. Пропускаем.")
                                success = True
                                continue

                            selected = select_react_combobox_option(
                                self.driver,
                                combo_input,
                                val,
                                wait=self.wait,
                                use_safe_input=False,
                                fallback_enter=True,
                                dropdown_css=SELECTOR_DROPDOWN_MENU_CSS,
                                type_pause=1.0,
                            )
                            if selected:
                                logger.info(f"🔘 Бот вписал [{clean_key}]: {val}")
                                success = True
                            time.sleep(0.5)

                    if success:
                        processed_keys.add(clean_key)

                except Exception:
                    continue
        except Exception as e:
            logger.error(f"Ошибка сканирования характеристик: {e}")

    def _fill_price(self, product: Product):
        if not product.price:
            return
        logger.info("Заполнение цены (финальный этап)...")
        try:
            price_field = self.wait.until(EC.visibility_of_element_located((By.XPATH, SELECTOR_PRICE_INPUT_XPATH)))
            self._safe_input(price_field, product.price)
            price_field.send_keys(Keys.TAB)
            time.sleep(0.5)
            logger.info("Цена надежно вставлена.")
        except Exception as e:
            logger.error(f"Ошибка при заполнении цены: {e}")

    def confirm_publish(self) -> str | None:
        """
        Нажимает 'Додати річ', затем проходит всю цепочку публикации Shafa:
          1. Нажать "Додати річ"
          2. Нажать "Опублікувати без реклами" (на странице /new/ID/thanks)
          3. Нажать "Сторінка товару" (извлекаем ID из href до клика)
          4. Дождаться финального редиректа на страницу товара
        Возвращает полный URL опубликованного товара или None при ошибке.
        """
        from selenium.webdriver.support.ui import WebDriverWait as _WDW
        try:
            # --- Шаг 1: Нажимаем "Додати річ" ---
            logger.info("Подготовка к публикации, стабилизация формы...")
            time.sleep(1.5)
            confirm_btn = None
            try:
                confirm_btn = self.wait.until(
                    EC.element_to_be_clickable((By.XPATH, SELECTOR_CONFIRM_PUBLISH_XPATH))
                )
            except Exception as primary_err:
                logger.warning(
                    f"Кнопка публикации не найдена основным селектором ({primary_err}). "
                    f"Пробуем резервный хэш-селектор..."
                )
                confirm_btn = self.wait.until(
                    EC.element_to_be_clickable((By.XPATH, SELECTOR_CONFIRM_PUBLISH_FALLBACK_XPATH))
                )

            self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", confirm_btn)
            time.sleep(0.5)
            self.driver.execute_script("arguments[0].click();", confirm_btn)
            logger.info("✅ Кнопка 'Додати річ' нажата. Ожидание страницы подтверждения...")

            # --- Шаг 2: Нажимаем "Опублікувати без реклами" ---
            # Важно: ищем именно тег //a (а не //*, который захватывает родительские div/body!)
            # Также проверяем href на наличие '/thanks'
            no_ads_xpath = SELECTOR_NO_ADS_XPATH
            no_ads_link = _WDW(self.driver, CONFIRM_NO_ADS_TIMEOUT).until(
                EC.element_to_be_clickable((By.XPATH, no_ads_xpath))
            )

            # Извлекаем href и ID товара заранее (он уже есть в /new/ID/thanks)
            thanks_href = no_ads_link.get_attribute("href") or ""
            import re as _re
            extracted_id = None
            if thanks_href:
                id_match = _re.search(r'/new/(\d+)/thanks', thanks_href)
                if id_match:
                    extracted_id = id_match.group(1)
                    logger.info(f"ID нового товара определён из ссылки: #{extracted_id}")

            # Прокручиваем к ссылке (она находится под карточками тарифов)
            self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", no_ads_link)
            time.sleep(0.8)

            logger.info("Найдена кнопка 'Опублікувати без реклами'. Нажимаем...")
            try:
                no_ads_link.click()
            except Exception:
                self.driver.execute_script("arguments[0].click();", no_ads_link)

            # Если после клика страница не сменилась (SPA не сработало), переходим по прямому URL
            time.sleep(1.5)
            if "/thanks" not in self.driver.current_url and thanks_href:
                logger.info(f"Переход на страницу благодарности по прямому адресу: {thanks_href}")
                self.driver.get(thanks_href)

            # --- Шаг 3: Нажимаем "Сторінка товару" ---
            product_page_xpath = SELECTOR_PRODUCT_PAGE_XPATH
            try:
                product_page_link = _WDW(self.driver, CONFIRM_PRODUCT_PAGE_TIMEOUT).until(
                    EC.element_to_be_clickable((By.XPATH, product_page_xpath))
                )

                href = product_page_link.get_attribute("href") or ""
                if not extracted_id and href:
                    p_match = _re.search(r'/p/(\d+)', href)
                    if p_match:
                        extracted_id = p_match.group(1)

                self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", product_page_link)
                time.sleep(0.5)
                logger.info("Найдена ссылка 'Сторінка товару'. Переходим...")
                try:
                    product_page_link.click()
                except Exception:
                    self.driver.execute_script("arguments[0].click();", product_page_link)

            except Exception as e_step3:
                logger.warning(f"Не удалось нажать 'Сторінка товару' ({e_step3}). Пробуем прямой переход...")
                # Запасной путь: если ID известен, открываем напрямую /p/ID
                if extracted_id:
                    direct_p_url = SHAFA_PRODUCT_SHORT_URL_TEMPLATE.format(item_id=extracted_id)
                    logger.info(f"Прямой переход на эндпоинт товара: {direct_p_url}")
                    self.driver.get(direct_p_url)

            # --- Шаг 4: Ждём перехода, перезагружаем страницу и забираем чистую ссылку ---
            time.sleep(2)
            try:
                def _is_transitioned(d):
                    u = d.current_url
                    return ("/p/" in u) or (extracted_id and extracted_id in u) or ("/new" not in u and "/thanks" not in u)
                _WDW(self.driver, CONFIRM_TRANSITION_TIMEOUT).until(_is_transitioned)
            except Exception:
                pass

            # Перезагружаем страницу, чтобы устранить баг фронтенда Шафы и зафиксировать финальный URL
            logger.info("🔄 Перезагрузка страницы товара для устранения бага отображения и фиксации URL...")
            try:
                self.driver.refresh()
                time.sleep(2.5)
            except Exception as e_ref:
                logger.warning(f"Не удалось выполнить refresh: {e_ref}")

            def _is_final_product_url(d):
                url = d.current_url
                if not is_valid_published_product_url(url):
                    return False
                if extracted_id and extracted_id not in url:
                    return False
                return True

            try:
                _WDW(self.driver, CONFIRM_FINAL_URL_TIMEOUT).until(_is_final_product_url)
            except Exception:
                pass

            final_url = self.driver.current_url
            if not is_valid_published_product_url(final_url):
                logger.error(
                    f"❌ После публикации получен невалидный URL (не страница товара): {final_url}"
                )
                return None

            logger.info(f"✅ Товар опубликован! URL: {final_url}")
            return final_url

        except Exception as e:
            logger.error(f"Ошибка в процессе подтверждения публикации: {e}")
            # Fallback допустим ТОЛЬКО если браузер уже реально оказался на странице созданного товара
            try:
                fallback_url = self.driver.current_url
                if is_valid_published_product_url(fallback_url):
                    logger.warning(f"⚠️ Используем fallback URL созданного товара: {fallback_url}")
                    return fallback_url
                logger.warning(
                    f"⚠️ Fallback URL отклонён (не является страницей созданного товара): {fallback_url}"
                )
            except Exception:
                pass
            return None

    def _fill_keywords(self, product: Product):
        logger.info("Генерация и заполнение ключевых слов...")
        raw_keywords = []
        first_word = ""
        if product.title:
            title_parts = product.title.split()
            for part in title_parts:
                candidate = sanitize_keyword_tag(part)
                if candidate:
                    first_word = candidate
                    break
        if first_word:
            raw_keywords.append(first_word)

        raw_brand = clean_brand_name(product.brand)
        has_real_brand = bool(raw_brand) and not is_placeholder_brand(raw_brand)
        cleaned_kw_brand = ""
        if has_real_brand:
            cleaned_kw_brand = sanitize_keyword_tag(raw_brand)
            if not cleaned_kw_brand or is_placeholder_brand(cleaned_kw_brand):
                has_real_brand = False
                cleaned_kw_brand = ""

        if has_real_brand:
            raw_keywords.append(cleaned_kw_brand)
        if first_word and has_real_brand:
            raw_keywords.append(f"{first_word} {cleaned_kw_brand}")

        unique_keywords = prepare_keyword_tags(raw_keywords)

        if not unique_keywords:
            return

        try:
            keyword_xpath = SELECTOR_KEYWORDS_INPUT_XPATH
            keyword_input = self.wait.until(EC.presence_of_element_located((By.XPATH, keyword_xpath)))

            self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", keyword_input)
            time.sleep(0.5)

            for key in unique_keywords:
                safe_key = sanitize_keyword_tag(key)
                if not safe_key:
                    continue
                logger.info(f"Ввод ключевого слова: {safe_key}...")
                selected = select_react_combobox_option(
                    self.driver,
                    keyword_input,
                    safe_key,
                    wait=self.wait,
                    use_safe_input=False,
                    fallback_enter=True,
                    dropdown_css=SELECTOR_DROPDOWN_MENU_CSS,
                    type_pause=1.0,
                )
                if selected:
                    logger.info(f"✅ Добавлено ключевое слово: {safe_key}")
                time.sleep(0.5)
        except Exception as e:
            logger.error(f"Ошибка при заполнении ключевых слов: {e}")

    def deactivate_my_item(self, driver=None, my_item_id: str = None, my_item_url: str = None) -> bool:
        """
        Снимает своё опубликованное объявление: в API-режиме (при driver=None) сначала пробует GraphQL API,
        а при переданном driver или откате использует Selenium-функцию deactivate_my_item().
        """
        target_url = ""
        if my_item_url is not None:
            target_url = str(my_item_url).strip()
        if not target_url and my_item_id is not None and str(my_item_id).strip():
            target_url = SHAFA_PRODUCT_SHORT_URL_TEMPLATE.format(item_id=str(my_item_id).strip())

        if driver is None and target_url and getattr(self, "publisher_mode", "selenium") == "api":
            try:
                api_poster = self._get_api_poster()
                self._sync_api_cookies_if_needed(force=False)
                if api_poster.deactivate_by_url(target_url):
                    logger.info(f"✅ [API] Своё объявление ({my_item_id or target_url}) снято через GraphQL API.")
                    return True
                api_cookies = None
                api_client = getattr(api_poster, "client", None)
                api_session = getattr(api_client, "session", None)
                if api_session is not None:
                    api_cookies = getattr(api_session, "cookies", None)
                if check_published_item_status(target_url, cookies=api_cookies) == "rejected":
                    logger.info(
                        f"ℹ️ [API] Объявление ({my_item_id or target_url}) имеет статус Відхилено — "
                        "считаем уже неактивным."
                    )
                    return True
            except Exception as err:
                logger.warning(
                    f"[API] Не удалось снять своё объявление через API ({err}), переключаюсь на Selenium..."
                )

        active_driver = driver
        if active_driver is None:
            self._ensure_browser_started()
            active_driver = self.driver

        return deactivate_my_item(
            active_driver,
            my_item_id=my_item_id,
            my_item_url=my_item_url,
        )

    def deactivate_original(self, original_url: str):
        if not original_url:
            logger.warning("Нет ссылки на оригинальный товар. Пропуск деактивации.")
            return

        if getattr(self, "publisher_mode", "selenium") == "api":
            try:
                api_poster = self._get_api_poster()
                self._sync_api_cookies_if_needed(force=False)
                if api_poster.deactivate_by_url(original_url):
                    logger.info("✅ [API] Оригинальное объявление успешно деактивировано через GraphQL API!")
                    return
            except Exception as e:
                logger.warning(f"[API] Не удалось деактивировать через API ({e}), откатываюсь на Selenium...")

        self._ensure_browser_started()
        browser = getattr(self, "browser", None)
        current_tab = self.driver.current_window_handle
        logger.info(f"Переход на старое объявление для деактивации: {original_url}")

        if browser is not None:
            browser.open_new_tab(original_url)
        else:
            self.driver.execute_script("window.open(arguments[0], '_blank');", original_url)
            self.driver.switch_to.window(self.driver.window_handles[-1])
        time.sleep(3)

        try:
            deactivate_btn = self.wait.until(EC.element_to_be_clickable((By.XPATH, SELECTOR_DEACTIVATE_BTN_XPATH)))
            self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", deactivate_btn)
            time.sleep(0.5)
            self.driver.execute_script("arguments[0].click();", deactivate_btn)
            logger.info("✅ Оригинальное объявление успешно деактивировано!")
            time.sleep(2)
        except Exception as e:
            logger.error(f"Не удалось деактивировать товар: {e}")
        finally:
            if browser is not None:
                browser.close_current_tab_and_switch(current_tab)
            else:
                try:
                    self.driver.close()
                except Exception:
                    pass
                self.driver.switch_to.window(current_tab)

    def close(self):
        """Аккуратно закрывает собственный экземпляр драйвера браузера."""
        browser = getattr(self, "browser", None)
        if browser is not None:
            browser.close()
            self.driver = None
            return

        if getattr(self, "driver", None) is not None:
            try:
                self.driver.quit()
            except Exception as e:
                logger.warning(f"Предупреждение при закрытии драйвера браузера: {e}")
            finally:
                self.driver = None
