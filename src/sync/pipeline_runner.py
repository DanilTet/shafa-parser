"""
Единый конвейер публикации товаров Shafa.ua (src/sync/pipeline_runner.py)
для Вкладки 1 (ручной список ссылок) и Вкладки 2 (миграция профиля донора).

Обеспечивает:
- сохранение прогресса Вкладки 1 через state_manager.py без дублирования при перезапуске;
- сохранение прогресса и связок my_item_id Вкладки 2 через ProfileStore;
- разбивку на пачки по MANUAL_BATCH_SIZE при auto_publish=False с паузой и диалогом пользователя;
- случайную антибан-паузу (PAUSE_BETWEEN_ITEMS_MIN .. PAUSE_BETWEEN_ITEMS_MAX) между товарами;
- обнаружение слёта авторизации и капчи/антибот-блока внутри цикла с постановкой на паузу
  (без провала оставшейся очереди в статус failed).
"""
import concurrent.futures
import random
import re
import time
from selenium.webdriver.common.by import By

import src.config as app_config
from src.config import (
    CROPPED_FOLDER,
    HASH_IMAGES_ON_PUBLISH,
    INFO_JSON_PATH,
    INFO_TXT_PATH,
    MANUAL_BATCH_SIZE,
    PAUSE_BETWEEN_ITEMS_MAX,
    PAUSE_BETWEEN_ITEMS_MIN,
    SELECTOR_AUTH_FORM_OR_PROFILE_XPATH,
    SELECTOR_AUTH_LOGIN_BUTTON_XPATH,
)
from src.scraper.parser import DonorItemUnavailableError
from src.sync.matching import normalize_slug
from src.sync.profile_store import ProfileStore
from src.utils.file_utils import save_product_to_json, save_product_to_txt
from src.utils.image_hash_utils import compute_gallery_phashes_from_files, get_gallery_phashes
from src.utils.image_utils import prepare_images_for_upload
from src.utils.logger import logger
from src.utils.state_manager import prepare_manual_state, update_item_status

_INITIAL_RUNNER_HASH_ON_PUBLISH_FLAG = HASH_IMAGES_ON_PUBLISH

CAPTCHA_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "один момент",
    "проверка безопасности",
    "перевірка безпеки",
    "access denied",
    "403 forbidden",
    "429 too many requests",
    "ddos-guard",
)

CAPTCHA_URL_MARKERS = (
    "/cdn-cgi/",
    "__cf_chl",
    "/challenge",
    "/captcha",
    "?captcha",
    "&captcha",
)

CAPTCHA_DOM_CSS_SELECTOR = (
    "iframe[src*='challenges.cloudflare.com'], "
    "iframe[src*='turnstile'], "
    "iframe[src*='recaptcha/api2/bframe'], "
    "iframe[src*='recaptcha/enterprise/bframe'], "
    "iframe[src*='hcaptcha'], "
    "#challenge-running, "
    "#challenge-form, "
    "#cf-challenge-running, "
    "[class*='cf-turnstile']"
)


def _is_captcha_node_visible(node) -> bool:
    """Проверяет, что найденный DOM-узел капчи реально видим на экране и не является скрытым 0x0-элементом."""
    if node is None:
        return False

    try:
        if not node.is_displayed():
            return False
    except Exception:
        return False

    try:
        size = getattr(node, "size", None)
        if isinstance(size, dict):
            width = size.get("width")
            height = size.get("height")
            if isinstance(width, (int, float)) and isinstance(height, (int, float)):
                if width < 20 or height < 20:
                    return False
    except Exception:
        pass

    return True


def extract_shafa_item_id(url: str) -> str | None:
    """Извлекает числовой ID товара из URL вида /217094977-slug или /p/217094977."""
    if not url:
        return None
    text = str(url)
    slug_match = re.search(r"/(\d+)-[a-zA-Z0-9_-]+", text)
    if slug_match:
        return slug_match.group(1)

    short_match = re.search(r"/p/(\d+)", text)
    if short_match:
        return short_match.group(1)

    return None


def inspect_page_for_session_issue(driver) -> str | None:
    """
    Пассивно проверяет текущую вкладку браузера (без перезагрузки страницы,
    чтобы не затереть открытые черновики):
    - возвращает 'auth', если произошел редирект на логин или отображается форма входа вместо /new;
    - возвращает 'captcha', если обнаружена капча, Cloudflare Turnstile или антибот-блокировка;
    - возвращает None, если проблем не обнаружено.
    """
    if driver is None:
        return None

    current_url = ""
    try:
        raw_url = driver.current_url
        if isinstance(raw_url, str):
            current_url = raw_url.strip().lower()
    except Exception:
        return None

    if current_url:
        if (
            current_url.startswith("about:")
            or current_url.startswith("data:")
            or current_url.startswith("chrome:")
        ):
            return None

        if "/login" in current_url or "/signup" in current_url or "/auth" in current_url:
            return "auth"

        for url_marker in CAPTCHA_URL_MARKERS:
            if url_marker in current_url:
                return "captcha"

    try:
        raw_title = driver.title
        if isinstance(raw_title, str) and raw_title.strip():
            low_title = raw_title.strip().lower()
            for marker in CAPTCHA_TITLE_MARKERS:
                if marker in low_title:
                    return "captcha"
    except Exception:
        pass

    if current_url.startswith("http"):
        try:
            captcha_nodes = driver.find_elements(By.CSS_SELECTOR, CAPTCHA_DOM_CSS_SELECTOR)
            if isinstance(captcha_nodes, (list, tuple)):
                for node in captcha_nodes:
                    if _is_captcha_node_visible(node):
                        return "captcha"
        except Exception:
            pass

        if "/new" in current_url:
            try:
                form_nodes = driver.find_elements(By.XPATH, SELECTOR_AUTH_FORM_OR_PROFILE_XPATH)
                login_nodes = driver.find_elements(By.XPATH, SELECTOR_AUTH_LOGIN_BUTTON_XPATH)
                if (
                    isinstance(form_nodes, (list, tuple))
                    and isinstance(login_nodes, (list, tuple))
                    and len(form_nodes) == 0
                    and len(login_nodes) > 0
                ):
                    return "auth"
            except Exception:
                pass

    return None


def detect_error_session_issue(err: Exception) -> str | None:
    """Определяет по тексту исключения, не вызван ли сбой капчей, лимитом 429 или потерей сессии."""
    if err is None:
        return None

    text = str(err).lower()
    captcha_keywords = (
        "captcha",
        "капча",
        "cloudflare",
        "turnstile",
        "429",
        "too many requests",
        "anti-bot",
        "антибот",
    )
    for kw in captcha_keywords:
        if kw in text:
            return "captcha"

    auth_keywords = (
        "не авторизован",
        "not authorized",
        "требуется авторизация",
        "требуется вход",
        "401 unauthorized",
    )
    for kw in auth_keywords:
        if kw in text:
            return "auth"

    return None


def detect_error_donor_unavailable(err: Exception) -> bool:
    """Определяет, что ошибка парсинга вызвана тем, что товар донора уже продан, снят или возвращает 404/410."""
    if err is None:
        return False
    if isinstance(err, DonorItemUnavailableError):
        return True

    text = str(err).lower()
    unavailable_keywords = (
        "http-статус 404",
        "http 404",
        "404 not found",
        "http-статус 410",
        "http 410",
        "товар продан",
        "товар продано",
        "товар удален",
        "товар видалено",
        "товар неактивен",
        "товар неактивний",
        "товар снят",
        "товар знято",
        "товар недоступен",
        "товар недоступний",
        "оголошення неактивне",
        "объявление неактивно",
        "страница не найдена",
        "сторінку не знайдено",
    )
    for kw in unavailable_keywords:
        if kw in text:
            return True

    return False


def ensure_alive_tab_focused(browser) -> bool:
    """
    Переключает фокус драйвера на живую вкладку после ручного закрытия черновиков пользователем.
    Возвращает True, если есть хотя бы одна открытая вкладка.
    """
    if browser is None or getattr(browser, "driver", None) is None:
        return False

    try:
        handles = browser.driver.window_handles
        if not isinstance(handles, (list, tuple)):
            return True
        if len(handles) == 0:
            return False
        browser.driver.switch_to.window(handles[-1])
        return True
    except Exception:
        return False


class _SessionIssuePauseSignal(Exception):
    """Внутреннее исключение конвейера для постановки элемента на паузу при слёте сессии или капче."""

    def __init__(self, issue_type: str):
        super().__init__(issue_type)
        self.issue_type = issue_type


class PipelineRunner:
    """
    Единый исполнитель очереди публикации для ручных ссылок (Вкладка 1)
    и миграции товаров профиля донора (Вкладка 2).
    """

    def __init__(
        self,
        browser,
        poster,
        parser,
        profile_store: ProfileStore = None,
        prepare_images_fn=None,
        cropped_folder: str = CROPPED_FOLDER,
        manual_batch_size: int = MANUAL_BATCH_SIZE,
        pause_min: float = PAUSE_BETWEEN_ITEMS_MIN,
        pause_max: float = PAUSE_BETWEEN_ITEMS_MAX,
        state_path: str = None,
        hash_images_on_publish: bool = None,
    ):
        self.browser = browser
        self.poster = poster
        self.parser = parser

        if profile_store is not None:
            self.profile_store = profile_store
        else:
            self.profile_store = ProfileStore()

        if prepare_images_fn is not None:
            self.prepare_images_fn = prepare_images_fn
        else:
            self.prepare_images_fn = prepare_images_for_upload

        self.cropped_folder = cropped_folder
        self.manual_batch_size = manual_batch_size
        self.pause_min = pause_min
        self.pause_max = pause_max
        self.state_path = state_path
        self.hash_images_on_publish = hash_images_on_publish

    def _is_hash_images_on_publish_enabled(self) -> bool:
        if self.hash_images_on_publish is not None:
            return bool(self.hash_images_on_publish)
        if HASH_IMAGES_ON_PUBLISH != _INITIAL_RUNNER_HASH_ON_PUBLISH_FLAG:
            return bool(HASH_IMAGES_ON_PUBLISH)
        return bool(getattr(app_config, "HASH_IMAGES_ON_PUBLISH", False))

    def _check_auth_non_destructive(self, auto_publish: bool) -> bool:
        """
        Проверяет авторизацию через browser.is_authorized(), не затирая открытые черновики:
        при auto_publish=False открывает временную вкладку для проверки и закрывает её.
        """
        if auto_publish and getattr(self.browser, "driver", None) is None:
            api_auth_fn = getattr(self.poster, "is_api_authorized", None)
            if callable(api_auth_fn) and api_auth_fn():
                return True

        if self.browser is None:
            return False

        if getattr(self.browser, "driver", None) is None:
            start_fn = getattr(self.browser, "start", None)
            if callable(start_fn):
                start_fn()

        driver = getattr(self.browser, "driver", None)
        opened_temp_tab = False
        previous_handle = None

        if not auto_publish and driver is not None:
            try:
                handles = driver.window_handles
                if isinstance(handles, (list, tuple)) and len(handles) >= 1:
                    previous_handle = driver.current_window_handle
                    self.browser.open_new_tab("about:blank")
                    opened_temp_tab = True
            except Exception:
                opened_temp_tab = False

        authorized = bool(self.browser.is_authorized())

        if opened_temp_tab and authorized:
            try:
                self.browser.close_current_tab_and_switch(fallback_handle=previous_handle)
            except Exception:
                pass

        return authorized

    def _pause_for_user_resolution(
        self,
        issue_type: str,
        use_secondary_monitor: bool,
        request_login_fn,
        on_session_issue_fn,
    ) -> bool:
        """
        Ставит конвейер на паузу при слёте авторизации или появлении капчи/блока,
        раскрывает окно браузера и запрашивает действие пользователя.
        Возвращает True, если проблема устранена и можно продолжать.
        """
        if issue_type == "captcha":
            logger.warning("🛑 Обнаружена капча или антибот-проверка! Конвейер поставлен на паузу.")
        else:
            logger.warning("🛑 Обнаружен слёт авторизации на Shafa.ua! Конвейер поставлен на паузу.")

        if self.browser is not None:
            if getattr(self.browser, "driver", None) is None:
                start_fn = getattr(self.browser, "start", None)
                if callable(start_fn):
                    start_fn()
            self.browser.reveal_window(use_secondary_monitor=use_secondary_monitor)

        callback = None
        if on_session_issue_fn is not None:
            callback = lambda: on_session_issue_fn(issue_type)
        elif request_login_fn is not None:
            callback = request_login_fn

        if callback is None:
            logger.error("Обработчик диалога паузы не передан. Конвейер безопасно остановлен.")
            return False

        user_agreed = bool(callback())
        if not user_agreed:
            logger.info("Конвейер остановлен пользователем во время паузы авторизации/капчи.")
            return False

        ensure_alive_tab_focused(self.browser)

        remaining_page_issue = inspect_page_for_session_issue(getattr(self.browser, "driver", None))
        if remaining_page_issue is not None:
            logger.error(f"Проблема ({remaining_page_issue}) всё ещё присутствует на странице. Остановка конвейера.")
            return False

        if issue_type == "auth":
            if not self.browser.is_authorized():
                logger.error("Авторизация не подтверждена после паузы. Конвейер безопасно остановлен.")
                return False

        logger.info("▶️ Доступ восстановлен! Продолжаем выполнение конвейера.")
        return True

    def _sleep_antiban(self):
        """Выполняет случайную антибан-паузу между товарами."""
        if self.pause_max <= 0:
            return

        low = max(0.0, float(self.pause_min))
        high = max(low, float(self.pause_max))
        if high <= 0:
            return

        delay = random.uniform(low, high)
        if delay > 0:
            logger.info(f"Пауза {delay:.1f} сек")
            time.sleep(delay)

    def _ensure_initial_authorization(
        self,
        hidden_mode: bool,
        use_secondary_monitor: bool,
        request_login_fn,
        auto_publish: bool = False,
    ) -> bool:
        """Проверяет авторизацию перед стартом конвейера."""
        if auto_publish and getattr(self.browser, "driver", None) is None:
            api_auth_fn = getattr(self.poster, "is_api_authorized", None)
            if callable(api_auth_fn) and api_auth_fn():
                return True

        if self.browser is None:
            return False

        if getattr(self.browser, "driver", None) is None:
            start_fn = getattr(self.browser, "start", None)
            if callable(start_fn):
                start_fn()

        if self.browser.is_authorized():
            return True

        if hidden_mode or self.browser is not None:
            self.browser.reveal_window(use_secondary_monitor=use_secondary_monitor)

        if request_login_fn is None:
            logger.error("Авторизация отсутствует, диалог входа недоступен. Конвейер остановлен.")
            return False

        user_agreed = bool(request_login_fn())
        if not user_agreed or not self.browser.is_authorized():
            logger.error("Авторизация не подтверждена. Конвейер остановлен.")
            return False

        return True

    def _run_queue(
        self,
        queue_items: list[dict],
        auto_publish: bool,
        deactivate_original: bool,
        use_secondary_monitor: bool,
        hidden_mode: bool,
        save_single_item_files: bool,
        total_items_count: int,
        initial_processed: int,
        initial_success: int,
        should_stop_fn,
        request_login_fn,
        on_session_issue_fn,
        on_batch_pause_fn,
        on_item_start_fn,
        on_item_success_fn,
        on_item_failed_fn,
        on_progress_fn,
        on_item_skipped_fn=None,
        pre_item_check_fn=None,
        on_item_published_fn=None,
    ) -> dict:
        processed = initial_processed
        success = initial_success
        failed = 0
        skipped = 0
        total_time: float = 0.0
        measured_items: int = 0
        batch_filled_count = 0
        stopped = False
        published_items = []
        failed_items = []

        if not queue_items:
            return {
                "total": total_items_count,
                "processed": processed,
                "success": success,
                "failed": failed,
                "skipped": skipped,
                "avg_time": 0.0,
                "stopped": False,
                "authorized": True,
                "published_items": published_items,
                "failed_items": failed_items,
            }

        if not self._ensure_initial_authorization(
            hidden_mode=hidden_mode,
            use_secondary_monitor=use_secondary_monitor,
            request_login_fn=request_login_fn,
            auto_publish=auto_publish,
        ):
            return {
                "total": total_items_count,
                "processed": processed,
                "success": success,
                "failed": failed,
                "skipped": skipped,
                "avg_time": 0.0,
                "stopped": True,
                "authorized": False,
                "published_items": published_items,
                "failed_items": failed_items,
            }

        queue_len = len(queue_items)
        prefetch_enabled = bool(auto_publish and getattr(app_config, "ENABLE_NEXT_ITEM_PREFETCH", True))
        prefetch_executor = (
            concurrent.futures.ThreadPoolExecutor(max_workers=1)
            if prefetch_enabled and queue_len > 1
            else None
        )
        prefetched_state: tuple[str, concurrent.futures.Future] | None = None

        def _prefetch_item_task(target_url: str):
            p_data = self.parser.parse_item(target_url, fallback_driver=None)
            p_imgs = self.prepare_images_fn(p_data.downloaded_images, self.cropped_folder)
            return p_data, p_imgs

        for idx, item in enumerate(queue_items):
            if should_stop_fn is not None and should_stop_fn():
                logger.info("Конвейер мягко остановлен пользователем.")
                stopped = True
                break

            if pre_item_check_fn is not None:
                skip_reason = pre_item_check_fn(item)
                if skip_reason:
                    skipped += 1
                    processed += 1
                    if on_item_skipped_fn is not None:
                        on_item_skipped_fn(item=item, reason=skip_reason, donor_sold=False)
                    if measured_items > 0:
                        avg_time = round(total_time / measured_items, 2)
                    else:
                        avg_time = 0.0
                    if on_progress_fn is not None:
                        on_progress_fn(
                            processed=processed,
                            total=total_items_count,
                            success=success,
                            failed=failed,
                            avg_time=avg_time,
                        )
                    continue

            # 1. Пассивная проверка страницы перед началом товара (капча / слёт логина)
            pre_issue = inspect_page_for_session_issue(getattr(self.browser, "driver", None))
            if pre_issue is not None:
                resumed = self._pause_for_user_resolution(
                    issue_type=pre_issue,
                    use_secondary_monitor=use_secondary_monitor,
                    request_login_fn=request_login_fn,
                    on_session_issue_fn=on_session_issue_fn,
                )
                if not resumed:
                    stopped = True
                    break

            url = item["url"]
            item_id = item.get("item_id")
            title = item.get("title", "")

            if on_item_start_fn is not None:
                on_item_start_fn(item, processed + 1, total_items_count)

            if item_id:
                short_title = f" — {title[:60]}" if title else ""
                logger.info(f"[{processed + 1}/{total_items_count}] #{item_id}{short_title}")
            else:
                logger.info(f"[{processed + 1}/{total_items_count}] {url}")

            attempt = 0
            max_attempts = 2
            aborted_on_pause = False
            parsed_product = None

            while attempt < max_attempts:
                attempt += 1
                start_time = time.perf_counter()

                try:
                    used_prefetch = False
                    if attempt == 1 and prefetched_state is not None and prefetched_state[0] == url:
                        prefetched_future = prefetched_state[1]
                        prefetched_state = None
                        product_data, processed_images = prefetched_future.result()
                        used_prefetch = True
                        logger.debug(f"[Prefetch] Использованы предзагруженные данные для: {url}")
                    else:
                        if prefetched_state is not None and prefetched_state[0] == url:
                            prefetched_state = None
                        product_data = self.parser.parse_item(
                            url,
                            fallback_driver=getattr(self.browser, "driver", None),
                        )
                        processed_images = self.prepare_images_fn(
                            product_data.downloaded_images,
                            self.cropped_folder,
                        )

                    parsed_product = product_data
                    if save_single_item_files:
                        save_product_to_txt(product_data, INFO_TXT_PATH)
                        save_product_to_json(product_data, INFO_JSON_PATH)

                    new_url = self.poster.publish(
                        product_data,
                        processed_images,
                        deactivate_original=deactivate_original,
                        auto_publish=auto_publish,
                    )

                    # Проверяем, не оказалась ли вкладка после заполнения на странице логина или капчи
                    post_issue = inspect_page_for_session_issue(getattr(self.browser, "driver", None))
                    if post_issue is not None:
                        raise _SessionIssuePauseSignal(post_issue)

                    if auto_publish and not new_url:
                        if not self._check_auth_non_destructive(auto_publish=True):
                            raise _SessionIssuePauseSignal("auth")
                        raise RuntimeError("Публикация не подтверждена: Shafa не вернула URL нового товара")

                    time_spent = round(time.perf_counter() - start_time, 2)
                    total_time += time_spent
                    measured_items += 1
                    success += 1
                    processed += 1
                    batch_filled_count += 1

                    my_item_id = extract_shafa_item_id(new_url)
                    resolved_donor_id = item_id
                    if not resolved_donor_id:
                        resolved_donor_id = extract_shafa_item_id(url)

                    resolved_title = title
                    raw_prod_title = getattr(product_data, "title", None)
                    if isinstance(raw_prod_title, str) and raw_prod_title.strip():
                        resolved_title = raw_prod_title.strip()

                    resolved_price = str(item.get("price", "") or "")
                    raw_prod_price = getattr(product_data, "price", None)
                    if raw_prod_price is not None and str(raw_prod_price).strip():
                        resolved_price = str(raw_prod_price).strip()

                    published_record = {
                        "donor_url": url,
                        "donor_item_id": resolved_donor_id,
                        "title": resolved_title,
                        "price": resolved_price,
                        "my_item_url": new_url,
                        "my_item_id": my_item_id,
                        "time_spent": time_spent,
                        "product": product_data,
                    }
                    published_items.append(published_record)

                    if on_item_success_fn is not None:
                        on_item_success_fn(
                            item=item,
                            new_url=new_url,
                            my_item_id=my_item_id,
                            time_spent=time_spent,
                            processed_images=processed_images,
                        )
                    if on_item_published_fn is not None:
                        on_item_published_fn(published_record)
                    break

                except _SessionIssuePauseSignal as pause_sig:
                    resumed = self._pause_for_user_resolution(
                        issue_type=pause_sig.issue_type,
                        use_secondary_monitor=use_secondary_monitor,
                        request_login_fn=request_login_fn,
                        on_session_issue_fn=on_session_issue_fn,
                    )
                    if resumed and attempt < max_attempts:
                        logger.info(f"🔄 Повторная попытка обработки товара после паузы: {url}")
                        continue
                    aborted_on_pause = True
                    stopped = True
                    break

                except Exception as err:
                    if detect_error_donor_unavailable(err):
                        if item_id:
                            logger.warning(
                                f"⏭️ Товар #{item_id} ({url}) уже продан/снят/404 у донора ({err}). "
                                f"Публикация отменена, статус → skipped / sold_or_deleted."
                            )
                        else:
                            logger.warning(
                                f"⏭️ Товар ({url}) уже продан/снят/404 у донора ({err}). Пропускаем без публикации."
                            )
                        skipped += 1
                        processed += 1
                        if on_item_skipped_fn is not None:
                            on_item_skipped_fn(item=item, reason=str(err), donor_sold=True)
                        break

                    detected_issue = inspect_page_for_session_issue(getattr(self.browser, "driver", None))
                    if detected_issue is None:
                        detected_issue = detect_error_session_issue(err)
                    if detected_issue is None:
                        if not self._check_auth_non_destructive(auto_publish=auto_publish):
                            detected_issue = "auth"

                    if detected_issue is not None:
                        resumed = self._pause_for_user_resolution(
                            issue_type=detected_issue,
                            use_secondary_monitor=use_secondary_monitor,
                            request_login_fn=request_login_fn,
                            on_session_issue_fn=on_session_issue_fn,
                        )
                        if resumed and attempt < max_attempts:
                            logger.info(f"🔄 Повторная попытка обработки товара после восстановления доступа: {url}")
                            continue
                        aborted_on_pause = True
                        stopped = True
                        break

                    time_spent = round(time.perf_counter() - start_time, 2)
                    if title:
                        err_label = title
                    else:
                        err_label = url
                    logger.error(f"❌ Ошибка обработки товара ({err_label}): {err}", exc_info=True)
                    failed += 1
                    processed += 1

                    failed_donor_id = item_id
                    if not failed_donor_id:
                        failed_donor_id = extract_shafa_item_id(url)

                    failed_title = title
                    if parsed_product is not None:
                        raw_parsed_title = getattr(parsed_product, "title", None)
                        if isinstance(raw_parsed_title, str) and raw_parsed_title.strip():
                            failed_title = raw_parsed_title.strip()

                    failed_items.append({
                        "donor_url": url,
                        "donor_item_id": failed_donor_id,
                        "title": failed_title,
                        "error": str(err),
                        "time_spent": time_spent,
                    })
                    if on_item_failed_fn is not None:
                        on_item_failed_fn(item=item, error=str(err), time_spent=time_spent)
                    break

            if aborted_on_pause:
                break

            if measured_items > 0:
                avg_time = round(total_time / measured_items, 2)
            else:
                avg_time = 0.0

            if on_progress_fn is not None:
                on_progress_fn(
                    processed=processed,
                    total=total_items_count,
                    success=success,
                    failed=failed,
                    avg_time=avg_time,
                )

            has_more_items = idx < (queue_len - 1)
            if should_stop_fn is not None and should_stop_fn():
                has_more_items = False

            if not has_more_items:
                continue

            # 2. Разбивка на пачки при выключенной автопубликации (auto_publish=False)
            paused_for_batch = False
            if (
                not auto_publish
                and self.manual_batch_size > 0
                and batch_filled_count >= self.manual_batch_size
            ):
                batch_filled_count = 0
                paused_for_batch = True
                logger.info(
                    f"⏸️ Заполнена пачка из {self.manual_batch_size} черновиков "
                    f"(обработано {processed}/{total_items_count}). Ожидание пользователя..."
                )
                if self.browser is not None:
                    self.browser.reveal_window(use_secondary_monitor=use_secondary_monitor)

                if on_batch_pause_fn is not None:
                    continue_next_batch = bool(
                        on_batch_pause_fn(processed, total_items_count, self.manual_batch_size)
                    )
                    if not continue_next_batch:
                        logger.info("Конвейер остановлен пользователем после проверки пачки черновиков.")
                        stopped = True
                        break

                    if not ensure_alive_tab_focused(self.browser):
                        logger.warning("Окно браузера было закрыто пользователем во время паузы. Перезапуск окна...")
                        self.browser.close()
                        self.browser.start()
                        self.poster.driver = self.browser.driver
                        self.poster.wait = self.browser.wait
                        self.poster._initial_tab_consumed = False

            # 3. Случайная антибан-пауза между товарами (параллельно предзагружаем следующий товар)
            if not paused_for_batch:
                if should_stop_fn is None or not should_stop_fn():
                    if prefetch_executor is not None and (idx + 1) < queue_len:
                        next_url = queue_items[idx + 1].get("url")
                        if next_url:
                            logger.debug(f"⚡ [Prefetch] Фоновая предзагрузка следующего товара: {next_url}")
                            prefetched_state = (
                                next_url,
                                prefetch_executor.submit(_prefetch_item_task, next_url),
                            )
                    self._sleep_antiban()

        if prefetch_executor is not None:
            prefetch_executor.shutdown(wait=False, cancel_futures=True)

        if measured_items > 0:
            final_avg_time = round(total_time / measured_items, 2)
        else:
            final_avg_time = 0.0

        return {
            "total": total_items_count,
            "processed": processed,
            "success": success,
            "failed": failed,
            "skipped": skipped,
            "avg_time": final_avg_time,
            "stopped": stopped,
            "authorized": True,
            "published_items": published_items,
            "failed_items": failed_items,
        }

    def run_manual_urls(
        self,
        urls: list[str],
        auto_publish: bool = False,
        deactivate_original: bool = False,
        use_secondary_monitor: bool = True,
        hidden_mode: bool = False,
        should_stop_fn=None,
        request_login_fn=None,
        on_session_issue_fn=None,
        on_batch_pause_fn=None,
        on_item_start_fn=None,
        on_progress_fn=None,
        on_item_published_fn=None,
    ) -> dict:
        """
        Запускает единый конвейер для списка ручных ссылок (Вкладка 1)
        с сохранением прогресса в state_manager.py.
        """
        state, pending_urls, skipped_count = prepare_manual_state(urls, state_path=self.state_path)
        total_all = len(state.get("urls", []))

        if skipped_count > 0:
            logger.info(
                f"⏭️ Восстановление прогресса Вкладки 1: пропущено уже выставленных ссылок — {skipped_count} шт., "
                f"осталось обработать — {len(pending_urls)} шт."
            )

        if on_progress_fn is not None and skipped_count > 0:
            on_progress_fn(
                processed=skipped_count,
                total=total_all,
                success=skipped_count,
                failed=0,
                avg_time=0.0,
            )

        queue_items = []
        for url in pending_urls:
            queue_items.append({
                "url": url,
                "item_id": None,
                "title": url,
            })

        def handle_success(
            item: dict,
            new_url: str,
            my_item_id: str,
            time_spent: float,
            processed_images: list = None,
        ):
            if auto_publish:
                manual_status = "success"
            else:
                manual_status = "filled_awaiting_manual"

            update_item_status(
                item["url"],
                manual_status,
                time_spent=time_spent,
                error=None,
                my_item_url=new_url,
                state_path=self.state_path,
            )
            if new_url:
                logger.info(f"OK ({time_spent}s) {new_url}")
            else:
                logger.info(f"OK ({time_spent}s) {item['url']}")

        def handle_failed(item: dict, error: str, time_spent: float):
            update_item_status(
                item["url"],
                "failed",
                time_spent=time_spent,
                error=error,
                state_path=self.state_path,
            )

        summary = self._run_queue(
            queue_items=queue_items,
            auto_publish=auto_publish,
            deactivate_original=deactivate_original,
            use_secondary_monitor=use_secondary_monitor,
            hidden_mode=hidden_mode,
            save_single_item_files=True,
            total_items_count=total_all,
            initial_processed=skipped_count,
            initial_success=skipped_count,
            should_stop_fn=should_stop_fn,
            request_login_fn=request_login_fn,
            on_session_issue_fn=on_session_issue_fn,
            on_batch_pause_fn=on_batch_pause_fn,
            on_item_start_fn=on_item_start_fn,
            on_item_success_fn=handle_success,
            on_item_failed_fn=handle_failed,
            on_progress_fn=on_progress_fn,
            on_item_published_fn=on_item_published_fn,
        )
        summary["skipped"] = skipped_count + summary.get("skipped", 0)

        if self.browser is not None and hidden_mode and not auto_publish and len(pending_urls) > 0:
            if summary.get("authorized", False):
                self.browser.reveal_window(use_secondary_monitor=use_secondary_monitor)

        return summary

    def run_profile_migration(
        self,
        username: str,
        batch_limit: int = None,
        auto_publish: bool = False,
        use_secondary_monitor: bool = True,
        hidden_mode: bool = False,
        should_stop_fn=None,
        request_login_fn=None,
        on_session_issue_fn=None,
        on_batch_pause_fn=None,
        on_item_start_fn=None,
        on_progress_fn=None,
        on_item_published_fn=None,
        category_key: str = None,
        selected_item_ids: list[str] = None,
        skip_scan: bool = False,
    ) -> dict:
        """
        Запускает единый конвейер для миграции очереди товаров профиля донора (Вкладка 2).
        Деактивация оригинала жестко отключена (deactivate_original=False).
        Поддерживает фильтрацию по category_key, строгому списку selected_item_ids и режим skip_scan.
        """
        if skip_scan:
            logger.info(f"📂 Перенос профиля '{username}' из сохранённой базы без повторного сканирования.")

        if selected_item_ids is not None:
            pending_items = self.profile_store.get_pending_items_by_ids(
                username,
                item_ids=selected_item_ids,
            )
            if batch_limit and batch_limit > 0:
                pending_items = pending_items[:batch_limit]
        elif (
            category_key is not None
            and str(category_key).strip() != ""
            and str(category_key).strip() != "__all__"
        ):
            pending_items = self.profile_store.get_pending_items_by_category(
                username,
                category_key=category_key,
                limit=batch_limit,
            )
        else:
            pending_items = self.profile_store.get_items_by_status(
                username,
                status="pending",
                limit=batch_limit,
            )
        total_items = len(pending_items)

        profile_data = self.profile_store.load_profile(username)
        active_published_slugs = {}
        for existing_id, existing_entry in profile_data.items():
            if not isinstance(existing_entry, dict):
                continue
            if existing_entry.get("status") != "published":
                continue
            if existing_entry.get("donor_state") != "active":
                continue
            existing_slug_source = existing_entry.get("slug") or existing_entry.get("url", "")
            existing_norm_slug = normalize_slug(existing_slug_source)
            if existing_norm_slug and len(existing_norm_slug) > 3:
                if existing_norm_slug not in active_published_slugs:
                    resolved_existing_id = existing_entry.get("item_id")
                    if resolved_existing_id is None or str(resolved_existing_id).strip() == "":
                        resolved_existing_id = existing_id
                    active_published_slugs[existing_norm_slug] = str(resolved_existing_id)

        filtered_pending_items = []
        pre_skipped_count = 0
        for item in pending_items:
            item_slug_source = item.get("slug") or item.get("url", "")
            item_norm_slug = normalize_slug(item_slug_source)
            if item_norm_slug and len(item_norm_slug) > 3 and item_norm_slug in active_published_slugs:
                existing_active_id = active_published_slugs[item_norm_slug]
                donor_item_id = item.get("item_id")
                dup_reason = f"Дубль по слагу с активным опубликованным товаром #{existing_active_id}"
                logger.info(
                    f"⏭️ Пропуск дубля по слагу: товар #{donor_item_id} ({item.get('url', '')}) "
                    f"совпадает по слагу с уже опубликованным активным #{existing_active_id}."
                )
                self.profile_store.mark_item_status(
                    username,
                    donor_item_id,
                    "skipped",
                    error=dup_reason,
                )
                pre_skipped_count += 1
            else:
                filtered_pending_items.append(item)

        if on_progress_fn is not None and pre_skipped_count > 0:
            on_progress_fn(
                processed=pre_skipped_count,
                total=total_items,
                success=0,
                failed=0,
                avg_time=0.0,
            )

        def handle_success(
            item: dict,
            new_url: str,
            my_item_id: str,
            time_spent: float,
            processed_images: list = None,
        ):
            donor_item_id = item["item_id"]
            computed_my_hashes = None
            if self._is_hash_images_on_publish_enabled():
                if processed_images:
                    local_hashes = compute_gallery_phashes_from_files(processed_images)
                    if local_hashes:
                        computed_my_hashes = local_hashes
                if not computed_my_hashes and new_url:
                    remote_hashes = get_gallery_phashes(new_url)
                    if remote_hashes:
                        computed_my_hashes = remote_hashes

            self.profile_store.mark_item_status(
                username,
                donor_item_id,
                "published",
                my_item_url=new_url,
                my_item_id=my_item_id,
                my_image_hashes=computed_my_hashes,
            )
            if my_item_id:
                logger.info(f"OK #{donor_item_id} -> #{my_item_id} ({time_spent}s) {new_url}")
            else:
                logger.info(f"OK #{donor_item_id} ({time_spent}s)")

        def handle_failed(item: dict, error: str, time_spent: float):
            donor_item_id = item["item_id"]
            self.profile_store.mark_item_status(
                username,
                donor_item_id,
                "failed",
                error=error,
            )

        def handle_skipped(item: dict, reason: str, donor_sold: bool = False):
            donor_item_id = item["item_id"]
            target_donor_state = None
            if donor_sold:
                target_donor_state = "sold_or_deleted"
            self.profile_store.mark_item_status(
                username,
                donor_item_id,
                "skipped",
                error=reason,
                donor_state=target_donor_state,
            )

        summary = self._run_queue(
            queue_items=filtered_pending_items,
            auto_publish=auto_publish,
            deactivate_original=False,
            use_secondary_monitor=use_secondary_monitor,
            hidden_mode=hidden_mode,
            save_single_item_files=False,
            total_items_count=total_items,
            initial_processed=pre_skipped_count,
            initial_success=0,
            should_stop_fn=should_stop_fn,
            request_login_fn=request_login_fn,
            on_session_issue_fn=on_session_issue_fn,
            on_batch_pause_fn=on_batch_pause_fn,
            on_item_start_fn=on_item_start_fn,
            on_item_success_fn=handle_success,
            on_item_failed_fn=handle_failed,
            on_progress_fn=on_progress_fn,
            on_item_skipped_fn=handle_skipped,
            on_item_published_fn=on_item_published_fn,
        )
        summary["skipped"] = pre_skipped_count + summary.get("skipped", 0)

        if self.browser is not None and hidden_mode and len(filtered_pending_items) > 0:
            if summary.get("authorized", False):
                self.browser.reveal_window(use_secondary_monitor=use_secondary_monitor)

        return summary
