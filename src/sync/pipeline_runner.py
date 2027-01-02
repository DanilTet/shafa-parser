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
from datetime import datetime
import os
import random
import re
import shutil
import tempfile
import time
import requests
from selenium.webdriver.common.by import By

import src.config as app_config
from src.api.shafa_graphql import ShafaGraphQLClient
from src.browser.manager import BrowserManager
from src.config import (
    CROPPED_FOLDER,
    HASH_IMAGES_ON_PUBLISH,
    INFO_JSON_PATH,
    INFO_TXT_PATH,
    MANUAL_BATCH_SIZE,
    PAUSE_BETWEEN_ITEMS_MAX,
    PAUSE_BETWEEN_ITEMS_MIN,
    SAVE_FOLDER,
    SELECTOR_AUTH_FORM_OR_PROFILE_XPATH,
    SELECTOR_AUTH_LOGIN_BUTTON_XPATH,
)
from src.publisher.api_poster import ShafaApiPoster
from src.publisher.poster import ShafaPoster, check_published_item_status, deactivate_my_item
from src.scraper.parser import DonorItemUnavailableError, ShafaParser
from src.scraper.profile_scanner import ProfileScanner
from src.sync.category_utils import (
    DEFAULT_CATEGORY_KEY,
    format_category_label,
    parse_category_from_url,
)
from src.sync.matching import normalize_slug
from src.sync.profile_store import (
    ProfileStore,
    load_my_items_meta,
    remove_my_item_meta,
    save_my_item_published_date,
)
from src.utils.file_utils import prepare_image_folder, save_product_to_json, save_product_to_txt
from src.utils.image_hash_utils import compute_gallery_phashes_from_files, get_gallery_phashes
from src.utils.image_utils import prepare_images_for_upload
from src.utils.logger import logger
from src.utils.state_manager import prepare_manual_state, update_item_status

_INITIAL_RUNNER_HASH_ON_PUBLISH_FLAG = HASH_IMAGES_ON_PUBLISH
POST_PUBLISH_STATUS_CHECK_DELAY = 1.5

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


def parse_published_at_datetime(raw_published_at) -> datetime | None:
    """
    Парсит дату публикации (ISO, 'YYYY-MM-DD HH:MM:SS', 'DD.MM.YYYY' и т.д.) в naive datetime.
    Возвращает None, если дата отсутствует или не распознана.
    """
    if raw_published_at is None:
        return None
    raw_text = str(raw_published_at).strip()
    if not raw_text:
        return None

    if " (" in raw_text:
        raw_text = raw_text.split(" (", 1)[0].strip()

    dmy_match = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})", raw_text)
    if dmy_match:
        try:
            return datetime(
                int(dmy_match.group(3)),
                int(dmy_match.group(2)),
                int(dmy_match.group(1)),
            )
        except ValueError:
            return None

    iso_candidate = raw_text
    if iso_candidate.endswith("Z"):
        iso_candidate = iso_candidate[:-1] + "+00:00"

    parsed_dt = None
    try:
        parsed_dt = datetime.fromisoformat(iso_candidate)
    except ValueError:
        parsed_dt = None

    if parsed_dt is None:
        ymd_match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", raw_text)
        if ymd_match:
            try:
                parsed_dt = datetime(
                    int(ymd_match.group(1)),
                    int(ymd_match.group(2)),
                    int(ymd_match.group(3)),
                )
            except ValueError:
                return None

    if parsed_dt is None:
        return None

    if parsed_dt.tzinfo is not None:
        parsed_dt = parsed_dt.replace(tzinfo=None)
    return parsed_dt


def format_short_published_date(raw_published_at) -> str:
    """
    Форматирует дату публикации (ISO, 'YYYY-MM-DD HH:MM:SS', 'DD.MM.YYYY' и т.д.)
    в короткий вид 'DD.MM.YYYY'. Возвращает пустую строку, если дата отсутствует.
    """
    parsed_dt = parse_published_at_datetime(raw_published_at)
    if parsed_dt is None:
        return ""
    return parsed_dt.strftime("%d.%m.%Y")


_LIVE_PUBLISHED_DATE_RE = re.compile(
    r"(?:Опубліковано|Опубликовано)(?:\s|&nbsp;|&#160;)+(\d{2}\.\d{2}\.\d{4})",
    flags=re.IGNORECASE,
)

_LIVE_LIKES_SPAN_RE = re.compile(
    r"(?:Подобається|Нравится)\s*:?\s*(?:</[^>]+>\s*)*<span[^>]*>\s*(\d+)\s*</span>",
    flags=re.IGNORECASE | re.DOTALL,
)

_LIVE_LIKES_PLAIN_RE = re.compile(
    r"(?:Подобається|Нравится)\s*:\s*(\d+)",
    flags=re.IGNORECASE,
)

_LIVE_STATS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "uk-UA,uk;q=0.9,ru-UA;q=0.8,ru;q=0.7,en;q=0.5",
}


def parse_my_item_live_stats_from_html(html: str) -> dict:
    """
    Извлекает из HTML карточки товара реальную дату публикации (Опубліковано / Опубликовано DD.MM.YYYY)
    и количество лайков (Подобається: / Нравится: -> следующий <span>).
    """
    result = {
        "published_date": "",
        "published_at": None,
        "likes_count": None,
    }
    if not html or not isinstance(html, str):
        return result

    date_match = _LIVE_PUBLISHED_DATE_RE.search(html)
    if date_match:
        dmy_str = date_match.group(1)
        result["published_date"] = dmy_str
        parts = dmy_str.split(".")
        if len(parts) == 3:
            result["published_at"] = f"{parts[2]}-{parts[1]}-{parts[0]}"

    likes_match = _LIVE_LIKES_SPAN_RE.search(html)
    if likes_match is None:
        likes_match = _LIVE_LIKES_PLAIN_RE.search(html)
    if likes_match is not None:
        try:
            likes_num = int(likes_match.group(1))
            if likes_num >= 0:
                result["likes_count"] = likes_num
        except (ValueError, TypeError):
            pass

    return result


def fetch_my_item_live_stats(url: str, cookies=None, timeout: float = 8.0) -> dict:
    """
    Загружает HTML карточки товара через requests.get и парсит реальную дату публикации и лайки.
    Возвращает {'published_date': str, 'published_at': str | None, 'likes_count': int | None}.
    """
    empty_res = {
        "published_date": "",
        "published_at": None,
        "likes_count": None,
    }
    if not url:
        return empty_res

    target_url = str(url).strip()
    if not target_url:
        return empty_res
    if target_url.startswith("/"):
        target_url = "https://shafa.ua" + target_url

    try:
        resp = requests.get(
            target_url,
            headers=_LIVE_STATS_HEADERS,
            cookies=cookies,
            timeout=timeout,
        )
        if getattr(resp, "status_code", 0) != 200:
            return empty_res
        raw_html = getattr(resp, "text", "")
        parsed = parse_my_item_live_stats_from_html(raw_html)
        if parsed.get("published_date") or parsed.get("published_at"):
            live_item_id = extract_shafa_item_id(target_url)
            if live_item_id:
                save_my_item_published_date(
                    live_item_id,
                    published_at=parsed.get("published_at"),
                    published_date=parsed.get("published_date"),
                    likes_count=parsed.get("likes_count"),
                )
        return parsed
    except Exception as err:
        logger.debug(f"fetch_my_item_live_stats({target_url}): {err}")
        return empty_res


_MY_ITEMS_DATES_GRAPHQL_QUERY = """
query GetMyProductsDates($first: Int!, $after: String) {
  viewer {
    products(first: $first, after: $after) {
      pageInfo {
        hasNextPage
        endCursor
      }
      edges {
        node {
          id
          createdAt
          likes
          isOutOfStock
        }
      }
    }
  }
}
""".strip()


def fetch_my_items_meta_via_graphql(cookies_path: str = None) -> dict:
    """
    Быстро (за 1-3 сек) подтягивает точные даты создания (createdAt) и лайки (likes)
    всех активных объявлений аккаунта через Shafa GraphQL API и сохраняет их в data/my_items_meta.json.
    При любой ошибке сети/авторизации возвращает пустой словарь для мягкого фоллбэка на локальную БД.
    """
    resolved_cookies = cookies_path
    if not resolved_cookies:
        resolved_cookies = os.path.join(app_config.DATA_DIR, "shafa_api_cookies.json")
    if not resolved_cookies or not os.path.isfile(resolved_cookies):
        return {}

    fetched_map = {}
    client = None
    try:
        client = ShafaGraphQLClient()
        client.load_cookies_from_file(resolved_cookies)

        after_cursor = None
        max_pages = 30
        for _page_idx in range(max_pages):
            variables = {"first": 100}
            if after_cursor:
                variables["after"] = after_cursor
            data = client._post_graphql(
                "GetMyProductsDates",
                _MY_ITEMS_DATES_GRAPHQL_QUERY,
                variables,
            )
            viewer_obj = data.get("viewer")
            if not isinstance(viewer_obj, dict):
                break
            prods_obj = viewer_obj.get("products")
            if not isinstance(prods_obj, dict):
                break
            edges = prods_obj.get("edges")
            if not isinstance(edges, list) or len(edges) == 0:
                break

            for edge in edges:
                if not isinstance(edge, dict):
                    continue
                node = edge.get("node")
                if not isinstance(node, dict):
                    continue
                if node.get("isOutOfStock") is True:
                    continue
                if node.get("isRejected") is True:
                    continue

                raw_node_status = str(node.get("status", "") or "").strip().lower()
                if "reject" in raw_node_status or "відхил" in raw_node_status or "отклон" in raw_node_status:
                    continue

                raw_pid = node.get("id")
                raw_created = node.get("createdAt")
                if raw_pid is None or not raw_created:
                    continue
                pid_str = str(raw_pid).strip()
                created_str = str(raw_created).strip()
                if not pid_str or len(created_str) < 10:
                    continue

                clean_iso = created_str[:19]
                dmy_str = f"{created_str[8:10]}.{created_str[5:7]}.{created_str[0:4]}"
                raw_likes = node.get("likes")
                likes_val = None
                if raw_likes is not None:
                    try:
                        parsed_likes = int(raw_likes)
                        if parsed_likes >= 0:
                            likes_val = parsed_likes
                    except (ValueError, TypeError):
                        likes_val = None

                save_my_item_published_date(
                    pid_str,
                    published_at=clean_iso,
                    published_date=dmy_str,
                    likes_count=likes_val,
                )
                fetched_map[pid_str] = {
                    "published_at": clean_iso,
                    "published_date": dmy_str,
                    "likes_count": likes_val,
                }

            page_info = prods_obj.get("pageInfo")
            if not isinstance(page_info, dict):
                break
            if not page_info.get("hasNextPage"):
                break
            next_cursor = page_info.get("endCursor")
            if not next_cursor:
                break
            after_cursor = next_cursor
            time.sleep(0.1)

        if fetched_map:
            logger.info(
                f"⚡ [GraphQL] Подтянуты точные даты и лайки для {len(fetched_map)} моих объявлений."
            )
    except Exception as err:
        logger.debug(f"fetch_my_items_meta_via_graphql: фоллбэк на локальный my_items_meta.json ({err})")
        return {}
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    return fetched_map


def summarize_my_active_categories(items: list[dict]) -> list[dict]:
    """
    Группирует список моих активных объявлений по category_key и возвращает сводку
    отсортированную по убыванию количества (при равенстве — по названию).
    """
    counts = {}
    labels = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        cat_key = item.get("category_key")
        if not cat_key:
            cat_key = DEFAULT_CATEGORY_KEY
        cat_label = item.get("category_label")
        if not cat_label:
            cat_label = format_category_label(cat_key)

        if cat_key in counts:
            counts[cat_key] += 1
        else:
            counts[cat_key] = 1
            labels[cat_key] = cat_label

    summary = []
    for cat_key, cnt in counts.items():
        if cnt > 0:
            summary.append({
                "category_key": cat_key,
                "category_label": labels[cat_key],
                "count": cnt,
            })

    summary.sort(key=lambda rec: (-rec["count"], rec["category_label"]))
    return summary


def filter_my_active_items(
    items: list[dict],
    category_key: str = None,
    item_ids: list[str] = None,
    limit: int = None,
) -> list[dict]:
    """
    Фильтрует отсортированный список моих активных объявлений по item_ids, category_key и limit.
    Если переданы item_ids — возвращает выбранные объявления строго в порядке item_ids.
    """
    if not items:
        return []

    if item_ids is not None:
        by_id = {}
        for entry in items:
            if not isinstance(entry, dict):
                continue
            eid = str(entry.get("item_id", "") or "").strip()
            if eid and eid not in by_id:
                by_id[eid] = entry

        selected = []
        seen = set()
        for raw_id in item_ids:
            if raw_id is None:
                continue
            sid = str(raw_id).strip()
            if not sid or sid in seen:
                continue
            seen.add(sid)
            if sid in by_id:
                selected.append(by_id[sid])

        if limit and limit > 0:
            return selected[:limit]
        return selected

    filter_by_cat = False
    target_key = None
    if category_key is not None:
        cleaned_key = str(category_key).strip().lower()
        if cleaned_key and cleaned_key != "__all__":
            filter_by_cat = True
            target_key = cleaned_key

    filtered = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        if filter_by_cat:
            entry_cat = str(entry.get("category_key", "") or "").strip().lower()
            if entry_cat != target_key:
                continue
        filtered.append(entry)

    if limit and limit > 0:
        return filtered[:limit]
    return filtered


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
        profile_scanner=None,
    ):
        self.browser = browser
        self.poster = poster
        self.parser = parser
        self.profile_scanner = profile_scanner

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

    def _get_request_cookies(self):
        """Извлекает cookies из API-сессии постера или активного браузера для HTTP-проверок."""
        poster = getattr(self, "poster", None)
        if poster is not None:
            api_poster = getattr(poster, "_api_poster", None)
            if api_poster is not None:
                api_client = getattr(api_poster, "client", None)
                api_session = getattr(api_client, "session", None)
                if api_session is not None:
                    session_cookies = getattr(api_session, "cookies", None)
                    if session_cookies is not None:
                        return session_cookies

        driver = getattr(self.browser, "driver", None)
        if driver is not None:
            get_cookies_fn = getattr(driver, "get_cookies", None)
            if callable(get_cookies_fn):
                try:
                    raw_cookies = get_cookies_fn()
                    if isinstance(raw_cookies, list) and len(raw_cookies) > 0:
                        cookies_dict = {}
                        for ck in raw_cookies:
                            if not isinstance(ck, dict):
                                continue
                            ck_name = ck.get("name")
                            ck_val = ck.get("value")
                            if ck_name is not None and ck_val is not None:
                                cookies_dict[str(ck_name)] = str(ck_val)
                        if cookies_dict:
                            return cookies_dict
                except Exception:
                    pass
        return None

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
        allow_duplicates: bool = False,
        on_item_rejected_fn=None,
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
        rejected_items = []

        if not queue_items:
            return {
                "total": total_items_count,
                "processed": processed,
                "success": success,
                "failed": failed,
                "skipped": skipped,
                "rejected": 0,
                "avg_time": 0.0,
                "stopped": False,
                "authorized": True,
                "published_items": published_items,
                "failed_items": failed_items,
                "rejected_items": rejected_items,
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
                "rejected": 0,
                "avg_time": 0.0,
                "stopped": True,
                "authorized": False,
                "published_items": published_items,
                "failed_items": failed_items,
                "rejected_items": rejected_items,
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

            if not allow_duplicates and self.profile_store is not None:
                find_dup_fn = getattr(self.profile_store, "find_published_duplicate", None)
                if callable(find_dup_fn):
                    check_donor_id = item.get("item_id")
                    if not check_donor_id:
                        check_donor_id = extract_shafa_item_id(item.get("url", ""))
                    if check_donor_id:
                        dup_info = find_dup_fn(check_donor_id, state_path=self.state_path)
                        if dup_info is not None:
                            dup_my_url = str(dup_info.get("my_item_url", "") or "").strip()
                            if not dup_my_url:
                                dup_my_url = str(dup_info.get("my_item_id", "") or "").strip()
                            logger.info(f"⏭️ Пропущено (дубль, уже опубликован: {dup_my_url})")
                            skipped += 1
                            processed += 1
                            if on_item_skipped_fn is not None:
                                on_item_skipped_fn(
                                    item=item,
                                    reason=f"Дубль, уже опубликован: {dup_my_url}",
                                    donor_sold=False,
                                )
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

                    if auto_publish and new_url:
                        if POST_PUBLISH_STATUS_CHECK_DELAY > 0:
                            time.sleep(POST_PUBLISH_STATUS_CHECK_DELAY)
                        published_status = check_published_item_status(
                            new_url,
                            cookies=self._get_request_cookies(),
                        )
                        if published_status == "rejected":
                            time_spent = round(time.perf_counter() - start_time, 2)
                            total_time += time_spent
                            measured_items += 1
                            processed += 1
                            logger.warning(f"⚠️ Товар отклонён Шафой (Відхилено): {new_url}")
                            rejected_record = {
                                "donor_url": url,
                                "donor_item_id": resolved_donor_id,
                                "title": resolved_title,
                                "price": resolved_price,
                                "my_item_url": new_url,
                                "my_item_id": my_item_id,
                                "status": "rejected",
                                "time_spent": time_spent,
                            }
                            rejected_items.append(rejected_record)
                            if on_item_rejected_fn is not None:
                                on_item_rejected_fn(
                                    item=item,
                                    new_url=new_url,
                                    my_item_id=my_item_id,
                                    time_spent=time_spent,
                                )
                            break

                    time_spent = round(time.perf_counter() - start_time, 2)
                    total_time += time_spent
                    measured_items += 1
                    success += 1
                    processed += 1
                    batch_filled_count += 1

                    if auto_publish and my_item_id:
                        save_my_item_published_date(my_item_id)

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

        run_state_label = "завершено"
        if stopped:
            run_state_label = "остановлено"

        logger.info("------------------------------------------------------------")
        logger.info(
            f"ИТОГО ({run_state_label}): обработано {processed}/{total_items_count} | "
            f"выставлено успешно: {success} | ошибок: {failed} | "
            f"пропущено: {skipped} | отклонено: {len(rejected_items)} | "
            f"среднее время: {final_avg_time}s"
        )
        logger.info("------------------------------------------------------------")

        return {
            "total": total_items_count,
            "processed": processed,
            "success": success,
            "failed": failed,
            "skipped": skipped,
            "rejected": len(rejected_items),
            "avg_time": final_avg_time,
            "stopped": stopped,
            "authorized": True,
            "published_items": published_items,
            "failed_items": failed_items,
            "rejected_items": rejected_items,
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
        allow_duplicates: bool = False,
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

        def handle_rejected(item: dict, new_url: str, my_item_id: str, time_spent: float):
            update_item_status(
                item["url"],
                "rejected",
                time_spent=time_spent,
                error="Відхилено Шафой",
                my_item_url=new_url,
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
            allow_duplicates=allow_duplicates,
            on_item_rejected_fn=handle_rejected,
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
        allow_duplicates: bool = False,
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

        def handle_rejected(item: dict, new_url: str, my_item_id: str, time_spent: float):
            donor_item_id = item["item_id"]
            self.profile_store.mark_item_status(
                username,
                donor_item_id,
                "rejected",
                error="Відхилено Шафой",
                my_item_url=new_url,
                my_item_id=my_item_id,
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
            allow_duplicates=allow_duplicates,
            on_item_rejected_fn=handle_rejected,
        )
        summary["skipped"] = pre_skipped_count + summary.get("skipped", 0)

        if self.browser is not None and hidden_mode and len(filtered_pending_items) > 0:
            if summary.get("authorized", False):
                self.browser.reveal_window(use_secondary_monitor=use_secondary_monitor)

        return summary

    def _deactivate_old_my_item(self, my_item_id, my_item_url) -> bool:
        """Снимает старое собственное объявление через poster.deactivate_my_item или deactivate_my_item."""
        has_id = my_item_id is not None and str(my_item_id).strip() != ""
        has_url = my_item_url is not None and str(my_item_url).strip() != ""
        if not has_id and not has_url:
            return True

        driver = getattr(self.browser, "driver", None)
        poster_deactivate = getattr(self.poster, "deactivate_my_item", None)
        if callable(poster_deactivate):
            return bool(poster_deactivate(driver, my_item_id, my_item_url))
        return bool(deactivate_my_item(driver, my_item_id, my_item_url))

    def run_profile_relist(
        self,
        username_or_url: str,
        category_key: str = None,
        limit: int = 5,
        headless: bool = True,
        use_secondary_monitor: bool = False,
        hidden_mode: bool = False,
        should_stop_fn=None,
        request_login_fn=None,
        on_session_issue_fn=None,
        on_item_start_fn=None,
        on_progress_fn=None,
    ) -> dict:
        """
        Конвейер перевыставления («Поднять старые товары»):
        1. Берёт limit самых старых published-товаров из ProfileStore.
        2. Для каждого товара проверяет и парсит карточку донора:
           - если донор продан / 404 — снимает старое объявление у себя, помечает товар как проданный и идёт дальше;
           - если донор активен — вызывает deactivate_my_item() для старого my_item_id,
             затем публикует товар заново через существующий poster и обновляет запись в профиле.
        3. Возвращает подробный отчёт (relisted_items, sold_removed_items, failed_items).
        """
        username = self.profile_store._clean_username(username_or_url)
        candidates = self.profile_store.get_oldest_published_items(
            username,
            category_key=category_key,
            limit=limit,
        )

        relisted_items = []
        sold_removed_items = []
        failed_items = []
        total_items = len(candidates)
        processed = 0
        total_time = 0.0
        measured_items = 0
        stopped = False

        if not candidates:
            return {
                "username": username,
                "category_key": category_key,
                "total": 0,
                "processed": 0,
                "relisted": 0,
                "sold_removed": 0,
                "failed": 0,
                "avg_time": 0.0,
                "stopped": False,
                "authorized": True,
                "relisted_items": relisted_items,
                "sold_removed_items": sold_removed_items,
                "failed_items": failed_items,
            }

        if not self._ensure_initial_authorization(
            hidden_mode=hidden_mode,
            use_secondary_monitor=use_secondary_monitor,
            request_login_fn=request_login_fn,
            auto_publish=True,
        ):
            return {
                "username": username,
                "category_key": category_key,
                "total": total_items,
                "processed": 0,
                "relisted": 0,
                "sold_removed": 0,
                "failed": 0,
                "avg_time": 0.0,
                "stopped": True,
                "authorized": False,
                "relisted_items": relisted_items,
                "sold_removed_items": sold_removed_items,
                "failed_items": failed_items,
            }

        queue_len = len(candidates)
        for idx, item in enumerate(candidates):
            if should_stop_fn is not None and should_stop_fn():
                logger.info("Конвейер перевыставления мягко остановлен пользователем.")
                stopped = True
                break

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

            donor_url = str(item.get("url", "") or "").strip()
            donor_item_id = str(item.get("item_id", "") or "").strip()
            if not donor_item_id:
                extracted_donor_id = extract_shafa_item_id(donor_url)
                if extracted_donor_id:
                    donor_item_id = extracted_donor_id

            old_my_item_id = item.get("my_item_id")
            old_my_item_url = item.get("my_item_url")
            title = str(item.get("title", "") or "").strip()

            if on_item_start_fn is not None:
                on_item_start_fn(item, processed + 1, total_items)

            logger.info(
                f"[Перевыставление {processed + 1}/{total_items}] "
                f"донор #{donor_item_id} (мой #{old_my_item_id})"
            )

            start_time = time.perf_counter()
            attempt = 0
            max_attempts = 2
            aborted_on_pause = False

            while attempt < max_attempts:
                attempt += 1
                try:
                    if not donor_url:
                        raise RuntimeError("У товара в профиле отсутствует URL донора")

                    # 1. Проверяем и парсим карточку донора
                    product_data = self.parser.parse_item(
                        donor_url,
                        fallback_driver=getattr(self.browser, "driver", None),
                    )
                    processed_images = self.prepare_images_fn(
                        product_data.downloaded_images,
                        self.cropped_folder,
                    )

                    # 2. Донор активен -> снимаем своё старое объявление
                    deactivated_ok = self._deactivate_old_my_item(old_my_item_id, old_my_item_url)
                    if not deactivated_ok:
                        raise RuntimeError(
                            f"Не удалось снять старое объявление #{old_my_item_id or old_my_item_url} "
                            "перед перевыставлением"
                        )

                    # 3. Публикуем товар заново через существующий poster
                    new_url = self.poster.publish(
                        product_data,
                        processed_images,
                        deactivate_original=False,
                        auto_publish=True,
                    )

                    post_issue = inspect_page_for_session_issue(getattr(self.browser, "driver", None))
                    if post_issue is not None:
                        raise _SessionIssuePauseSignal(post_issue)

                    if not new_url:
                        if not self._check_auth_non_destructive(auto_publish=True):
                            raise _SessionIssuePauseSignal("auth")
                        raise RuntimeError("Публикация не подтверждена: Shafa не вернула URL нового товара")

                    new_my_item_id = extract_shafa_item_id(new_url)
                    now_iso = datetime.now().isoformat(timespec="seconds")

                    if old_my_item_id:
                        remove_my_item_meta(old_my_item_id)
                    if new_my_item_id:
                        save_my_item_published_date(new_my_item_id, published_at=now_iso)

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

                    # 4. Обновляем запись в data/sync_profiles/<username>.json
                    self.profile_store.mark_item_status(
                        username,
                        donor_item_id,
                        "published",
                        my_item_url=new_url,
                        my_item_id=new_my_item_id,
                        my_image_hashes=computed_my_hashes,
                        donor_state="active",
                        published_at=now_iso,
                    )

                    resolved_title = title
                    raw_prod_title = getattr(product_data, "title", None)
                    if isinstance(raw_prod_title, str) and raw_prod_title.strip():
                        resolved_title = raw_prod_title.strip()

                    resolved_price = str(item.get("price", "") or "")
                    raw_prod_price = getattr(product_data, "price", None)
                    if raw_prod_price is not None and str(raw_prod_price).strip():
                        resolved_price = str(raw_prod_price).strip()

                    time_spent = round(time.perf_counter() - start_time, 2)
                    total_time += time_spent
                    measured_items += 1
                    processed += 1

                    relisted_items.append({
                        "donor_item_id": donor_item_id,
                        "donor_url": donor_url,
                        "title": resolved_title,
                        "price": resolved_price,
                        "old_my_item_id": old_my_item_id,
                        "old_my_item_url": old_my_item_url,
                        "my_item_id": new_my_item_id,
                        "my_item_url": new_url,
                        "published_at": now_iso,
                        "time_spent": time_spent,
                    })
                    logger.info(
                        f"♻️ Перевыставлено #{donor_item_id}: #{old_my_item_id} -> #{new_my_item_id} "
                        f"({time_spent}s) {new_url}"
                    )
                    break

                except _SessionIssuePauseSignal as pause_sig:
                    resumed = self._pause_for_user_resolution(
                        issue_type=pause_sig.issue_type,
                        use_secondary_monitor=use_secondary_monitor,
                        request_login_fn=request_login_fn,
                        on_session_issue_fn=on_session_issue_fn,
                    )
                    if resumed and attempt < max_attempts:
                        logger.info(f"🔄 Повтор перевыставления после паузы: {donor_url}")
                        continue
                    aborted_on_pause = True
                    stopped = True
                    break

                except Exception as err:
                    if detect_error_donor_unavailable(err):
                        logger.warning(
                            f"🗑 Донор #{donor_item_id} ({donor_url}) продан/404 ({err}). "
                            f"Снимаем старое объявление #{old_my_item_id} и помечаем проданным."
                        )
                        deactivated_ok = self._deactivate_old_my_item(old_my_item_id, old_my_item_url)
                        self.profile_store.mark_item_status(
                            username,
                            donor_item_id,
                            "skipped",
                            error=f"Донор продан/удалён при перевыставлении: {err}",
                            donor_state="sold_or_deleted",
                        )
                        processed += 1
                        sold_removed_items.append({
                            "donor_item_id": donor_item_id,
                            "donor_url": donor_url,
                            "title": title,
                            "old_my_item_id": old_my_item_id,
                            "old_my_item_url": old_my_item_url,
                            "deactivated": deactivated_ok,
                            "reason": str(err),
                        })
                        break

                    detected_issue = inspect_page_for_session_issue(getattr(self.browser, "driver", None))
                    if detected_issue is None:
                        detected_issue = detect_error_session_issue(err)
                    if detected_issue is None:
                        if not self._check_auth_non_destructive(auto_publish=True):
                            detected_issue = "auth"

                    if detected_issue is not None:
                        resumed = self._pause_for_user_resolution(
                            issue_type=detected_issue,
                            use_secondary_monitor=use_secondary_monitor,
                            request_login_fn=request_login_fn,
                            on_session_issue_fn=on_session_issue_fn,
                        )
                        if resumed and attempt < max_attempts:
                            logger.info(f"🔄 Повтор перевыставления после восстановления доступа: {donor_url}")
                            continue
                        aborted_on_pause = True
                        stopped = True
                        break

                    time_spent = round(time.perf_counter() - start_time, 2)
                    logger.error(
                        f"❌ Ошибка перевыставления #{donor_item_id} ({donor_url}): {err}",
                        exc_info=True,
                    )
                    processed += 1
                    failed_items.append({
                        "donor_item_id": donor_item_id,
                        "donor_url": donor_url,
                        "title": title,
                        "old_my_item_id": old_my_item_id,
                        "old_my_item_url": old_my_item_url,
                        "error": str(err),
                        "time_spent": time_spent,
                    })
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
                    total=total_items,
                    success=len(relisted_items),
                    failed=len(failed_items),
                    avg_time=avg_time,
                )

            has_more = idx < (queue_len - 1)
            if should_stop_fn is not None and should_stop_fn():
                has_more = False
            if has_more:
                self._sleep_antiban()

        if measured_items > 0:
            final_avg_time = round(total_time / measured_items, 2)
        else:
            final_avg_time = 0.0

        return {
            "username": username,
            "category_key": category_key,
            "total": total_items,
            "processed": processed,
            "relisted": len(relisted_items),
            "sold_removed": len(sold_removed_items),
            "failed": len(failed_items),
            "avg_time": final_avg_time,
            "stopped": stopped,
            "authorized": True,
            "relisted_items": relisted_items,
            "sold_removed_items": sold_removed_items,
            "failed_items": failed_items,
        }

    def scan_my_active_items(
        self,
        headless: bool = True,
        use_secondary_monitor: bool = False,
        hidden_mode: bool = False,
        request_login_fn=None,
    ) -> list[dict]:
        """
        Парсит список активных объявлений напрямую из моего кабинета /uk/my/clothes
        (item_id, url, title, price, category_key, category_label)
        и сортирует от самых старых к новым (по возрастанию числового item_id,
        а при нечисловом ID — в обратном порядке с конца витрины).
        """
        if not self._ensure_initial_authorization(
            hidden_mode=hidden_mode,
            use_secondary_monitor=use_secondary_monitor,
            request_login_fn=request_login_fn,
            auto_publish=False,
        ):
            raise RuntimeError("Требуется авторизация на Shafa.ua для сканирования /uk/my/clothes")

        driver = getattr(self.browser, "driver", None)
        if driver is None:
            raise RuntimeError("Драйвер браузера не запущен для сканирования /uk/my/clothes")

        scanner = self.profile_scanner
        if scanner is None:
            scanner = ProfileScanner()

        raw_listings = scanner.scan_target_account_listings(driver)
        if not raw_listings:
            return []

        api_meta_map = {}
        try:
            api_meta_map = fetch_my_items_meta_via_graphql()
        except Exception as err:
            logger.debug(f"scan_my_active_items: GraphQL meta fallback ({err})")
            api_meta_map = {}

        meta_map = load_my_items_meta()
        if isinstance(api_meta_map, dict):
            for meta_pid, meta_val in api_meta_map.items():
                if isinstance(meta_val, dict):
                    meta_map[str(meta_pid)] = meta_val

        enriched = []
        seen_ids = set()
        for orig_idx, raw in enumerate(raw_listings):
            if not isinstance(raw, dict):
                continue

            if raw.get("is_rejected") is True:
                continue
            raw_status_parts = []
            for status_key in ("status", "state", "moderation_status", "badge"):
                raw_st_val = raw.get(status_key)
                if raw_st_val is not None:
                    raw_status_parts.append(str(raw_st_val).strip().lower())
            is_rejected_entry = False
            for st_text in raw_status_parts:
                if "reject" in st_text or "відхил" in st_text or "отклон" in st_text:
                    is_rejected_entry = True
                    break
            if is_rejected_entry:
                continue

            url_str = str(raw.get("url", "") or "").strip()
            if url_str.startswith("/"):
                url_str = "https://shafa.ua" + url_str

            raw_id = raw.get("item_id")
            if raw_id is not None and str(raw_id).strip() != "":
                item_id_str = str(raw_id).strip()
            else:
                extracted_id = extract_shafa_item_id(url_str)
                if extracted_id:
                    item_id_str = str(extracted_id)
                else:
                    item_id_str = ""

            if not item_id_str or item_id_str in seen_ids:
                continue
            seen_ids.add(item_id_str)

            title_str = str(raw.get("title", "") or "").strip()
            raw_price = raw.get("price")
            if raw_price is not None:
                price_str = str(raw_price).strip()
            else:
                price_str = ""

            image_url_str = str(raw.get("image_url", "") or "").strip()

            raw_likes = raw.get("likes_count")
            likes_val = None
            if raw_likes is not None and str(raw_likes).strip() != "":
                try:
                    parsed_likes = int(raw_likes)
                    if parsed_likes >= 0:
                        likes_val = parsed_likes
                except (ValueError, TypeError):
                    likes_val = None

            raw_pub_at = raw.get("published_at")
            if raw_pub_at is not None and str(raw_pub_at).strip() != "":
                pub_at_str = str(raw_pub_at).strip()
            else:
                pub_at_str = None

            short_date_str = str(raw.get("published_date", "") or "").strip()

            meta_entry = meta_map.get(item_id_str)
            if isinstance(meta_entry, dict):
                meta_status_low = str(meta_entry.get("status", "") or "").strip().lower()
                if (
                    meta_entry.get("is_rejected") is True
                    or "reject" in meta_status_low
                    or "відхил" in meta_status_low
                    or "отклон" in meta_status_low
                ):
                    continue
                if not pub_at_str:
                    meta_pub_at = meta_entry.get("published_at")
                    if meta_pub_at is not None and str(meta_pub_at).strip() != "":
                        pub_at_str = str(meta_pub_at).strip()
                if not short_date_str:
                    meta_pub_date = meta_entry.get("published_date")
                    if meta_pub_date is not None and str(meta_pub_date).strip() != "":
                        short_date_str = str(meta_pub_date).strip()
                if likes_val is None and meta_entry.get("likes_count") is not None:
                    try:
                        meta_likes = int(meta_entry.get("likes_count"))
                        if meta_likes >= 0:
                            likes_val = meta_likes
                    except (ValueError, TypeError):
                        pass

            parsed_dt = parse_published_at_datetime(pub_at_str)
            if parsed_dt is None and short_date_str:
                parsed_dt = parse_published_at_datetime(short_date_str)
            if not short_date_str and parsed_dt is not None:
                short_date_str = parsed_dt.strftime("%d.%m.%Y")

            cat_key, cat_label = parse_category_from_url(url_str, title=title_str)

            if item_id_str.isdigit():
                id_secondary = (0, int(item_id_str), "")
            else:
                id_secondary = (1, 0, item_id_str)

            # Если реальная дата публикации известна — сортируем по дате по возрастанию
            # (с item_id как вторичным ключом); без даты — строго по возрастанию числового item_id.
            if parsed_dt is not None:
                sort_key = (0, parsed_dt, id_secondary, -orig_idx)
            else:
                sort_key = (1, datetime.max, id_secondary, -orig_idx)

            enriched.append((
                sort_key,
                {
                    "item_id": item_id_str,
                    "url": url_str,
                    "title": title_str,
                    "price": price_str,
                    "image_url": image_url_str,
                    "likes_count": likes_val,
                    "published_at": pub_at_str,
                    "published_date": short_date_str,
                    "category_key": cat_key,
                    "category_label": cat_label,
                },
            ))

        enriched.sort(key=lambda pair: pair[0])

        result = []
        for _sort_key, entry in enriched:
            result.append(entry)

        logger.info(f"📋 Просканировано моих активных объявлений (/uk/my/clothes): {len(result)} шт.")
        return result

    def run_my_relist(
        self,
        item_ids: list[str] = None,
        category_key: str = None,
        limit: int = 5,
        headless: bool = True,
        my_items: list[dict] = None,
        use_secondary_monitor: bool = False,
        hidden_mode: bool = False,
        should_stop_fn=None,
        request_login_fn=None,
        on_session_issue_fn=None,
        on_item_start_fn=None,
        on_progress_fn=None,
    ) -> dict:
        """
        Перевыставление моих активных объявлений напрямую с моей старой карточки:
        1. Берёт my_items (или сканирует /uk/my/clothes через scan_my_active_items).
        2. Отбирает нужные товары по item_ids или по category_key + limit самых старых.
        3. Для каждого товара:
           - парсит данные (фото, название, описание, цена, бренд, размер, цвета, характеристики)
             прямо с моей старой карточки;
           - снимает/удаляет старую карточку через deactivate_my_item();
           - публикует товар заново через poster.publish(..., auto_publish=True);
           - если старый my_item_id числится в каком-либо data/sync_profiles/*.json,
             обновляет там my_item_id, my_item_url и published_at (ISO).
        """
        relisted_items = []
        failed_items = []
        rejected_items = []
        updated_profiles_all = []
        updated_profiles_seen = set()

        if my_items is None:
            try:
                source_items = self.scan_my_active_items(
                    headless=headless,
                    use_secondary_monitor=use_secondary_monitor,
                    hidden_mode=hidden_mode,
                    request_login_fn=request_login_fn,
                )
            except RuntimeError as auth_err:
                if "авторизац" in str(auth_err).lower():
                    return {
                        "category_key": category_key,
                        "total": 0,
                        "processed": 0,
                        "relisted": 0,
                        "failed": 0,
                        "rejected": 0,
                        "avg_time": 0.0,
                        "stopped": True,
                        "authorized": False,
                        "relisted_items": relisted_items,
                        "failed_items": failed_items,
                        "rejected_items": rejected_items,
                        "updated_profiles": updated_profiles_all,
                    }
                raise
        else:
            source_items = list(my_items)

        candidates = filter_my_active_items(
            source_items,
            category_key=category_key,
            item_ids=item_ids,
            limit=limit,
        )

        total_items = len(candidates)
        processed = 0
        total_time = 0.0
        measured_items = 0
        stopped = False

        if not candidates:
            return {
                "category_key": category_key,
                "total": 0,
                "processed": 0,
                "relisted": 0,
                "failed": 0,
                "rejected": 0,
                "avg_time": 0.0,
                "stopped": False,
                "authorized": True,
                "relisted_items": relisted_items,
                "failed_items": failed_items,
                "rejected_items": rejected_items,
                "updated_profiles": updated_profiles_all,
            }

        if not self._ensure_initial_authorization(
            hidden_mode=hidden_mode,
            use_secondary_monitor=use_secondary_monitor,
            request_login_fn=request_login_fn,
            auto_publish=True,
        ):
            return {
                "category_key": category_key,
                "total": total_items,
                "processed": 0,
                "relisted": 0,
                "failed": 0,
                "rejected": 0,
                "avg_time": 0.0,
                "stopped": True,
                "authorized": False,
                "relisted_items": relisted_items,
                "failed_items": failed_items,
                "rejected_items": rejected_items,
                "updated_profiles": updated_profiles_all,
            }

        queue_len = len(candidates)
        for idx, item in enumerate(candidates):
            if should_stop_fn is not None and should_stop_fn():
                logger.info("Перевыставление моих товаров мягко остановлено пользователем.")
                stopped = True
                break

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

            old_my_item_url = str(item.get("url", "") or "").strip()
            old_my_item_id = str(item.get("item_id", "") or "").strip()
            if not old_my_item_id:
                extracted_old_id = extract_shafa_item_id(old_my_item_url)
                if extracted_old_id:
                    old_my_item_id = extracted_old_id

            title = str(item.get("title", "") or "").strip()

            if on_item_start_fn is not None:
                on_item_start_fn(item, processed + 1, total_items)

            logger.info(
                f"[Перевыставление {processed + 1}/{total_items}] "
                f"мой товар #{old_my_item_id} ({old_my_item_url})"
            )

            start_time = time.perf_counter()
            attempt = 0
            max_attempts = 2
            aborted_on_pause = False

            while attempt < max_attempts:
                attempt += 1
                try:
                    if not old_my_item_url:
                        raise RuntimeError("У выбранного товара отсутствует URL карточки")

                    # 1. Парсим данные прямо с моей старой карточки
                    product_data = self.parser.parse_item(
                        old_my_item_url,
                        fallback_driver=getattr(self.browser, "driver", None),
                    )
                    processed_images = self.prepare_images_fn(
                        product_data.downloaded_images,
                        self.cropped_folder,
                    )

                    # 2. Строго снимаем/удаляем старую карточку; без успешного снятия новую не публикуем
                    deactivated_ok = False
                    if old_my_item_id or old_my_item_url:
                        deactivated_ok = self._deactivate_old_my_item(old_my_item_id, old_my_item_url)
                    if deactivated_ok is not True:
                        deact_err = (
                            f"Не удалось снять старую карточку #{old_my_item_id or old_my_item_url} "
                            "перед перевыставлением — публикация новой копии отменена во избежание дубля"
                        )
                        logger.error(f"❌ {deact_err}")
                        time_spent = round(time.perf_counter() - start_time, 2)
                        processed += 1
                        failed_items.append({
                            "donor_url": old_my_item_url,
                            "old_my_item_id": old_my_item_id,
                            "old_my_item_url": old_my_item_url,
                            "title": title,
                            "error": deact_err,
                            "time_spent": time_spent,
                        })
                        break

                    # 3. Публикуем товар заново
                    new_url = self.poster.publish(
                        product_data,
                        processed_images,
                        deactivate_original=False,
                        auto_publish=True,
                    )

                    post_issue = inspect_page_for_session_issue(getattr(self.browser, "driver", None))
                    if post_issue is not None:
                        raise _SessionIssuePauseSignal(post_issue)

                    if not new_url:
                        if not self._check_auth_non_destructive(auto_publish=True):
                            raise _SessionIssuePauseSignal("auth")
                        raise RuntimeError("Публикация не подтверждена: Shafa не вернула URL нового товара")

                    new_my_item_id = extract_shafa_item_id(new_url)

                    resolved_title = title
                    raw_prod_title = getattr(product_data, "title", None)
                    if isinstance(raw_prod_title, str) and raw_prod_title.strip():
                        resolved_title = raw_prod_title.strip()

                    resolved_price = str(item.get("price", "") or "")
                    raw_prod_price = getattr(product_data, "price", None)
                    if raw_prod_price is not None and str(raw_prod_price).strip():
                        resolved_price = str(raw_prod_price).strip()

                    if POST_PUBLISH_STATUS_CHECK_DELAY > 0:
                        time.sleep(POST_PUBLISH_STATUS_CHECK_DELAY)
                    relist_status = check_published_item_status(
                        new_url,
                        cookies=self._get_request_cookies(),
                    )
                    if relist_status == "rejected":
                        time_spent = round(time.perf_counter() - start_time, 2)
                        total_time += time_spent
                        measured_items += 1
                        processed += 1
                        logger.warning(f"⚠️ Товар отклонён Шафой (Відхилено): {new_url}")
                        rejected_items.append({
                            "title": resolved_title,
                            "price": resolved_price,
                            "old_my_item_id": old_my_item_id,
                            "old_my_item_url": old_my_item_url,
                            "my_item_id": new_my_item_id,
                            "my_item_url": new_url,
                            "donor_url": old_my_item_url,
                            "status": "rejected",
                            "time_spent": time_spent,
                        })
                        break

                    now_iso = datetime.now().isoformat(timespec="seconds")

                    if old_my_item_id:
                        remove_my_item_meta(old_my_item_id)
                    if new_my_item_id:
                        save_my_item_published_date(new_my_item_id, published_at=now_iso)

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

                    # 4. Синхронизируем my_item_id / my_item_url / published_at во всех data/sync_profiles/*.json
                    synced_profiles = self.profile_store.update_my_item_across_profiles(
                        old_my_item_id=old_my_item_id,
                        new_my_item_id=new_my_item_id,
                        new_my_item_url=new_url,
                        published_at=now_iso,
                        my_image_hashes=computed_my_hashes,
                    )
                    for prof_name in synced_profiles:
                        if prof_name not in updated_profiles_seen:
                            updated_profiles_seen.add(prof_name)
                            updated_profiles_all.append(prof_name)

                    time_spent = round(time.perf_counter() - start_time, 2)
                    total_time += time_spent
                    measured_items += 1
                    processed += 1

                    relisted_items.append({
                        "title": resolved_title,
                        "price": resolved_price,
                        "old_my_item_id": old_my_item_id,
                        "old_my_item_url": old_my_item_url,
                        "my_item_id": new_my_item_id,
                        "my_item_url": new_url,
                        "donor_url": old_my_item_url,
                        "published_at": now_iso,
                        "synced_profiles": synced_profiles,
                        "time_spent": time_spent,
                    })
                    logger.info(
                        f"♻️ Перевыставлен мой товар #{old_my_item_id} -> #{new_my_item_id} "
                        f"({time_spent}s) {new_url}"
                    )
                    break

                except _SessionIssuePauseSignal as pause_sig:
                    resumed = self._pause_for_user_resolution(
                        issue_type=pause_sig.issue_type,
                        use_secondary_monitor=use_secondary_monitor,
                        request_login_fn=request_login_fn,
                        on_session_issue_fn=on_session_issue_fn,
                    )
                    if resumed and attempt < max_attempts:
                        logger.info(f"🔄 Повтор перевыставления после паузы: {old_my_item_url}")
                        continue
                    aborted_on_pause = True
                    stopped = True
                    break

                except Exception as err:
                    detected_issue = inspect_page_for_session_issue(getattr(self.browser, "driver", None))
                    if detected_issue is None:
                        detected_issue = detect_error_session_issue(err)
                    if detected_issue is None:
                        if not self._check_auth_non_destructive(auto_publish=True):
                            detected_issue = "auth"

                    if detected_issue is not None:
                        resumed = self._pause_for_user_resolution(
                            issue_type=detected_issue,
                            use_secondary_monitor=use_secondary_monitor,
                            request_login_fn=request_login_fn,
                            on_session_issue_fn=on_session_issue_fn,
                        )
                        if resumed and attempt < max_attempts:
                            logger.info(f"🔄 Повтор перевыставления после восстановления доступа: {old_my_item_url}")
                            continue
                        aborted_on_pause = True
                        stopped = True
                        break

                    time_spent = round(time.perf_counter() - start_time, 2)
                    logger.error(
                        f"❌ Ошибка перевыставления моего товара #{old_my_item_id} ({old_my_item_url}): {err}",
                        exc_info=True,
                    )
                    processed += 1
                    failed_items.append({
                        "donor_url": old_my_item_url,
                        "old_my_item_id": old_my_item_id,
                        "old_my_item_url": old_my_item_url,
                        "title": title,
                        "error": str(err),
                        "time_spent": time_spent,
                    })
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
                    total=total_items,
                    success=len(relisted_items),
                    failed=len(failed_items),
                    avg_time=avg_time,
                )

            has_more = idx < (queue_len - 1)
            if should_stop_fn is not None and should_stop_fn():
                has_more = False
            if has_more:
                self._sleep_antiban()

        if measured_items > 0:
            final_avg_time = round(total_time / measured_items, 2)
        else:
            final_avg_time = 0.0

        relist_state_label = "завершено"
        if stopped:
            relist_state_label = "остановлено"

        logger.info("------------------------------------------------------------")
        logger.info(
            f"ИТОГО перевыставление ({relist_state_label}): обработано {processed}/{total_items} | "
            f"перевыставлено успешно: {len(relisted_items)} | ошибок: {len(failed_items)} | "
            f"отклонено: {len(rejected_items)} | среднее время: {final_avg_time}s"
        )
        logger.info("------------------------------------------------------------")

        return {
            "category_key": category_key,
            "total": total_items,
            "processed": processed,
            "relisted": len(relisted_items),
            "failed": len(failed_items),
            "rejected": len(rejected_items),
            "avg_time": final_avg_time,
            "stopped": stopped,
            "authorized": True,
            "relisted_items": relisted_items,
            "failed_items": failed_items,
            "rejected_items": rejected_items,
            "updated_profiles": updated_profiles_all,
        }


def _extract_isolated_request_cookies(gql_client, browser):
    """Извлекает cookies строго из изолированного API-клиента или изолированного браузера."""
    if gql_client is not None:
        api_session = getattr(gql_client, "session", None)
        if api_session is not None:
            session_cookies = getattr(api_session, "cookies", None)
            if session_cookies is not None and len(session_cookies) > 0:
                return session_cookies

    driver = getattr(browser, "driver", None)
    if driver is not None:
        get_cookies_fn = getattr(driver, "get_cookies", None)
        if callable(get_cookies_fn):
            try:
                raw_cookies = get_cookies_fn()
                if isinstance(raw_cookies, list) and len(raw_cookies) > 0:
                    cookies_dict = {}
                    for ck in raw_cookies:
                        if not isinstance(ck, dict):
                            continue
                        ck_name = ck.get("name")
                        ck_val = ck.get("value")
                        if ck_name is not None and ck_val is not None:
                            cookies_dict[str(ck_name)] = str(ck_val)
                    if cookies_dict:
                        return cookies_dict
            except Exception:
                pass
    return None


def run_isolated_relist_by_urls(
    urls: list[str],
    chrome_profile_dir: str,
    cookies_file: str,
    headless: bool = True,
    should_stop_fn=None,
    on_item_start_fn=None,
    pause_min: float = PAUSE_BETWEEN_ITEMS_MIN,
    pause_max: float = PAUSE_BETWEEN_ITEMS_MAX,
) -> dict:
    """
    Полностью изолированное перевыставление списка ссылок для отдельного аккаунта:
    - работает строго через переданные chrome_profile_dir и cookies_file;
    - НЕ читает и НЕ изменяет data/sync_profiles/*.json, data/state.json и data/my_items_meta.json;
    - для каждой ссылки: парсит товар -> снимает старое объявление (если не снялось — не публикует дубль)
      -> публикует новое -> проверяет статус через check_published_item_status() на «Відхилено»
      -> возвращает отчёт с новыми ссылками, отклонёнными и ошибками.
    """
    resolved_profile_dir = ""
    if chrome_profile_dir is not None:
        resolved_profile_dir = str(chrome_profile_dir).strip()

    resolved_cookies_file = ""
    if cookies_file is not None:
        resolved_cookies_file = str(cookies_file).strip()

    if not resolved_profile_dir:
        raise ValueError("chrome_profile_dir обязателен для изолированного перевыставления")
    if not resolved_cookies_file:
        raise ValueError("cookies_file обязателен для изолированного перевыставления")

    cleaned_urls = []
    seen_keys = set()
    if urls:
        for raw_url in urls:
            if raw_url is None:
                continue
            url_text = str(raw_url).strip()
            if not url_text:
                continue
            item_id_key = extract_shafa_item_id(url_text)
            if item_id_key:
                dedup_key = f"id:{item_id_key}"
            else:
                dedup_key = f"url:{url_text}"
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            cleaned_urls.append(url_text)

    relisted_items = []
    rejected_items = []
    failed_items = []
    total_items = len(cleaned_urls)
    processed = 0
    total_time = 0.0
    measured_items = 0
    stopped = False

    if total_items == 0:
        return {
            "total": 0,
            "processed": 0,
            "relisted": 0,
            "rejected": 0,
            "failed": 0,
            "avg_time": 0.0,
            "stopped": False,
            "authorized": True,
            "relisted_items": relisted_items,
            "rejected_items": rejected_items,
            "failed_items": failed_items,
        }

    browser = None
    parser = None
    gql_client = None
    isolated_cropped_folder = None

    try:
        prepare_image_folder(SAVE_FOLDER)
        isolated_cropped_folder = tempfile.mkdtemp(prefix="shafa_isolated_crop_")

        gql_client = ShafaGraphQLClient(
            cookies_path=resolved_cookies_file,
            auto_load_cookies=True,
        )
        api_poster = ShafaApiPoster(client=gql_client)

        raw_pub_mode = getattr(app_config, "PUBLISHER_MODE", "api")
        if raw_pub_mode:
            publisher_mode = str(raw_pub_mode).strip().lower()
        else:
            publisher_mode = "api"
        auto_start_browser = publisher_mode != "api"

        browser = BrowserManager(
            use_secondary_monitor=False,
            hidden_mode=False,
            profile_path=resolved_profile_dir,
            auto_start=auto_start_browser,
            headless=headless,
        )
        poster = ShafaPoster(
            use_secondary_monitor=False,
            hidden_mode=False,
            browser_manager=browser,
            headless=headless,
            api_poster=api_poster,
        )
        parser = ShafaParser()

        is_authorized = False
        api_auth_fn = getattr(poster, "is_api_authorized", None)
        if callable(api_auth_fn) and api_auth_fn():
            is_authorized = True
        else:
            if getattr(browser, "driver", None) is None:
                start_fn = getattr(browser, "start", None)
                if callable(start_fn):
                    start_fn()
            if browser.is_authorized():
                is_authorized = True
                driver_now = getattr(browser, "driver", None)
                if driver_now is not None:
                    try:
                        gql_client.sync_cookies_from_driver(driver_now, save_to_file=True)
                    except Exception as sync_err:
                        logger.debug(
                            f"[Изолированный режим] Не удалось обновить cookies из Chrome: {sync_err}"
                        )

        if not is_authorized:
            logger.error(
                f"[Изолированный режим] Авторизация не подтверждена "
                f"(profile={resolved_profile_dir}, cookies={resolved_cookies_file})."
            )
            return {
                "total": total_items,
                "processed": 0,
                "relisted": 0,
                "rejected": 0,
                "failed": 0,
                "avg_time": 0.0,
                "stopped": True,
                "authorized": False,
                "relisted_items": relisted_items,
                "rejected_items": rejected_items,
                "failed_items": failed_items,
            }

        for idx, target_url in enumerate(cleaned_urls):
            if should_stop_fn is not None and should_stop_fn():
                logger.info("[Изолированный режим] Перевыставление мягко остановлено.")
                stopped = True
                break

            pre_issue = inspect_page_for_session_issue(getattr(browser, "driver", None))
            if pre_issue is not None:
                logger.warning(
                    f"[Изолированный режим] Обнаружена проблема сессии ({pre_issue}), остановка."
                )
                stopped = True
                break

            old_item_id = extract_shafa_item_id(target_url)
            if on_item_start_fn is not None:
                on_item_start_fn(target_url, processed + 1, total_items)

            logger.info(
                f"[Изолированный режим {processed + 1}/{total_items}] Перевыставление: {target_url}"
            )

            start_time = time.perf_counter()
            resolved_title = ""
            resolved_price = ""

            try:
                # 1. Парсим карточку товара
                product_data = parser.parse_item(
                    target_url,
                    fallback_driver=getattr(browser, "driver", None),
                )
                raw_prod_title = getattr(product_data, "title", None)
                if isinstance(raw_prod_title, str) and raw_prod_title.strip():
                    resolved_title = raw_prod_title.strip()
                raw_prod_price = getattr(product_data, "price", None)
                if raw_prod_price is not None and str(raw_prod_price).strip():
                    resolved_price = str(raw_prod_price).strip()

                processed_images = prepare_images_for_upload(
                    product_data.downloaded_images,
                    isolated_cropped_folder,
                )

                # 2. Снимаем старое объявление; если не снялось — новую копию не публикуем
                deactivated_ok = False
                poster_deactivate = getattr(poster, "deactivate_my_item", None)
                active_driver = getattr(browser, "driver", None)
                if callable(poster_deactivate):
                    deactivated_ok = bool(
                        poster_deactivate(active_driver, old_item_id, target_url)
                    )
                else:
                    deactivated_ok = bool(
                        deactivate_my_item(active_driver, old_item_id, target_url)
                    )

                if deactivated_ok is not True:
                    if old_item_id:
                        item_label = f"#{old_item_id}"
                    else:
                        item_label = target_url
                    deact_err = (
                        f"Не удалось снять старое объявление {item_label} "
                        "перед перевыставлением — публикация новой копии отменена во избежание дубля"
                    )
                    logger.error(f"[Изолированный режим] {deact_err}")
                    time_spent = round(time.perf_counter() - start_time, 2)
                    processed += 1
                    failed_items.append({
                        "donor_url": target_url,
                        "old_my_item_id": old_item_id,
                        "old_my_item_url": target_url,
                        "title": resolved_title,
                        "price": resolved_price,
                        "error": deact_err,
                        "time_spent": time_spent,
                    })
                else:
                    # 3. Публикуем новое объявление
                    new_url = poster.publish(
                        product_data,
                        processed_images,
                        deactivate_original=False,
                        auto_publish=True,
                    )

                    post_issue = inspect_page_for_session_issue(getattr(browser, "driver", None))
                    if post_issue is not None:
                        raise RuntimeError(f"Проблема сессии после публикации ({post_issue})")

                    if not new_url:
                        raise RuntimeError(
                            "Публикация не подтверждена: Shafa не вернула URL нового товара"
                        )

                    new_item_id = extract_shafa_item_id(new_url)

                    # 4. Проверяем статус новой карточки на «Відхилено»
                    if POST_PUBLISH_STATUS_CHECK_DELAY > 0:
                        time.sleep(POST_PUBLISH_STATUS_CHECK_DELAY)

                    req_cookies = _extract_isolated_request_cookies(gql_client, browser)
                    published_status = check_published_item_status(
                        new_url,
                        cookies=req_cookies,
                    )

                    time_spent = round(time.perf_counter() - start_time, 2)
                    total_time += time_spent
                    measured_items += 1
                    processed += 1

                    if published_status == "rejected":
                        logger.warning(
                            f"[Изолированный режим] Товар отклонён Шафой (Відхилено): {new_url}"
                        )
                        rejected_items.append({
                            "title": resolved_title,
                            "price": resolved_price,
                            "old_my_item_id": old_item_id,
                            "old_my_item_url": target_url,
                            "donor_url": target_url,
                            "my_item_id": new_item_id,
                            "my_item_url": new_url,
                            "status": "rejected",
                            "time_spent": time_spent,
                        })
                    else:
                        logger.info(
                            f"[Изолированный режим] Перевыставлено #{old_item_id} -> #{new_item_id} "
                            f"({time_spent}s) {new_url}"
                        )
                        relisted_items.append({
                            "title": resolved_title,
                            "price": resolved_price,
                            "old_my_item_id": old_item_id,
                            "old_my_item_url": target_url,
                            "donor_url": target_url,
                            "my_item_id": new_item_id,
                            "my_item_url": new_url,
                            "status": published_status,
                            "time_spent": time_spent,
                        })

            except Exception as err:
                time_spent = round(time.perf_counter() - start_time, 2)
                logger.error(
                    f"[Изолированный режим] Ошибка перевыставления ({target_url}): {err}",
                    exc_info=True,
                )
                processed += 1
                failed_items.append({
                    "donor_url": target_url,
                    "old_my_item_id": old_item_id,
                    "old_my_item_url": target_url,
                    "title": resolved_title,
                    "price": resolved_price,
                    "error": str(err),
                    "time_spent": time_spent,
                })

                detected_issue = inspect_page_for_session_issue(getattr(browser, "driver", None))
                if detected_issue is None:
                    detected_issue = detect_error_session_issue(err)
                if detected_issue is not None:
                    logger.warning(
                        f"[Изолированный режим] Остановка из-за проблемы сессии ({detected_issue})."
                    )
                    stopped = True
                    break

            has_more = idx < (total_items - 1)
            if should_stop_fn is not None and should_stop_fn():
                has_more = False
            if has_more and pause_max > 0:
                low_pause = max(0.0, float(pause_min))
                high_pause = max(low_pause, float(pause_max))
                if high_pause > 0:
                    delay = random.uniform(low_pause, high_pause)
                    if delay > 0:
                        logger.info(f"[Изолированный режим] Пауза {delay:.1f} сек")
                        time.sleep(delay)

        if measured_items > 0:
            final_avg_time = round(total_time / measured_items, 2)
        else:
            final_avg_time = 0.0

        return {
            "total": total_items,
            "processed": processed,
            "relisted": len(relisted_items),
            "rejected": len(rejected_items),
            "failed": len(failed_items),
            "avg_time": final_avg_time,
            "stopped": stopped,
            "authorized": True,
            "relisted_items": relisted_items,
            "rejected_items": rejected_items,
            "failed_items": failed_items,
        }
    finally:
        if parser is not None:
            try:
                parser.close()
            except Exception:
                pass
        if gql_client is not None:
            try:
                gql_client.close()
            except Exception:
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if isolated_cropped_folder and os.path.isdir(isolated_cropped_folder):
            shutil.rmtree(isolated_cropped_folder, ignore_errors=True)
