import asyncio
import os
import re
import sys
from typing import Any, Callable, Awaitable

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    TelegramObject,
)
from dotenv import load_dotenv

from src.browser.manager import BrowserManager
from src.config import (
    BASE_DIR,
    CHROME_WORKER_LOCK_PATH,
    CROPPED_FOLDER,
    HTTP_PAGE_TIMEOUT,
    MOM_CHROME_PROFILE_DIR,
    MOM_COOKIES_FILE,
    MOM_TG_USER_ID,
    SAVE_FOLDER,
    TG_BOT_INSTANCE_LOCK_PATH,
    TG_DEBOUNCE_SECONDS,
    TG_QUEUE_PATH,
    parse_optional_tg_user_id,
    resolve_config_path,
)
from src.dictionaries import UI_PLACEHOLDER_TITLES
from src.publisher.poster import ShafaPoster
from src.scraper.parser import ShafaParser
from src.scraper.profile_scanner import ProfileScanner
from src.sync.category_utils import format_category_label
from src.sync.pipeline_runner import (
    PipelineRunner,
    filter_my_active_items,
    run_isolated_relist_by_urls,
    summarize_my_active_categories,
)
from src.sync.profile_store import ProfileStore
from src.sync.sold_checker import SoldChecker
from src.sync.tg_queue import (
    TG_MANUAL_PROFILE_NAME,
    LinkDebounceCollector,
    TgQueueStore,
    build_publication_report,
    check_donor_html_sold_or_unavailable,
    deduplicate_shafa_urls,
    extract_donor_username_from_html,
    extract_shafa_urls_from_message,
    extract_shafa_urls_from_text,
    filter_active_sold_audit_results,
    format_failed_item_line,
    format_published_item_line,
    format_short_title,
    is_user_allowed,
    normalize_shafa_url,
    parse_allowed_ids,
    summarize_error_reason,
)
from src.utils.display_utils import PowerSleepController
from src.utils.file_utils import prepare_image_folder
from src.utils.image_utils import prepare_images_for_upload
from src.utils.lock_utils import InterProcessFileLock
from src.utils.logger import logger
from src.utils.state_manager import STATE_FILE_PATH, load_state

BTN_AUDIT_SOLD = "Аудит проданных"
BTN_SCAN_AND_TRANSFER = "Скан и перенос"
BTN_RELIST_OLD = "♻️ Поднять старые"
BTN_STATUS_QUEUE = "Статус / Очередь"

ROLE_ADMIN = "admin"
ROLE_MOM = "mom"
MOM_START_GREETING = (
    "Просто отправь ссылки на свои товары на Шафе — "
    "я сниму старые и выставлю заново как свежие"
)

POWER_CHECK_INTERVAL_SECONDS = 30.0
TELEGRAM_MAX_CHUNK_LEN = 3800
CATEGORIES_PER_PAGE = 8
MANUAL_ITEMS_PER_PAGE = 6
MANUAL_BUTTON_TITLE_MAX_LEN = 32


def ensure_safe_stdio():
    """
    При запуске через pythonw.exe без консольного окна sys.stdout и sys.stderr равны None.
    Перенаправляет отсутствующие потоки в os.devnull, чтобы библиотеки не падали при записи.
    """
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def split_telegram_message(text: str, max_len: int = TELEGRAM_MAX_CHUNK_LEN) -> list[str]:
    """Разбивает длинный текст отчёта по строкам, чтобы не превысить лимит 4096 символов Telegram."""
    if not text:
        return []

    if len(text) <= max_len:
        return [text]

    chunks = []
    current_lines = []
    current_len = 0

    for line in text.split("\n"):
        line_len = len(line) + 1
        if current_lines and (current_len + line_len) > max_len:
            chunks.append("\n".join(current_lines))
            current_lines = []
            current_len = 0

        if len(line) > max_len:
            start_idx = 0
            while start_idx < len(line):
                chunks.append(line[start_idx:start_idx + max_len])
                start_idx += max_len
        else:
            current_lines.append(line)
            current_len += line_len

    if current_lines:
        chunks.append("\n".join(current_lines))

    return chunks


def format_audit_item_title(item: dict) -> str:
    """Формирует читаемый заголовок позиции аудита без технических плашек Шафы."""
    raw_title = item.get("my_item_title")
    if not raw_title:
        raw_title = item.get("donor_title")
    if not raw_title:
        raw_title = f"Товар #{item.get('donor_item_id', '')}"

    title_str = str(raw_title).strip()
    lower_title = title_str.lower()

    is_placeholder = False
    if lower_title in UI_PLACEHOLDER_TITLES:
        is_placeholder = True
    elif "заповнено" in lower_title or "%" in lower_title:
        is_placeholder = True

    if is_placeholder:
        source_url = item.get("my_item_url")
        if not source_url:
            source_url = item.get("donor_url", "")
        slug_match = re.search(r"/\d+-([a-zA-Z0-9_-]+)", str(source_url))
        if slug_match:
            title_str = slug_match.group(1).replace("-", " ").capitalize()
        elif item.get("donor_title"):
            title_str = str(item.get("donor_title")).strip()

    return title_str


def resolve_user_role(
    user_id,
    admin_ids: set[int],
    mom_user_id: int | None = None,
) -> str | None:
    """Определяет роль пользователя: 'admin', 'mom' или None (доступ запрещён)."""
    parsed_id = parse_optional_tg_user_id(user_id)
    if parsed_id is None:
        return None
    if admin_ids and parsed_id in admin_ids:
        return ROLE_ADMIN
    if mom_user_id is not None and parsed_id == mom_user_id:
        return ROLE_MOM
    return None


class AllowedUsersMiddleware(BaseMiddleware):
    """
    Middleware доступа: пропускает сообщения и нажатия кнопок только от пользователей
    из белого списка TG_ALLOWED_IDS (роль 'admin') и опционального MOM_TG_USER_ID (роль 'mom').
    Всех остальных молча игнорирует.
    """

    def __init__(self, allowed_ids: set[int], mom_user_id: int | None = None):
        super().__init__()
        self.allowed_ids = set(allowed_ids)
        self.mom_user_id = mom_user_id

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None and isinstance(data, dict):
            user = data.get("event_from_user")

        user_id = None
        if user is not None:
            user_id = getattr(user, "id", None)

        role = resolve_user_role(
            user_id,
            self.allowed_ids,
            mom_user_id=self.mom_user_id,
        )
        if role is None:
            return None

        if isinstance(data, dict):
            data["user_role"] = role

        return await handler(event, data)


def build_main_menu_keyboard() -> ReplyKeyboardMarkup:
    """Создаёт постоянную клавиатуру главного меню бота."""
    rows = [
        [
            KeyboardButton(text=BTN_AUDIT_SOLD),
            KeyboardButton(text=BTN_SCAN_AND_TRANSFER),
        ],
        [
            KeyboardButton(text=BTN_RELIST_OLD),
            KeyboardButton(text=BTN_STATUS_QUEUE),
        ],
    ]
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        is_persistent=True,
    )


def build_profiles_inline_keyboard(profiles: list[str], action_prefix: str, include_all: bool = False) -> InlineKeyboardMarkup:
    """Строит Inline-клавиатуру выбора профиля донора из data/sync_profiles/*.json."""
    rows = []
    if include_all and len(profiles) > 1:
        rows.append([
            InlineKeyboardButton(
                text="🔍 Все сохранённые профили",
                callback_data=f"{action_prefix}:__all__",
            )
        ])

    for prof in profiles:
        rows.append([
            InlineKeyboardButton(
                text=f"👤 {prof}",
                callback_data=f"{action_prefix}:{prof}",
            )
        ])

    rows.append([
        InlineKeyboardButton(
            text="✖️ Отмена",
            callback_data="menu_cancel",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_scan_limit_inline_keyboard(profile_name: str) -> InlineKeyboardMarkup:
    """Строит Inline-клавиатуру выбора лимита публикации (5 / 10 / Все) для «Скан и перенос»."""
    rows = [
        [
            InlineKeyboardButton(text="5", callback_data=f"scan_go:{profile_name}:5"),
            InlineKeyboardButton(text="10", callback_data=f"scan_go:{profile_name}:10"),
            InlineKeyboardButton(text="Все", callback_data=f"scan_go:{profile_name}:all"),
        ],
        [
            InlineKeyboardButton(text="⬅️ Назад", callback_data="scan_back"),
            InlineKeyboardButton(text="✖️ Отмена", callback_data="menu_cancel"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


class ScanSelectionState:
    """
    Хранит в памяти состояние навигации «Скан и перенос» по user_id,
    чтобы все callback_data оставались короткими (< 64 байт).
    """

    def __init__(self):
        self._sessions: dict[int, dict] = {}

    def get(self, user_id: int) -> dict:
        if user_id not in self._sessions:
            self._sessions[user_id] = {
                "profiles": [],
                "profile": None,
                "categories": [],
                "cat_page": 0,
                "category_key": None,
                "category_label": "Все категории",
                "category_count": 0,
                "manual_items": [],
                "manual_page": 0,
                "selected_ids": [],
            }
        return self._sessions[user_id]

    def clear(self, user_id: int):
        if user_id in self._sessions:
            del self._sessions[user_id]


class RelistSelectionState:
    """
    Хранит в памяти состояние навигации «♻️ Поднять старые» (мои товары из /uk/my/clothes)
    по user_id, чтобы все callback_data оставались короткими (< 64 байт).
    """

    def __init__(self):
        self._sessions: dict[int, dict] = {}

    def get(self, user_id: int) -> dict:
        if user_id not in self._sessions:
            self._sessions[user_id] = {
                "items": [],
                "categories": [],
                "cat_page": 0,
                "category_key": None,
                "category_label": "Все категории",
                "category_count": 0,
                "manual_items": [],
                "manual_page": 0,
                "selected_ids": [],
            }
        return self._sessions[user_id]

    def clear(self, user_id: int):
        if user_id in self._sessions:
            del self._sessions[user_id]


def build_relist_categories_menu(
    categories: list[dict],
    page: int = 0,
    per_page: int = CATEGORIES_PER_PAGE,
) -> tuple[str, InlineKeyboardMarkup]:
    """Строит текст и Inline-клавиатуру выбора категории моих активных товаров с пагинацией."""
    total_active = 0
    for cat in categories:
        total_active += int(cat.get("count", 0))

    if total_active == 0 or len(categories) == 0:
        rows = [
            [
                InlineKeyboardButton(text="✖️ Закрыть", callback_data="menu_cancel"),
            ]
        ]
        return (
            "♻️ В вашем кабинете /uk/my/clothes не найдено активных объявлений.",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    total_pages = (len(categories) + per_page - 1) // per_page
    if page < 0:
        page = 0
    if page >= total_pages:
        page = total_pages - 1

    rows = [
        [
            InlineKeyboardButton(
                text=f"Все категории (всего {total_active})",
                callback_data="rc:all",
            )
        ]
    ]

    start_idx = page * per_page
    end_idx = start_idx + per_page
    if end_idx > len(categories):
        end_idx = len(categories)

    for idx in range(start_idx, end_idx):
        cat = categories[idx]
        cat_label = str(cat.get("category_label", "Інше"))
        cat_cnt = int(cat.get("count", 0))
        rows.append([
            InlineKeyboardButton(
                text=f"{cat_label} ({cat_cnt} шт.)",
                callback_data=f"rc:{idx}",
            )
        ])

    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="◀️", callback_data=f"rcp:{page - 1}"))
        nav_row.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton(text="▶️", callback_data=f"rcp:{page + 1}"))
        rows.append(nav_row)

    rows.append([
        InlineKeyboardButton(text="✖️ Отмена", callback_data="menu_cancel"),
    ])

    text = (
        f"♻️ Поднять старые — ваши активные объявления ({total_active} шт.)\n"
        f"Выберите категорию (стр. {page + 1}/{total_pages}):"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def build_relist_limit_menu(
    category_label: str,
    active_count: int,
) -> tuple[str, InlineKeyboardMarkup]:
    """Строит текст и клавиатуру выбора режима перевыставления (5 / 10 / 20 самых старых или вручную)."""
    text = (
        "♻️ Поднять старые — мои объявления\n"
        f"📁 Категория: {category_label}\n"
        f"Активных товаров: {active_count} шт.\n\n"
        "Выберите количество самых старых товаров или ручной выбор:"
    )
    rows = [
        [
            InlineKeyboardButton(text="5 самых старых", callback_data="rl:5"),
            InlineKeyboardButton(text="10 самых старых", callback_data="rl:10"),
        ],
        [
            InlineKeyboardButton(text="20 самых старых", callback_data="rl:20"),
        ],
        [
            InlineKeyboardButton(text="☑️ Выбрать вручную", callback_data="rl:man"),
        ],
        [
            InlineKeyboardButton(text="⬅️ Назад к категориям", callback_data="rl:back"),
            InlineKeyboardButton(text="✖️ Отмена", callback_data="menu_cancel"),
        ],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def build_relist_manual_selection_menu(
    category_label: str,
    items: list[dict],
    selected_ids: list[str],
    page: int = 0,
    per_page: int = MANUAL_ITEMS_PER_PAGE,
) -> tuple[str, InlineKeyboardMarkup]:
    """
    Строит постраничное меню ручного выбора моих самых старых вещей (по 6 шт. на страницу)
    с ценой и кликабельными ссылками на объявления в тексте сообщения.
    """
    if not items:
        rows = [
            [
                InlineKeyboardButton(text="⬅️ Назад к категориям", callback_data="rl:back"),
                InlineKeyboardButton(text="✖️ Отмена", callback_data="menu_cancel"),
            ]
        ]
        return (
            f"♻️ Категория: {category_label}\nВ этой категории нет активных объявлений.",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    selected_set = set()
    for raw_sid in selected_ids:
        selected_set.add(str(raw_sid))

    total_pages = (len(items) + per_page - 1) // per_page
    if page < 0:
        page = 0
    if page >= total_pages:
        page = total_pages - 1

    start_idx = page * per_page
    end_idx = start_idx + per_page
    if end_idx > len(items):
        end_idx = len(items)

    text_lines = [
        "☑️ Ручной выбор — самые старые вещи",
        f"📁 {category_label} | Стр. {page + 1}/{total_pages} | Выбрано: {len(selected_set)} шт.",
        "",
    ]
    rows = []

    for idx in range(start_idx, end_idx):
        item = items[idx]
        item_id = str(item.get("item_id", "") or "")
        if item_id in selected_set:
            mark = "✅"
        else:
            mark = "⬜"

        raw_title = item.get("title", "")
        if not raw_title:
            raw_title = f"Товар #{item_id}"
        short_title = format_short_title(raw_title, max_chars=MANUAL_BUTTON_TITLE_MAX_LEN)
        price_str = format_manual_item_price(item.get("price"))

        if price_str:
            btn_text = f"{mark} {short_title} • {price_str}"
            line_head = f"{idx + 1}. {mark} {short_title} • {price_str}"
        else:
            btn_text = f"{mark} {short_title}"
            line_head = f"{idx + 1}. {mark} {short_title}"

        rows.append([
            InlineKeyboardButton(
                text=btn_text,
                callback_data=f"rmt:{idx}",
            )
        ])

        item_url = str(item.get("url", "") or "").strip()
        if item_url:
            text_lines.append(f"{line_head}\n{item_url}")
        else:
            text_lines.append(line_head)

    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="◀️", callback_data=f"rmp:{page - 1}"))
        nav_row.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton(text="▶️", callback_data=f"rmp:{page + 1}"))
        rows.append(nav_row)

    rows.append([
        InlineKeyboardButton(
            text=f"🚀 Перевыставить выбранные ({len(selected_set)})",
            callback_data="rmgo",
        )
    ])
    rows.append([
        InlineKeyboardButton(text="⬅️ Назад", callback_data="rmback"),
        InlineKeyboardButton(text="✖️ Отмена", callback_data="menu_cancel"),
    ])

    return "\n".join(text_lines), InlineKeyboardMarkup(inline_keyboard=rows)


def build_relist_report(
    category_label: str,
    limit_label: str,
    summary: dict,
) -> str:
    """Формирует подробный отчёт о перевыставлении моих товаров со ссылками на новые карточки и ошибки."""
    relisted_items = summary.get("relisted_items") or []
    failed_items = summary.get("failed_items") or []
    updated_profiles = summary.get("updated_profiles") or []

    lines = [
        f"♻️ Перевыставление завершено ({category_label}, {limit_label}):",
        f"• Перевыставлено заново: {len(relisted_items)} шт.",
        f"• Ошибок: {len(failed_items)} шт.",
    ]
    if updated_profiles:
        lines.append(f"• Обновлены связки в профилях (для аудита): {', '.join(updated_profiles)}")

    if relisted_items:
        lines.append("")
        lines.append("✅ Новые выставленные карточки:")
        for rec in relisted_items:
            lines.append(format_published_item_line(rec))

    if failed_items:
        lines.append("")
        lines.append("❌ Ошибки:")
        for rec in failed_items:
            lines.append(format_failed_item_line(rec))

    if summary.get("stopped"):
        lines.append("")
        lines.append("⚠️ Перевыставление было приостановлено (капча, потеря сессии или остановка бота).")

    return "\n".join(lines)


def build_isolated_relist_report(summary: dict) -> str:
    """Формирует простой отчёт изолированного перевыставления (новые ссылки и «Відхилено»)."""
    if not summary.get("authorized", False):
        return (
            "❌ Нет авторизации в аккаунте Shafa.ua.\n"
            "Нужно заново войти через login_mom.py и отправить ссылки ещё раз."
        )

    relisted_items = summary.get("relisted_items") or []
    rejected_items = summary.get("rejected_items") or []
    failed_items = summary.get("failed_items") or []

    lines = [
        "♻️ Перевыставление завершено:",
        f"• Выставлено заново: {len(relisted_items)} шт.",
    ]
    if rejected_items:
        lines.append(f"• ⚠️ Ушло в «Відхилено»: {len(rejected_items)} шт.")
    if failed_items:
        lines.append(f"• ❌ Ошибок: {len(failed_items)} шт.")

    if relisted_items:
        lines.append("")
        lines.append("✅ Новые ссылки:")
        for rec in relisted_items:
            lines.append(format_published_item_line(rec))

    if rejected_items:
        lines.append("")
        lines.append("⚠️ Внимание! Ушло в «Відхилено» (проверьте вручную на Шафе):")
        for rec in rejected_items:
            lines.append(format_published_item_line(rec))

    if failed_items:
        lines.append("")
        lines.append("❌ Не удалось перевыставить:")
        for rec in failed_items:
            lines.append(format_failed_item_line(rec))

    if summary.get("stopped"):
        lines.append("")
        lines.append("⚠️ Перевыставление было остановлено (возможна капча или потеря сессии).")

    return "\n".join(lines)


def build_scan_profiles_inline_keyboard(profiles: list[str]) -> InlineKeyboardMarkup:
    """Строит Inline-клавиатуру выбора профиля донора с короткими индексными callback_data."""
    rows = []
    for idx, prof in enumerate(profiles):
        rows.append([
            InlineKeyboardButton(
                text=f"👤 {prof}",
                callback_data=f"sp:{idx}",
            )
        ])
    rows.append([
        InlineKeyboardButton(
            text="✖️ Отмена",
            callback_data="menu_cancel",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_scan_mode_inline_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура выбора режима после выбора профиля в «Скан и перенос»."""
    rows = [
        [
            InlineKeyboardButton(
                text="🔄 Обновить скан и выбрать категорию",
                callback_data="sm:scan",
            )
        ],
        [
            InlineKeyboardButton(
                text="📂 Категории из базы",
                callback_data="sm:db",
            )
        ],
        [
            InlineKeyboardButton(text="⬅️ Назад", callback_data="scan_back"),
            InlineKeyboardButton(text="✖️ Отмена", callback_data="menu_cancel"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_categories_menu(
    profile_name: str,
    categories: list[dict],
    page: int = 0,
    per_page: int = CATEGORIES_PER_PAGE,
    prefix_note: str = "",
) -> tuple[str, InlineKeyboardMarkup]:
    """Строит текст и Inline-клавиатуру меню категорий с пагинацией (8 на страницу)."""
    total_pending = 0
    for cat in categories:
        total_pending += int(cat.get("count", 0))

    if total_pending == 0 or len(categories) == 0:
        header_parts = []
        if prefix_note:
            header_parts.append(prefix_note)
        header_parts.append(
            f"📂 Профиль «{profile_name}»: в базе нет товаров со статусом pending."
        )
        rows = [
            [
                InlineKeyboardButton(
                    text="🔄 Обновить скан и выбрать категорию",
                    callback_data="sm:scan",
                )
            ],
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data="scan_back"),
                InlineKeyboardButton(text="✖️ Отмена", callback_data="menu_cancel"),
            ],
        ]
        return "\n\n".join(header_parts), InlineKeyboardMarkup(inline_keyboard=rows)

    total_pages = (len(categories) + per_page - 1) // per_page
    if page < 0:
        page = 0
    if page >= total_pages:
        page = total_pages - 1

    rows = [
        [
            InlineKeyboardButton(
                text=f"Все категории (всего {total_pending})",
                callback_data="sc:all",
            )
        ]
    ]

    start_idx = page * per_page
    end_idx = start_idx + per_page
    if end_idx > len(categories):
        end_idx = len(categories)

    for idx in range(start_idx, end_idx):
        cat = categories[idx]
        cat_label = str(cat.get("category_label", "Інше"))
        cat_cnt = int(cat.get("count", 0))
        rows.append([
            InlineKeyboardButton(
                text=f"{cat_label} ({cat_cnt} шт.)",
                callback_data=f"sc:{idx}",
            )
        ])

    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="◀️", callback_data=f"scp:{page - 1}"))
        nav_row.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton(text="▶️", callback_data=f"scp:{page + 1}"))
        rows.append(nav_row)

    rows.append([
        InlineKeyboardButton(text="⬅️ Назад", callback_data="sc:back"),
        InlineKeyboardButton(text="✖️ Отмена", callback_data="menu_cancel"),
    ])

    text_lines = []
    if prefix_note:
        text_lines.append(prefix_note)
    text_lines.append(f"📂 Профиль: {profile_name}")
    text_lines.append(
        f"Выберите категорию (pending: {total_pending} шт., стр. {page + 1}/{total_pages}):"
    )
    return "\n".join(text_lines), InlineKeyboardMarkup(inline_keyboard=rows)


def build_category_volume_menu(
    profile_name: str,
    category_label: str,
    pending_count: int,
) -> tuple[str, InlineKeyboardMarkup]:
    """Строит текст и клавиатуру выбора объёма переноса в выбранной категории."""
    text = (
        f"👤 Профиль: {profile_name}\n"
        f"📁 Категория: {category_label}\n"
        f"Ожидают переноса (pending): {pending_count} шт.\n\n"
        "Выберите объём для переноса:"
    )
    rows = [
        [
            InlineKeyboardButton(text="Первые 5", callback_data="sv:5"),
            InlineKeyboardButton(text="Первые 10", callback_data="sv:10"),
        ],
        [
            InlineKeyboardButton(text="Все в категории", callback_data="sv:all"),
        ],
        [
            InlineKeyboardButton(text="☑️ Выбрать вручную", callback_data="sv:man"),
        ],
        [
            InlineKeyboardButton(text="⬅️ Назад к категориям", callback_data="sv:back"),
            InlineKeyboardButton(text="✖️ Отмена", callback_data="menu_cancel"),
        ],
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def format_manual_item_price(raw_price) -> str:
    """Форматирует цену товара для отображения в списке ручного выбора."""
    if raw_price is None:
        return ""
    price_str = str(raw_price).strip()
    if not price_str:
        return ""
    if "грн" in price_str.lower():
        return price_str
    return f"{price_str} грн"


def build_manual_selection_menu(
    profile_name: str,
    category_label: str,
    items: list[dict],
    selected_ids: list[str],
    page: int = 0,
    per_page: int = MANUAL_ITEMS_PER_PAGE,
) -> tuple[str, InlineKeyboardMarkup]:
    """
    Строит постраничное меню ручного выбора pending-товаров (по 6 шт. на страницу)
    с кликабельными ссылками доноров в тексте сообщения.
    """
    if not items:
        rows = [
            [
                InlineKeyboardButton(text="⬅️ Назад к категориям", callback_data="sv:back"),
                InlineKeyboardButton(text="✖️ Отмена", callback_data="menu_cancel"),
            ]
        ]
        return (
            f"📂 Профиль: {profile_name}\n📁 Категория: {category_label}\n"
            "В этой категории нет товаров со статусом pending.",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    selected_set = set()
    for raw_sid in selected_ids:
        selected_set.add(str(raw_sid))

    total_pages = (len(items) + per_page - 1) // per_page
    if page < 0:
        page = 0
    if page >= total_pages:
        page = total_pages - 1

    start_idx = page * per_page
    end_idx = start_idx + per_page
    if end_idx > len(items):
        end_idx = len(items)

    text_lines = [
        f"☑️ Ручной выбор — {profile_name}",
        f"📁 {category_label} | Стр. {page + 1}/{total_pages} | Выбрано: {len(selected_set)} шт.",
        "",
    ]
    rows = []

    for idx in range(start_idx, end_idx):
        item = items[idx]
        item_id = str(item.get("item_id", "") or "")
        if item_id in selected_set:
            mark = "✅"
        else:
            mark = "⬜"

        raw_title = item.get("title", "")
        if not raw_title:
            raw_title = f"Товар #{item_id}"
        short_title = format_short_title(raw_title, max_chars=MANUAL_BUTTON_TITLE_MAX_LEN)
        price_str = format_manual_item_price(item.get("price"))

        if price_str:
            btn_text = f"{mark} {short_title} • {price_str}"
            line_head = f"{idx + 1}. {mark} {short_title} • {price_str}"
        else:
            btn_text = f"{mark} {short_title}"
            line_head = f"{idx + 1}. {mark} {short_title}"

        rows.append([
            InlineKeyboardButton(
                text=btn_text,
                callback_data=f"mt:{idx}",
            )
        ])

        donor_url = str(item.get("url", "") or "").strip()
        if donor_url:
            text_lines.append(f"{line_head}\n{donor_url}")
        else:
            text_lines.append(line_head)

    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="◀️", callback_data=f"mp:{page - 1}"))
        nav_row.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton(text="▶️", callback_data=f"mp:{page + 1}"))
        rows.append(nav_row)

    rows.append([
        InlineKeyboardButton(
            text=f"🚀 Выставить выбранные ({len(selected_set)})",
            callback_data="mgo",
        )
    ])
    rows.append([
        InlineKeyboardButton(text="⬅️ Назад", callback_data="mback"),
        InlineKeyboardButton(text="✖️ Отмена", callback_data="menu_cancel"),
    ])

    return "\n".join(text_lines), InlineKeyboardMarkup(inline_keyboard=rows)


def get_scannable_donor_profiles(profile_store: ProfileStore) -> list[str]:
    """Возвращает сохранённые профили реальных продавцов-доноров (без виртуального tg_manual)."""
    all_saved = profile_store.get_saved_profiles()
    scannable = []
    for prof_name in all_saved:
        if prof_name != TG_MANUAL_PROFILE_NAME:
            scannable.append(prof_name)
    return scannable


class TgWorkerManager:
    """
    Единый последовательный воркер фоновых задач Chrome (asyncio.to_thread).
    Гарантирует выполнение задач строго по одной с захватом общего межпроцессного
    lock-файла (защита профиля Chrome от конфликта с main.py).
    Все сессии Chrome запускаются с headless=True и auto_publish=True.
    """

    def __init__(
        self,
        bot: Bot,
        queue_store: TgQueueStore,
        profile_store: ProfileStore,
        lock_path: str = CHROME_WORKER_LOCK_PATH,
        runner_state_path: str = STATE_FILE_PATH,
    ):
        self.bot = bot
        self.queue_store = queue_store
        self.profile_store = profile_store
        self.lock_path = lock_path
        self.runner_state_path = runner_state_path

        self._task_queue: asyncio.Queue = asyncio.Queue()
        self._execution_lock: asyncio.Lock = asyncio.Lock()
        self._worker_task: asyncio.Task | None = None
        self._stopping = False
        self._current_task_title: str | None = None
        self._publish_job_queued = False
        self._last_links_chat_id: int | None = None

    @property
    def current_task_title(self) -> str | None:
        return self._current_task_title

    @property
    def queued_tasks_count(self) -> int:
        return self._task_queue.qsize()

    def start(self):
        if self._worker_task is None or self._worker_task.done():
            self._stopping = False
            loop = asyncio.get_running_loop()
            self._worker_task = loop.create_task(self._worker_loop())

    async def stop(self):
        self._stopping = True
        if self._worker_task is not None and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass

    async def enqueue_publish_links(self, chat_id: int | None = None) -> bool:
        """Ставит задачу обработки очереди tg_queue.json, если она ещё не стоит в очереди воркера."""
        if chat_id is not None:
            self._last_links_chat_id = chat_id

        if self._publish_job_queued:
            return False

        if self.queue_store.pending_count() == 0:
            return False

        self._publish_job_queued = True
        await self._task_queue.put({
            "kind": "publish_links",
            "chat_id": chat_id,
        })
        return True

    async def enqueue_audit(self, chat_id: int, profile_name: str):
        await self._task_queue.put({
            "kind": "audit",
            "chat_id": chat_id,
            "profile": profile_name,
        })

    async def enqueue_scan_only(
        self,
        chat_id: int,
        user_id: int,
        profile_name: str,
        on_complete_cb=None,
    ):
        await self._task_queue.put({
            "kind": "scan_only",
            "chat_id": chat_id,
            "user_id": user_id,
            "profile": profile_name,
            "on_complete_cb": on_complete_cb,
        })

    async def enqueue_scan_and_transfer(
        self,
        chat_id: int,
        profile_name: str,
        limit: int | None,
        category_key: str = None,
        selected_item_ids: list[str] = None,
        skip_scan: bool = False,
    ):
        await self._task_queue.put({
            "kind": "scan_and_transfer",
            "chat_id": chat_id,
            "profile": profile_name,
            "limit": limit,
            "category_key": category_key,
            "selected_item_ids": selected_item_ids,
            "skip_scan": skip_scan,
        })

    async def enqueue_scan_my_items(
        self,
        chat_id: int,
        user_id: int,
        on_complete_cb=None,
    ):
        await self._task_queue.put({
            "kind": "scan_my_items",
            "chat_id": chat_id,
            "user_id": user_id,
            "on_complete_cb": on_complete_cb,
        })

    async def enqueue_relist(
        self,
        chat_id: int,
        limit: int | None = 5,
        category_key: str = None,
        item_ids: list[str] = None,
        my_items: list[dict] = None,
    ):
        await self._task_queue.put({
            "kind": "relist",
            "chat_id": chat_id,
            "limit": limit,
            "category_key": category_key,
            "item_ids": item_ids,
            "my_items": my_items,
        })

    async def enqueue_isolated_relist(
        self,
        chat_id: int,
        urls: list[str],
        chrome_profile_dir: str = MOM_CHROME_PROFILE_DIR,
        cookies_file: str = MOM_COOKIES_FILE,
    ):
        await self._task_queue.put({
            "kind": "isolated_relist",
            "chat_id": chat_id,
            "urls": list(urls),
            "chrome_profile_dir": chrome_profile_dir,
            "cookies_file": cookies_file,
        })

    async def _send_report(self, chat_id: int | None, text: str):
        if chat_id is None or not text:
            return

        chunks = split_telegram_message(text)
        for chunk in chunks:
            try:
                await self.bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    disable_web_page_preview=True,
                )
            except Exception as err:
                logger.error(f"Не удалось отправить отчёт в Telegram (chat_id={chat_id}): {err}")

    async def _worker_loop(self):
        logger.info("⚙️ Последовательный воркер Telegram-бота запущен.")
        while not self._stopping:
            try:
                job = await self._task_queue.get()
            except asyncio.CancelledError:
                break

            kind = job.get("kind")
            chat_id = job.get("chat_id")

            if kind == "publish_links":
                self._publish_job_queued = False

            try:
                async with self._execution_lock:
                    if kind == "publish_links":
                        self._current_task_title = "Публикация ссылок из очереди"
                        reports = await asyncio.to_thread(self._execute_publish_links_sync, chat_id)
                        for target_chat_id, report_text in reports:
                            await self._send_report(target_chat_id, report_text)

                    elif kind == "audit":
                        prof = job.get("profile", "")
                        if prof == "__all__":
                            self._current_task_title = "Аудит проданных: все профили"
                        else:
                            self._current_task_title = f"Аудит проданных: {prof}"
                        report_text = await asyncio.to_thread(self._execute_audit_sync, prof)
                        await self._send_report(chat_id, report_text)

                    elif kind == "scan_only":
                        prof = job.get("profile", "")
                        user_id = job.get("user_id")
                        on_complete_cb = job.get("on_complete_cb")
                        self._current_task_title = f"Сканирование витрины: {prof}"
                        scan_result = await asyncio.to_thread(self._execute_scan_only_sync, prof)
                        if not scan_result.get("ok"):
                            err_msg = scan_result.get("error") or "❌ Ошибка сканирования профиля."
                            await self._send_report(chat_id, err_msg)
                        elif on_complete_cb is not None:
                            await on_complete_cb(chat_id, user_id, prof, scan_result)
                        else:
                            await self._send_report(
                                chat_id,
                                f"✅ Сканирование «{prof}» завершено: всего {scan_result.get('total_count', 0)}, "
                                f"новых {scan_result.get('new_count', 0)}, pending {scan_result.get('pending_count', 0)}.",
                            )

                    elif kind == "scan_and_transfer":
                        prof = job.get("profile", "")
                        limit = job.get("limit")
                        category_key = job.get("category_key")
                        selected_item_ids = job.get("selected_item_ids")
                        skip_scan = bool(job.get("skip_scan", False))
                        if selected_item_ids is not None:
                            limit_str = f"ручной выбор {len(selected_item_ids)} шт."
                        elif limit is not None:
                            limit_str = str(limit)
                        else:
                            limit_str = "Все"
                        if skip_scan:
                            self._current_task_title = f"Перенос из базы: {prof} ({limit_str})"
                        else:
                            self._current_task_title = f"Скан и перенос: {prof} (лимит: {limit_str})"
                        if category_key is None and selected_item_ids is None and not skip_scan:
                            report_text = await asyncio.to_thread(self._execute_scan_and_transfer_sync, prof, limit)
                        else:
                            report_text = await asyncio.to_thread(
                                self._execute_scan_and_transfer_sync,
                                prof,
                                limit,
                                category_key,
                                selected_item_ids,
                                skip_scan,
                            )
                        await self._send_report(chat_id, report_text)

                    elif kind == "scan_my_items":
                        user_id = job.get("user_id")
                        on_complete_cb = job.get("on_complete_cb")
                        self._current_task_title = "Сканирование моих объявлений (/uk/my/clothes)"
                        scan_result = await asyncio.to_thread(self._execute_scan_my_items_sync)
                        if not scan_result.get("ok"):
                            err_msg = scan_result.get("error") or "❌ Ошибка сканирования /uk/my/clothes."
                            await self._send_report(chat_id, err_msg)
                        elif on_complete_cb is not None:
                            await on_complete_cb(chat_id, user_id, scan_result)
                        else:
                            items_found = scan_result.get("items") or []
                            await self._send_report(
                                chat_id,
                                f"✅ Найдено моих активных объявлений: {len(items_found)} шт.",
                            )

                    elif kind == "relist":
                        limit = job.get("limit")
                        category_key = job.get("category_key")
                        item_ids = job.get("item_ids")
                        my_items = job.get("my_items")
                        if item_ids is not None:
                            self._current_task_title = f"Перевыставление моих товаров (выбрано {len(item_ids)} шт.)"
                        else:
                            self._current_task_title = f"Перевыставление моих товаров ({limit or 5} самых старых)"
                        report_text = await asyncio.to_thread(
                            self._execute_relist_sync,
                            limit,
                            category_key,
                            item_ids,
                            my_items,
                        )
                        await self._send_report(chat_id, report_text)

                    elif kind == "isolated_relist":
                        target_urls = job.get("urls") or []
                        profile_dir = job.get("chrome_profile_dir") or MOM_CHROME_PROFILE_DIR
                        cookies_path = job.get("cookies_file") or MOM_COOKIES_FILE
                        self._current_task_title = f"Изолированное перевыставление ({len(target_urls)} шт.)"
                        report_text = await asyncio.to_thread(
                            self._execute_isolated_relist_sync,
                            target_urls,
                            profile_dir,
                            cookies_path,
                        )
                        await self._send_report(chat_id, report_text)

            except asyncio.CancelledError:
                self._task_queue.task_done()
                break
            except Exception as err:
                logger.error(f"Ошибка выполнения задачи воркера ({kind}): {err}", exc_info=True)
                await self._send_report(chat_id, f"❌ Ошибка при выполнении задачи: {err}")
            finally:
                self._current_task_title = None
                self._task_queue.task_done()

            # Если за время работы накопились новые pending-ссылки в tg_queue.json — подхватываем их
            if not self._stopping and not self._publish_job_queued:
                if self.queue_store.pending_count() > 0:
                    await self.enqueue_publish_links(chat_id=self._last_links_chat_id)

    def _acquire_chrome_lock_sync(self, lock_obj: InterProcessFileLock, base_title: str) -> bool:
        def on_waiting():
            self._current_task_title = f"{base_title} (ожидание освобождения Chrome от main.py...)"
            logger.info("⏳ Ожидание освобождения общего lock-файла профиля Chrome...")

        acquired = lock_obj.acquire(
            blocking=True,
            poll_interval=1.0,
            should_abort_fn=lambda: self._stopping,
            on_wait_fn=on_waiting,
        )
        if acquired:
            self._current_task_title = base_title
        return acquired

    def _resolve_donor_username_for_record(self, published_record: dict, http_session=None) -> str | None:
        """
        Определяет username донора для опубликованного по прямой ссылке товара:
        1) из атрибутов спарсенного Product (если переданы);
        2) по наличию donor_item_id среди уже существующих профилей data/sync_profiles/*.json;
        3) со страницы карточки товара донора (через __APOLLO_STATE__ или ссылку /member/...).
        """
        product_obj = published_record.get("product")
        if product_obj is not None:
            for attr_name in ("donor_username", "seller_username"):
                raw_attr = getattr(product_obj, attr_name, None)
                if isinstance(raw_attr, str) and raw_attr.strip():
                    return self.profile_store._clean_username(raw_attr)

        donor_item_id = published_record.get("donor_item_id")
        if donor_item_id:
            existing_prof = self.profile_store.find_existing_profile_by_item_id(
                str(donor_item_id),
                exclude_profiles=(TG_MANUAL_PROFILE_NAME,),
            )
            if existing_prof:
                return existing_prof

        donor_url = published_record.get("donor_url")
        if donor_url and "/member/" in str(donor_url):
            member_match = re.search(r"/member/([^/?#]+)", str(donor_url))
            if member_match:
                return self.profile_store._clean_username(member_match.group(1))

        if http_session is not None and donor_url:
            try:
                resp = http_session.get(donor_url, timeout=HTTP_PAGE_TIMEOUT)
                raw_html = getattr(resp, "text", None)
                if isinstance(raw_html, str) and raw_html:
                    extracted_user = extract_donor_username_from_html(raw_html)
                    if extracted_user:
                        return self.profile_store._clean_username(extracted_user)
            except Exception as err:
                logger.debug(f"Не удалось определить автора карточки {donor_url} по HTTP: {err}")

        return None

    def _persist_direct_link_publication(self, published_record: dict, http_session=None) -> str:
        """
        Записывает опубликованный по прямой ссылке товар в базу профилей:
        в существующий профиль data/sync_profiles/<donor>.json или в data/sync_profiles/tg_manual.json,
        а также сразу отмечает ссылку выполненной в data/tg_queue.json.
        """
        donor_url = str(published_record.get("donor_url", "") or "")
        my_url = str(published_record.get("my_item_url", "") or "")
        donor_item_id = published_record.get("donor_item_id")
        my_item_id = published_record.get("my_item_id")
        title = str(published_record.get("title", "") or "")
        price = str(published_record.get("price", "") or "")

        donor_username = self._resolve_donor_username_for_record(
            published_record,
            http_session=http_session,
        )
        saved_profile_name = self.profile_store.save_manual_published_item(
            donor_url=donor_url,
            my_item_url=my_url,
            donor_item_id=donor_item_id,
            my_item_id=my_item_id,
            title=title,
            price=price,
            donor_username=donor_username,
            fallback_profile=TG_MANUAL_PROFILE_NAME,
        )
        if donor_url:
            self.queue_store.update_status(donor_url, "done", my_item_url=my_url)
        logger.info(
            f"💾 Прямая ссылка привязана к профилю '{saved_profile_name}.json': "
            f"донор #{donor_item_id} → мой товар #{my_item_id} ({my_url})"
        )
        return saved_profile_name

    def _execute_publish_links_sync(self, fallback_chat_id: int | None) -> list[tuple[int | None, str]]:
        pending_entries = self.queue_store.get_pending_items()
        if not pending_entries:
            return []

        batch_urls = []
        target_chat_id = fallback_chat_id
        for entry in pending_entries:
            url = entry.get("url")
            if url:
                batch_urls.append(url)
                if target_chat_id is None and entry.get("chat_id") is not None:
                    target_chat_id = entry.get("chat_id")

        if not batch_urls:
            return []

        base_title = f"Публикация ссылок (0/{len(batch_urls)})"
        worker_lock = InterProcessFileLock(self.lock_path)
        browser = None
        parser = None

        try:
            if not self._acquire_chrome_lock_sync(worker_lock, base_title):
                return []

            for url in batch_urls:
                self.queue_store.update_status(url, "processing")

            prepare_image_folder(SAVE_FOLDER)

            from src.config import PUBLISHER_MODE
            browser = BrowserManager(
                use_secondary_monitor=False,
                hidden_mode=False,
                headless=True,
                auto_start=(PUBLISHER_MODE != "api"),
            )
            poster = ShafaPoster(
                use_secondary_monitor=False,
                hidden_mode=False,
                browser_manager=browser,
                headless=True,
            )
            parser = ShafaParser()
            runner = PipelineRunner(
                browser=browser,
                poster=poster,
                parser=parser,
                profile_store=self.profile_store,
                prepare_images_fn=prepare_images_for_upload,
                cropped_folder=CROPPED_FOLDER,
                state_path=self.runner_state_path,
            )

            def on_item_start(item, index_num, total_count):
                self._current_task_title = f"Публикация ссылок ({index_num}/{total_count})"

            def on_item_published(published_record: dict):
                http_sess = getattr(parser, "session", None)
                self._persist_direct_link_publication(published_record, http_session=http_sess)

            summary = runner.run_manual_urls(
                urls=batch_urls,
                auto_publish=True,
                deactivate_original=False,
                use_secondary_monitor=False,
                hidden_mode=False,
                should_stop_fn=lambda: self._stopping,
                on_item_start_fn=on_item_start,
                on_item_published_fn=on_item_published,
            )

            if not summary.get("authorized", False):
                for url in batch_urls:
                    self.queue_store.update_status(url, "pending")
                return [(
                    target_chat_id,
                    "❌ Ошибка авторизации на Shafa.ua (сессия истекла или требуется вход).\n"
                    "Войдите в аккаунт через main.py — ссылки сохранены в очереди.",
                )]

            published_items = summary.get("published_items", [])
            failed_items = summary.get("failed_items", [])
            newly_published_urls = set()
            for pub_rec in published_items:
                p_url = pub_rec.get("donor_url")
                if p_url:
                    newly_published_urls.add(p_url)

            final_state = load_state(state_path=self.runner_state_path)
            state_by_url = {}
            if isinstance(final_state, dict):
                raw_state_urls = final_state.get("urls")
                if isinstance(raw_state_urls, list):
                    for st_item in raw_state_urls:
                        if isinstance(st_item, dict) and st_item.get("url"):
                            state_by_url[st_item["url"]] = st_item

            for url in batch_urls:
                if url in newly_published_urls:
                    continue

                st_entry = state_by_url.get(url)
                st_status = None
                if st_entry is not None:
                    st_status = st_entry.get("status")

                if st_status in ("success", "published"):
                    # Уже был ранее выставлен по данным StateManager (data/state.json)
                    my_url = st_entry.get("my_item_url")
                    self.queue_store.update_status(url, "done", my_item_url=my_url)
                elif st_status == "failed":
                    err_text = st_entry.get("error")
                    self.queue_store.update_status(url, "failed", error=err_text)
                else:
                    if summary.get("stopped"):
                        self.queue_store.update_status(url, "pending")
                    else:
                        self.queue_store.update_status(
                            url,
                            "skipped",
                            error="Товар продан или недоступен у донора",
                        )

            skipped_total = summary.get("skipped", 0)
            header_lines = [
                f"✅ Публикация по ссылкам завершена ({len(batch_urls)} шт.):",
                f"• Опубликовано: {len(published_items)} шт.",
                f"• Пропущено (ранее выставлено / продано / 404): {skipped_total} шт.",
                f"• Ошибок: {len(failed_items)} шт.",
            ]
            footer_lines = []
            if summary.get("stopped"):
                footer_lines.append(
                    "⚠️ Конвейер был остановлен (возможно, капча или потеря сессии). "
                    "Оставшиеся ссылки сохранены в очереди."
                )

            report_text = build_publication_report(
                header_lines=header_lines,
                published_items=published_items,
                failed_items=failed_items,
                footer_lines=footer_lines,
            )
            return [(target_chat_id, report_text)]

        except Exception as err:
            logger.error(f"Сбой при публикации очереди ссылок: {err}", exc_info=True)
            items_now = self.queue_store.load_items()
            for entry in items_now:
                if entry.get("status") == "processing":
                    entry["status"] = "pending"
            self.queue_store.save_items(items_now)
            short_err = summarize_error_reason(str(err))
            return [(target_chat_id, f"❌ Не удалось запустить публикацию ссылок: {short_err}")]
        finally:
            if parser is not None:
                parser.close()
            if browser is not None:
                browser.close()
            worker_lock.release()

    def _audit_manual_profile_items(
        self,
        driver,
        checker: SoldChecker,
        scanner: ProfileScanner,
        progress_callback=None,
    ) -> list[dict]:
        """
        Проверяет товары из виртуального профиля tg_manual.json напрямую по ссылкам доноров
        (так как у tg_manual нет единой витрины /member/tg_manual) и сверяет пропавшие с /uk/my/clothes.
        """
        profile_data = self.profile_store.load_profile(TG_MANUAL_PROFILE_NAME)
        if not profile_data:
            return []

        tracked_items = []
        for entry in profile_data.values():
            if not isinstance(entry, dict):
                continue
            if entry.get("audit_ignored") is True:
                continue
            if entry.get("status") == "published":
                tracked_items.append(entry)

        if not tracked_items:
            return []

        temp_parser = ShafaParser()
        missing_items = []
        total_tracked = len(tracked_items)

        try:
            for idx, item in enumerate(tracked_items, 1):
                donor_url = item.get("url", "")
                item_id = str(item.get("item_id", "") or "")
                if progress_callback is not None:
                    progress_callback(
                        f"Проверка прямых ссылок ({TG_MANUAL_PROFILE_NAME}): {idx}/{total_tracked}...",
                        0.8 * (idx / total_tracked),
                    )
                if not donor_url:
                    continue

                is_sold = None
                try:
                    resp = temp_parser.session.get(donor_url, timeout=HTTP_PAGE_TIMEOUT)
                    is_sold = check_donor_html_sold_or_unavailable(
                        getattr(resp, "text", None),
                        status_code=getattr(resp, "status_code", 0),
                    )
                except Exception as err:
                    logger.debug(f"Ошибка HTTP-проверки ссылки донора {donor_url}: {err}")

                if is_sold is True:
                    missing_items.append(item)
                    if item_id:
                        self.profile_store.mark_donor_sold(TG_MANUAL_PROFILE_NAME, item_id)
                elif is_sold is False:
                    if item_id:
                        self.profile_store.mark_donor_active(TG_MANUAL_PROFILE_NAME, item_id)
        finally:
            temp_parser.close()

        if not missing_items:
            return []

        user_listings = scanner.scan_target_account_listings(driver)
        if not user_listings:
            logger.error(
                "Личный кабинет вернул 0 объявлений при аудите tg_manual. Аудит остановлен для безопасности."
            )
            return []

        return checker.match_missing_items(TG_MANUAL_PROFILE_NAME, missing_items, user_listings)

    def _execute_audit_sync(self, profile_name: str) -> str:
        if profile_name == "__all__":
            label = "все профили"
        else:
            label = profile_name

        base_title = f"Аудит проданных: {label}"
        worker_lock = InterProcessFileLock(self.lock_path)
        browser = None

        try:
            if not self._acquire_chrome_lock_sync(worker_lock, base_title):
                return "⏹️ Аудит отменён (остановка бота)."

            browser = BrowserManager(
                use_secondary_monitor=False,
                hidden_mode=False,
                headless=True,
            )
            if not browser.is_authorized():
                return (
                    "❌ Ошибка авторизации на Shafa.ua!\n"
                    "Войдите в аккаунт через браузер в main.py и повторите аудит."
                )

            scanner = ProfileScanner()
            checker = SoldChecker(
                profile_store=self.profile_store,
                profile_scanner=scanner,
            )

            def on_audit_progress(msg, _frac):
                self._current_task_title = f"Аудит ({label}): {msg}"

            if profile_name == "__all__":
                raw_results = []
                all_saved = self.profile_store.get_saved_profiles()
                for saved_prof in all_saved:
                    if saved_prof == TG_MANUAL_PROFILE_NAME:
                        manual_res = self._audit_manual_profile_items(
                            browser.driver,
                            checker,
                            scanner,
                            progress_callback=on_audit_progress,
                        )
                        for m_entry in manual_res:
                            raw_results.append(m_entry)
                    else:
                        donor_res = checker.audit_donor_profile(
                            saved_prof,
                            browser.driver,
                            progress_callback=on_audit_progress,
                        )
                        for d_entry in donor_res:
                            raw_results.append(d_entry)
            elif profile_name == TG_MANUAL_PROFILE_NAME:
                raw_results = self._audit_manual_profile_items(
                    browser.driver,
                    checker,
                    scanner,
                    progress_callback=on_audit_progress,
                )
            else:
                username = self.profile_store._clean_username(profile_name)
                raw_results = checker.audit_donor_profile(
                    username,
                    browser.driver,
                    progress_callback=on_audit_progress,
                )

            active_sold_items = filter_active_sold_audit_results(raw_results)
            if not active_sold_items:
                return (
                    f"✅ Аудит проданных ({label}) завершён.\n"
                    "Позиций «Активен у вас + Продан у донора» не обнаружено!"
                )

            lines = [
                f"⚠️ Аудит проданных ({label}): найдено {len(active_sold_items)} поз. "
                "«Активен у вас + Продан у донора» (требуют снятия):\n"
            ]
            for idx, item in enumerate(active_sold_items, 1):
                title_str = format_audit_item_title(item)
                my_url = item.get("my_item_url", "")
                donor_user = item.get("donor_username", "")
                if profile_name == "__all__" and donor_user:
                    lines.append(f"{idx}. [{donor_user}] {title_str}\n{my_url}")
                else:
                    lines.append(f"{idx}. {title_str}\n{my_url}")

            return "\n\n".join(lines)

        finally:
            if browser is not None:
                browser.close()
            worker_lock.release()

    def _execute_scan_only_sync(self, profile_name: str) -> dict:
        """Выполняет только сканирование витрины донора и обновление локальной базы профиля."""
        username = self.profile_store._clean_username(profile_name)
        base_title = f"Сканирование витрины: {username}"
        worker_lock = InterProcessFileLock(self.lock_path)
        browser = None

        try:
            if not self._acquire_chrome_lock_sync(worker_lock, base_title):
                return {"ok": False, "error": "⏹️ Сканирование отменено (остановка бота)."}

            browser = BrowserManager(
                use_secondary_monitor=False,
                hidden_mode=False,
                headless=True,
            )
            if not browser.is_authorized():
                return {
                    "ok": False,
                    "error": (
                        "❌ Ошибка авторизации на Shafa.ua!\n"
                        "Войдите в аккаунт через браузер в main.py и повторите попытку."
                    ),
                }

            scanner = ProfileScanner()
            self._current_task_title = f"Сканирование витрины донора '{username}'..."

            def on_scan_step(count, _step):
                self._current_task_title = f"Сканирование '{username}': найдено {count} шт."

            scanned_items = scanner.scan_profile_items(
                username,
                driver=browser.driver,
                progress_callback=on_scan_step,
            )
            new_cnt, total_cnt = self.profile_store.upsert_scanned_items(username, scanned_items)
            stats = self.profile_store.get_stats(username)
            return {
                "ok": True,
                "error": None,
                "new_count": new_cnt,
                "total_count": total_cnt,
                "pending_count": stats.get("pending", 0),
            }
        finally:
            if browser is not None:
                browser.close()
            worker_lock.release()

    def _select_pending_preview(
        self,
        username: str,
        limit: int | None,
        category_key: str = None,
        selected_item_ids: list[str] = None,
    ) -> list[dict]:
        """Возвращает pending-товары с учётом фильтров category_key / selected_item_ids / limit."""
        if selected_item_ids is not None:
            items = self.profile_store.get_pending_items_by_ids(username, selected_item_ids)
            if limit and limit > 0:
                return items[:limit]
            return items
        if category_key is not None and str(category_key).strip() != "" and str(category_key).strip() != "__all__":
            return self.profile_store.get_pending_items_by_category(
                username,
                category_key=category_key,
                limit=limit,
            )
        return self.profile_store.get_items_by_status(
            username,
            status="pending",
            limit=limit,
        )

    def _execute_scan_and_transfer_sync(
        self,
        profile_name: str,
        limit: int | None,
        category_key: str = None,
        selected_item_ids: list[str] = None,
        skip_scan: bool = False,
    ) -> str:
        username = self.profile_store._clean_username(profile_name)
        if selected_item_ids is not None:
            limit_label = f"ручной выбор ({len(selected_item_ids)} шт.)"
        elif limit is not None:
            limit_label = str(limit)
        else:
            limit_label = "Все"

        if category_key and category_key != "__all__":
            cat_label = format_category_label(category_key)
        else:
            cat_label = "Все категории"

        if skip_scan:
            base_title = f"Перенос из базы: {username} ({cat_label}, {limit_label})"
        else:
            base_title = f"Скан и перенос: {username} (лимит: {limit_label})"

        if skip_scan:
            pending_check = self._select_pending_preview(
                username=username,
                limit=limit,
                category_key=category_key,
                selected_item_ids=selected_item_ids,
            )
            if not pending_check:
                stats_now = self.profile_store.get_stats(username)
                return (
                    f"ℹ️ В профиле «{username}» нет pending-товаров для выбранного фильтра ({cat_label}).\n"
                    f"Всего в базе: {stats_now['total']} (pending: {stats_now['pending']}, "
                    f"опубликовано: {stats_now['published']})."
                )

        worker_lock = InterProcessFileLock(self.lock_path)
        browser = None
        parser = None

        try:
            if not self._acquire_chrome_lock_sync(worker_lock, base_title):
                return "⏹️ Задача отменена (остановка бота)."

            prepare_image_folder(SAVE_FOLDER)
            browser = BrowserManager(
                use_secondary_monitor=False,
                hidden_mode=False,
                headless=True,
            )
            if not browser.is_authorized():
                return (
                    "❌ Ошибка авторизации на Shafa.ua!\n"
                    "Войдите в аккаунт через браузер в main.py и повторите попытку."
                )

            new_cnt = 0
            total_cnt = 0
            if not skip_scan:
                scanner = ProfileScanner()
                self._current_task_title = f"Сканирование витрины донора '{username}'..."

                def on_scan_step(count, _step):
                    self._current_task_title = f"Сканирование '{username}': найдено {count} шт."

                scanned_items = scanner.scan_profile_items(
                    username,
                    driver=browser.driver,
                    progress_callback=on_scan_step,
                )
                new_cnt, total_cnt = self.profile_store.upsert_scanned_items(username, scanned_items)

            pending_before = self._select_pending_preview(
                username=username,
                limit=limit,
                category_key=category_key,
                selected_item_ids=selected_item_ids,
            )
            if not pending_before:
                stats_after_scan = self.profile_store.get_stats(username)
                if skip_scan:
                    return (
                        f"ℹ️ В профиле «{username}» нет pending-товаров для переноса ({cat_label}).\n"
                        f"Опубликовано: {stats_after_scan['published']}."
                    )
                return (
                    f"✅ Сканирование профиля «{username}» завершено.\n"
                    f"Всего в базе: {total_cnt} (новых: {new_cnt}).\n"
                    f"Товаров со статусом pending для переноса нет (опубликовано: {stats_after_scan['published']})."
                )

            poster = ShafaPoster(
                use_secondary_monitor=False,
                hidden_mode=False,
                browser_manager=browser,
                headless=True,
            )
            parser = ShafaParser()
            runner = PipelineRunner(
                browser=browser,
                poster=poster,
                parser=parser,
                profile_store=self.profile_store,
                prepare_images_fn=prepare_images_for_upload,
                cropped_folder=CROPPED_FOLDER,
            )

            def on_migration_item_start(item, index_num, total_count):
                self._current_task_title = f"Перенос '{username}' ({index_num}/{total_count})"

            summary = runner.run_profile_migration(
                username=username,
                batch_limit=limit,
                auto_publish=True,
                use_secondary_monitor=False,
                hidden_mode=False,
                should_stop_fn=lambda: self._stopping,
                on_item_start_fn=on_migration_item_start,
                category_key=category_key,
                selected_item_ids=selected_item_ids,
                skip_scan=skip_scan,
            )

            stats_final = self.profile_store.get_stats(username)
            published_items = summary.get("published_items", [])
            failed_items = summary.get("failed_items", [])

            if skip_scan:
                header_lines = [
                    f"✅ Перенос профиля «{username}» завершён ({cat_label}, {limit_label}):",
                    f"• Перенесено успешно: {summary.get('success', 0)} шт.",
                    f"• Пропущено (дубли/продано): {summary.get('skipped', 0)} шт.",
                    f"• Ошибок: {summary.get('failed', 0)} шт.",
                    f"• Осталось в очереди pending профиля: {stats_final.get('pending', 0)} шт.",
                ]
            else:
                header_lines = [
                    f"✅ Скан и перенос профиля «{username}» завершён (лимит: {limit_label}):",
                    f"• Сканирование: всего {total_cnt} шт. (новых добавлено: {new_cnt})",
                    f"• Перенесено успешно: {summary.get('success', 0)} шт.",
                    f"• Пропущено (дубли/продано): {summary.get('skipped', 0)} шт.",
                    f"• Ошибок: {summary.get('failed', 0)} шт.",
                    f"• Осталось в очереди pending профиля: {stats_final.get('pending', 0)} шт.",
                ]
            footer_lines = []
            if summary.get("stopped"):
                footer_lines.append("⚠️ Перенос был приостановлен (капча, потеря сессии или остановка бота).")

            return build_publication_report(
                header_lines=header_lines,
                published_items=published_items,
                failed_items=failed_items,
                footer_lines=footer_lines,
            )

        finally:
            if parser is not None:
                parser.close()
            if browser is not None:
                browser.close()
            worker_lock.release()

    def _execute_scan_my_items_sync(self) -> dict:
        """Сканирует активные объявления из моего кабинета /uk/my/clothes."""
        base_title = "Сканирование моих объявлений (/uk/my/clothes)"
        worker_lock = InterProcessFileLock(self.lock_path)
        browser = None

        try:
            if not self._acquire_chrome_lock_sync(worker_lock, base_title):
                return {"ok": False, "error": "⏹️ Сканирование отменено (остановка бота).", "items": []}

            browser = BrowserManager(
                use_secondary_monitor=False,
                hidden_mode=False,
                headless=True,
            )
            if not browser.is_authorized():
                return {
                    "ok": False,
                    "error": (
                        "❌ Ошибка авторизации на Shafa.ua!\n"
                        "Войдите в аккаунт через браузер в main.py и повторите попытку."
                    ),
                    "items": [],
                }

            runner = PipelineRunner(
                browser=browser,
                poster=None,
                parser=None,
                profile_store=self.profile_store,
                profile_scanner=ProfileScanner(),
            )
            items = runner.scan_my_active_items(headless=True)
            return {
                "ok": True,
                "error": None,
                "items": items,
            }
        finally:
            if browser is not None:
                browser.close()
            worker_lock.release()

    def _execute_relist_sync(
        self,
        limit: int | None = 5,
        category_key: str = None,
        item_ids: list[str] = None,
        my_items: list[dict] = None,
    ) -> str:
        if category_key and category_key != "__all__":
            cat_label = format_category_label(category_key)
        else:
            cat_label = "Все категории"

        if item_ids is not None:
            limit_label = f"ручной выбор ({len(item_ids)} шт.)"
        elif limit is not None:
            limit_label = f"{limit} самых старых"
        else:
            limit_label = "все"

        base_title = f"Перевыставление моих товаров ({cat_label}, {limit_label})"
        worker_lock = InterProcessFileLock(self.lock_path)
        browser = None
        parser = None

        try:
            if not self._acquire_chrome_lock_sync(worker_lock, base_title):
                return "⏹️ Перевыставление отменено (остановка бота)."

            prepare_image_folder(SAVE_FOLDER)
            browser = BrowserManager(
                use_secondary_monitor=False,
                hidden_mode=False,
                headless=True,
            )
            if not browser.is_authorized():
                return (
                    "❌ Ошибка авторизации на Shafa.ua!\n"
                    "Войдите в аккаунт через браузер в main.py и повторите попытку."
                )

            poster = ShafaPoster(
                use_secondary_monitor=False,
                hidden_mode=False,
                browser_manager=browser,
                headless=True,
            )
            parser = ShafaParser()
            runner = PipelineRunner(
                browser=browser,
                poster=poster,
                parser=parser,
                profile_store=self.profile_store,
                prepare_images_fn=prepare_images_for_upload,
                cropped_folder=CROPPED_FOLDER,
                profile_scanner=ProfileScanner(),
            )

            def on_relist_item_start(item, index_num, total_count):
                self._current_task_title = f"Перевыставление ({index_num}/{total_count})"

            summary = runner.run_my_relist(
                item_ids=item_ids,
                category_key=category_key,
                limit=limit,
                headless=True,
                my_items=my_items,
                use_secondary_monitor=False,
                hidden_mode=False,
                should_stop_fn=lambda: self._stopping,
                on_item_start_fn=on_relist_item_start,
            )

            if not summary.get("authorized", False):
                return (
                    "❌ Ошибка авторизации на Shafa.ua!\n"
                    "Войдите в аккаунт через браузер в main.py и повторите попытку."
                )

            if summary.get("total", 0) == 0:
                return (
                    f"ℹ️ В категории «{cat_label}» не найдено активных объявлений для перевыставления."
                )

            return build_relist_report(
                category_label=cat_label,
                limit_label=limit_label,
                summary=summary,
            )
        finally:
            if parser is not None:
                parser.close()
            if browser is not None:
                browser.close()
            worker_lock.release()

    def _execute_isolated_relist_sync(
        self,
        urls: list[str],
        chrome_profile_dir: str,
        cookies_file: str,
    ) -> str:
        """Запускает изолированное перевыставление под общим lock-файлом Chrome."""
        if not urls:
            return "ℹ️ Не найдено ссылок для перевыставления."

        base_title = f"Изолированное перевыставление (0/{len(urls)})"
        worker_lock = InterProcessFileLock(self.lock_path)

        try:
            if not self._acquire_chrome_lock_sync(worker_lock, base_title):
                return "⏹️ Перевыставление отменено (остановка бота)."

            def on_item_start(_item_url, index_num, total_count):
                self._current_task_title = f"Изолированное перевыставление ({index_num}/{total_count})"

            def should_stop():
                return self._stopping

            summary = run_isolated_relist_by_urls(
                urls=urls,
                chrome_profile_dir=chrome_profile_dir,
                cookies_file=cookies_file,
                headless=True,
                should_stop_fn=should_stop,
                on_item_start_fn=on_item_start,
            )
            return build_isolated_relist_report(summary)
        except Exception as err:
            logger.error(f"Сбой при изолированном перевыставлении: {err}", exc_info=True)
            short_err = summarize_error_reason(str(err))
            return f"❌ Не удалось выполнить перевыставление: {short_err}"
        finally:
            worker_lock.release()


def create_bot_router(
    queue_store: TgQueueStore,
    profile_store: ProfileStore,
    worker: TgWorkerManager,
    debouncer: LinkDebounceCollector,
    power_controller: PowerSleepController,
    scan_state: ScanSelectionState = None,
    relist_state: RelistSelectionState = None,
    mom_user_id: int | None = None,
    mom_chrome_profile_dir: str = MOM_CHROME_PROFILE_DIR,
    mom_cookies_file: str = MOM_COOKIES_FILE,
) -> Router:
    """Создаёт и настраивает Router со всеми командами, кнопками меню и приёмом ссылок."""
    router = Router()
    if scan_state is not None:
        state_store = scan_state
    else:
        state_store = ScanSelectionState()
    if relist_state is not None:
        relist_store = relist_state
    else:
        relist_store = RelistSelectionState()

    def _resolve_user_id_from_message(message: Message) -> int:
        if message.from_user is not None:
            return int(message.from_user.id)
        return int(message.chat.id)

    def _resolve_user_id_from_callback(callback: CallbackQuery) -> int:
        if callback.from_user is not None:
            return int(callback.from_user.id)
        if callback.message is not None and callback.message.chat is not None:
            return int(callback.message.chat.id)
        return 0

    def _resolve_chat_id_from_callback(callback: CallbackQuery) -> int | None:
        if callback.message is not None and callback.message.chat is not None:
            return int(callback.message.chat.id)
        if callback.from_user is not None:
            return int(callback.from_user.id)
        return None

    def _is_mom_user_id(user_id) -> bool:
        if mom_user_id is None or user_id is None:
            return False
        parsed_uid = parse_optional_tg_user_id(user_id)
        if parsed_uid is None:
            return False
        return parsed_uid == mom_user_id

    def _is_mom_message(message: Message) -> bool:
        if mom_user_id is None:
            return False
        if message.from_user is None:
            return False
        return _is_mom_user_id(getattr(message.from_user, "id", None))

    def _is_mom_callback(callback: CallbackQuery) -> bool:
        if mom_user_id is None:
            return False
        if callback.from_user is None:
            return False
        return _is_mom_user_id(getattr(callback.from_user, "id", None))

    def _build_profile_mode_text(profile_name: str) -> str:
        stats = profile_store.get_stats(profile_name)
        return (
            f"👤 Профиль: {profile_name}\n"
            f"В базе сейчас: всего {stats['total']} | ожидают (pending): {stats['pending']} | "
            f"опубликовано: {stats['published']}\n\n"
            "Выберите действие:"
        )

    @router.message(Command("start", "menu"))
    async def handle_start(message: Message):
        if _is_mom_message(message):
            await message.answer(
                MOM_START_GREETING,
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        await message.answer(
            "🤖 Фоновый бот Shafa Parser активен.\n\n"
            "• Отправьте или перешлите сообщения со ссылками shafa.ua — они склеятся (debounce 6 сек), "
            "дедуплицируются и автоматически опубликуются.\n"
            "• Используйте кнопки меню ниже для аудита, сканирования и проверки очереди.",
            reply_markup=build_main_menu_keyboard(),
        )

    @router.message(Command("status"))
    @router.message(F.text == BTN_STATUS_QUEUE)
    async def handle_status(message: Message):
        if _is_mom_message(message):
            await message.answer(
                MOM_START_GREETING,
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        current_task = worker.current_task_title
        if current_task:
            task_line = f"⚙️ Выполняется: {current_task}"
        else:
            task_line = "🟢 Свободен (нет активной задачи)"

        worker_q_size = worker.queued_tasks_count
        pending_links = queue_store.pending_count()
        buffered_links = debouncer.buffered_urls_count()

        if power_controller.is_sleep_blocked:
            power_line = "🔌 От сети (анти-сон ES_SYSTEM_REQUIRED активен)"
        else:
            power_line = "🔋 От батареи / анти-сон снят"

        lines = [
            "📊 Статус воркера и очереди:",
            f"• Текущая задача: {task_line}",
            f"• Задач в очереди воркера: {worker_q_size}",
            f"• Ссылок в очереди (tg_queue.json): {pending_links}",
        ]
        if buffered_links > 0:
            lines.append(f"• В буфере склейки (debounce): {buffered_links}")
        lines.append(f"• Питание: {power_line}")

        await message.answer(
            "\n".join(lines),
            reply_markup=build_main_menu_keyboard(),
        )

    @router.message(F.text == BTN_AUDIT_SOLD)
    async def handle_audit_menu(message: Message):
        if _is_mom_message(message):
            await message.answer(
                MOM_START_GREETING,
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        profiles = profile_store.get_saved_profiles()
        if not profiles:
            await message.answer(
                "⚠️ В папке data/sync_profiles/ нет сохранённых профилей (.json).",
                reply_markup=build_main_menu_keyboard(),
            )
            return

        kb = build_profiles_inline_keyboard(profiles, action_prefix="audit_run", include_all=True)
        await message.answer(
            "🔍 Выберите профиль донора для запуска аудита проданных товаров:",
            reply_markup=kb,
        )

    @router.message(F.text == BTN_SCAN_AND_TRANSFER)
    async def handle_scan_menu(message: Message):
        if _is_mom_message(message):
            await message.answer(
                MOM_START_GREETING,
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        profiles = get_scannable_donor_profiles(profile_store)
        if not profiles:
            await message.answer(
                "⚠️ В папке data/sync_profiles/ нет сохранённых профилей продавцов-доноров (.json).",
                reply_markup=build_main_menu_keyboard(),
            )
            return

        user_id = _resolve_user_id_from_message(message)
        session = state_store.get(user_id)
        session["profiles"] = list(profiles)
        session["profile"] = None
        session["categories"] = []
        session["cat_page"] = 0
        session["manual_items"] = []
        session["manual_page"] = 0
        session["selected_ids"] = []

        kb = build_scan_profiles_inline_keyboard(profiles)
        await message.answer(
            "🔄 Выберите профиль донора для сканирования и переноса:",
            reply_markup=kb,
        )

    @router.message(F.text == BTN_RELIST_OLD)
    async def handle_relist_menu(message: Message):
        if _is_mom_message(message):
            await message.answer(
                MOM_START_GREETING,
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        user_id = _resolve_user_id_from_message(message)
        chat_id = int(message.chat.id)
        session = relist_store.get(user_id)
        session["items"] = []
        session["categories"] = []
        session["cat_page"] = 0
        session["category_key"] = None
        session["category_label"] = "Все категории"
        session["category_count"] = 0
        session["manual_items"] = []
        session["manual_page"] = 0
        session["selected_ids"] = []

        async def on_my_scan_finished(target_chat_id: int, target_user_id: int, scan_res: dict):
            scanned_items = scan_res.get("items") or []
            cats = summarize_my_active_categories(scanned_items)
            user_sess = relist_store.get(target_user_id)
            user_sess["items"] = list(scanned_items)
            user_sess["categories"] = cats
            user_sess["cat_page"] = 0
            user_sess["category_key"] = None
            user_sess["category_label"] = "Все категории"
            user_sess["category_count"] = len(scanned_items)
            user_sess["manual_items"] = []
            user_sess["manual_page"] = 0
            user_sess["selected_ids"] = []

            cat_text, cat_kb = build_relist_categories_menu(cats, page=0)
            try:
                await worker.bot.send_message(
                    chat_id=target_chat_id,
                    text=cat_text,
                    reply_markup=cat_kb,
                    disable_web_page_preview=True,
                )
            except Exception as err:
                logger.error(f"Не удалось отправить меню моих категорий (chat_id={target_chat_id}): {err}")

        await worker.enqueue_scan_my_items(
            chat_id=chat_id,
            user_id=user_id,
            on_complete_cb=on_my_scan_finished,
        )
        await message.answer(
            "⏳ Сканирую ваши активные объявления (/uk/my/clothes)...\n"
            "Сразу после завершения откроется выбор категорий.",
            reply_markup=build_main_menu_keyboard(),
        )

    @router.callback_query(_is_mom_callback)
    async def handle_mom_callback_blocked(callback: CallbackQuery):
        await callback.answer("Эта кнопка недоступна.", show_alert=True)

    @router.callback_query(F.data == "noop")
    async def handle_callback_noop(callback: CallbackQuery):
        await callback.answer()

    @router.callback_query(F.data == "menu_cancel")
    async def handle_callback_cancel(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        state_store.clear(user_id)
        relist_store.clear(user_id)
        if callback.message is not None:
            try:
                await callback.message.edit_text("✖️ Действие отменено.")
            except Exception:
                pass
        await callback.answer()

    @router.callback_query(F.data.startswith("rcp:"))
    async def handle_callback_relist_categories_page(callback: CallbackQuery):
        raw_data = callback.data or ""
        parts = raw_data.split(":", 1)
        if len(parts) < 2 or not parts[1].isdigit():
            await callback.answer()
            return

        page = int(parts[1])
        user_id = _resolve_user_id_from_callback(callback)
        session = relist_store.get(user_id)
        categories = session.get("categories") or []
        if not categories:
            await callback.answer("Сессия устарела, нажмите «♻️ Поднять старые» заново", show_alert=True)
            return

        session["cat_page"] = page
        text, kb = build_relist_categories_menu(categories, page=page)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(F.data == "rc:all")
    async def handle_callback_relist_category_all(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        session = relist_store.get(user_id)
        all_items = session.get("items") or []
        if not all_items:
            await callback.answer("Сессия устарела, нажмите «♻️ Поднять старые» заново", show_alert=True)
            return

        session["category_key"] = None
        session["category_label"] = "Все категории"
        session["category_count"] = len(all_items)
        session["manual_items"] = []
        session["manual_page"] = 0
        session["selected_ids"] = []

        text, kb = build_relist_limit_menu("Все категории", len(all_items))
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(F.data.startswith("rc:"))
    async def handle_callback_relist_category_idx(callback: CallbackQuery):
        raw_data = callback.data or ""
        parts = raw_data.split(":", 1)
        if len(parts) < 2 or not parts[1].isdigit():
            await callback.answer("Некорректная категория", show_alert=True)
            return

        cat_idx = int(parts[1])
        user_id = _resolve_user_id_from_callback(callback)
        session = relist_store.get(user_id)
        categories = session.get("categories") or []
        all_items = session.get("items") or []
        if not all_items or cat_idx < 0 or cat_idx >= len(categories):
            await callback.answer("Сессия устарела, нажмите «♻️ Поднять старые» заново", show_alert=True)
            return

        chosen_cat = categories[cat_idx]
        cat_key = chosen_cat.get("category_key")
        cat_label = chosen_cat.get("category_label") or format_category_label(cat_key)
        cat_items = filter_my_active_items(all_items, category_key=cat_key)

        session["category_key"] = cat_key
        session["category_label"] = cat_label
        session["category_count"] = len(cat_items)
        session["manual_items"] = []
        session["manual_page"] = 0
        session["selected_ids"] = []

        text, kb = build_relist_limit_menu(cat_label, len(cat_items))
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(F.data == "rl:back")
    async def handle_callback_relist_limit_back(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        session = relist_store.get(user_id)
        categories = session.get("categories") or []
        if not categories:
            await callback.answer("Сессия устарела, нажмите «♻️ Поднять старые» заново", show_alert=True)
            return

        page = int(session.get("cat_page", 0))
        text, kb = build_relist_categories_menu(categories, page=page)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(F.data == "rl:man")
    async def handle_callback_relist_manual(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        session = relist_store.get(user_id)
        all_items = session.get("items") or []
        if not all_items:
            await callback.answer("Сессия устарела, нажмите «♻️ Поднять старые» заново", show_alert=True)
            return

        cat_key = session.get("category_key")
        cat_label = session.get("category_label") or "Все категории"
        items = filter_my_active_items(all_items, category_key=cat_key)
        session["manual_items"] = items
        session["manual_page"] = 0
        session["selected_ids"] = []

        text, kb = build_relist_manual_selection_menu(
            category_label=cat_label,
            items=items,
            selected_ids=[],
            page=0,
        )
        if callback.message is not None:
            await callback.message.edit_text(
                text,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        await callback.answer()

    @router.callback_query(F.data.startswith("rmt:"))
    async def handle_callback_relist_manual_toggle(callback: CallbackQuery):
        raw_data = callback.data or ""
        parts = raw_data.split(":", 1)
        if len(parts) < 2 or not parts[1].isdigit():
            await callback.answer()
            return

        item_idx = int(parts[1])
        user_id = _resolve_user_id_from_callback(callback)
        session = relist_store.get(user_id)
        items = session.get("manual_items") or []
        if item_idx < 0 or item_idx >= len(items):
            await callback.answer("Сессия устарела, откройте выбор заново", show_alert=True)
            return

        target_item_id = str(items[item_idx].get("item_id", "") or "")
        selected_ids = list(session.get("selected_ids") or [])
        if target_item_id in selected_ids:
            new_selected = []
            for sid in selected_ids:
                if sid != target_item_id:
                    new_selected.append(sid)
            selected_ids = new_selected
        else:
            if target_item_id:
                selected_ids.append(target_item_id)
        session["selected_ids"] = selected_ids

        cat_label = session.get("category_label") or "Все категории"
        page = int(session.get("manual_page", 0))
        text, kb = build_relist_manual_selection_menu(
            category_label=cat_label,
            items=items,
            selected_ids=selected_ids,
            page=page,
        )
        if callback.message is not None:
            await callback.message.edit_text(
                text,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        await callback.answer()

    @router.callback_query(F.data.startswith("rmp:"))
    async def handle_callback_relist_manual_page(callback: CallbackQuery):
        raw_data = callback.data or ""
        parts = raw_data.split(":", 1)
        if len(parts) < 2 or not parts[1].isdigit():
            await callback.answer()
            return

        page = int(parts[1])
        user_id = _resolve_user_id_from_callback(callback)
        session = relist_store.get(user_id)
        items = session.get("manual_items") or []
        if not items:
            await callback.answer("Сессия устарела, откройте выбор заново", show_alert=True)
            return

        session["manual_page"] = page
        cat_label = session.get("category_label") or "Все категории"
        selected_ids = list(session.get("selected_ids") or [])
        text, kb = build_relist_manual_selection_menu(
            category_label=cat_label,
            items=items,
            selected_ids=selected_ids,
            page=page,
        )
        if callback.message is not None:
            await callback.message.edit_text(
                text,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        await callback.answer()

    @router.callback_query(F.data == "rmback")
    async def handle_callback_relist_manual_back(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        session = relist_store.get(user_id)
        cat_label = session.get("category_label") or "Все категории"
        cat_count = len(session.get("manual_items") or [])
        text, kb = build_relist_limit_menu(cat_label, cat_count)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(F.data == "rmgo")
    async def handle_callback_relist_manual_submit(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        chat_id = _resolve_chat_id_from_callback(callback)
        session = relist_store.get(user_id)
        selected_ids = list(session.get("selected_ids") or [])
        all_items = list(session.get("items") or [])
        if not all_items:
            await callback.answer("Сессия устарела, нажмите «♻️ Поднять старые» заново", show_alert=True)
            return

        if len(selected_ids) == 0:
            await callback.answer("Выберите хотя бы один товар", show_alert=True)
            return

        cat_key = session.get("category_key")
        cat_label = session.get("category_label") or "Все категории"

        if chat_id is not None:
            await worker.enqueue_relist(
                chat_id=chat_id,
                limit=None,
                category_key=cat_key,
                item_ids=selected_ids,
                my_items=all_items,
            )

        if callback.message is not None:
            await callback.message.edit_text(
                f"⏳ Ручное перевыставление поставлено в очередь воркера:\n"
                f"• Категория: {cat_label}\n"
                f"• Выбрано товаров: {len(selected_ids)} шт."
            )
        await callback.answer("Задача добавлена")

    @router.callback_query(F.data.in_(("rl:5", "rl:10", "rl:20")))
    async def handle_callback_relist_run(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        chat_id = _resolve_chat_id_from_callback(callback)
        session = relist_store.get(user_id)
        all_items = list(session.get("items") or [])
        if not all_items:
            await callback.answer("Сессия устарела, нажмите «♻️ Поднять старые» заново", show_alert=True)
            return

        raw_data = callback.data or ""
        if raw_data == "rl:5":
            limit_val = 5
        elif raw_data == "rl:10":
            limit_val = 10
        else:
            limit_val = 20

        cat_key = session.get("category_key")
        cat_label = session.get("category_label") or "Все категории"

        if chat_id is not None:
            await worker.enqueue_relist(
                chat_id=chat_id,
                limit=limit_val,
                category_key=cat_key,
                item_ids=None,
                my_items=all_items,
            )

        if callback.message is not None:
            await callback.message.edit_text(
                f"⏳ Перевыставление старых товаров поставлено в очередь воркера:\n"
                f"• Категория: {cat_label}\n"
                f"• Количество: {limit_val} самых старых"
            )
        await callback.answer("Задача добавлена")

    @router.callback_query(F.data == "scan_back")
    async def handle_callback_scan_back(callback: CallbackQuery):
        profiles = get_scannable_donor_profiles(profile_store)
        user_id = _resolve_user_id_from_callback(callback)
        session = state_store.get(user_id)
        session["profiles"] = list(profiles)
        session["profile"] = None

        if callback.message is not None:
            if not profiles:
                await callback.message.edit_text("⚠️ Профили доноров не найдены.")
            else:
                kb = build_scan_profiles_inline_keyboard(profiles)
                await callback.message.edit_text(
                    "🔄 Выберите профиль донора для сканирования и переноса:",
                    reply_markup=kb,
                )
        await callback.answer()

    @router.callback_query(F.data.startswith("audit_run:"))
    async def handle_callback_audit_run(callback: CallbackQuery):
        raw_data = callback.data or ""
        parts = raw_data.split(":", 1)
        if len(parts) < 2 or not parts[1]:
            await callback.answer("Некорректный профиль", show_alert=True)
            return

        chosen_profile = parts[1]
        saved_profiles = profile_store.get_saved_profiles()
        if chosen_profile != "__all__" and chosen_profile not in saved_profiles:
            await callback.answer("Профиль не найден", show_alert=True)
            return

        if chosen_profile == "__all__":
            display_name = "все сохранённые профили"
        else:
            display_name = chosen_profile

        chat_id = _resolve_chat_id_from_callback(callback)
        if chat_id is not None:
            await worker.enqueue_audit(chat_id=chat_id, profile_name=chosen_profile)

        if callback.message is not None:
            await callback.message.edit_text(
                f"⏳ Аудит проданных ({display_name}) поставлен в очередь воркера."
            )
        await callback.answer("Задача добавлена")

    @router.callback_query(F.data.startswith("sp:"))
    async def handle_callback_scan_profile_idx(callback: CallbackQuery):
        raw_data = callback.data or ""
        parts = raw_data.split(":", 1)
        if len(parts) < 2 or not parts[1].isdigit():
            await callback.answer("Некорректный профиль", show_alert=True)
            return

        prof_idx = int(parts[1])
        user_id = _resolve_user_id_from_callback(callback)
        session = state_store.get(user_id)
        profiles = session.get("profiles")
        if not profiles:
            profiles = get_scannable_donor_profiles(profile_store)
            session["profiles"] = list(profiles)

        if prof_idx < 0 or prof_idx >= len(profiles):
            await callback.answer("Сессия устарела, откройте «Скан и перенос» заново", show_alert=True)
            return

        chosen_profile = profiles[prof_idx]
        saved_profiles = get_scannable_donor_profiles(profile_store)
        if chosen_profile not in saved_profiles:
            await callback.answer("Профиль не найден", show_alert=True)
            return

        session["profile"] = chosen_profile
        session["categories"] = []
        session["cat_page"] = 0
        session["category_key"] = None
        session["category_label"] = "Все категории"
        session["manual_items"] = []
        session["manual_page"] = 0
        session["selected_ids"] = []

        kb = build_scan_mode_inline_keyboard()
        if callback.message is not None:
            await callback.message.edit_text(
                _build_profile_mode_text(chosen_profile),
                reply_markup=kb,
            )
        await callback.answer()

    @router.callback_query(F.data == "sm:db")
    async def handle_callback_mode_from_db(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        session = state_store.get(user_id)
        chosen_profile = session.get("profile")
        if not chosen_profile:
            await callback.answer("Сессия устарела, выберите профиль заново", show_alert=True)
            return

        categories = profile_store.get_pending_categories_summary(chosen_profile)
        session["categories"] = categories
        session["cat_page"] = 0

        text, kb = build_categories_menu(chosen_profile, categories, page=0)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(F.data == "sm:scan")
    async def handle_callback_mode_rescan(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        chat_id = _resolve_chat_id_from_callback(callback)
        session = state_store.get(user_id)
        chosen_profile = session.get("profile")
        if not chosen_profile:
            await callback.answer("Сессия устарела, выберите профиль заново", show_alert=True)
            return

        async def on_scan_finished(target_chat_id: int, target_user_id: int, prof: str, scan_res: dict):
            user_sess = state_store.get(target_user_id)
            user_sess["profile"] = prof
            cats = profile_store.get_pending_categories_summary(prof)
            user_sess["categories"] = cats
            user_sess["cat_page"] = 0
            note = (
                f"✅ Сканирование «{prof}» завершено: "
                f"всего {scan_res.get('total_count', 0)} шт. "
                f"(новых: {scan_res.get('new_count', 0)}, pending: {scan_res.get('pending_count', 0)})."
            )
            cat_text, cat_kb = build_categories_menu(prof, cats, page=0, prefix_note=note)
            try:
                await worker.bot.send_message(
                    chat_id=target_chat_id,
                    text=cat_text,
                    reply_markup=cat_kb,
                    disable_web_page_preview=True,
                )
            except Exception as err:
                logger.error(f"Не удалось отправить меню категорий после скана (chat_id={target_chat_id}): {err}")

        if chat_id is not None:
            await worker.enqueue_scan_only(
                chat_id=chat_id,
                user_id=user_id,
                profile_name=chosen_profile,
                on_complete_cb=on_scan_finished,
            )

        if callback.message is not None:
            await callback.message.edit_text(
                f"⏳ Сканирование витрины «{chosen_profile}» поставлено в очередь воркера.\n"
                "Сразу после завершения откроется меню категорий."
            )
        await callback.answer("Сканирование запущено")

    @router.callback_query(F.data == "sc:back")
    async def handle_callback_categories_back(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        session = state_store.get(user_id)
        chosen_profile = session.get("profile")
        if not chosen_profile:
            await callback.answer("Сессия устарела, выберите профиль заново", show_alert=True)
            return

        kb = build_scan_mode_inline_keyboard()
        if callback.message is not None:
            await callback.message.edit_text(
                _build_profile_mode_text(chosen_profile),
                reply_markup=kb,
            )
        await callback.answer()

    @router.callback_query(F.data.startswith("scp:"))
    async def handle_callback_categories_page(callback: CallbackQuery):
        raw_data = callback.data or ""
        parts = raw_data.split(":", 1)
        if len(parts) < 2 or not parts[1].isdigit():
            await callback.answer()
            return

        page = int(parts[1])
        user_id = _resolve_user_id_from_callback(callback)
        session = state_store.get(user_id)
        chosen_profile = session.get("profile")
        if not chosen_profile:
            await callback.answer("Сессия устарела, выберите профиль заново", show_alert=True)
            return

        categories = session.get("categories")
        if not categories:
            categories = profile_store.get_pending_categories_summary(chosen_profile)
            session["categories"] = categories

        session["cat_page"] = page
        text, kb = build_categories_menu(chosen_profile, categories, page=page)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(F.data == "sc:all")
    async def handle_callback_category_all(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        session = state_store.get(user_id)
        chosen_profile = session.get("profile")
        if not chosen_profile:
            await callback.answer("Сессия устарела, выберите профиль заново", show_alert=True)
            return

        all_pending = profile_store.get_pending_items_by_category(chosen_profile, category_key=None)
        session["category_key"] = None
        session["category_label"] = "Все категории"
        session["category_count"] = len(all_pending)
        session["manual_items"] = []
        session["manual_page"] = 0
        session["selected_ids"] = []

        text, kb = build_category_volume_menu(chosen_profile, "Все категории", len(all_pending))
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(F.data.startswith("sc:"))
    async def handle_callback_category_idx(callback: CallbackQuery):
        raw_data = callback.data or ""
        parts = raw_data.split(":", 1)
        if len(parts) < 2 or not parts[1].isdigit():
            await callback.answer("Некорректная категория", show_alert=True)
            return

        cat_idx = int(parts[1])
        user_id = _resolve_user_id_from_callback(callback)
        session = state_store.get(user_id)
        chosen_profile = session.get("profile")
        categories = session.get("categories") or []
        if not chosen_profile or cat_idx < 0 or cat_idx >= len(categories):
            await callback.answer("Сессия устарела, откройте категории заново", show_alert=True)
            return

        chosen_cat = categories[cat_idx]
        cat_key = chosen_cat.get("category_key")
        cat_label = chosen_cat.get("category_label") or format_category_label(cat_key)
        cat_items = profile_store.get_pending_items_by_category(chosen_profile, category_key=cat_key)

        session["category_key"] = cat_key
        session["category_label"] = cat_label
        session["category_count"] = len(cat_items)
        session["manual_items"] = []
        session["manual_page"] = 0
        session["selected_ids"] = []

        text, kb = build_category_volume_menu(chosen_profile, cat_label, len(cat_items))
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(F.data == "sv:back")
    async def handle_callback_volume_back(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        session = state_store.get(user_id)
        chosen_profile = session.get("profile")
        if not chosen_profile:
            await callback.answer("Сессия устарела, выберите профиль заново", show_alert=True)
            return

        categories = profile_store.get_pending_categories_summary(chosen_profile)
        session["categories"] = categories
        page = int(session.get("cat_page", 0))
        text, kb = build_categories_menu(chosen_profile, categories, page=page)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(F.data == "sv:man")
    async def handle_callback_volume_manual(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        session = state_store.get(user_id)
        chosen_profile = session.get("profile")
        if not chosen_profile:
            await callback.answer("Сессия устарела, выберите профиль заново", show_alert=True)
            return

        cat_key = session.get("category_key")
        cat_label = session.get("category_label") or "Все категории"
        items = profile_store.get_pending_items_by_category(chosen_profile, category_key=cat_key)
        session["manual_items"] = items
        session["manual_page"] = 0
        session["selected_ids"] = []

        text, kb = build_manual_selection_menu(
            profile_name=chosen_profile,
            category_label=cat_label,
            items=items,
            selected_ids=[],
            page=0,
        )
        if callback.message is not None:
            await callback.message.edit_text(
                text,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        await callback.answer()

    @router.callback_query(F.data.in_(("sv:5", "sv:10", "sv:all")))
    async def handle_callback_volume_run(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        chat_id = _resolve_chat_id_from_callback(callback)
        session = state_store.get(user_id)
        chosen_profile = session.get("profile")
        if not chosen_profile:
            await callback.answer("Сессия устарела, выберите профиль заново", show_alert=True)
            return

        raw_data = callback.data or ""
        if raw_data == "sv:5":
            limit_val = 5
            limit_label = "Первые 5"
        elif raw_data == "sv:10":
            limit_val = 10
            limit_label = "Первые 10"
        else:
            limit_val = None
            limit_label = "Все в категории"

        cat_key = session.get("category_key")
        cat_label = session.get("category_label") or "Все категории"

        if chat_id is not None:
            await worker.enqueue_scan_and_transfer(
                chat_id=chat_id,
                profile_name=chosen_profile,
                limit=limit_val,
                category_key=cat_key,
                selected_item_ids=None,
                skip_scan=True,
            )

        if callback.message is not None:
            await callback.message.edit_text(
                f"⏳ Задача переноса поставлена в очередь воркера:\n"
                f"• Профиль: {chosen_profile}\n"
                f"• Категория: {cat_label}\n"
                f"• Объём: {limit_label} (из базы без повторного скана)"
            )
        await callback.answer("Задача добавлена")

    @router.callback_query(F.data.startswith("mt:"))
    async def handle_callback_manual_toggle(callback: CallbackQuery):
        raw_data = callback.data or ""
        parts = raw_data.split(":", 1)
        if len(parts) < 2 or not parts[1].isdigit():
            await callback.answer()
            return

        item_idx = int(parts[1])
        user_id = _resolve_user_id_from_callback(callback)
        session = state_store.get(user_id)
        chosen_profile = session.get("profile")
        items = session.get("manual_items") or []
        if not chosen_profile or item_idx < 0 or item_idx >= len(items):
            await callback.answer("Сессия устарела, откройте выбор заново", show_alert=True)
            return

        target_item_id = str(items[item_idx].get("item_id", "") or "")
        selected_ids = list(session.get("selected_ids") or [])
        if target_item_id in selected_ids:
            new_selected = []
            for sid in selected_ids:
                if sid != target_item_id:
                    new_selected.append(sid)
            selected_ids = new_selected
        else:
            if target_item_id:
                selected_ids.append(target_item_id)
        session["selected_ids"] = selected_ids

        cat_label = session.get("category_label") or "Все категории"
        page = int(session.get("manual_page", 0))
        text, kb = build_manual_selection_menu(
            profile_name=chosen_profile,
            category_label=cat_label,
            items=items,
            selected_ids=selected_ids,
            page=page,
        )
        if callback.message is not None:
            await callback.message.edit_text(
                text,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        await callback.answer()

    @router.callback_query(F.data.startswith("mp:"))
    async def handle_callback_manual_page(callback: CallbackQuery):
        raw_data = callback.data or ""
        parts = raw_data.split(":", 1)
        if len(parts) < 2 or not parts[1].isdigit():
            await callback.answer()
            return

        page = int(parts[1])
        user_id = _resolve_user_id_from_callback(callback)
        session = state_store.get(user_id)
        chosen_profile = session.get("profile")
        items = session.get("manual_items") or []
        if not chosen_profile or not items:
            await callback.answer("Сессия устарела, откройте выбор заново", show_alert=True)
            return

        session["manual_page"] = page
        cat_label = session.get("category_label") or "Все категории"
        selected_ids = list(session.get("selected_ids") or [])
        text, kb = build_manual_selection_menu(
            profile_name=chosen_profile,
            category_label=cat_label,
            items=items,
            selected_ids=selected_ids,
            page=page,
        )
        if callback.message is not None:
            await callback.message.edit_text(
                text,
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        await callback.answer()

    @router.callback_query(F.data == "mback")
    async def handle_callback_manual_back(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        session = state_store.get(user_id)
        chosen_profile = session.get("profile")
        if not chosen_profile:
            await callback.answer("Сессия устарела, выберите профиль заново", show_alert=True)
            return

        cat_label = session.get("category_label") or "Все категории"
        cat_count = len(session.get("manual_items") or [])
        text, kb = build_category_volume_menu(chosen_profile, cat_label, cat_count)
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(F.data == "mgo")
    async def handle_callback_manual_submit(callback: CallbackQuery):
        user_id = _resolve_user_id_from_callback(callback)
        chat_id = _resolve_chat_id_from_callback(callback)
        session = state_store.get(user_id)
        chosen_profile = session.get("profile")
        selected_ids = list(session.get("selected_ids") or [])
        if not chosen_profile:
            await callback.answer("Сессия устарела, выберите профиль заново", show_alert=True)
            return

        if len(selected_ids) == 0:
            await callback.answer("Выберите хотя бы один товар", show_alert=True)
            return

        cat_key = session.get("category_key")
        cat_label = session.get("category_label") or "Все категории"

        if chat_id is not None:
            await worker.enqueue_scan_and_transfer(
                chat_id=chat_id,
                profile_name=chosen_profile,
                limit=None,
                category_key=cat_key,
                selected_item_ids=selected_ids,
                skip_scan=True,
            )

        if callback.message is not None:
            await callback.message.edit_text(
                f"⏳ Ручной перенос поставлен в очередь воркера:\n"
                f"• Профиль: {chosen_profile}\n"
                f"• Категория: {cat_label}\n"
                f"• Выбрано товаров: {len(selected_ids)} шт. (из базы без повторного скана)"
            )
        await callback.answer("Задача добавлена")

    @router.message()
    async def handle_incoming_message(message: Message):
        urls = extract_shafa_urls_from_message(message)
        if _is_mom_message(message):
            if not urls:
                await message.answer(
                    MOM_START_GREETING,
                    reply_markup=ReplyKeyboardRemove(),
                )
                return

            chat_id = int(message.chat.id)
            await worker.enqueue_isolated_relist(
                chat_id=chat_id,
                urls=urls,
                chrome_profile_dir=mom_chrome_profile_dir,
                cookies_file=mom_cookies_file,
            )
            await message.answer(
                f"⏳ Ссылки приняты в очередь на перевыставление ({len(urls)} шт.).\n"
                "Как закончу — пришлю новые ссылки!",
                reply_markup=ReplyKeyboardRemove(),
            )
            return

        if not urls:
            await message.answer(
                "Отправьте или перешлите ссылки на товары shafa.ua, либо выберите действие в меню 👇",
                reply_markup=build_main_menu_keyboard(),
            )
            return

        chat_id = message.chat.id
        add_result = queue_store.add_urls(urls, chat_id=chat_id)
        debouncer.record_message_links(
            chat_id=chat_id,
            added_urls=add_result["added"],
            duplicate_urls=add_result["duplicates"],
        )

    return router


async def power_monitor_loop(
    power_controller: PowerSleepController,
    interval_seconds: float = POWER_CHECK_INTERVAL_SECONDS,
):
    """Фоновая задача на главном потоке: следит за питанием от сети и держит/снимает ES_SYSTEM_REQUIRED."""
    power_controller.refresh()
    try:
        while True:
            await asyncio.sleep(interval_seconds)
            power_controller.refresh()
    except asyncio.CancelledError:
        pass
    finally:
        power_controller.release()


async def async_main():
    load_dotenv(os.path.join(BASE_DIR, ".env"))

    bot_token = os.getenv("TG_BOT_TOKEN", "").strip()
    raw_allowed_ids = os.getenv("TG_ALLOWED_IDS", "").strip()
    allowed_ids = parse_allowed_ids(raw_allowed_ids)

    mom_user_id = parse_optional_tg_user_id(os.getenv("MOM_TG_USER_ID"))
    if mom_user_id is None:
        mom_user_id = MOM_TG_USER_ID

    mom_chrome_profile_dir = resolve_config_path(
        os.getenv("MOM_CHROME_PROFILE_DIR"),
        MOM_CHROME_PROFILE_DIR,
    )
    mom_cookies_file = resolve_config_path(
        os.getenv("MOM_COOKIES_FILE"),
        MOM_COOKIES_FILE,
    )

    if not bot_token:
        logger.error("TG_BOT_TOKEN не задан в .env! Укажите токен бота и перезапустите tg_bot.py.")
        return

    if not allowed_ids and mom_user_id is None:
        logger.error("TG_ALLOWED_IDS и MOM_TG_USER_ID пусты в .env! Бот не будет отвечать никому до настройки.")

    instance_lock = InterProcessFileLock(TG_BOT_INSTANCE_LOCK_PATH)
    if not instance_lock.acquire(blocking=False):
        logger.warning("Экземпляр tg_bot.py уже запущен в системе. Повторный запуск отменён.")
        return

    bot = Bot(token=bot_token)
    dp = Dispatcher()

    auth_middleware = AllowedUsersMiddleware(allowed_ids, mom_user_id=mom_user_id)
    dp.message.outer_middleware(auth_middleware)
    dp.callback_query.outer_middleware(auth_middleware)

    queue_store = TgQueueStore(TG_QUEUE_PATH)
    recovered_count = queue_store.recover_interrupted()
    if recovered_count > 0:
        logger.info(f"Восстановлено прерванных ссылок в tg_queue.json: {recovered_count} шт.")

    profile_store = ProfileStore()
    power_controller = PowerSleepController()
    worker = TgWorkerManager(
        bot=bot,
        queue_store=queue_store,
        profile_store=profile_store,
    )

    async def on_debounce_flush(
        chat_id: int,
        added_urls: list[str],
        duplicate_urls: list[str],
        messages_count: int,
    ):
        pending_total = queue_store.pending_count()
        lines = []
        if messages_count > 1:
            lines.append(f"📥 Склеено сообщений: {messages_count}")
        lines.append(
            f"Добавлено новых ссылок: {len(added_urls)} шт. "
            f"(дубликатов пропущено: {len(duplicate_urls)} шт.)."
        )
        lines.append(f"Всего ожидает в очереди: {pending_total} шт.")

        try:
            await bot.send_message(
                chat_id=chat_id,
                text="\n".join(lines),
                reply_markup=build_main_menu_keyboard(),
            )
        except Exception as err:
            logger.error(f"Ошибка отправки подтверждения очереди (chat_id={chat_id}): {err}")

        if pending_total > 0:
            await worker.enqueue_publish_links(chat_id=chat_id)

    debouncer = LinkDebounceCollector(
        on_flush=on_debounce_flush,
        debounce_seconds=TG_DEBOUNCE_SECONDS,
    )

    router = create_bot_router(
        queue_store=queue_store,
        profile_store=profile_store,
        worker=worker,
        debouncer=debouncer,
        power_controller=power_controller,
        mom_user_id=mom_user_id,
        mom_chrome_profile_dir=mom_chrome_profile_dir,
        mom_cookies_file=mom_cookies_file,
    )
    dp.include_router(router)

    power_task = asyncio.create_task(power_monitor_loop(power_controller))
    worker.start()

    # Если с прошлого запуска остались неопубликованные ссылки — запускаем их обработку
    existing_pending = queue_store.get_pending_items()
    if existing_pending:
        resume_chat_id = existing_pending[0].get("chat_id")
        if resume_chat_id is None and len(allowed_ids) == 1:
            for single_id in allowed_ids:
                resume_chat_id = single_id
        logger.info(f"Подхват необработанных ссылок из tg_queue.json: {len(existing_pending)} шт.")
        await worker.enqueue_publish_links(chat_id=resume_chat_id)

    if mom_user_id is not None:
        mom_status_str = f"включён (ID {mom_user_id})"
    else:
        mom_status_str = "отключён"
    logger.info(
        f"🚀 Telegram-бот запущен (админов: {len(allowed_ids)}, режим mom: {mom_status_str})."
    )
    try:
        await dp.start_polling(bot)
    finally:
        logger.info("Остановка Telegram-бота...")
        await debouncer.cancel_all()
        await worker.stop()
        power_task.cancel()
        try:
            await power_task
        except asyncio.CancelledError:
            pass
        power_controller.release()
        await bot.session.close()
        instance_lock.release()
        logger.info("Telegram-бот остановлен.")


def main():
    ensure_safe_stdio()
    try:
        asyncio.run(async_main())
    except (KeyboardInterrupt, SystemExit):
        pass


if __name__ == "__main__":
    main()
