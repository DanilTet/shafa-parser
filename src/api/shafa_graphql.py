"""
Клиент GraphQL API Shafa.ua (src/api/shafa_graphql.py).

Обеспечивает:
- работу с сессией requests и синхронизацию cookies из Selenium/CDP;
- динамическую подстановку заголовка X-CSRFToken и обязательных заголовков Shafa web;
- загрузку фотографий через multipart/form-data (UploadPhoto);
- создание, активацию, деактивацию и изменение цены товаров;
- получение справочников (цвета, состояния, бренды, категории, размеры, характеристики);
- распознавание ошибок авторизации (ShafaAuthError) и антибот/rate-limit (ShafaRateLimitError).
"""
from __future__ import annotations

import json
import mimetypes
import os
import tempfile
import time
from typing import Any

import requests
from requests.cookies import create_cookie

import src.config as app_config
from src.utils.logger import logger

DEFAULT_GRAPHQL_URL = "https://shafa.ua/api/v3/graphiql"
DEFAULT_BASE_URL = "https://shafa.ua"
DEFAULT_NEW_ITEM_URL = "https://shafa.ua/uk/new"
DEFAULT_PRODUCT_SHORT_URL_TEMPLATE = "https://shafa.ua/uk/p/{item_id}"
DEFAULT_APP_PLATFORM = "web"
DEFAULT_APP_VERSION = "v2026.12.18.2"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/135.0.0.0 Safari/537.36"
)

_CLOUDFLARE_HTML_MARKERS = (
    "cloudflare",
    "cf-chl",
    "__cf_chl",
    "challenges.cloudflare.com",
    "turnstile",
    "just a moment",
    "attention required",
    "captcha",
    "ddos-guard",
    "access denied",
)

_UNAUTHENTICATED_MARKERS = (
    "user not authenticated",
    "not authenticated",
    "not authorized",
    "unauthenticated",
    "authentication credentials",
    "permission denied",
    "login required",
    "csrf",
)


_RETRYABLE_HTTP_STATUSES = {500, 502, 503, 504, 520, 521, 522, 523, 524}
_API_TRANSIENT_MAX_ATTEMPTS = 3


def _rewind_upload_files(files: dict[str, Any] | None) -> None:
    """Перематывает файловые объекты в начало перед повторной отправкой multipart."""
    if not files:
        return
    for val in files.values():
        file_obj = val[1] if isinstance(val, tuple) and len(val) >= 2 else val
        seek_fn = getattr(file_obj, "seek", None)
        if callable(seek_fn):
            try:
                seek_fn(0)
            except Exception:
                pass


# =============================================================================
# ИСКЛЮЧЕНИЯ
# =============================================================================

class ShafaApiError(RuntimeError):
    """Базовое исключение клиента GraphQL API Shafa.ua."""


class ShafaAuthError(ShafaApiError):
    """Ошибка авторизации / истекшей сессии Shafa.ua."""

    def __init__(self, message: str = "Требуется авторизация на Shafa.ua"):
        lowered = str(message).lower()
        if "401 unauthorized" not in lowered and "not authorized" not in lowered:
            message = f"{message} (401 unauthorized)"
        super().__init__(message)


class ShafaRateLimitError(ShafaApiError):
    """Ошибка превышения лимита запросов (HTTP 429) или антибот-проверки Cloudflare."""

    def __init__(self, message: str = "Превышен лимит запросов Shafa.ua (429)"):
        lowered = str(message).lower()
        if "429" not in lowered and "cloudflare" not in lowered:
            message = f"{message} (429 / cloudflare)"
        super().__init__(message)


def format_graphql_errors(errors: list[dict[str, Any]] | None) -> str:
    """Форматирует список ошибок GraphQL / GraphResponseError в читаемую строку."""
    if not errors:
        return "Неизвестная ошибка GraphQL"

    parts: list[str] = []
    for err in errors:
        if not isinstance(err, dict):
            parts.append(str(err))
            continue

        # Формат GraphResponseError: {"field": "...", "messages": [{"code": "...", "message": "..."}]}
        if "messages" in err and isinstance(err.get("messages"), list):
            field = err.get("field") or "__all__"
            msg_chunks: list[str] = []
            for item in err["messages"]:
                if isinstance(item, dict):
                    text = item.get("message") or ""
                    code = item.get("code") or ""
                    if text and code:
                        msg_chunks.append(f"{text} [{code}]")
                    elif text:
                        msg_chunks.append(str(text))
                    elif code:
                        msg_chunks.append(f"[{code}]")
                else:
                    msg_chunks.append(str(item))
            joined = "; ".join(msg_chunks) if msg_chunks else "ошибка валидации"
            parts.append(f"{field}: {joined}")
            continue

        # Стандартный формат GraphQL error: {"message": "...", "path": [...]}
        msg = err.get("message") or str(err)
        path = err.get("path")
        if isinstance(path, list) and path:
            path_str = ".".join(str(p) for p in path)
            parts.append(f"{path_str}: {msg}")
        else:
            parts.append(str(msg))

    return " | ".join(parts)


class ShafaGraphQLError(ShafaApiError):
    """Ошибка уровня GraphQL (top-level errors или ошибки валидации полей мутации)."""

    def __init__(
        self,
        errors: list[dict[str, Any]],
        operation_name: str | None = None,
        message: str | None = None,
    ):
        self.errors: list[dict[str, Any]] = list(errors) if isinstance(errors, list) else [{"message": str(errors)}]
        self.operation_name = operation_name
        formatted = format_graphql_errors(self.errors)
        if message:
            full_message = f"{message}: {formatted}"
        elif operation_name:
            full_message = f"GraphQL error in {operation_name}: {formatted}"
        else:
            full_message = f"GraphQL error: {formatted}"
        super().__init__(full_message)


# =============================================================================
# GRAPHQL-ЗАПРОСЫ И МУТАЦИИ
# =============================================================================

CHECK_AUTH_QUERY = """
query CheckAuth {
  viewer {
    id
    username
  }
}
""".strip()

GET_COLORS_QUERY = """
query ProductFormColorsSelect {
  filterColors {
    id
    name
    hex
    enum
  }
}
""".strip()

GET_CONDITIONS_QUERY = """
query ProductFormConditionSelect {
  filterCondition {
    id
    name
    enum
  }
}
""".strip()

SEARCH_BRANDS_QUERY = """
query ProductFormBrandSearch($searchStr: String) {
  productFormBrands(searchStr: $searchStr, first: 6) {
    __typename
    ... on BrandType {
      id
      name
      isUkrainian
    }
    ... on UserBrandType {
      id
      name
      onModeration
    }
  }
}
""".strip()

GET_CATALOG_INFO_QUERY = """
query ProductFormCatalog($catalogSlug: String!) {
  catalog(slug: $catalogSlug) {
    id
    isColorRequired
    sizeGroup {
      id
      name
    }
    sizeGroups {
      id
      name
      sizes {
        id
        name
        primarySizeName
        secondarySizeName
      }
    }
    characteristics(hideInternal: true) {
      id
      title
      maxCountForSelect
      isRequired
      choices {
        id
        title
      }
    }
  }
}
""".strip()

GET_SIZES_QUERY = """
query ProductFormSizes($catalogSlug: String!) {
  filterSize(catalogSlug: $catalogSlug) {
    id
    primarySizeName
    secondarySizeName
    sizeGroup {
      id
    }
  }
}
""".strip()

GET_RECOMMENDED_CATEGORIES_QUERY = """
query ProductFormRecommendedCategories($searchText: String!) {
  recommendedCategories(searchText: $searchText) {
    id
    name
    slug
    breadcrumbs {
      id
      name
      slug
    }
  }
}
""".strip()

UPLOAD_PHOTO_MUTATION = """
mutation UploadPhoto($file: String!) {
  uploadPhoto(uploadFile: $file) {
    idStr
    thumbnailUrl
    originalUrl
    errors {
      ...errorsData
    }
  }
}
fragment errorsData on GraphResponseError {
  field
  messages {
    code
    message
  }
}
""".strip()

CREATE_PRODUCT_MUTATION = """
mutation CreateProduct(
  $photosStr: [String],
  $nameUk: String,
  $nameRu: String,
  $descriptionUk: String,
  $descriptionRu: String,
  $isUkToRuTranslationEnabled: Boolean,
  $videoOverview: String,
  $catalog: String!,
  $condition: ConditionEnum!,
  $brand: Int,
  $userBrand: Int,
  $colors: [ColorEnum]!,
  $characteristics: [Int!],
  $size: Int,
  $additionalSizes: [Int],
  $count: Int,
  $sellingCondition: SellingConditionEnum!,
  $price: Int,
  $priceVariants: [CreatePriceVariantType!]
) {
  createProduct(
    photosStr: $photosStr,
    nameUk: $nameUk,
    nameRu: $nameRu,
    descriptionUk: $descriptionUk,
    descriptionRu: $descriptionRu,
    isUkToRuTranslationEnabled: $isUkToRuTranslationEnabled,
    videoOverview: $videoOverview,
    catalog: $catalog,
    condition: $condition,
    brand: $brand,
    userBrand: $userBrand,
    colors: $colors,
    characteristics: $characteristics,
    size: $size,
    additionalSizes: $additionalSizes,
    count: $count,
    sellingCondition: $sellingCondition,
    price: $price,
    priceVariants: $priceVariants
  ) {
    createdProduct {
      id
    }
    errors {
      ...errorsData
    }
  }
}
fragment errorsData on GraphResponseError {
  field
  messages {
    code
    message
  }
}
""".strip()

DEACTIVATE_PRODUCTS_MUTATION = """
mutation deactivateProducts($includeIds: [Int], $excludeIds: [Int], $allProducts: Boolean) {
  deactivateProducts(includeIds: $includeIds, excludeIds: $excludeIds, allProducts: $allProducts) {
    isSuccess
    errors {
      field
      messages {
        code
      }
    }
  }
}
""".strip()

ACTIVATE_PRODUCTS_MUTATION = """
mutation activateProducts($includeIds: [Int], $excludeIds: [Int], $allProducts: Boolean) {
  activateProducts(includeIds: $includeIds, excludeIds: $excludeIds, allProducts: $allProducts) {
    isSuccess
    errors {
      field
      messages {
        code
      }
    }
  }
}
""".strip()

CHANGE_PRICE_MY_CLOTHES_MUTATION = """
mutation ChangePriceMyClothes(
  $includeIds: [Int],
  $excludeIds: [Int],
  $allProducts: Boolean,
  $changePriceMethod: ChangePriceMethod!,
  $changePriceType: ChangePriceType!,
  $changePriceValue: Int!
) {
  changeProductPrice(
    includeIds: $includeIds,
    excludeIds: $excludeIds,
    allProducts: $allProducts,
    changePriceMethod: $changePriceMethod,
    changePriceType: $changePriceType,
    changePriceValue: $changePriceValue
  ) {
    isSuccess
    errors {
      field
      messages {
        code
        message
      }
    }
  }
}
""".strip()


# =============================================================================
# КЛИЕНТ GRAPHQL API
# =============================================================================

class ShafaGraphQLClient:
    """Клиент для взаимодействия с GraphQL API Shafa.ua."""

    def __init__(
        self,
        cookies_path: str | None = None,
        auto_load_cookies: bool = True,
        timeout: float | None = None,
    ):
        data_dir = getattr(app_config, "DATA_DIR", "data")
        self.graphql_url: str = getattr(app_config, "SHAFA_GRAPHQL_URL", DEFAULT_GRAPHQL_URL)
        self.base_url: str = getattr(app_config, "SHAFA_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
        self.new_item_url: str = getattr(app_config, "SHAFA_NEW_ITEM_URL", DEFAULT_NEW_ITEM_URL)
        self.short_url_template: str = getattr(
            app_config, "SHAFA_PRODUCT_SHORT_URL_TEMPLATE", DEFAULT_PRODUCT_SHORT_URL_TEMPLATE
        )
        self.app_platform: str = getattr(app_config, "SHAFA_APP_PLATFORM", DEFAULT_APP_PLATFORM)
        self.app_version: str = getattr(app_config, "SHAFA_APP_VERSION", DEFAULT_APP_VERSION)
        self.user_agent: str = getattr(app_config, "HTTP_USER_AGENT", DEFAULT_USER_AGENT)
        self.cookies_path: str = cookies_path or getattr(
            app_config,
            "API_COOKIES_PATH",
            os.path.join(data_dir, "shafa_cookies.json"),
        )
        self.timeout: float = float(timeout or getattr(app_config, "HTTP_PAGE_TIMEOUT", 12))
        self.upload_timeout: float = float(getattr(app_config, "PHOTO_UPLOAD_TIMEOUT", 45))

        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": self.user_agent,
                "x-app-platform": self.app_platform,
                "x-app-version": self.app_version,
                "Origin": self.base_url,
                "Referer": self.new_item_url,
                "Accept-Language": "uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7",
            }
        )

        # Внутренние кэши справочников
        self._colors_cache: list[dict[str, Any]] | None = None
        self._conditions_cache: list[dict[str, Any]] | None = None
        self._catalog_cache: dict[str, dict[str, Any]] = {}
        self._sizes_cache: dict[str, list[dict[str, Any]]] = {}

        if auto_load_cookies:
            self.load_cookies_from_file()

    def __enter__(self) -> "ShafaGraphQLClient":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def close(self) -> None:
        """Закрывает HTTP-сессию."""
        try:
            self.session.close()
        except Exception:
            pass

    def clear_cache(self) -> None:
        """Очищает кэш справочников (цвета, состояния, каталоги, размеры)."""
        self._colors_cache = None
        self._conditions_cache = None
        self._catalog_cache.clear()
        self._sizes_cache.clear()

    # -------------------------------------------------------------------------
    # Работа с cookies и CSRF
    # -------------------------------------------------------------------------

    def get_csrf_token(self) -> str | None:
        """Возвращает значение cookie `shafa_csrftoken` (или `csrftoken`) из текущей сессии."""
        for target_name in ("shafa_csrftoken", "csrftoken"):
            fallback: str | None = None
            for cookie in self.session.cookies:
                if cookie.name == target_name and cookie.value:
                    domain = (cookie.domain or "").lower()
                    if "shafa.ua" in domain:
                        return str(cookie.value)
                    fallback = str(cookie.value)
            if fallback:
                return fallback
            val = self.session.cookies.get(target_name)
            if val:
                return str(val)
        return None

    def _set_cookie_dict(self, item: dict[str, Any]) -> bool:
        """Добавляет один cookie-словарь в `self.session.cookies`."""
        name = item.get("name")
        value = item.get("value")
        if not name or value is None:
            return False

        domain = item.get("domain") or ".shafa.ua"
        path = item.get("path") or "/"
        secure = bool(item.get("secure", False))
        expires = item.get("expires")
        if expires is None:
            expires = item.get("expiry")
        if isinstance(expires, (int, float)) and expires <= 0:
            expires = None

        cookie = create_cookie(
            name=str(name),
            value=str(value),
            domain=str(domain),
            path=str(path),
            secure=secure,
            expires=expires,
        )
        self.session.cookies.set_cookie(cookie)
        return True

    def load_cookies_from_file(self, path: str | None = None) -> bool:
        """Загружает cookies из JSON-файла в текущую HTTP-сессию."""
        target_path = path or self.cookies_path
        if not target_path or not os.path.isfile(target_path):
            return False

        try:
            with open(target_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, json.JSONDecodeError) as err:
            logger.warning(f"Не удалось прочитать файл cookies {target_path}: {err}")
            return False

        loaded = 0
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict) and self._set_cookie_dict(item):
                    loaded += 1
        elif isinstance(raw, dict):
            cookies_list = raw.get("cookies")
            if isinstance(cookies_list, list):
                for item in cookies_list:
                    if isinstance(item, dict) and self._set_cookie_dict(item):
                        loaded += 1
            else:
                for name, value in raw.items():
                    if self._set_cookie_dict({"name": name, "value": value, "domain": ".shafa.ua"}):
                        loaded += 1

        if loaded > 0:
            logger.debug(f"Загружено {loaded} cookies из {target_path}")
            return True
        return False

    def save_cookies_to_file(self, path: str | None = None) -> bool:
        """Атомарно сохраняет cookies текущей сессии в JSON-файл."""
        target_path = path or self.cookies_path
        if not target_path:
            return False

        serialized: list[dict[str, Any]] = []
        for cookie in self.session.cookies:
            serialized.append(
                {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain,
                    "path": cookie.path,
                    "secure": bool(cookie.secure),
                    "expires": cookie.expires,
                }
            )

        parent_dir = os.path.dirname(os.path.abspath(target_path))
        os.makedirs(parent_dir, exist_ok=True)

        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix=".shafa_cookies_",
                suffix=".tmp",
                dir=parent_dir,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(serialized, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())

            max_retries = int(getattr(app_config, "SAVE_PROFILE_MAX_RETRIES", 3))
            retry_delay = float(getattr(app_config, "SAVE_PROFILE_RETRY_DELAY", 0.15))
            last_err: OSError | None = None
            for attempt in range(max(1, max_retries)):
                try:
                    os.replace(tmp_path, target_path)
                    tmp_path = None
                    logger.debug(f"Сохранено {len(serialized)} cookies в {target_path}")
                    return True
                except OSError as err:
                    last_err = err
                    if attempt + 1 < max_retries:
                        time.sleep(retry_delay)
            if last_err:
                raise last_err
            return False
        except OSError as err:
            logger.warning(f"Не удалось сохранить cookies в {target_path}: {err}")
            return False
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def sync_cookies_from_driver(self, driver: Any, save_to_file: bool = True) -> int:
        """
        Извлекает cookies домена shafa.ua из Selenium WebDriver (через CDP Network.getAllCookies
        с откатом на driver.get_cookies()), добавляет в сессию и опционально сохраняет в файл.
        """
        raw_cookies: list[dict[str, Any]] = []
        try:
            cdp_result = driver.execute_cdp_cmd("Network.getAllCookies", {})
            if isinstance(cdp_result, dict) and isinstance(cdp_result.get("cookies"), list):
                raw_cookies = cdp_result["cookies"]
        except Exception as cdp_err:
            logger.debug(f"CDP Network.getAllCookies недоступен, откат на driver.get_cookies(): {cdp_err}")
            try:
                fallback_cookies = driver.get_cookies()
                if isinstance(fallback_cookies, list):
                    raw_cookies = fallback_cookies
            except Exception as err:
                logger.warning(f"Не удалось получить cookies из драйвера: {err}")
                return 0

        synced = 0
        for item in raw_cookies:
            if not isinstance(item, dict):
                continue
            domain = str(item.get("domain") or "").lower()
            if "shafa.ua" not in domain:
                continue
            if self._set_cookie_dict(item):
                synced += 1

        logger.info(f"Синхронизировано {synced} cookies Shafa.ua из браузера")
        if save_to_file and synced > 0:
            self.save_cookies_to_file()
        return synced

    # -------------------------------------------------------------------------
    # Базовый транспорт GraphQL
    # -------------------------------------------------------------------------

    def _build_request_headers(self) -> dict[str, str]:
        """Формирует заголовки запроса с динамическим X-CSRFToken."""
        headers: dict[str, str] = {
            "User-Agent": self.user_agent,
            "x-app-platform": self.app_platform,
            "x-app-version": self.app_version,
            "Origin": self.base_url,
            "Referer": self.new_item_url,
            "Accept": "application/json, text/plain, */*",
        }
        csrf_token = self.get_csrf_token()
        if csrf_token:
            headers["X-CSRFToken"] = csrf_token
        return headers

    @staticmethod
    def _is_cloudflare_response(text: str) -> bool:
        lowered = (text or "").lower()
        return any(marker in lowered for marker in _CLOUDFLARE_HTML_MARKERS)

    @staticmethod
    def _is_unauthenticated_errors(errors: list[dict[str, Any]]) -> bool:
        formatted = format_graphql_errors(errors).lower()
        return any(marker in formatted for marker in _UNAUTHENTICATED_MARKERS)

    def _post_graphql(
        self,
        operation_name: str,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        files: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Выполняет POST-запрос к GraphQL API Shafa.ua (JSON или multipart/form-data)."""
        headers = self._build_request_headers()
        req_timeout = timeout or (self.upload_timeout if files else self.timeout)

        response = None
        last_exc: Exception | None = None
        for attempt in range(1, _API_TRANSIENT_MAX_ATTEMPTS + 1):
            if attempt > 1:
                _rewind_upload_files(files)
            try:
                if files is not None:
                    form_data = {
                        "operationName": operation_name,
                        "query": query,
                        "variables": json.dumps(variables or {}, ensure_ascii=False),
                    }
                    response = self.session.post(
                        self.graphql_url,
                        data=form_data,
                        files=files,
                        headers=headers,
                        timeout=req_timeout,
                    )
                else:
                    payload = {
                        "operationName": operation_name,
                        "query": query,
                        "variables": variables or {},
                    }
                    response = self.session.post(
                        self.graphql_url,
                        json=payload,
                        headers=headers,
                        timeout=req_timeout,
                    )
            except requests.RequestException as err:
                last_exc = err
                if attempt < _API_TRANSIENT_MAX_ATTEMPTS:
                    delay = 0.8 * attempt
                    logger.debug(
                        f"[API] Сетевой сбой при {operation_name} ({err}), повтор {attempt + 1}/{_API_TRANSIENT_MAX_ATTEMPTS} через {delay:.1f}с"
                    )
                    time.sleep(delay)
                    continue
                raise ShafaApiError(f"Сетевая ошибка при GraphQL-запросе {operation_name}: {err}") from err

            if response.status_code in _RETRYABLE_HTTP_STATUSES and attempt < _API_TRANSIENT_MAX_ATTEMPTS:
                delay = 0.8 * attempt
                logger.debug(
                    f"[API] Временный HTTP {response.status_code} при {operation_name}, повтор {attempt + 1}/{_API_TRANSIENT_MAX_ATTEMPTS} через {delay:.1f}с"
                )
                time.sleep(delay)
                continue
            break

        if response is None:
            raise ShafaApiError(f"Нет ответа при GraphQL-запросе {operation_name}: {last_exc}")

        status = response.status_code
        content_type = (response.headers.get("Content-Type") or "").lower()
        body_text = response.text or ""

        if status == 401:
            raise ShafaAuthError(f"HTTP 401 unauthorized при выполнении {operation_name}")

        if status == 429:
            raise ShafaRateLimitError(f"HTTP 429 Too Many Requests при выполнении {operation_name}")

        if status == 403:
            if self._is_cloudflare_response(body_text):
                raise ShafaRateLimitError(
                    f"Cloudflare challenge (HTTP 403) при выполнении {operation_name}"
                )
            if "csrf" in body_text.lower() or "auth" in body_text.lower() or "login" in body_text.lower():
                raise ShafaAuthError(
                    f"HTTP 403 (CSRF/авторизация) при выполнении {operation_name} (401 unauthorized)"
                )
            raise ShafaApiError(f"HTTP 403 Forbidden при выполнении {operation_name}: {body_text[:250]}")

        is_html = "text/html" in content_type or body_text.lstrip().lower().startswith(("<!doctype html", "<html"))
        if is_html:
            if self._is_cloudflare_response(body_text):
                raise ShafaRateLimitError(
                    f"Получена HTML-страница Cloudflare/captcha вместо JSON при {operation_name}"
                )
            if "/login" in (response.url or "").lower() or "login" in body_text[:1000].lower():
                raise ShafaAuthError(
                    f"Редирект на страницу входа при {operation_name} (401 unauthorized)"
                )
            raise ShafaApiError(
                f"Ожидался JSON, но получен HTML (HTTP {status}) при {operation_name}"
            )

        if status >= 400:
            raise ShafaApiError(
                f"HTTP {status} при выполнении {operation_name}: {body_text[:300]}"
            )

        try:
            parsed = response.json()
        except ValueError as err:
            if self._is_cloudflare_response(body_text):
                raise ShafaRateLimitError(
                    f"Некорректный JSON (Cloudflare challenge) при {operation_name}"
                ) from err
            raise ShafaApiError(
                f"Не удалось распарсить JSON-ответ {operation_name} (HTTP {status}): {body_text[:250]}"
            ) from err

        if not isinstance(parsed, dict):
            raise ShafaApiError(f"Неожиданный формат ответа {operation_name}: {type(parsed).__name__}")

        top_errors = parsed.get("errors")
        if top_errors:
            if isinstance(top_errors, list) and self._is_unauthenticated_errors(top_errors):
                raise ShafaAuthError(
                    f"Сессия Shafa.ua не авторизована ({format_graphql_errors(top_errors)}) (401 unauthorized)"
                )
            raise ShafaGraphQLError(top_errors, operation_name=operation_name)

        data = parsed.get("data")
        return data if isinstance(data, dict) else {}

    # -------------------------------------------------------------------------
    # Операции GraphQL API
    # -------------------------------------------------------------------------

    def check_auth(self) -> dict[str, Any] | None:
        """
        Проверяет текущую авторизацию через `viewer { id username }`.
        Возвращает словарь viewer или None, если пользователь не авторизован.
        """
        try:
            data = self._post_graphql("CheckAuth", CHECK_AUTH_QUERY)
        except ShafaAuthError:
            return None
        except ShafaGraphQLError as err:
            if self._is_unauthenticated_errors(err.errors):
                return None
            raise

        viewer = data.get("viewer")
        if isinstance(viewer, dict) and viewer.get("id") is not None:
            return viewer
        return None

    def get_colors(self, use_cache: bool = True) -> list[dict[str, Any]]:
        """Возвращает список доступных цветов Shafa."""
        if use_cache and self._colors_cache is not None:
            return self._colors_cache
        data = self._post_graphql("ProductFormColorsSelect", GET_COLORS_QUERY)
        colors = data.get("filterColors") or []
        if not isinstance(colors, list):
            colors = []
        self._colors_cache = colors
        return colors

    def get_conditions(self, use_cache: bool = True) -> list[dict[str, Any]]:
        """Возвращает список доступных состояний товара Shafa."""
        if use_cache and self._conditions_cache is not None:
            return self._conditions_cache
        data = self._post_graphql("ProductFormConditionSelect", GET_CONDITIONS_QUERY)
        conditions = data.get("filterCondition") or []
        if not isinstance(conditions, list):
            conditions = []
        self._conditions_cache = conditions
        return conditions

    def search_brands(self, search_str: str) -> list[dict[str, Any]]:
        """Ищет бренды (BrandType и UserBrandType) по подстроке."""
        data = self._post_graphql(
            "ProductFormBrandSearch",
            SEARCH_BRANDS_QUERY,
            {"searchStr": search_str},
        )
        brands = data.get("productFormBrands") or []
        return brands if isinstance(brands, list) else []

    def get_catalog_info(self, catalog_slug: str, use_cache: bool = True) -> dict[str, Any]:
        """Возвращает метаданные категории (размерные сетки, характеристики, обязательность цвета)."""
        if use_cache and catalog_slug in self._catalog_cache:
            return self._catalog_cache[catalog_slug]
        data = self._post_graphql(
            "ProductFormCatalog",
            GET_CATALOG_INFO_QUERY,
            {"catalogSlug": catalog_slug},
        )
        catalog = data.get("catalog") or {}
        if not isinstance(catalog, dict):
            catalog = {}
        if catalog:
            self._catalog_cache[catalog_slug] = catalog
        return catalog

    def get_sizes(self, catalog_slug: str, use_cache: bool = True) -> list[dict[str, Any]]:
        """Возвращает список размеров для указанного slug категории."""
        if use_cache and catalog_slug in self._sizes_cache:
            return self._sizes_cache[catalog_slug]
        data = self._post_graphql(
            "ProductFormSizes",
            GET_SIZES_QUERY,
            {"catalogSlug": catalog_slug},
        )
        sizes = data.get("filterSize") or []
        if not isinstance(sizes, list):
            sizes = []
        self._sizes_cache[catalog_slug] = sizes
        return sizes

    def get_recommended_categories(self, search_text: str) -> list[dict[str, Any]]:
        """Возвращает рекомендованные Shafa категории по названию/тексту товара."""
        data = self._post_graphql(
            "ProductFormRecommendedCategories",
            GET_RECOMMENDED_CATEGORIES_QUERY,
            {"searchText": search_text},
        )
        categories = data.get("recommendedCategories") or []
        return categories if isinstance(categories, list) else []

    def upload_photo(self, file_path: str) -> dict[str, Any]:
        """
        Загружает фото через multipart/form-data мутацию `UploadPhoto`.
        Возвращает словарь `data.uploadPhoto` (`idStr`, `thumbnailUrl`, `originalUrl`, `errors`).
        """
        if not file_path or not os.path.isfile(file_path):
            raise FileNotFoundError(f"Файл фотографии не найден: {file_path}")

        filename = os.path.basename(file_path)
        mime_type, _ = mimetypes.guess_type(file_path)
        if not mime_type:
            mime_type = "image/jpeg"

        with open(file_path, "rb") as file_obj:
            data = self._post_graphql(
                "UploadPhoto",
                UPLOAD_PHOTO_MUTATION,
                {"file": "file"},
                files={"file": (filename, file_obj, mime_type)},
                timeout=self.upload_timeout,
            )

        result = data.get("uploadPhoto")
        if not isinstance(result, dict):
            raise ShafaApiError(f"Пустой ответ uploadPhoto для файла {filename}")

        errors = result.get("errors")
        if errors:
            raise ShafaGraphQLError(errors, operation_name="UploadPhoto")

        if not result.get("idStr"):
            raise ShafaApiError(f"uploadPhoto не вернул idStr для файла {filename}")

        return result

    def create_product(self, variables: dict[str, Any]) -> dict[str, Any]:
        """
        Создаёт объявление через мутацию `CreateProduct`.
        Возвращает словарь `createdProduct` (содержит `id`).
        При наличии `errors` выбрасывает `ShafaGraphQLError`.
        """
        data = self._post_graphql(
            "CreateProduct",
            CREATE_PRODUCT_MUTATION,
            variables,
        )
        result = data.get("createProduct")
        if not isinstance(result, dict):
            raise ShafaApiError("Пустой ответ createProduct")

        errors = result.get("errors")
        if errors:
            raise ShafaGraphQLError(errors, operation_name="CreateProduct")

        created_product = result.get("createdProduct")
        if not isinstance(created_product, dict) or created_product.get("id") is None:
            raise ShafaApiError("createProduct не вернул createdProduct.id")

        return created_product

    def resolve_canonical_product_url(self, product_id: int | str) -> str:
        """
        Выполняет GET `https://shafa.ua/uk/p/{product_id}` с редиректами и возвращает
        канонический URL товара (или короткий URL при неудаче).
        """
        short_url = self.short_url_template.format(item_id=product_id)
        try:
            resp = self.session.get(
                short_url,
                headers={
                    "User-Agent": self.user_agent,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7",
                },
                allow_redirects=True,
                timeout=self.timeout,
            )
            final_url = (resp.url or "").strip()
            if (
                200 <= resp.status_code < 400
                and final_url.startswith("http")
                and "shafa.ua" in final_url.lower()
                and "/login" not in final_url.lower()
            ):
                return final_url
        except requests.RequestException as err:
            logger.debug(f"Не удалось разрешить канонический URL для {short_url}: {err}")
        return short_url

    def deactivate_products(
        self,
        include_ids: list[int],
        exclude_ids: list[int] | None = None,
        all_products: bool = False,
    ) -> bool:
        """Деактивирует указанные товары через мутацию `deactivateProducts`."""
        ids = [int(x) for x in include_ids]
        if not ids and not all_products:
            return False

        variables: dict[str, Any] = {
            "includeIds": ids,
            "excludeIds": [int(x) for x in exclude_ids] if exclude_ids else [],
            "allProducts": bool(all_products),
        }
        data = self._post_graphql("deactivateProducts", DEACTIVATE_PRODUCTS_MUTATION, variables)
        result = data.get("deactivateProducts")
        if not isinstance(result, dict):
            raise ShafaApiError("Пустой ответ deactivateProducts")

        errors = result.get("errors")
        if errors:
            raise ShafaGraphQLError(errors, operation_name="deactivateProducts")

        return bool(result.get("isSuccess"))

    def activate_products(
        self,
        include_ids: list[int],
        exclude_ids: list[int] | None = None,
        all_products: bool = False,
    ) -> bool:
        """Активирует указанные товары через мутацию `activateProducts`."""
        ids = [int(x) for x in include_ids]
        if not ids and not all_products:
            return False

        variables: dict[str, Any] = {
            "includeIds": ids,
            "excludeIds": [int(x) for x in exclude_ids] if exclude_ids else [],
            "allProducts": bool(all_products),
        }
        data = self._post_graphql("activateProducts", ACTIVATE_PRODUCTS_MUTATION, variables)
        result = data.get("activateProducts")
        if not isinstance(result, dict):
            raise ShafaApiError("Пустой ответ activateProducts")

        errors = result.get("errors")
        if errors:
            raise ShafaGraphQLError(errors, operation_name="activateProducts")

        return bool(result.get("isSuccess"))

    def change_product_price(
        self,
        include_ids: list[int],
        method: str,
        price_type: str,
        value: int,
        exclude_ids: list[int] | None = None,
        all_products: bool = False,
    ) -> bool:
        """Изменяет цену указанных товаров через мутацию `ChangePriceMyClothes`."""
        ids = [int(x) for x in include_ids]
        if not ids and not all_products:
            return False

        variables: dict[str, Any] = {
            "includeIds": ids,
            "excludeIds": [int(x) for x in exclude_ids] if exclude_ids else [],
            "allProducts": bool(all_products),
            "changePriceMethod": method,
            "changePriceType": price_type,
            "changePriceValue": int(value),
        }
        data = self._post_graphql(
            "ChangePriceMyClothes",
            CHANGE_PRICE_MY_CLOTHES_MUTATION,
            variables,
        )
        result = data.get("changeProductPrice")
        if not isinstance(result, dict):
            raise ShafaApiError("Пустой ответ changeProductPrice")

        errors = result.get("errors")
        if errors:
            raise ShafaGraphQLError(errors, operation_name="ChangePriceMyClothes")

        return bool(result.get("isSuccess"))
