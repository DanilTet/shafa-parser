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
    TelegramObject,
)
from dotenv import load_dotenv

from src.browser.manager import BrowserManager
from src.config import (
    BASE_DIR,
    CHROME_WORKER_LOCK_PATH,
    CROPPED_FOLDER,
    HTTP_PAGE_TIMEOUT,
    SAVE_FOLDER,
    TG_BOT_INSTANCE_LOCK_PATH,
    TG_DEBOUNCE_SECONDS,
    TG_QUEUE_PATH,
)
from src.dictionaries import UI_PLACEHOLDER_TITLES
from src.publisher.poster import ShafaPoster
from src.scraper.parser import ShafaParser
from src.scraper.profile_scanner import ProfileScanner
from src.sync.pipeline_runner import PipelineRunner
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
BTN_STATUS_QUEUE = "Статус / Очередь"

POWER_CHECK_INTERVAL_SECONDS = 30.0
TELEGRAM_MAX_CHUNK_LEN = 3800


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


class AllowedUsersMiddleware(BaseMiddleware):
    """
    Middleware доступа: пропускает сообщения и нажатия кнопок только от пользователей
    из белого списка TG_ALLOWED_IDS. Всех остальных молча игнорирует.
    """

    def __init__(self, allowed_ids: set[int]):
        super().__init__()
        self.allowed_ids = set(allowed_ids)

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

        if not is_user_allowed(user_id, self.allowed_ids):
            return None

        return await handler(event, data)


def build_main_menu_keyboard() -> ReplyKeyboardMarkup:
    """Создаёт постоянную клавиатуру главного меню бота."""
    rows = [
        [
            KeyboardButton(text=BTN_AUDIT_SOLD),
            KeyboardButton(text=BTN_SCAN_AND_TRANSFER),
        ],
        [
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

    async def enqueue_scan_and_transfer(self, chat_id: int, profile_name: str, limit: int | None):
        await self._task_queue.put({
            "kind": "scan_and_transfer",
            "chat_id": chat_id,
            "profile": profile_name,
            "limit": limit,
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

                elif kind == "scan_and_transfer":
                    prof = job.get("profile", "")
                    limit = job.get("limit")
                    if limit is not None:
                        limit_str = str(limit)
                    else:
                        limit_str = "Все"
                    self._current_task_title = f"Скан и перенос: {prof} (лимит: {limit_str})"
                    report_text = await asyncio.to_thread(self._execute_scan_and_transfer_sync, prof, limit)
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

            browser = BrowserManager(
                use_secondary_monitor=False,
                hidden_mode=False,
                headless=True,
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

    def _execute_scan_and_transfer_sync(self, profile_name: str, limit: int | None) -> str:
        username = self.profile_store._clean_username(profile_name)
        if limit is not None:
            limit_label = str(limit)
        else:
            limit_label = "Все"

        base_title = f"Скан и перенос: {username} (лимит: {limit_label})"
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

            pending_before = self.profile_store.get_items_by_status(
                username,
                status="pending",
                limit=limit,
            )
            if not pending_before:
                stats_after_scan = self.profile_store.get_stats(username)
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
            )

            stats_final = self.profile_store.get_stats(username)
            published_items = summary.get("published_items", [])
            failed_items = summary.get("failed_items", [])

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


def create_bot_router(
    queue_store: TgQueueStore,
    profile_store: ProfileStore,
    worker: TgWorkerManager,
    debouncer: LinkDebounceCollector,
    power_controller: PowerSleepController,
) -> Router:
    """Создаёт и настраивает Router со всеми командами, кнопками меню и приёмом ссылок."""
    router = Router()

    @router.message(Command("start", "menu"))
    async def handle_start(message: Message):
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
        profiles = get_scannable_donor_profiles(profile_store)
        if not profiles:
            await message.answer(
                "⚠️ В папке data/sync_profiles/ нет сохранённых профилей продавцов-доноров (.json).",
                reply_markup=build_main_menu_keyboard(),
            )
            return

        kb = build_profiles_inline_keyboard(profiles, action_prefix="scan_prof", include_all=False)
        await message.answer(
            "🔄 Выберите профиль донора для сканирования и переноса:",
            reply_markup=kb,
        )

    @router.callback_query(F.data == "menu_cancel")
    async def handle_callback_cancel(callback: CallbackQuery):
        if callback.message is not None:
            try:
                await callback.message.edit_text("✖️ Действие отменено.")
            except Exception:
                pass
        await callback.answer()

    @router.callback_query(F.data == "scan_back")
    async def handle_callback_scan_back(callback: CallbackQuery):
        profiles = get_scannable_donor_profiles(profile_store)
        if callback.message is not None:
            if not profiles:
                await callback.message.edit_text("⚠️ Профили доноров не найдены.")
            else:
                kb = build_profiles_inline_keyboard(profiles, action_prefix="scan_prof", include_all=False)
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

        chat_id = None
        if callback.message is not None and callback.message.chat is not None:
            chat_id = callback.message.chat.id
        elif callback.from_user is not None:
            chat_id = callback.from_user.id

        if chat_id is not None:
            await worker.enqueue_audit(chat_id=chat_id, profile_name=chosen_profile)

        if callback.message is not None:
            await callback.message.edit_text(
                f"⏳ Аудит проданных ({display_name}) поставлен в очередь воркера."
            )
        await callback.answer("Задача добавлена")

    @router.callback_query(F.data.startswith("scan_prof:"))
    async def handle_callback_scan_profile(callback: CallbackQuery):
        raw_data = callback.data or ""
        parts = raw_data.split(":", 1)
        if len(parts) < 2 or not parts[1]:
            await callback.answer("Некорректный профиль", show_alert=True)
            return

        chosen_profile = parts[1]
        saved_profiles = get_scannable_donor_profiles(profile_store)
        if chosen_profile not in saved_profiles:
            await callback.answer("Профиль не найден", show_alert=True)
            return

        stats = profile_store.get_stats(chosen_profile)
        kb = build_scan_limit_inline_keyboard(chosen_profile)
        if callback.message is not None:
            await callback.message.edit_text(
                f"👤 Профиль: {chosen_profile}\n"
                f"В базе сейчас: всего {stats['total']} | ожидают (pending): {stats['pending']} | "
                f"опубликовано: {stats['published']}\n\n"
                "Выберите лимит товаров для публикации после сканирования:",
                reply_markup=kb,
            )
        await callback.answer()

    @router.callback_query(F.data.startswith("scan_go:"))
    async def handle_callback_scan_go(callback: CallbackQuery):
        raw_data = callback.data or ""
        parts = raw_data.split(":")
        if len(parts) != 3:
            await callback.answer("Некорректные параметры", show_alert=True)
            return

        chosen_profile = parts[1]
        raw_limit = parts[2]

        saved_profiles = get_scannable_donor_profiles(profile_store)
        if chosen_profile not in saved_profiles:
            await callback.answer("Профиль не найден", show_alert=True)
            return

        limit_val = None
        limit_label = "Все"
        if raw_limit == "5":
            limit_val = 5
            limit_label = "5"
        elif raw_limit == "10":
            limit_val = 10
            limit_label = "10"
        elif raw_limit == "all":
            limit_val = None
            limit_label = "Все"
        else:
            await callback.answer("Некорректный лимит", show_alert=True)
            return

        chat_id = None
        if callback.message is not None and callback.message.chat is not None:
            chat_id = callback.message.chat.id
        elif callback.from_user is not None:
            chat_id = callback.from_user.id

        if chat_id is not None:
            await worker.enqueue_scan_and_transfer(
                chat_id=chat_id,
                profile_name=chosen_profile,
                limit=limit_val,
            )

        if callback.message is not None:
            await callback.message.edit_text(
                f"⏳ Задача «Скан и перенос» (профиль: {chosen_profile}, лимит: {limit_label}) "
                "поставлена в очередь воркера."
            )
        await callback.answer("Задача добавлена")

    @router.message()
    async def handle_incoming_message(message: Message):
        urls = extract_shafa_urls_from_message(message)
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

    if not bot_token:
        logger.error("TG_BOT_TOKEN не задан в .env! Укажите токен бота и перезапустите tg_bot.py.")
        return

    if not allowed_ids:
        logger.error("TG_ALLOWED_IDS пуст или некорректен в .env! Бот не будет отвечать никому до настройки.")

    instance_lock = InterProcessFileLock(TG_BOT_INSTANCE_LOCK_PATH)
    if not instance_lock.acquire(blocking=False):
        logger.warning("Экземпляр tg_bot.py уже запущен в системе. Повторный запуск отменён.")
        return

    bot = Bot(token=bot_token)
    dp = Dispatcher()

    auth_middleware = AllowedUsersMiddleware(allowed_ids)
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

    logger.info(f"🚀 Telegram-бот запущен (разрешённых пользователей: {len(allowed_ids)}).")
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
