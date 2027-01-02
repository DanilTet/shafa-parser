import os

# =============================================================================
# ПУТИ И ПАПКИ ПРОЕКТА
# =============================================================================

# Корень проекта (поднимаемся на уровень выше папки src)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Папка данных
DATA_DIR = os.path.join(BASE_DIR, "data")

# Папка для сохранения скачанных фото
SAVE_FOLDER = os.path.join(DATA_DIR, "img")

# Пути к файлам результатов поштучного парсинга
INFO_TXT_PATH = os.path.join(DATA_DIR, "thing-info.txt")
INFO_JSON_PATH = os.path.join(DATA_DIR, "thing-info.json")

# Папка для обрезанных (уникализированных) фото
CROPPED_FOLDER = os.path.join(DATA_DIR, "img_cropped")

# Профиль Chrome
CHROME_PROFILE_PATH = os.path.join(DATA_DIR, "chrome_profile")

# Папка для реестров синхронизации профилей
SYNC_PROFILES_DIR = os.path.join(DATA_DIR, "sync_profiles")

# Очередь и lock-файлы Telegram-бота и общего воркера Chrome
TG_QUEUE_PATH = os.path.join(DATA_DIR, "tg_queue.json")
TG_RUNNER_STATE_PATH = os.path.join(DATA_DIR, "tg_state.json")
CHROME_WORKER_LOCK_PATH = os.path.join(DATA_DIR, "chrome_worker.lock")
TG_BOT_INSTANCE_LOCK_PATH = os.path.join(DATA_DIR, "tg_bot.lock")
TG_DEBOUNCE_SECONDS = 6.0

# Логирование
LOG_DIR = os.path.join(DATA_DIR, "logs")
LOG_FILE_PATH = os.path.join(LOG_DIR, "shafa.log")
LOG_MAX_BYTES = 5 * 1024 * 1024  # 5 МБ
LOG_BACKUP_COUNT = 3
GUI_LOG_MAX_LINES = 500


# =============================================================================
# URL-АДРЕСА SHAFA.UA (ЕДИНАЯ ЛОКАЛЬ /uk/)
# =============================================================================

SHAFA_BASE_URL = "https://shafa.ua"
SHAFA_LOGIN_URL = "https://shafa.ua/uk/login"
SHAFA_NEW_ITEM_URL = "https://shafa.ua/uk/new"
SHAFA_MY_CLOTHES_URL = "https://shafa.ua/uk/my/clothes"
SHAFA_MEMBER_URL_TEMPLATE = "https://shafa.ua/uk/member/{username}"
SHAFA_PRODUCT_SHORT_URL_TEMPLATE = "https://shafa.ua/uk/p/{item_id}"


# =============================================================================
# HTTP-ЗАГОЛОВКИ И USER-AGENT
# =============================================================================

HTTP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/135.0.0.0 Safari/537.36"
)

HTTP_HEADERS = {
    "User-Agent": HTTP_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "uk-UA,uk;q=0.9,en-US;q=0.8,en;q=0.7",
}


# =============================================================================
# ТАЙМАУТЫ, ПАУЗЫ И ЛИМИТЫ
# =============================================================================

# HTTP-запросы (секунды)
HTTP_PAGE_TIMEOUT = 12
HTTP_IMAGE_TIMEOUT = 10

# Ожидания Selenium (секунды)
SELENIUM_WAIT_TIMEOUT = 15
BROWSER_FALLBACK_WAIT_TIMEOUT = 10
PHOTO_UPLOAD_TIMEOUT = 45
CONFIRM_NO_ADS_TIMEOUT = 20
CONFIRM_PRODUCT_PAGE_TIMEOUT = 15
CONFIRM_TRANSITION_TIMEOUT = 10
CONFIRM_FINAL_URL_TIMEOUT = 15

# Сканирование профилей и личного кабинета
PROFILE_INITIAL_LOAD_SECONDS = 15
PROFILE_MAX_SCROLLS = 300
PROFILE_MAX_NO_NEW_SCROLLS = 8
CABINET_INITIAL_LOAD_SECONDS = 20
CABINET_MAX_SCROLLS = 100
CABINET_MAX_NO_NEW_SCROLLS = 6

# Паузы и диапазоны задержек (секунды)
PAUSE_BETWEEN_ITEMS_MIN = 3.0
PAUSE_BETWEEN_ITEMS_MAX = 7.0
PAUSE_BETWEEN_PHOTOS = 1.2
PAUSE_SCROLL_DONOR = 0.7
PAUSE_SCROLL_CABINET = 0.6

# Размер пачки открытых вкладок в ручном режиме (при выключенной автопубликации)
MANUAL_BATCH_SIZE = 10

# Параметры скрытого окна Chrome
HIDDEN_WINDOW_X = -10000
HIDDEN_WINDOW_Y = -10000
HIDDEN_WINDOW_WIDTH = 1280
HIDDEN_WINDOW_HEIGHT = 900


# =============================================================================
# ПАРАМЕТРЫ ОБРАБОТКИ ФОТОГРАФИЙ
# =============================================================================

# Параметры обработки и валидации фотографий
IMAGE_CROP_BOTTOM_PX = 10
IMAGE_JPEG_QUALITY = 95
IMAGE_MIN_WIDTH_PX = 50
IMAGE_MIN_HEIGHT_PX = 50

# Перцептивное хеширование (pHash) галерей товаров
# По умолчанию строго False, чтобы не нагружать слабые ПК и не замедлять обычную публикацию
HASH_IMAGES_ON_PUBLISH = False
IMAGE_HASH_MIN_SIZE_PX = 200
PHASH_STRONG_DISTANCE_THRESHOLD = 8
PHASH_STRONG_MAX_MIN_DISTANCE = 6
PHASH_MEDIUM_DISTANCE_THRESHOLD = 10
PHASH_MEDIUM_MIN_MATCHES = 3
PHASH_MEDIUM_MAX_MIN_DISTANCE = 6

# Параметры HTTP-ретраев при скачивании изображений
HTTP_RETRY_TOTAL = 3
HTTP_RETRY_BACKOFF_FACTOR = 0.5
HTTP_RETRY_STATUS_FORCELIST = (429, 500, 502, 503, 504)


# =============================================================================
# ПОРОГИ СОПОСТАВЛЕНИЯ И ЗАЩИТЫ АУДИТА
# =============================================================================

PRICE_MAX_DIFF_RATIO = 0.35
RELIST_SLUG_OVERLAP_THRESHOLD = 0.75
RELIST_FUZZY_TITLE_THRESHOLD = 0.82
RELIST_TITLE_WORDS_THRESHOLD = 0.80
AUDIT_SLUG_WORDS_THRESHOLD = 0.70
AUDIT_FUZZY_TITLE_THRESHOLD = 0.70
AUDIT_MIN_DONOR_CATALOG_RATIO = 0.15
AUDIT_MIN_TRACKED_FOR_RATIO_GUARD = 30


# =============================================================================
# ОСНОВНЫЕ СЕЛЕКТОРЫ SHAFA.UA (Включая текущие рабочие хэш-селекторы)
# =============================================================================

# Проверка авторизации
SELECTOR_AUTH_FORM_OR_PROFILE_XPATH = (
    "//input[@name='titleUk'] | //input[@type='file'] | "
    "//a[contains(@href, '/member/')] | //a[contains(@href, '/my/')]"
)
SELECTOR_AUTH_LOGIN_BUTTON_XPATH = (
    "//a[contains(@href, '/login')] | "
    "//button[contains(., 'Увійти')] | "
    "//button[contains(., 'Вхід')]"
)

# Форма создания объявления (/uk/new)
SELECTOR_UPLOAD_INPUT_CSS = 'input[type="file"]'
SELECTOR_TITLE_INPUT_XPATH = "//input[@name='titleUk']"
SELECTOR_PRICE_INPUT_XPATH = "//input[@name='price']"
SELECTOR_CATEGORY_MODAL_XPATH = (
    "//p[normalize-space(text())='Виберіть категорію' or normalize-space(text())='Выберите категорию']"
    " | //div[contains(@class, 'modal') and .//*[contains(text(), 'категор')]]"
)
SELECTOR_CATEGORY_RECOMMENDED_XPATH = (
    "//p[contains(text(), 'Рекомендовані') or contains(text(), 'Рекомендованные')]"
    "/ancestor::div[contains(@class, 'lgtnl3') or .//ul]//button"
    " | //div[contains(@class, 'lgtnl3')]//button"
    " | //ul[contains(@class, 'I6ysXv')]//button"
)
SELECTOR_CATEGORY_LIST_XPATH = (
    "//p[contains(text(), 'Або виберіть') or contains(text(), 'Или выберите')]"
    "/ancestor::div[contains(@class, 'U_OD58') or .//ul]//button"
    " | //div[contains(@class, 'U_OD58')]//button"
    " | //ul[contains(@class, 'Y5sM3M')]//button"
)
SELECTOR_CATEGORY_MODAL_BUTTONS_XPATH = (
    "//div[contains(@class, 'modal') or .//p[contains(text(), 'Виберіть категорію') "
    "or contains(text(), 'Выберите категорию')]]//button"
)
SELECTOR_BRAND_INPUT_XPATH = "//*[text()='Бренд']/following::input[@role='combobox'][1]"
SELECTOR_DROPDOWN_MENU_CSS = "div[class*='menu']"
SELECTOR_CHAR_LABELS_XPATH = "//form//section//li/div/p[1]"
# Заполнение ключевых слов отключено по умолчанию (Shafa убрала поле из формы)
ENABLE_KEYWORDS = False
SELECTOR_KEYWORDS_INPUT_XPATH = "//div[text()='Введіть ключові слова']/following-sibling::div//input"

# Повторные попытки атомарного сохранения JSON на Windows
SAVE_PROFILE_MAX_RETRIES = 3
SAVE_PROFILE_RETRY_DELAY = 0.15

# Подтверждение публикации и деактивация
SELECTOR_CONFIRM_PUBLISH_XPATH = (
    "//form//button[@type='submit' and ("
    "contains(normalize-space(.), 'Додати річ') or "
    "contains(normalize-space(.), 'Добавить вещь')"
    ")] | "
    "//button[normalize-space(.)='Додати річ' or normalize-space(.)='Добавить вещь']"
)
SELECTOR_CONFIRM_PUBLISH_FALLBACK_XPATH = "//button[@class='vFhB6y vOHxES aVcdmD' and text()='Додати річ']"
SELECTOR_NO_ADS_XPATH = (
    "//a[contains(@href, '/thanks')] | "
    "//a[contains(normalize-space(.), 'без реклами') or contains(normalize-space(.), 'без рекламы')] | "
    "//button[contains(normalize-space(.), 'без реклами') or contains(normalize-space(.), 'без рекламы')]"
)
SELECTOR_PRODUCT_PAGE_XPATH = (
    "//a[contains(@href, '/p/')] | "
    "//a[contains(normalize-space(.), 'Сторінка товару') or contains(normalize-space(.), 'Страница товара')]"
)
SELECTOR_DEACTIVATE_BTN_XPATH = "//button[contains(., 'Деактивувати')]"

# Резервный браузерный парсер карточки товара
SELECTOR_FALLBACK_READ_MORE_XPATH = "//button[contains(text(), 'читати далі')]"
SELECTOR_FALLBACK_DESC_CSS = "p[class='xWgNd3']"
SELECTOR_FALLBACK_PRICE_CSS = "p[class='azxZhr']"
SELECTOR_FALLBACK_CONDITION_CSS = "p[class='GEL2FC']"
SELECTOR_FALLBACK_BRAND_CSS = "a[href*='/brands/']"
SELECTOR_FALLBACK_CHARS_XPATH = '//li[@class="KWwYZP"]'
SELECTOR_FALLBACK_MAIN_PHOTO_CSS = "img[class='RugQy_']"
SELECTOR_FALLBACK_GALLERY_CURRENT_CSS = "img.ril-image-current"
SELECTOR_FALLBACK_GALLERY_NEXT_CSS = "button.ril-next-button"


# =============================================================================
# GRAPHQL API ПУБЛИКАЦИЯ
# =============================================================================

SHAFA_GRAPHQL_URL = "https://shafa.ua/api/v3/graphiql"
SHAFA_APP_PLATFORM = "web"
SHAFA_APP_VERSION = "v2026.12.18.2"
API_COOKIES_PATH = os.path.join(DATA_DIR, "shafa_api_cookies.json")
PUBLISHER_MODE = os.getenv("PUBLISHER_MODE", "api").strip().lower()  # "api" | "selenium"
API_FALLBACK_TO_SELENIUM = os.getenv("API_FALLBACK_TO_SELENIUM", "true").strip().lower() not in ("0", "false", "no")
API_REQUEST_TIMEOUT = 25
API_UPLOAD_TIMEOUT = 45
IMAGE_DOWNLOAD_WORKERS = 3
API_PHOTO_UPLOAD_WORKERS = 3
ENABLE_NEXT_ITEM_PREFETCH = True


# =============================================================================
# ИЗОЛИРОВАННЫЙ АККАУНТ (МАМА)
# =============================================================================


def parse_optional_tg_user_id(raw_value) -> int | None:
    """Парсит опциональный числовой Telegram User ID (или возвращает None)."""
    if raw_value is None:
        return None
    cleaned = str(raw_value).strip()
    if not cleaned:
        return None
    try:
        parsed_id = int(cleaned)
    except ValueError:
        return None
    if parsed_id <= 0:
        return None
    return parsed_id


def resolve_config_path(raw_value, default_path: str) -> str:
    """Возвращает абсолютный путь из переменной окружения или default_path."""
    if raw_value is None:
        return default_path
    cleaned = str(raw_value).strip()
    if not cleaned:
        return default_path
    if os.path.isabs(cleaned):
        return cleaned
    return os.path.join(BASE_DIR, cleaned)


MOM_TG_USER_ID = parse_optional_tg_user_id(os.getenv("MOM_TG_USER_ID"))
MOM_CHROME_PROFILE_DIR = resolve_config_path(
    os.getenv("MOM_CHROME_PROFILE_DIR"),
    os.path.join(DATA_DIR, "chrome_profile_mom"),
)
MOM_COOKIES_FILE = resolve_config_path(
    os.getenv("MOM_COOKIES_FILE"),
    os.path.join(DATA_DIR, "mom_cookies.json"),
)
