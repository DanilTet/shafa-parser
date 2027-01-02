import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.types import ReplyKeyboardMarkup, ReplyKeyboardRemove

import src.sync.profile_store as profile_store_module
import src.utils.state_manager as state_manager_module
from src.browser.manager import BrowserManager
from src.config import (
    MOM_CHROME_PROFILE_DIR,
    MOM_COOKIES_FILE,
    MOM_TG_USER_ID,
    TG_DEBOUNCE_SECONDS,
)
from src.models import Product
from src.publisher.poster import check_published_item_status, deactivate_my_item
from src.scraper.parser import DonorItemUnavailableError
from src.sync.category_utils import format_category_label, parse_category_from_url
from src.sync.pipeline_runner import (
    PipelineRunner,
    fetch_my_item_live_stats,
    filter_my_active_items,
    run_isolated_relist_by_urls,
    summarize_my_active_categories,
)
from src.sync.profile_store import ProfileStore
from src.utils.display_utils import (
    ES_CONTINUOUS,
    ES_SYSTEM_REQUIRED,
    PowerSleepController,
)
from src.utils.lock_utils import InterProcessFileLock
from src.utils.state_manager import load_state
from tg_bot import (
    BTN_AUDIT_SOLD,
    BTN_RELIST_OLD,
    BTN_SCAN_AND_TRANSFER,
    BTN_STATUS_QUEUE,
    MOM_START_GREETING,
    ROLE_ADMIN,
    ROLE_MOM,
    TG_MANUAL_PROFILE_NAME,
    AllowedUsersMiddleware,
    LinkDebounceCollector,
    RelistSelectionState,
    ScanSelectionState,
    TgQueueStore,
    TgWorkerManager,
    build_categories_menu,
    build_category_volume_menu,
    build_isolated_relist_report,
    build_main_menu_keyboard,
    build_manual_selection_menu,
    build_publication_report,
    build_relist_categories_menu,
    build_relist_limit_menu,
    build_relist_manual_selection_menu,
    build_relist_report,
    build_scan_mode_inline_keyboard,
    build_scan_profiles_inline_keyboard,
    create_bot_router,
    extract_donor_username_from_html,
    extract_shafa_urls_from_message,
    extract_shafa_urls_from_text,
    filter_active_sold_audit_results,
    format_failed_item_line,
    format_published_item_line,
    format_short_title,
    get_scannable_donor_profiles,
    is_user_allowed,
    normalize_shafa_url,
    parse_allowed_ids,
    resolve_user_role,
    split_telegram_message,
    summarize_error_reason,
)


# =============================================================================
# 1. Фильтр доступа TG_ALLOWED_IDS и AllowedUsersMiddleware
# =============================================================================


def test_parse_allowed_ids_handles_commas_spaces_and_invalid_tokens():
    parsed = parse_allowed_ids(" 123456789 , +987654321, , invalid, -55, 0, 123456789 ")
    assert parsed == {123456789, 987654321}

    assert parse_allowed_ids("") == set()
    assert parse_allowed_ids("   ") == set()
    assert parse_allowed_ids(None) == set()


def test_is_user_allowed_checks_whitelist_strictly():
    whitelist = {111, 222}
    assert is_user_allowed(111, whitelist) is True
    assert is_user_allowed("222", whitelist) is True
    assert is_user_allowed(333, whitelist) is False
    assert is_user_allowed(None, whitelist) is False
    assert is_user_allowed("bad", whitelist) is False
    assert is_user_allowed(111, set()) is False


def test_allowed_users_middleware_allows_whitelisted_and_silently_ignores_others():
    async def run_scenario():
        middleware = AllowedUsersMiddleware({100500, 200600})
        handler = AsyncMock(return_value="handled_ok")

        allowed_event = SimpleNamespace(from_user=SimpleNamespace(id=100500))
        res_allowed = await middleware(handler, allowed_event, {})
        assert res_allowed == "handled_ok"
        assert handler.await_count == 1

        # Чужой пользователь: молча возвращается None, handler не вызывается
        foreign_event = SimpleNamespace(
            from_user=SimpleNamespace(id=999999),
            answer=AsyncMock(),
        )
        res_foreign = await middleware(handler, foreign_event, {})
        assert res_foreign is None
        assert handler.await_count == 1
        assert foreign_event.answer.await_count == 0

        # Событие без пользователя
        anon_event = SimpleNamespace(from_user=None)
        res_anon = await middleware(handler, anon_event, {})
        assert res_anon is None
        assert handler.await_count == 1

    asyncio.run(run_scenario())


# =============================================================================
# 2. Парсинг и дедупликация ссылок shafa.ua (текст, пересланные, caption, entities)
# =============================================================================


def test_normalize_and_extract_shafa_urls_from_text():
    raw_text = (
        "Посмотри эти вещи:\n"
        "1) https://shafa.ua/uk/women/sukni/217094977-suknya-zara?utm_source=tg!\n"
        "2) (http://www.shafa.ua/uk/men/dzhinsi/333444555-levis-501#gallery),\n"
        "3) shafa.ua/uk/p/777888999.\n"
        "4) Дубль первого товара короткой ссылкой: https://shafa.ua/uk/p/217094977\n"
        "5) Чужой сайт: https://google.com/search?q=shafa и корень https://shafa.ua/"
    )

    urls = extract_shafa_urls_from_text(raw_text)
    assert urls == [
        "https://shafa.ua/uk/women/sukni/217094977-suknya-zara",
        "https://shafa.ua/uk/men/dzhinsi/333444555-levis-501",
        "https://shafa.ua/uk/p/777888999",
    ]
    assert normalize_shafa_url("https://shafa.ua/") is None
    assert normalize_shafa_url("") is None


def test_extract_shafa_urls_from_message_text_caption_entities_and_forwarded():
    forwarded_msg = SimpleNamespace(
        forward_origin=SimpleNamespace(type="user"),
        text="Переслано: https://shafa.ua/uk/women/111222333-kurtka и скрытая ссылка ниже",
        entities=[
            SimpleNamespace(
                type="text_link",
                url="https://shafa.ua/uk/women/444555666-palto-mango?ref=share",
                offset=0,
                length=5,
            ),
            SimpleNamespace(
                type="text_link",
                url="https://t.me/some_channel",
                offset=6,
                length=5,
            ),
        ],
        caption="Фото с подписью shafa.ua/uk/p/888999000 и дубль https://shafa.ua/uk/p/111222333",
        caption_entities=[
            SimpleNamespace(
                type="text_link",
                url="https://www.shafa.ua/uk/men/999111222-krosivki-nike/",
                offset=0,
                length=4,
            ),
        ],
    )

    extracted = extract_shafa_urls_from_message(forwarded_msg)
    assert extracted == [
        "https://shafa.ua/uk/women/111222333-kurtka",
        "https://shafa.ua/uk/women/444555666-palto-mango",
        "https://shafa.ua/uk/p/888999000",
        "https://shafa.ua/uk/men/999111222-krosivki-nike",
    ]


# =============================================================================
# 3. Очередь data/tg_queue.json и склейка подряд идущих сообщений (debounce)
# =============================================================================


def test_tg_queue_store_persistence_deduplication_and_retry_failed(tmp_path):
    queue_file = str(tmp_path / "tg_queue.json")
    store = TgQueueStore(queue_path=queue_file)

    first_batch = store.add_urls(
        [
            "https://shafa.ua/uk/women/100001-platya",
            "https://shafa.ua/uk/p/100001",
            "https://shafa.ua/uk/men/100002-kurtka",
        ],
        chat_id=777,
    )
    assert first_batch["added"] == [
        "https://shafa.ua/uk/women/100001-platya",
        "https://shafa.ua/uk/men/100002-kurtka",
    ]
    assert first_batch["duplicates"] == []
    assert first_batch["pending_total"] == 2
    assert store.pending_count() == 2

    # Повторная отправка уже существующей ссылки + одна новая
    second_batch = store.add_urls(
        [
            "https://shafa.ua/uk/women/100001-platya?utm=1",
            "https://shafa.ua/uk/women/100003-spidnicya",
        ],
        chat_id=777,
    )
    assert second_batch["added"] == ["https://shafa.ua/uk/women/100003-spidnicya"]
    assert second_batch["duplicates"] == ["https://shafa.ua/uk/women/100001-platya"]
    assert store.pending_count() == 3

    # Переводим 100001 в done, 100002 в failed, 100003 в processing
    store.update_status(
        "https://shafa.ua/uk/women/100001-platya",
        "done",
        my_item_url="https://shafa.ua/uk/women/900001-platya",
    )
    store.update_status(
        "https://shafa.ua/uk/men/100002-kurtka",
        "failed",
        error="Timeout",
    )
    store.update_status(
        "https://shafa.ua/uk/women/100003-spidnicya",
        "processing",
    )
    assert store.pending_count() == 0

    # Восстановление прерванных задач после рестарта процесса
    recovered = store.recover_interrupted()
    assert recovered == 1
    assert store.pending_count() == 1

    # Повторная отправка: done остаётся дубликатом, а failed возвращается в pending
    retry_batch = store.add_urls(
        [
            "https://shafa.ua/uk/women/100001-platya",
            "https://shafa.ua/uk/men/100002-kurtka",
        ],
        chat_id=777,
    )
    assert retry_batch["added"] == ["https://shafa.ua/uk/men/100002-kurtka"]
    assert retry_batch["duplicates"] == ["https://shafa.ua/uk/women/100001-platya"]
    assert store.pending_count() == 2


def test_link_debounce_collector_merges_consecutive_forwarded_messages():
    assert TG_DEBOUNCE_SECONDS == 6.0

    async def run_debounce():
        flushed_events = []

        async def on_flush(chat_id, added_urls, duplicate_urls, messages_count):
            flushed_events.append({
                "chat_id": chat_id,
                "added": list(added_urls),
                "duplicates": list(duplicate_urls),
                "messages_count": messages_count,
            })

        collector = LinkDebounceCollector(on_flush=on_flush, debounce_seconds=0.06)
        assert collector.debounce_seconds == 0.06

        collector.record_message_links(555, ["https://shafa.ua/uk/p/1"], [])
        await asyncio.sleep(0.02)
        collector.record_message_links(555, ["https://shafa.ua/uk/p/2"], ["https://shafa.ua/uk/p/1"])
        await asyncio.sleep(0.02)
        collector.record_message_links(555, ["https://shafa.ua/uk/p/3"], [])

        assert collector.buffered_urls_count() == 3
        assert len(flushed_events) == 0

        await asyncio.sleep(0.10)
        assert len(flushed_events) == 1
        assert flushed_events[0]["chat_id"] == 555
        assert flushed_events[0]["messages_count"] == 3
        assert flushed_events[0]["added"] == [
            "https://shafa.ua/uk/p/1",
            "https://shafa.ua/uk/p/2",
            "https://shafa.ua/uk/p/3",
        ]
        assert flushed_events[0]["duplicates"] == ["https://shafa.ua/uk/p/1"]
        assert collector.buffered_urls_count() == 0

    asyncio.run(run_debounce())


# =============================================================================
# 4. Фильтр аудита, анти-сон от сети, headless Chrome и последовательный воркер
# =============================================================================


def test_filter_active_sold_audit_results_keeps_only_active_mine_with_direct_links():
    raw_audit = [
        {
            "donor_item_id": "10",
            "donor_title": "Куртка Zara",
            "my_item_id": "910",
            "my_item_url": "https://shafa.ua/uk/women/910-kurtka-zara",
            "is_active_on_my_account": True,
        },
        {
            "donor_item_id": "11",
            "donor_title": "Уже снятая вещь",
            "my_item_id": "911",
            "my_item_url": "https://shafa.ua/uk/women/911-removed",
            "is_active_on_my_account": False,
        },
        {
            "donor_item_id": "12",
            "donor_title": "Джинсы без полного URL, но с ID",
            "my_item_id": "912",
            "my_item_url": "",
            "is_active_on_my_account": True,
        },
    ]

    filtered = filter_active_sold_audit_results(raw_audit)
    assert len(filtered) == 2
    assert filtered[0]["my_item_url"] == "https://shafa.ua/uk/women/910-kurtka-zara"
    assert filtered[1]["my_item_url"] == "https://shafa.ua/uk/p/912"


def test_power_sleep_controller_toggles_es_system_required_by_ac_status():
    power_state = {"on_ac": True}
    calls = []

    def fake_ac_check():
        return power_state["on_ac"]

    def fake_set_state(flags):
        calls.append(flags)

    controller = PowerSleepController(
        ac_check_fn=fake_ac_check,
        set_exec_state_fn=fake_set_state,
    )

    # На зарядке -> держит ES_CONTINUOUS | ES_SYSTEM_REQUIRED
    assert controller.refresh() is True
    assert controller.is_sleep_blocked is True
    assert calls[-1] == (ES_CONTINUOUS | ES_SYSTEM_REQUIRED)

    # Переход на батарею -> снимает блокировку (ES_CONTINUOUS)
    power_state["on_ac"] = False
    assert controller.refresh() is False
    assert controller.is_sleep_blocked is False
    assert calls[-1] == ES_CONTINUOUS

    # Снова подключили зарядку -> снова ставит ES_SYSTEM_REQUIRED
    power_state["on_ac"] = True
    assert controller.refresh() is True
    assert calls[-1] == (ES_CONTINUOUS | ES_SYSTEM_REQUIRED)

    # Остановка бота -> снимает блокировку
    controller.release()
    assert controller.is_sleep_blocked is False
    assert calls[-1] == ES_CONTINUOUS


def test_interprocess_file_lock_and_headless_browser_options(tmp_path):
    lock_file = str(tmp_path / "chrome_worker.lock")
    lock_a = InterProcessFileLock(lock_file)
    lock_b = InterProcessFileLock(lock_file)

    assert lock_a.acquire(blocking=False) is True
    try:
        assert lock_b.acquire(blocking=False) is False
    finally:
        lock_a.release()

    assert lock_b.acquire(blocking=False) is True
    lock_b.release()

    mock_driver = MagicMock()
    with patch("src.browser.manager.check_chrome_profile_lock"), \
         patch("src.browser.manager.webdriver.Chrome", return_value=mock_driver) as mock_chrome:
        bm = BrowserManager(
            use_secondary_monitor=False,
            hidden_mode=False,
            profile_path=str(tmp_path / "profile"),
            headless=True,
        )
        passed_options = mock_chrome.call_args.kwargs["options"]
        assert "--headless=new" in passed_options.arguments
        bm.reveal_window()
        mock_driver.maximize_window.assert_not_called()
        bm.close()


def test_worker_runs_tasks_strictly_sequentially(tmp_path):
    async def run_worker_test():
        bot = MagicMock()
        bot.send_message = AsyncMock()
        queue_store = TgQueueStore(str(tmp_path / "tg_queue.json"))
        profile_store = MagicMock()

        worker = TgWorkerManager(
            bot=bot,
            queue_store=queue_store,
            profile_store=profile_store,
            lock_path=str(tmp_path / "worker.lock"),
            runner_state_path=str(tmp_path / "tg_state.json"),
        )

        execution_trace = []

        def fake_audit(prof):
            execution_trace.append(f"start_audit:{prof}")
            import time as _time
            _time.sleep(0.03)
            execution_trace.append(f"end_audit:{prof}")
            return f"Audit done: {prof}"

        def fake_scan(prof, limit):
            execution_trace.append(f"start_scan:{prof}:{limit}")
            import time as _time
            _time.sleep(0.03)
            execution_trace.append(f"end_scan:{prof}:{limit}")
            return f"Scan done: {prof}:{limit}"

        worker._execute_audit_sync = fake_audit
        worker._execute_scan_and_transfer_sync = fake_scan

        worker.start()
        try:
            await worker.enqueue_audit(chat_id=101, profile_name="elena_tet")
            await worker.enqueue_scan_and_transfer(chat_id=101, profile_name="lybuch", limit=5)
            await asyncio.wait_for(worker._task_queue.join(), timeout=3.0)
        finally:
            await worker.stop()

        assert execution_trace == [
            "start_audit:elena_tet",
            "end_audit:elena_tet",
            "start_scan:lybuch:5",
            "end_scan:lybuch:5",
        ]
        assert bot.send_message.await_count == 2

    asyncio.run(run_worker_test())


def test_split_telegram_message_respects_max_len():
    long_text = "Строка 1\nСтрока 2\nСтрока 3"
    chunks = split_telegram_message(long_text, max_len=12)
    assert len(chunks) == 3
    assert chunks[0] == "Строка 1"
    assert chunks[1] == "Строка 2"
    assert chunks[2] == "Строка 3"


# =============================================================================
# 5. Формат отчётов (название до ~50 симв. + мой URL, ошибки с донором) и запись в БД
# =============================================================================


def test_publication_report_format_titles_errors_and_4096_splitting():
    very_long_title = "Очень длинное название женской демисезонной куртки Zara oversize с капюшоном"
    short_title = format_short_title(very_long_title, max_chars=50)
    assert len(short_title) <= 50
    assert short_title.endswith("…")

    pub_line = format_published_item_line({
        "title": very_long_title,
        "donor_url": "https://shafa.ua/uk/women/111-donor",
        "my_item_url": "https://shafa.ua/uk/women/999-my-created-item",
    })
    assert pub_line.startswith("• ")
    assert " — https://shafa.ua/uk/women/999-my-created-item" in pub_line

    raw_selenium_err = (
        "Message: Не удалось выбрать обязательную категорию товара\n"
        "Stacktrace:\n"
        "\tGetHandleVerifier [0x00007FF71234]\n"
        "\tBaseThreadInitThunk [0x00007FF79999]"
    )
    assert summarize_error_reason(raw_selenium_err) == "Не удалось выбрать обязательную категорию товара"

    fail_line = format_failed_item_line({
        "donor_url": "https://shafa.ua/uk/women/222-broken-donor",
        "error": raw_selenium_err,
    })
    assert fail_line == (
        "• https://shafa.ua/uk/women/222-broken-donor — "
        "Не удалось выбрать обязательную категорию товара"
    )

    many_published = []
    for idx in range(70):
        many_published.append({
            "title": f"Тестовая куртка зимняя номер {idx} бренда Columbia оригинал",
            "donor_url": f"https://shafa.ua/uk/men/{1000 + idx}-donor",
            "my_item_url": f"https://shafa.ua/uk/men/{9000 + idx}-my-columbia-jacket",
        })

    big_report = build_publication_report(
        header_lines=["✅ Отчёт большой публикации:"],
        published_items=many_published,
        failed_items=[{
            "donor_url": "https://shafa.ua/uk/men/7777-bad",
            "error": raw_selenium_err,
        }],
    )
    assert len(big_report) > 4096
    report_chunks = split_telegram_message(big_report)
    assert len(report_chunks) >= 2
    for chunk in report_chunks:
        assert len(chunk) <= 4096


def test_extract_donor_username_from_apollo_and_member_link():
    apollo_html = (
        "<script>window.__APOLLO_STATE__ = "
        + json.dumps({
            "User:42": {"__typename": "User", "username": "Elena_Tet"},
            "ProductDetails:500": {
                "__typename": "ProductDetails",
                "id": "500",
                "owner": {"__ref": "User:42"},
            },
        })
        + ";</script>"
    )
    assert extract_donor_username_from_html(apollo_html) == "elena_tet"

    link_html = '<div><a href="/uk/member/lybuch">Продавець</a></div>'
    assert extract_donor_username_from_html(link_html) == "lybuch"


def test_direct_links_save_to_state_manager_existing_donor_profile_and_tg_manual(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    store = ProfileStore()
    # Создаём уже существующий профиль донора elena_tet.json
    store.save_profile("elena_tet", {})

    queue_file = str(tmp_path / "tg_queue.json")
    state_file = str(tmp_path / "state.json")
    lock_file = str(tmp_path / "worker.lock")

    q_store = TgQueueStore(queue_file)
    url_known_donor = "https://shafa.ua/uk/women/500111-suknya-zara"
    url_unknown_donor = "https://shafa.ua/uk/men/600222-kurtka-nike"
    url_failing = "https://shafa.ua/uk/women/700333-broken-card"
    q_store.add_urls([url_known_donor, url_unknown_donor, url_failing], chat_id=321)

    bot = MagicMock()
    worker = TgWorkerManager(
        bot=bot,
        queue_store=q_store,
        profile_store=store,
        lock_path=lock_file,
        runner_state_path=state_file,
    )

    mock_browser = MagicMock()
    mock_browser.is_authorized.return_value = True
    mock_browser.driver = MagicMock()
    mock_browser.driver.current_url = "https://shafa.ua/uk/new"
    mock_browser.driver.title = "Shafa"
    mock_browser.driver.find_elements.return_value = []

    mock_parser = MagicMock()

    def fake_session_get(target_url, timeout=12):
        if "500111" in target_url:
            html = '<a href="/uk/member/elena_tet">elena_tet</a>'
        else:
            html = '<a href="/uk/member/other_random_seller">other_random_seller</a>'
        return SimpleNamespace(status_code=200, text=html)

    mock_parser.session.get.side_effect = fake_session_get

    def fake_parse_item(target_url, fallback_driver=None):
        if "500111" in target_url:
            return Product(
                title="Сукня міді Zara шовкова",
                price="750",
                description="Опис",
                condition="Ідеальний",
                brand="Zara",
                original_url=target_url,
                downloaded_images=["a.jpg"],
            )
        if "600222" in target_url:
            return Product(
                title="Куртка чоловіча Nike вітровка чорна",
                price="1200",
                description="Опис",
                condition="Новий",
                brand="Nike",
                original_url=target_url,
                downloaded_images=["b.jpg"],
            )
        raise RuntimeError("Message: Ошибка загрузки фотографий товара\nStacktrace:\n\t0x001122")

    mock_parser.parse_item.side_effect = fake_parse_item

    mock_poster = MagicMock()

    def fake_publish(product, images, deactivate_original=False, auto_publish=False):
        if "500111" in product.original_url:
            return "https://shafa.ua/uk/women/9500111-suknya-midi-zara"
        return "https://shafa.ua/uk/men/9600222-kurtka-cholovicha-nike"

    mock_poster.publish.side_effect = fake_publish

    with patch("tg_bot.prepare_image_folder"), \
         patch("tg_bot.prepare_images_for_upload", return_value=["crop.jpg"]), \
         patch("src.sync.pipeline_runner.save_product_to_txt"), \
         patch("src.sync.pipeline_runner.save_product_to_json"), \
         patch("src.sync.pipeline_runner.PipelineRunner._sleep_antiban"), \
         patch("tg_bot.BrowserManager", return_value=mock_browser), \
         patch("tg_bot.ShafaPoster", return_value=mock_poster), \
         patch("tg_bot.ShafaParser", return_value=mock_parser):
        reports = worker._execute_publish_links_sync(fallback_chat_id=321)

    assert len(reports) == 1
    chat_id, report_text = reports[0]
    assert chat_id == 321

    # 1. Проверяем формат отчёта: мои созданные ссылки + ошибка со ссылкой на донора без Stacktrace
    assert "• Сукня міді Zara шовкова — https://shafa.ua/uk/women/9500111-suknya-midi-zara" in report_text
    assert "• Куртка чоловіча Nike вітровка чорна — https://shafa.ua/uk/men/9600222-kurtka-cholovicha-nike" in report_text
    assert "• https://shafa.ua/uk/women/700333-broken-card — Ошибка загрузки фотографий товара" in report_text
    assert "Stacktrace" not in report_text

    # 2. Проверяем запись в StateManager (state.json)
    saved_state = load_state(state_path=state_file)
    assert saved_state is not None
    assert url_known_donor in saved_state["completed_urls"]
    assert url_unknown_donor in saved_state["completed_urls"]
    assert saved_state["completed_urls"][url_known_donor]["my_item_url"] == (
        "https://shafa.ua/uk/women/9500111-suknya-midi-zara"
    )

    # 3. Товар существующего донора записан в elena_tet.json
    elena_items = store.load_profile("elena_tet")
    assert "500111" in elena_items
    assert elena_items["500111"]["status"] == "published"
    assert elena_items["500111"]["url"] == url_known_donor
    assert elena_items["500111"]["my_item_id"] == "9500111"
    assert elena_items["500111"]["my_item_url"] == "https://shafa.ua/uk/women/9500111-suknya-midi-zara"

    # 4. Товар неизвестного донора записан в tg_manual.json
    manual_items = store.load_profile(TG_MANUAL_PROFILE_NAME)
    assert "600222" in manual_items
    assert manual_items["600222"]["status"] == "published"
    assert manual_items["600222"]["url"] == url_unknown_donor
    assert manual_items["600222"]["my_item_id"] == "9600222"
    assert manual_items["600222"]["my_item_url"] == "https://shafa.ua/uk/men/9600222-kurtka-cholovicha-nike"
    assert manual_items["600222"]["donor_username"] == "other_random_seller"


def test_scan_and_transfer_report_includes_created_links_and_error_reasons(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    store = ProfileStore()
    q_store = TgQueueStore(str(tmp_path / "tg_queue.json"))
    worker = TgWorkerManager(
        bot=MagicMock(),
        queue_store=q_store,
        profile_store=store,
        lock_path=str(tmp_path / "worker.lock"),
        runner_state_path=str(tmp_path / "state.json"),
    )

    mock_browser = MagicMock()
    mock_browser.is_authorized.return_value = True
    mock_browser.driver = MagicMock()
    mock_browser.driver.current_url = "https://shafa.ua/uk/new"
    mock_browser.driver.title = "Shafa"
    mock_browser.driver.find_elements.return_value = []

    mock_scanner = MagicMock()
    mock_scanner.scan_profile_items.return_value = [
        {
            "item_id": "801",
            "url": "https://shafa.ua/uk/women/801-bluzka-mango",
            "title": "Блузка Mango біла",
            "price": "450",
        },
        {
            "item_id": "802",
            "url": "https://shafa.ua/uk/women/802-spidnicya-hm",
            "title": "Спідниця H&M",
            "price": "390",
        },
    ]

    mock_parser = MagicMock()

    def fake_parse(target_url, fallback_driver=None):
        if "801" in target_url:
            return Product(
                title="Блузка Mango біла шовкова",
                price="450",
                description="Опис",
                condition="Новий",
                brand="Mango",
                original_url=target_url,
                downloaded_images=["1.jpg"],
            )
        raise RuntimeError("Не заполнено поле цены")

    mock_parser.parse_item.side_effect = fake_parse

    mock_poster = MagicMock()
    mock_poster.publish.return_value = "https://shafa.ua/uk/women/9801-bluzka-mango-bila"

    with patch("tg_bot.prepare_image_folder"), \
         patch("tg_bot.prepare_images_for_upload", return_value=["crop.jpg"]), \
         patch("src.sync.pipeline_runner.PipelineRunner._sleep_antiban"), \
         patch("tg_bot.BrowserManager", return_value=mock_browser), \
         patch("tg_bot.ProfileScanner", return_value=mock_scanner), \
         patch("tg_bot.ShafaPoster", return_value=mock_poster), \
         patch("tg_bot.ShafaParser", return_value=mock_parser):
        report_text = worker._execute_scan_and_transfer_sync("lybuch", limit=5)

    assert "• Блузка Mango біла шовкова — https://shafa.ua/uk/women/9801-bluzka-mango-bila" in report_text
    assert "• https://shafa.ua/uk/women/802-spidnicya-hm — Не заполнено поле цены" in report_text

    lybuch_data = store.load_profile("lybuch")
    assert lybuch_data["801"]["status"] == "published"
    assert lybuch_data["801"]["my_item_id"] == "9801"
    assert lybuch_data["802"]["status"] == "failed"


def test_tg_manual_excluded_from_scan_list_and_audited_by_direct_url(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    store = ProfileStore()
    store.save_profile("elena_tet", {})
    store.save_manual_published_item(
        donor_url="https://shafa.ua/uk/men/600222-kurtka-nike",
        my_item_url="https://shafa.ua/uk/men/9600222-kurtka-nike",
        donor_item_id="600222",
        my_item_id="9600222",
        title="Куртка Nike",
        price="1200",
    )

    assert store.get_saved_profiles() == ["elena_tet", "tg_manual"]
    assert get_scannable_donor_profiles(store) == ["elena_tet"]

    worker = TgWorkerManager(
        bot=MagicMock(),
        queue_store=TgQueueStore(str(tmp_path / "tg_queue.json")),
        profile_store=store,
        lock_path=str(tmp_path / "worker.lock"),
        runner_state_path=str(tmp_path / "state.json"),
    )

    mock_parser = MagicMock()
    mock_parser.session.get.return_value = SimpleNamespace(status_code=404, text="Not Found")

    mock_scanner = MagicMock()
    mock_scanner.scan_target_account_listings.return_value = [
        {
            "item_id": "9600222",
            "url": "https://shafa.ua/uk/men/9600222-kurtka-nike",
            "title": "Куртка Nike",
            "price": "1200",
        }
    ]

    from src.sync.sold_checker import SoldChecker
    checker = SoldChecker(profile_store=store, profile_scanner=mock_scanner)

    with patch("tg_bot.ShafaParser", return_value=mock_parser):
        audit_results = worker._audit_manual_profile_items(
            driver=MagicMock(),
            checker=checker,
            scanner=mock_scanner,
        )

    active_sold = filter_active_sold_audit_results(audit_results)
    assert len(active_sold) == 1
    assert active_sold[0]["my_item_url"] == "https://shafa.ua/uk/men/9600222-kurtka-nike"
    assert store.load_profile(TG_MANUAL_PROFILE_NAME)["600222"]["donor_state"] == "sold_or_deleted"


# =============================================================================
# 6. Извлечение категорий из URL, backfill старых JSON, фильтрация и UI-навигация
# =============================================================================


def test_parse_category_from_url_known_and_fallback_slugs():
    key1, label1 = parse_category_from_url(
        "https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/217094977-kurtka-zara"
    )
    assert key1 == "women/verhnyaya-odezhda"
    assert label1 == "Жін: Верхній одяг"

    key2, label2 = parse_category_from_url("https://shafa.ua/men/rubashki/123456-sorochka-polo")
    assert key2 == "men/rubashki"
    assert label2 == "Чол: Сорочки"

    key3, label3 = parse_category_from_url("https://shafa.ua/ru/women/kofty/999111-sviter-hm")
    assert key3 == "women/kofty"
    assert label3 == "Жін: Светри/Кофти"

    key4, label4 = parse_category_from_url("https://shafa.ua/uk/women/dzhinsy/888222-levis-501")
    assert key4 == "women/dzhinsy"
    assert label4 == "Жін: Джинси/Штани"

    key5, label5 = parse_category_from_url("https://shafa.ua/uk/women/vintage-corsets/777333-corset")
    assert key5 == "women/vintage-corsets"
    assert label5 == "Жін: Vintage corsets"

    key6, label6 = parse_category_from_url("https://shafa.ua/uk/p/555444")
    assert key6 == "other"
    assert label6 == "Інше"

    key7, label7 = parse_category_from_url("")
    assert key7 == "other"
    assert label7 == "Інше"
    assert format_category_label("men/verhnyaya-odezhda") == "Чол: Верхній одяг"


def test_profile_store_backfills_old_json_and_returns_category_summaries(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    # Пишем старый JSON без category_key / category_label
    legacy_file = profiles_dir / "legacy_seller.json"
    legacy_payload = {
        "101": {
            "item_id": "101",
            "url": "https://shafa.ua/uk/women/verhnyaya-odezhda/kurtki/101-kurtka-1",
            "title": "Куртка 1",
            "price": "900",
            "status": "pending",
            "donor_state": "active",
        },
        "102": {
            "item_id": "102",
            "url": "https://shafa.ua/uk/women/verhnyaya-odezhda/palto/102-palto-2",
            "title": "Пальто 2",
            "price": "1500",
            "status": "pending",
            "donor_state": "active",
        },
        "103": {
            "item_id": "103",
            "url": "https://shafa.ua/uk/men/rubashki/103-sorochka-3",
            "title": "Сорочка 3",
            "price": "400",
            "status": "pending",
            "donor_state": "active",
        },
        "104": {
            "item_id": "104",
            "url": "https://shafa.ua/uk/women/platya/104-suknya-published",
            "title": "Сукня вже опублікована",
            "price": "700",
            "status": "published",
            "donor_state": "active",
        },
    }
    with open(legacy_file, "w", encoding="utf-8") as f:
        json.dump(legacy_payload, f, ensure_ascii=False, indent=2)

    store = ProfileStore()
    loaded = store.load_profile("legacy_seller")

    assert loaded["101"]["category_key"] == "women/verhnyaya-odezhda"
    assert loaded["101"]["category_label"] == "Жін: Верхній одяг"
    assert loaded["103"]["category_key"] == "men/rubashki"
    assert loaded["103"]["category_label"] == "Чол: Сорочки"
    assert loaded["104"]["category_key"] == "women/platya"

    # Проверяем, что backfill сохранился на диск
    with open(legacy_file, "r", encoding="utf-8") as f:
        persisted = json.load(f)
    assert persisted["101"]["category_key"] == "women/verhnyaya-odezhda"
    assert persisted["103"]["category_label"] == "Чол: Сорочки"

    # Сводка категорий: отсортирована по убыванию pending, published исключены
    summary = store.get_pending_categories_summary("legacy_seller")
    assert len(summary) == 2
    assert summary[0] == {
        "category_key": "women/verhnyaya-odezhda",
        "category_label": "Жін: Верхній одяг",
        "count": 2,
    }
    assert summary[1] == {
        "category_key": "men/rubashki",
        "category_label": "Чол: Сорочки",
        "count": 1,
    }

    # Выборка по category_key с limit
    outerwear_one = store.get_pending_items_by_category(
        "legacy_seller",
        category_key="women/verhnyaya-odezhda",
        limit=1,
    )
    assert len(outerwear_one) == 1
    assert outerwear_one[0]["item_id"] == "101"

    # Выборка строго по selected_item_ids (в порядке списка, игнорируя published)
    by_ids = store.get_pending_items_by_ids("legacy_seller", ["103", "104", "102", "999"])
    returned_ids = []
    for rec in by_ids:
        returned_ids.append(rec["item_id"])
    assert returned_ids == ["103", "102"]


def test_pipeline_runner_filters_by_category_key_and_selected_item_ids(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    store = ProfileStore()
    store.upsert_scanned_items(
        "donor_cat",
        [
            {
                "item_id": "201",
                "url": "https://shafa.ua/uk/women/verhnyaya-odezhda/201-kurtka-a",
                "title": "Куртка A",
                "price": "800",
            },
            {
                "item_id": "202",
                "url": "https://shafa.ua/uk/women/verhnyaya-odezhda/202-kurtka-b",
                "title": "Куртка B",
                "price": "850",
            },
            {
                "item_id": "203",
                "url": "https://shafa.ua/uk/men/rubashki/203-sorochka-c",
                "title": "Сорочка C",
                "price": "450",
            },
            {
                "item_id": "204",
                "url": "https://shafa.ua/uk/women/platya/204-suknya-d",
                "title": "Сукня D",
                "price": "600",
            },
        ],
    )

    mock_browser = MagicMock()
    mock_browser.is_authorized.return_value = True
    mock_browser.driver = MagicMock()
    mock_browser.driver.current_url = "https://shafa.ua/uk/new"
    mock_browser.driver.title = "Shafa"
    mock_browser.driver.find_elements.return_value = []

    parsed_urls = []

    def fake_parse(url, fallback_driver=None):
        parsed_urls.append(url)
        return Product(
            title="Товар " + url.split("/")[-1],
            price="500",
            description="Опис",
            condition="Новий",
            brand="Zara",
            original_url=url,
            downloaded_images=["img.jpg"],
        )

    mock_parser = MagicMock()
    mock_parser.parse_item.side_effect = fake_parse

    publish_counter = {"n": 0}

    def fake_publish(product, images, deactivate_original=False, auto_publish=False):
        publish_counter["n"] += 1
        return f"https://shafa.ua/uk/women/{9000 + publish_counter['n']}-created"

    mock_poster = MagicMock()
    mock_poster.publish.side_effect = fake_publish

    runner = PipelineRunner(
        browser=mock_browser,
        poster=mock_poster,
        parser=mock_parser,
        profile_store=store,
        prepare_images_fn=lambda imgs, folder: ["crop.jpg"],
        pause_min=0.0,
        pause_max=0.0,
    )

    # 1. Фильтр по category_key с batch_limit=1 -> перенесётся только 201
    res_cat = runner.run_profile_migration(
        username="donor_cat",
        batch_limit=1,
        auto_publish=True,
        category_key="women/verhnyaya-odezhda",
        skip_scan=True,
    )
    assert res_cat["success"] == 1
    assert parsed_urls == ["https://shafa.ua/uk/women/verhnyaya-odezhda/201-kurtka-a"]

    # 2. Фильтр строго по selected_item_ids=["204", "202"]
    parsed_urls.clear()
    res_sel = runner.run_profile_migration(
        username="donor_cat",
        auto_publish=True,
        selected_item_ids=["204", "202"],
        skip_scan=True,
    )
    assert res_sel["success"] == 2
    assert parsed_urls == [
        "https://shafa.ua/uk/women/platya/204-suknya-d",
        "https://shafa.ua/uk/women/verhnyaya-odezhda/202-kurtka-b",
    ]

    # Товар 203 остался pending
    final_data = store.load_profile("donor_cat")
    assert final_data["201"]["status"] == "published"
    assert final_data["202"]["status"] == "published"
    assert final_data["204"]["status"] == "published"
    assert final_data["203"]["status"] == "pending"


def test_callback_data_lengths_pagination_and_manual_selection_flow(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    store = ProfileStore()
    long_profile = "very_long_donor_shop_username_exceeding_forty_chars_12345"
    scanned = []
    # 10 разных категорий для проверки пагинации по 8 категорий на страницу
    cat_slugs = [
        "verhnyaya-odezhda",
        "kofty",
        "platya",
        "yubki",
        "dzhinsy",
        "rubashki",
        "shorty",
        "kostyumy",
        "sumki",
        "aksessuary",
    ]
    item_seq = 1000
    for c_idx, slug in enumerate(cat_slugs):
        # В первой категории создадим 8 товаров для проверки ручного выбора (по 6 на страницу)
        if c_idx == 0:
            items_in_cat = 8
        else:
            items_in_cat = 1
        for k in range(items_in_cat):
            item_seq += 1
            scanned.append({
                "item_id": str(item_seq),
                "url": f"https://shafa.ua/uk/women/{slug}/{item_seq}-tovar-{k}",
                "title": f"Очень длинное название вещи номер {k} бренда Zara для проверки обрезки",
                "price": str(500 + k * 50),
            })

    store.upsert_scanned_items(long_profile, scanned)

    # Проверяем длину всех callback_data (< 64 байт) во всех билдерах меню
    def assert_all_callbacks_short(markup):
        for row in markup.inline_keyboard:
            for btn in row:
                assert btn.callback_data is not None
                assert len(btn.callback_data.encode("utf-8")) < 64

    prof_kb = build_scan_profiles_inline_keyboard([long_profile])
    assert_all_callbacks_short(prof_kb)

    mode_kb = build_scan_mode_inline_keyboard()
    assert_all_callbacks_short(mode_kb)

    cats = store.get_pending_categories_summary(long_profile)
    assert len(cats) == 10

    cat_text_p0, cat_kb_p0 = build_categories_menu(long_profile, cats, page=0)
    assert_all_callbacks_short(cat_kb_p0)
    assert cat_kb_p0.inline_keyboard[0][0].text == "Все категории (всего 17)"
    # 1 (Все категории) + 8 (категорий) + 1 (пагинация) + 1 (назад/отмена) = 11 строк
    assert len(cat_kb_p0.inline_keyboard) == 11
    assert "Жін: Верхній одяг (8 шт.)" == cat_kb_p0.inline_keyboard[1][0].text

    _cat_text_p1, cat_kb_p1 = build_categories_menu(long_profile, cats, page=1)
    assert_all_callbacks_short(cat_kb_p1)
    # 1 (Все категории) + 2 (оставшиеся категории) + 1 (пагинация) + 1 (назад/отмена) = 5 строк
    assert len(cat_kb_p1.inline_keyboard) == 5

    _vol_text, vol_kb = build_category_volume_menu(long_profile, "Жін: Верхній одяг", 8)
    assert_all_callbacks_short(vol_kb)

    outerwear_items = store.get_pending_items_by_category(long_profile, "women/verhnyaya-odezhda")
    man_text_p0, man_kb_p0 = build_manual_selection_menu(
        long_profile,
        "Жін: Верхній одяг",
        outerwear_items,
        selected_ids=["1001"],
        page=0,
    )
    assert_all_callbacks_short(man_kb_p0)
    assert "https://shafa.ua/uk/women/verhnyaya-odezhda/1001-tovar-0" in man_text_p0
    assert man_kb_p0.inline_keyboard[0][0].text.startswith("✅ ")
    assert man_kb_p0.inline_keyboard[1][0].text.startswith("⬜ ")
    assert "500 грн" in man_kb_p0.inline_keyboard[0][0].text
    # 6 товаров + 1 пагинация + 1 "Выставить выбранные" + 1 "Назад/Отмена" = 9 строк
    assert len(man_kb_p0.inline_keyboard) == 9
    assert man_kb_p0.inline_keyboard[7][0].text == "🚀 Выставить выбранные (1)"

    # Прогоняем полный callback-сценарий через Router
    async def run_callback_flow():
        queue_store = TgQueueStore(str(tmp_path / "tg_queue.json"))
        worker = MagicMock()
        worker.enqueue_scan_and_transfer = AsyncMock()
        worker.enqueue_scan_only = AsyncMock()
        worker.bot = MagicMock()
        worker.bot.send_message = AsyncMock()
        debouncer = MagicMock()
        power = MagicMock()
        scan_state = ScanSelectionState()

        router = create_bot_router(
            queue_store=queue_store,
            profile_store=store,
            worker=worker,
            debouncer=debouncer,
            power_controller=power,
            scan_state=scan_state,
        )

        # Вспомогательный поиск и вызов обработчика в router
        async def dispatch_message(text_val: str):
            msg = SimpleNamespace(
                text=text_val,
                chat=SimpleNamespace(id=777),
                from_user=SimpleNamespace(id=555),
                answer=AsyncMock(),
            )
            for h in router.message.handlers:
                passed, data = await h.check(msg, bot=worker.bot)
                if passed:
                    await h.call(msg, **data)
                    return msg
            raise AssertionError(f"Handler not found for message {text_val}")

        async def dispatch_callback(cb_data: str):
            edit_mock = AsyncMock()
            answer_mock = AsyncMock()
            cb = SimpleNamespace(
                data=cb_data,
                from_user=SimpleNamespace(id=555),
                message=SimpleNamespace(
                    chat=SimpleNamespace(id=777),
                    edit_text=edit_mock,
                ),
                answer=answer_mock,
            )
            for h in router.callback_query.handlers:
                passed, data = await h.check(cb, bot=worker.bot)
                if passed:
                    await h.call(cb, **data)
                    return cb
            raise AssertionError(f"Handler not found for callback {cb_data}")

        # 1. Нажатие «Скан и перенос» -> выбор профиля sp:0
        msg1 = await dispatch_message(BTN_SCAN_AND_TRANSFER)
        assert msg1.answer.await_count == 1
        await dispatch_callback("sp:0")
        assert scan_state.get(555)["profile"] == long_profile

        # 2. Нажатие «Категории из базы» -> пагинация scp:1 -> возврат scp:0 -> выбор категории sc:0
        await dispatch_callback("sm:db")
        assert len(scan_state.get(555)["categories"]) == 10
        await dispatch_callback("scp:1")
        assert scan_state.get(555)["cat_page"] == 1
        await dispatch_callback("scp:0")
        await dispatch_callback("sc:0")
        assert scan_state.get(555)["category_key"] == "women/verhnyaya-odezhda"

        # 3. Переход в ручной выбор -> клик по 1-му товару (mt:0), переход на стр. 2 (mp:1), клик по 7-му (mt:6)
        await dispatch_callback("sv:man")
        await dispatch_callback("mt:0")
        await dispatch_callback("mp:1")
        await dispatch_callback("mt:6")
        assert scan_state.get(555)["selected_ids"] == ["1001", "1007"]

        # 4. Запуск публикации выбранных (mgo)
        await dispatch_callback("mgo")
        worker.enqueue_scan_and_transfer.assert_awaited_once_with(
            chat_id=777,
            profile_name=long_profile,
            limit=None,
            category_key="women/verhnyaya-odezhda",
            selected_item_ids=["1001", "1007"],
            skip_scan=True,
        )

        # 5. Проверяем режим «Обновить скан и выбрать категорию» (sm:scan)
        await dispatch_callback("sm:scan")
        assert worker.enqueue_scan_only.await_count == 1

    asyncio.run(run_callback_flow())


# =============================================================================
# 7. Поднятие старых товаров (Перевыставление): сортировка, конвейер, TG-навигация
# =============================================================================


def test_profile_store_published_summary_and_oldest_items_sorting(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    store = ProfileStore()
    payload = {
        "301": {
            "item_id": "301",
            "url": "https://shafa.ua/uk/women/platya/301-suknya-new",
            "title": "Сукня найновіша",
            "price": "900",
            "status": "published",
            "donor_state": "active",
            "my_item_id": "9301",
            "my_item_url": "https://shafa.ua/uk/women/platya/9301-my-suknya-new",
            "published_at": "2026-12-10T10:00:00",
        },
        "302": {
            "item_id": "302",
            "url": "https://shafa.ua/uk/women/platya/302-suknya-old",
            "title": "Сукня стара",
            "price": "700",
            "status": "published",
            "donor_state": "active",
            "my_item_id": "9302",
            "my_item_url": "https://shafa.ua/uk/women/platya/9302-my-suknya-old",
            "published_at": "2026-01-15 08:30:00 (автосверка)",
        },
        "303": {
            "item_id": "303",
            "url": "https://shafa.ua/uk/women/platya/303-suknya-no-date",
            "title": "Сукня без дати",
            "price": "650",
            "status": "published",
            "donor_state": "active",
            "my_item_id": "9303",
            "my_item_url": "https://shafa.ua/uk/women/platya/9303-my-suknya-no-date",
            "published_at": None,
        },
        "304": {
            "item_id": "304",
            "url": "https://shafa.ua/uk/men/rubashki/304-sorochka-mid",
            "title": "Сорочка середня",
            "price": "500",
            "status": "published",
            "donor_state": "active",
            "my_item_id": "9304",
            "my_item_url": "https://shafa.ua/uk/men/rubashki/9304-my-sorochka-mid",
            "published_at": "2026-06-01 12:00:00",
        },
        "305": {
            "item_id": "305",
            "url": "https://shafa.ua/uk/men/rubashki/305-sorochka-pending",
            "title": "Сорочка pending",
            "price": "450",
            "status": "pending",
            "donor_state": "active",
            "published_at": None,
        },
    }
    store.save_profile("relist_shop", payload)

    # 1. Сводка published-категорий (сортировка по убыванию, pending исключены)
    summary = store.get_published_categories_summary("relist_shop")
    assert len(summary) == 2
    assert summary[0] == {
        "category_key": "women/platya",
        "category_label": "Жін: Сукні",
        "count": 3,
    }
    assert summary[1] == {
        "category_key": "men/rubashki",
        "category_label": "Чол: Сорочки",
        "count": 1,
    }

    # 2. Сортировка всех published от самых старых к новым (без published_at — самые первые)
    oldest_all = store.get_oldest_published_items("relist_shop")
    ordered_ids = []
    for entry in oldest_all:
        ordered_ids.append(entry["item_id"])
    assert ordered_ids == ["303", "302", "304", "301"]

    # 3. Фильтрация по категории и limit
    oldest_platya_two = store.get_oldest_published_items(
        "relist_shop",
        category_key="women/platya",
        limit=2,
    )
    platya_ids = []
    for entry in oldest_platya_two:
        platya_ids.append(entry["item_id"])
    assert platya_ids == ["303", "302"]


def test_deactivate_my_item_handles_already_inactive_and_active_item():
    # Случай 1: объявление уже снято / 404
    inactive_driver = MagicMock()
    inactive_driver.window_handles = ["h1"]
    inactive_driver.current_window_handle = "h1"
    inactive_driver.current_url = "https://shafa.ua/uk/women/9001-removed"
    inactive_driver.title = "Сторінку не знайдено — Shafa"
    inactive_driver.find_elements.return_value = []

    with patch("src.publisher.poster.time.sleep"):
        assert deactivate_my_item(inactive_driver, "9001", "https://shafa.ua/uk/women/9001-removed") is True

    # Случай 2: активное объявление с кнопкой «Деактивувати»
    active_driver = MagicMock()
    active_driver.window_handles = ["h1"]
    active_driver.current_window_handle = "h1"
    active_driver.current_url = "https://shafa.ua/uk/women/9002-active"
    active_driver.title = "Куртка Zara — Shafa"

    deact_btn = MagicMock()
    deact_btn.is_displayed.return_value = True
    state_flags = {"clicked": False}

    def fake_exec_script(script, *args):
        if "click()" in str(script):
            state_flags["clicked"] = True

    active_driver.execute_script.side_effect = fake_exec_script

    def fake_find_elements(by, val):
        if "Деактивувати" in str(val) and not state_flags["clicked"]:
            return [deact_btn]
        return []

    active_driver.find_elements.side_effect = fake_find_elements

    with patch("src.publisher.poster.time.sleep"):
        assert deactivate_my_item(active_driver, "9002", "https://shafa.ua/uk/women/9002-active") is True
    assert state_flags["clicked"] is True


def test_run_profile_relist_active_and_sold_donors(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    store = ProfileStore()
    store.save_profile(
        "relist_donor",
        {
            "401": {
                "item_id": "401",
                "url": "https://shafa.ua/uk/women/platya/401-live-donor",
                "title": "Сукня живий донор",
                "price": "800",
                "status": "published",
                "donor_state": "active",
                "my_item_id": "8401",
                "my_item_url": "https://shafa.ua/uk/women/platya/8401-old-my-live",
                "published_at": "2026-01-01T10:00:00",
            },
            "402": {
                "item_id": "402",
                "url": "https://shafa.ua/uk/women/platya/402-sold-donor",
                "title": "Сукня проданий донор",
                "price": "750",
                "status": "published",
                "donor_state": "active",
                "my_item_id": "8402",
                "my_item_url": "https://shafa.ua/uk/women/platya/8402-old-my-sold",
                "published_at": "2026-01-02T10:00:00",
            },
            "403": {
                "item_id": "403",
                "url": "https://shafa.ua/uk/women/platya/403-newer-donor",
                "title": "Сукня новіша (поза лімітом)",
                "price": "950",
                "status": "published",
                "donor_state": "active",
                "my_item_id": "8403",
                "my_item_url": "https://shafa.ua/uk/women/platya/8403-old-my-newer",
                "published_at": "2026-12-01T10:00:00",
            },
        },
    )

    mock_browser = MagicMock()
    mock_browser.is_authorized.return_value = True
    mock_browser.driver = MagicMock()
    mock_browser.driver.current_url = "https://shafa.ua/uk/new"
    mock_browser.driver.title = "Shafa"
    mock_browser.driver.find_elements.return_value = []

    call_order = []

    def fake_parse(url, fallback_driver=None):
        call_order.append(f"parse:{url}")
        if "401" in url:
            return Product(
                title="Сукня живий донор оновлена",
                price="820",
                description="Опис",
                condition="Новий",
                brand="Zara",
                original_url=url,
                downloaded_images=["a.jpg"],
            )
        raise DonorItemUnavailableError("HTTP-статус 404: товар продано або видалено")

    mock_parser = MagicMock()
    mock_parser.parse_item.side_effect = fake_parse

    deactivated_calls = []

    def fake_deactivate(driver, my_item_id, my_item_url):
        call_order.append(f"deactivate:{my_item_id}")
        deactivated_calls.append((my_item_id, my_item_url))
        return True

    def fake_publish(product, images, deactivate_original=False, auto_publish=False):
        call_order.append(f"publish:{product.original_url}")
        assert deactivate_original is False
        assert auto_publish is True
        return "https://shafa.ua/uk/women/platya/99401-new-relisted-suknya"

    mock_poster = MagicMock()
    mock_poster.deactivate_my_item.side_effect = fake_deactivate
    mock_poster.publish.side_effect = fake_publish

    runner = PipelineRunner(
        browser=mock_browser,
        poster=mock_poster,
        parser=mock_parser,
        profile_store=store,
        prepare_images_fn=lambda imgs, folder: ["crop.jpg"],
        pause_min=0.0,
        pause_max=0.0,
    )

    report = runner.run_profile_relist(
        username_or_url="relist_donor",
        category_key="women/platya",
        limit=2,
        headless=True,
    )

    assert report["authorized"] is True
    assert report["total"] == 2
    assert report["relisted"] == 1
    assert report["sold_removed"] == 1
    assert report["failed"] == 0

    # Порядок для живого донора: parse -> deactivate -> publish; для проданого: parse -> deactivate
    assert call_order == [
        "parse:https://shafa.ua/uk/women/platya/401-live-donor",
        "deactivate:8401",
        "publish:https://shafa.ua/uk/women/platya/401-live-donor",
        "parse:https://shafa.ua/uk/women/platya/402-sold-donor",
        "deactivate:8402",
    ]
    assert deactivated_calls == [
        ("8401", "https://shafa.ua/uk/women/platya/8401-old-my-live"),
        ("8402", "https://shafa.ua/uk/women/platya/8402-old-my-sold"),
    ]

    # Проверяем обновление JSON профиля
    updated = store.load_profile("relist_donor")
    assert updated["401"]["status"] == "published"
    assert updated["401"]["my_item_id"] == "99401"
    assert updated["401"]["my_item_url"] == "https://shafa.ua/uk/women/platya/99401-new-relisted-suknya"
    assert "T" in updated["401"]["published_at"]
    assert updated["401"]["published_at"] != "2026-01-01T10:00:00"

    assert updated["402"]["status"] == "skipped"
    assert updated["402"]["donor_state"] == "sold_or_deleted"

    # 403 не тронут (вне limit=2)
    assert updated["403"]["my_item_id"] == "8403"
    assert updated["403"]["published_at"] == "2026-12-01T10:00:00"


def test_scan_my_active_items_and_run_my_relist_updates_donor_profiles(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    store = ProfileStore()
    store.save_profile(
        "elena_tet",
        {
            "5001": {
                "item_id": "5001",
                "url": "https://shafa.ua/uk/women/platya/5001-donor-suknya",
                "title": "Сукня Zara",
                "price": "800",
                "status": "published",
                "donor_state": "active",
                "my_item_id": "8101",
                "my_item_url": "https://shafa.ua/uk/women/platya/8101-my-old-suknya",
                "published_at": "2026-01-10T09:00:00",
            },
        },
    )

    mock_browser = MagicMock()
    mock_browser.is_authorized.return_value = True
    mock_browser.driver = MagicMock()
    mock_browser.driver.current_url = "https://shafa.ua/uk/my/clothes"
    mock_browser.driver.title = "Мої товари — Shafa"
    mock_browser.driver.find_elements.return_value = []

    mock_scanner = MagicMock()
    # В кабинете товары без дат (8202 и 8101) НЕ должны подставлять фейковую дату из ProfileStore;
    # с реальной датой (8305) сортируются по дате по возрастанию, без даты — строго по возрастанию item_id
    mock_scanner.scan_target_account_listings.return_value = [
        {
            "item_id": "8305",
            "url": "/uk/women/platya/8305-my-newest-suknya",
            "title": "Сукня найновіша",
            "price": "950",
            "image_url": "https://img.shafa.ua/8305.jpg",
            "published_at": None,
            "likes_count": 7,
        },
        {
            "item_id": "8202",
            "url": "https://shafa.ua/uk/men/rubashki/8202-my-sorochka",
            "title": "Сорочка чоловіча",
            "price": "500",
            "image_url": "https://img.shafa.ua/8202.jpg",
            "published_at": None,
            "likes_count": None,
        },
        {
            "item_id": "8101",
            "url": "https://shafa.ua/uk/women/platya/8101-my-old-suknya",
            "title": "Сукня стара Zara",
            "price": "800",
            "image_url": "https://img.shafa.ua/8101.jpg",
            "published_at": None,
            "likes_count": 3,
        },
    ]

    call_order = []

    def fake_parse(url, fallback_driver=None):
        call_order.append(f"parse:{url}")
        if "8101" in url:
            return Product(
                title="Сукня стара Zara",
                price="800",
                description="Опис з моєї картки",
                condition="Ідеальний",
                brand="Zara",
                original_url=url,
                downloaded_images=["my_img.jpg"],
            )
        raise RuntimeError("Помилка читання картки")

    mock_parser = MagicMock()
    mock_parser.parse_item.side_effect = fake_parse

    def fake_deactivate(driver, my_item_id, my_item_url):
        call_order.append(f"deactivate:{my_item_id}")
        return True

    def fake_publish(product, images, deactivate_original=False, auto_publish=False):
        call_order.append(f"publish:{product.original_url}")
        assert deactivate_original is False
        assert auto_publish is True
        return "https://shafa.ua/uk/women/platya/99101-my-relisted-suknya"

    mock_poster = MagicMock()
    mock_poster.deactivate_my_item.side_effect = fake_deactivate
    mock_poster.publish.side_effect = fake_publish

    runner = PipelineRunner(
        browser=mock_browser,
        poster=mock_poster,
        parser=mock_parser,
        profile_store=store,
        prepare_images_fn=lambda imgs, folder: ["crop.jpg"],
        pause_min=0.0,
        pause_max=0.0,
        profile_scanner=mock_scanner,
    )

    # 1. Сканирование моих объявлений: без дат сортировка строго по возрастанию числового item_id,
    # а фейковая дата из elena_tet.json (2026-01-10) НЕ подставляется
    my_items = runner.scan_my_active_items(headless=True)
    scanned_ids = []
    for rec in my_items:
        scanned_ids.append(rec["item_id"])
    assert scanned_ids == ["8101", "8202", "8305"]
    assert my_items[0]["category_key"] == "women/platya"
    assert my_items[0]["category_label"] == "Жін: Сукні"
    assert my_items[0]["published_at"] is None
    assert my_items[0]["published_date"] == ""
    assert my_items[0]["likes_count"] == 3
    assert my_items[1]["likes_count"] is None
    assert my_items[2]["url"] == "https://shafa.ua/uk/women/platya/8305-my-newest-suknya"
    assert my_items[2]["likes_count"] == 7

    cats = summarize_my_active_categories(my_items)
    assert len(cats) == 2
    assert cats[0]["category_key"] == "women/platya"
    assert cats[0]["count"] == 2
    assert cats[1]["category_key"] == "men/rubashki"
    assert cats[1]["count"] == 1

    # 2. Перевыставление 2 самых старых в категории women/platya (8101 -> успех, 8305 -> ошибка)
    report = runner.run_my_relist(
        category_key="women/platya",
        limit=2,
        headless=True,
        my_items=my_items,
    )

    assert report["authorized"] is True
    assert report["total"] == 2
    assert report["relisted"] == 1
    assert report["failed"] == 1
    assert report["updated_profiles"] == ["elena_tet"]

    assert call_order == [
        "parse:https://shafa.ua/uk/women/platya/8101-my-old-suknya",
        "deactivate:8101",
        "publish:https://shafa.ua/uk/women/platya/8101-my-old-suknya",
        "parse:https://shafa.ua/uk/women/platya/8305-my-newest-suknya",
    ]

    # Проверяем, что связка в elena_tet.json автоматически обновилась для «Аудита проданных»
    elena_after = store.load_profile("elena_tet")
    assert elena_after["5001"]["my_item_id"] == "99101"
    assert elena_after["5001"]["my_item_url"] == "https://shafa.ua/uk/women/platya/99101-my-relisted-suknya"
    assert "T" in elena_after["5001"]["published_at"]
    assert elena_after["5001"]["published_at"] != "2026-01-10T09:00:00"

    # Проверяем отчёт для Telegram (< 4096 символов)
    report_text = build_relist_report(
        category_label="Жін: Сукні",
        limit_label="2 самых старых",
        summary=report,
    )
    assert "https://shafa.ua/uk/women/platya/99101-my-relisted-suknya" in report_text
    assert "elena_tet" in report_text
    assert "Помилка читання картки" in report_text
    for chunk in split_telegram_message(report_text):
        assert len(chunk) <= 4096


def test_tg_relist_menu_and_callback_navigation_flow(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    # Проверяем наличие кнопки в главном меню
    main_kb = build_main_menu_keyboard()
    menu_texts = []
    for row in main_kb.keyboard:
        for btn in row:
            menu_texts.append(btn.text)
    assert BTN_RELIST_OLD in menu_texts

    store = ProfileStore()
    cat_slugs = [
        "verhnyaya-odezhda",
        "kofty",
        "platya",
        "yubki",
        "dzhinsy",
        "rubashki",
        "shorty",
        "kostyumy",
        "sumki",
    ]
    my_items = []
    seq = 5000
    for c_idx, slug in enumerate(cat_slugs):
        if c_idx == 0:
            cnt = 8
        else:
            cnt = 1
        for k in range(cnt):
            seq += 1
            item_url = f"https://shafa.ua/uk/women/{slug}/{seq}-my-item-{k}"
            cat_key, cat_label = parse_category_from_url(item_url)
            my_items.append({
                "item_id": str(seq),
                "url": item_url,
                "title": f"Моя річ {seq} Zara",
                "price": str(450 + k * 50),
                "category_key": cat_key,
                "category_label": cat_label,
            })

    cats = summarize_my_active_categories(my_items)
    assert len(cats) == 9

    def assert_all_callbacks_short(markup):
        for row in markup.inline_keyboard:
            for btn in row:
                assert btn.callback_data is not None
                assert len(btn.callback_data.encode("utf-8")) < 64

    _c_text, c_kb = build_relist_categories_menu(cats, page=0)
    assert_all_callbacks_short(c_kb)
    assert c_kb.inline_keyboard[0][0].text == "Все категории (всего 16)"

    _l_text, l_kb = build_relist_limit_menu("Жін: Верхній одяг", 8)
    assert_all_callbacks_short(l_kb)

    outerwear_items = filter_my_active_items(my_items, category_key="women/verhnyaya-odezhda")
    man_text, man_kb = build_relist_manual_selection_menu(
        "Жін: Верхній одяг",
        outerwear_items,
        selected_ids=["5001"],
        page=0,
    )
    assert_all_callbacks_short(man_kb)
    assert "https://shafa.ua/uk/women/verhnyaya-odezhda/5001-my-item-0" in man_text
    assert "450 грн" in man_kb.inline_keyboard[0][0].text
    assert man_kb.inline_keyboard[7][0].text == "🚀 Перевыставить выбранные (1)"

    async def run_relist_callbacks():
        queue_store = TgQueueStore(str(tmp_path / "tg_queue.json"))
        worker = MagicMock()
        worker.enqueue_scan_my_items = AsyncMock()
        worker.enqueue_relist = AsyncMock()
        worker.bot = MagicMock()
        worker.bot.send_message = AsyncMock()
        debouncer = MagicMock()
        power = MagicMock()
        relist_state = RelistSelectionState()

        router = create_bot_router(
            queue_store=queue_store,
            profile_store=store,
            worker=worker,
            debouncer=debouncer,
            power_controller=power,
            relist_state=relist_state,
        )

        async def dispatch_message(text_val: str):
            msg = SimpleNamespace(
                text=text_val,
                chat=SimpleNamespace(id=888),
                from_user=SimpleNamespace(id=666),
                answer=AsyncMock(),
            )
            for h in router.message.handlers:
                passed, data = await h.check(msg, bot=worker.bot)
                if passed:
                    await h.call(msg, **data)
                    return msg
            raise AssertionError(f"Handler not found for message {text_val}")

        async def dispatch_callback(cb_data: str):
            cb = SimpleNamespace(
                data=cb_data,
                from_user=SimpleNamespace(id=666),
                message=SimpleNamespace(
                    chat=SimpleNamespace(id=888),
                    edit_text=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            for h in router.callback_query.handlers:
                passed, data = await h.check(cb, bot=worker.bot)
                if passed:
                    await h.call(cb, **data)
                    return cb
            raise AssertionError(f"Handler not found for callback {cb_data}")

        # 1. Нажатие «♻️ Поднять старые» сразу ставит скан /uk/my/clothes без выбора донора
        msg1 = await dispatch_message(BTN_RELIST_OLD)
        assert msg1.answer.await_count == 1
        assert worker.enqueue_scan_my_items.await_count == 1

        # Имитируем завершение сканирования колбэком on_complete_cb
        scan_kwargs = worker.enqueue_scan_my_items.await_args.kwargs
        on_complete_cb = scan_kwargs["on_complete_cb"]
        await on_complete_cb(888, 666, {"ok": True, "items": my_items})
        assert worker.bot.send_message.await_count == 1
        assert len(relist_state.get(666)["categories"]) == 9

        # 2. Пагинация категорий rcp:1 -> rcp:0 -> выбор категории rc:0 -> ручной выбор rl:man
        await dispatch_callback("rcp:1")
        assert relist_state.get(666)["cat_page"] == 1
        await dispatch_callback("rcp:0")
        await dispatch_callback("rc:0")
        assert relist_state.get(666)["category_key"] == "women/verhnyaya-odezhda"

        await dispatch_callback("rl:man")
        await dispatch_callback("rmt:0")
        await dispatch_callback("rmp:1")
        await dispatch_callback("rmt:6")
        assert relist_state.get(666)["selected_ids"] == ["5001", "5007"]

        # 3. Запуск ручного перевыставления выбранных (rmgo)
        await dispatch_callback("rmgo")
        assert worker.enqueue_relist.await_count == 1
        first_call = worker.enqueue_relist.await_args_list[0].kwargs
        assert first_call["chat_id"] == 888
        assert first_call["category_key"] == "women/verhnyaya-odezhda"
        assert first_call["limit"] is None
        assert first_call["item_ids"] == ["5001", "5007"]
        assert len(first_call["my_items"]) == 16

        # 4. Возврат rmback -> rl:back -> «Все категории» rc:all -> «10 самых старых» rl:10
        await dispatch_callback("rmback")
        await dispatch_callback("rl:back")
        await dispatch_callback("rc:all")
        assert relist_state.get(666)["category_key"] is None
        await dispatch_callback("rl:10")
        assert worker.enqueue_relist.await_count == 2
        second_call = worker.enqueue_relist.await_args_list[1].kwargs
        assert second_call["chat_id"] == 888
        assert second_call["category_key"] is None
        assert second_call["limit"] == 10
        assert second_call["item_ids"] is None

    asyncio.run(run_relist_callbacks())


def test_fetch_my_item_live_stats_parses_uk_and_ru_html():
    uk_html = (
        "<div><span>Опубліковано&nbsp;14.11.2026</span>"
        "<div><span>Подобається:</span><span class='likes-num'>12</span></div></div>"
    )
    ru_html = (
        "<div><span>Опубликовано 03.09.2025</span>"
        "<div><span>Нравится: </span> <span data-test='fav'>5</span></div></div>"
    )

    with patch(
        "src.sync.pipeline_runner.requests.get",
        return_value=SimpleNamespace(status_code=200, text=uk_html),
    ):
        uk_stats = fetch_my_item_live_stats("https://shafa.ua/uk/women/123-item")
    assert uk_stats == {
        "published_date": "14.11.2026",
        "published_at": "2026-11-14",
        "likes_count": 12,
    }

    with patch(
        "src.sync.pipeline_runner.requests.get",
        return_value=SimpleNamespace(status_code=200, text=ru_html),
    ):
        ru_stats = fetch_my_item_live_stats("/uk/women/456-item")
    assert ru_stats == {
        "published_date": "03.09.2025",
        "published_at": "2025-09-03",
        "likes_count": 5,
    }


# =============================================================================
# Защита от дублей и статуса «Відхилено»
# =============================================================================


def test_duplicate_guard_skips_already_published_and_respects_allow_duplicates(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    store = ProfileStore()
    store.upsert_published_item(
        username_or_url="donor_shop",
        donor_item_id="111222333",
        donor_url="https://shafa.ua/uk/women/111222333-kurtka",
        my_item_url="https://shafa.ua/uk/item/999888777-kurtka",
        my_item_id="999888777",
        title="Куртка",
        price="500",
    )

    state_file = tmp_path / "state.json"
    parser = MagicMock()
    parser.parse_item.return_value = Product(
        title="Куртка",
        price="500",
        description="Опис",
        condition="Ідеальний",
        brand="Zara",
        downloaded_images=[],
    )
    poster = MagicMock()
    poster.publish.return_value = "https://shafa.ua/uk/item/555444333-kurtka"
    browser = MagicMock()
    browser.driver = None
    browser.check_is_authorized.return_value = True

    runner = PipelineRunner(
        browser=browser,
        parser=parser,
        poster=poster,
        profile_store=store,
        prepare_images_fn=lambda imgs, folder: [],
        state_path=str(state_file),
    )
    runner._ensure_initial_authorization = MagicMock(return_value=True)

    # По умолчанию allow_duplicates=False: дубль пропускается без вызова parser/poster
    with patch("src.sync.pipeline_runner.POST_PUBLISH_STATUS_CHECK_DELAY", 0.0):
        summary_skip = runner.run_manual_urls(
            urls=["https://shafa.ua/uk/women/111222333-kurtka"],
            auto_publish=True,
        )
    assert summary_skip["skipped"] == 1
    assert summary_skip["success"] == 0
    assert poster.publish.call_count == 0

    # При allow_duplicates=True (ручной форс) публикация выполняется
    state_file_force = tmp_path / "state_force.json"
    runner.state_path = str(state_file_force)
    with patch("src.sync.pipeline_runner.POST_PUBLISH_STATUS_CHECK_DELAY", 0.0):
        with patch("src.sync.pipeline_runner.check_published_item_status", return_value="active"):
            summary_force = runner.run_manual_urls(
                urls=["https://shafa.ua/uk/women/111222333-kurtka"],
                auto_publish=True,
                allow_duplicates=True,
            )
    assert summary_force["success"] == 1
    assert poster.publish.call_count == 1


def test_run_my_relist_aborts_publish_when_deactivate_fails(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    store = ProfileStore()
    parser = MagicMock()
    parser.parse_item.return_value = Product(
        title="Блуза",
        price="300",
        description="Опис",
        condition="Ідеальний",
        brand="Zara",
        downloaded_images=[],
    )
    poster = MagicMock()
    poster.deactivate_my_item.return_value = False
    poster.publish.return_value = "https://shafa.ua/uk/item/777888999-bluza"
    browser = MagicMock()
    browser.driver = None

    runner = PipelineRunner(
        browser=browser,
        parser=parser,
        poster=poster,
        profile_store=store,
        prepare_images_fn=lambda imgs, folder: [],
        state_path=str(tmp_path / "state.json"),
    )
    runner._ensure_initial_authorization = MagicMock(return_value=True)

    summary = runner.run_my_relist(
        my_items=[
            {
                "item_id": "222333444",
                "url": "https://shafa.ua/uk/item/222333444-bluza",
                "title": "Блуза",
                "price": "300",
                "category_key": "women/rubashki-i-bluzy",
            }
        ],
        limit=1,
    )
    assert summary["relisted"] == 0
    assert summary["failed"] == 1
    assert poster.publish.call_count == 0


def test_check_published_item_status_detects_rejected_moderation_active():
    with patch(
        "src.publisher.poster.requests.get",
        return_value=SimpleNamespace(status_code=200, text="<div>Статус: Відхилено модератором</div>"),
    ):
        assert check_published_item_status("https://shafa.ua/uk/item/123-test") == "rejected"

    with patch(
        "src.publisher.poster.requests.get",
        return_value=SimpleNamespace(status_code=200, text="<div>Товар на модерації</div>"),
    ):
        assert check_published_item_status("https://shafa.ua/uk/item/123-test") == "moderation"

    with patch(
        "src.publisher.poster.requests.get",
        return_value=SimpleNamespace(status_code=200, text="<div>Купити зараз</div>"),
    ):
        assert check_published_item_status("https://shafa.ua/uk/item/123-test") == "active"


def test_post_publish_rejected_status_not_marked_published_and_reported(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    store = ProfileStore()
    state_file = tmp_path / "state.json"

    parser = MagicMock()
    parser.parse_item.return_value = Product(
        title="Кофта",
        price="400",
        description="Опис",
        condition="Ідеальний",
        brand="Zara",
        downloaded_images=[],
    )
    poster = MagicMock()
    poster.publish.return_value = "https://shafa.ua/uk/item/888999000-kofta"
    browser = MagicMock()
    browser.driver = None

    runner = PipelineRunner(
        browser=browser,
        parser=parser,
        poster=poster,
        profile_store=store,
        prepare_images_fn=lambda imgs, folder: [],
        state_path=str(state_file),
    )
    runner._ensure_initial_authorization = MagicMock(return_value=True)

    with patch("src.sync.pipeline_runner.POST_PUBLISH_STATUS_CHECK_DELAY", 0.0):
        with patch("src.sync.pipeline_runner.check_published_item_status", return_value="rejected"):
            summary = runner.run_manual_urls(
                urls=["https://shafa.ua/uk/women/444555666-kofta"],
                auto_publish=True,
            )

    assert summary["success"] == 0
    assert summary["published_items"] == []
    assert summary["rejected"] == 1
    assert len(summary["rejected_items"]) == 1
    assert summary["rejected_items"][0]["my_item_url"] == "https://shafa.ua/uk/item/888999000-kofta"

    saved_state = load_state(str(state_file))
    assert saved_state is not None
    completed_map = saved_state.get("completed_urls")
    if isinstance(completed_map, dict) and "https://shafa.ua/uk/women/444555666-kofta" in completed_map:
        assert completed_map["https://shafa.ua/uk/women/444555666-kofta"].get("status") == "rejected"


def test_deactivate_my_item_treats_rejected_as_inactive_and_scanner_filters_rejected(tmp_path, monkeypatch):
    # 1. deactivate_my_item возвращает True без ошибки, если на странице карточки «Відхилено»
    driver = MagicMock()
    driver.window_handles = ["main"]
    driver.current_window_handle = "main"
    driver.current_url = "https://shafa.ua/uk/item/333222111-palto"
    driver.title = "Пальто - Shafa"
    body_el = SimpleNamespace(text="Оголошення Відхилено модерацією")

    def fake_find_elements(by, val):
        if val == "body":
            return [body_el]
        return []

    driver.find_elements.side_effect = fake_find_elements

    with patch("src.publisher.poster.time.sleep"):
        deact_ok = deactivate_my_item(
            driver,
            my_item_id="333222111",
            my_item_url="https://shafa.ua/uk/item/333222111-palto",
        )
    assert deact_ok is True

    # 2. scan_my_active_items отфильтровывает карточки со статусом rejected / Відхилено
    scanner = MagicMock()
    scanner.scan_target_account_listings.return_value = [
        {
            "item_id": "1001",
            "url": "https://shafa.ua/uk/women/1001-active-item",
            "title": "Активный товар",
            "price": "200",
            "status": "active",
        },
        {
            "item_id": "1002",
            "url": "https://shafa.ua/uk/women/1002-rejected-item",
            "title": "Отклонённый товар",
            "price": "250",
            "status": "Відхилено",
        },
        {
            "item_id": "1003",
            "url": "https://shafa.ua/uk/women/1003-rejected-api",
            "title": "Отклонённый API",
            "price": "300",
            "status": "rejected",
        },
    ]
    browser = MagicMock()
    browser.driver = MagicMock()
    runner = PipelineRunner(
        browser=browser,
        parser=MagicMock(),
        poster=MagicMock(),
        profile_store=ProfileStore(),
        profile_scanner=scanner,
        state_path=str(tmp_path / "state.json"),
    )
    runner._ensure_initial_authorization = MagicMock(return_value=True)

    with patch("src.sync.pipeline_runner.fetch_my_items_meta_via_graphql", return_value={}):
        active_items = runner.scan_my_active_items()
    assert len(active_items) == 1
    assert active_items[0]["item_id"] == "1001"


def test_my_items_meta_saves_on_publish_relist_live_and_hydrates_scan(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    meta_file = tmp_path / "my_items_meta.json"
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))
    monkeypatch.setattr(profile_store_module, "MY_ITEMS_META_PATH", str(meta_file))

    store = ProfileStore()
    parser = MagicMock()
    parser.parse_item.return_value = Product(
        title="Светр",
        price="450",
        description="Опис",
        condition="Ідеальний",
        brand="Zara",
        downloaded_images=[],
    )
    poster = MagicMock()
    poster.publish.return_value = "https://shafa.ua/uk/item/9001001-svetr"
    poster.deactivate_my_item.return_value = True
    browser = MagicMock()
    browser.driver = None

    runner = PipelineRunner(
        browser=browser,
        parser=parser,
        poster=poster,
        profile_store=store,
        prepare_images_fn=lambda imgs, folder: [],
        state_path=str(tmp_path / "state.json"),
    )
    runner._ensure_initial_authorization = MagicMock(return_value=True)

    # 1. Успешная публикация сохраняет дату в my_items_meta.json
    with patch("src.sync.pipeline_runner.POST_PUBLISH_STATUS_CHECK_DELAY", 0.0):
        with patch("src.sync.pipeline_runner.check_published_item_status", return_value="active"):
            pub_summary = runner.run_manual_urls(
                urls=["https://shafa.ua/uk/women/7001001-svetr"],
                auto_publish=True,
            )
    assert pub_summary["success"] == 1
    meta_after_pub = profile_store_module.load_my_items_meta()
    assert "9001001" in meta_after_pub
    assert meta_after_pub["9001001"].get("published_at")
    assert meta_after_pub["9001001"].get("published_date")

    # 2. Перевыставление удаляет старый ID (9001001) и сохраняет новый ID (9002002)
    poster.publish.return_value = "https://shafa.ua/uk/item/9002002-svetr"
    with patch("src.sync.pipeline_runner.POST_PUBLISH_STATUS_CHECK_DELAY", 0.0):
        with patch("src.sync.pipeline_runner.check_published_item_status", return_value="active"):
            relist_summary = runner.run_my_relist(
                my_items=[
                    {
                        "item_id": "9001001",
                        "url": "https://shafa.ua/uk/item/9001001-svetr",
                        "title": "Светр",
                        "price": "450",
                        "category_key": "women/kofty",
                    }
                ],
                limit=1,
            )
    assert relist_summary["relisted"] == 1
    meta_after_relist = profile_store_module.load_my_items_meta()
    assert "9001001" not in meta_after_relist
    assert "9002002" in meta_after_relist
    assert meta_after_relist["9002002"].get("published_date")

    # 3. fetch_my_item_live_stats также сохраняет дату в my_items_meta.json
    live_html = "<div><span>Опубліковано 05.10.2026</span><span>Подобається: 7</span></div>"
    with patch(
        "src.sync.pipeline_runner.requests.get",
        return_value=SimpleNamespace(status_code=200, text=live_html),
    ):
        live_res = fetch_my_item_live_stats("https://shafa.ua/uk/women/9003003-plattya")
    assert live_res["published_date"] == "05.10.2026"
    meta_after_live = profile_store_module.load_my_items_meta()
    assert "9003003" in meta_after_live
    assert meta_after_live["9003003"]["published_date"] == "05.10.2026"
    assert meta_after_live["9003003"]["likes_count"] == 7

    # 4. scan_my_active_items подхватывает даты из my_items_meta.json без live-запросов
    scanner = MagicMock()
    scanner.scan_target_account_listings.return_value = [
        {
            "item_id": "9002002",
            "url": "https://shafa.ua/uk/item/9002002-svetr",
            "title": "Светр",
            "price": "450",
        },
        {
            "item_id": "9003003",
            "url": "https://shafa.ua/uk/women/9003003-plattya",
            "title": "Плаття",
            "price": "600",
        },
    ]
    browser.driver = MagicMock()
    runner.profile_scanner = scanner
    with patch("src.sync.pipeline_runner.fetch_my_items_meta_via_graphql", return_value={}):
        scanned = runner.scan_my_active_items()
    assert len(scanned) == 2

    scanned_by_id = {}
    for entry in scanned:
        scanned_by_id[entry["item_id"]] = entry

    assert scanned_by_id["9002002"]["published_date"] == meta_after_relist["9002002"]["published_date"]
    assert scanned_by_id["9003003"]["published_date"] == "05.10.2026"
    assert scanned_by_id["9003003"]["published_at"] == "2026-10-05"
    assert scanned_by_id["9003003"]["likes_count"] == 7


def test_scan_my_active_items_graphql_meta_and_fallback(tmp_path, monkeypatch):
    meta_file = tmp_path / "my_items_meta.json"
    monkeypatch.setattr(profile_store_module, "MY_ITEMS_META_PATH", str(meta_file))

    profile_store_module.save_my_item_published_date(
        "5501",
        published_at="2025-04-06T12:00:00",
        published_date="06.04.2025",
        likes_count=2,
    )

    scanner = MagicMock()
    scanner.scan_target_account_listings.return_value = [
        {
            "item_id": "5501",
            "url": "https://shafa.ua/uk/women/5501-old-item",
            "title": "Старый товар",
            "price": "300",
        },
        {
            "item_id": "5502",
            "url": "https://shafa.ua/uk/women/5502-rejected-item",
            "title": "Отклонённый товар",
            "price": "350",
            "status": "Відхилено",
        },
        {
            "item_id": "5503",
            "url": "https://shafa.ua/uk/women/5503-new-item",
            "title": "Новый товар",
            "price": "400",
        },
    ]

    browser = MagicMock()
    browser.driver = MagicMock()
    runner = PipelineRunner(
        browser=browser,
        parser=MagicMock(),
        poster=MagicMock(),
        profile_store=ProfileStore(),
        profile_scanner=scanner,
        state_path=str(tmp_path / "state.json"),
    )
    runner._ensure_initial_authorization = MagicMock(return_value=True)

    # 1. GraphQL API отдаёт свежие даты и лайки; Відхилено отфильтровывается
    gql_data = {
        "5501": {
            "published_at": "2025-04-06T12:00:00",
            "published_date": "06.04.2025",
            "likes_count": 5,
        },
        "5503": {
            "published_at": "2026-12-30T10:00:00",
            "published_date": "30.12.2026",
            "likes_count": 1,
        },
    }
    with patch("src.sync.pipeline_runner.fetch_my_items_meta_via_graphql", return_value=gql_data):
        res_api = runner.scan_my_active_items()

    assert len(res_api) == 2
    assert res_api[0]["item_id"] == "5501"
    assert res_api[0]["published_date"] == "06.04.2025"
    assert res_api[0]["likes_count"] == 5
    assert res_api[1]["item_id"] == "5503"
    assert res_api[1]["published_date"] == "30.12.2026"
    assert res_api[1]["likes_count"] == 1

    # 2. Фоллбэк при ошибке GraphQL API: даты подхватываются из локального my_items_meta.json
    with patch(
        "src.sync.pipeline_runner.fetch_my_items_meta_via_graphql",
        side_effect=RuntimeError("API down"),
    ):
        res_fallback = runner.scan_my_active_items()

    assert len(res_fallback) == 2
    fallback_by_id = {}
    for row in res_fallback:
        fallback_by_id[row["item_id"]] = row
    assert fallback_by_id["5501"]["published_date"] == "06.04.2025"
    assert fallback_by_id["5501"]["likes_count"] == 2
    assert "5502" not in fallback_by_id


def test_logger_strips_emojis_cleanly():
    from src.utils.logger import strip_emojis

    raw = "✅ Товар выставлен! ⚠️ Пропущено (дубль) ♻️ 🔄 ❌ ⏭️ — 500 грн"
    cleaned = strip_emojis(raw)
    assert "✅" not in cleaned
    assert "⚠️" not in cleaned
    assert "♻️" not in cleaned
    assert "🔄" not in cleaned
    assert "❌" not in cleaned
    assert "⏭️" not in cleaned
    assert cleaned == "Товар выставлен! Пропущено (дубль) — 500 грн"


# =============================================================================
# Изолированный режим для второго аккаунта (роль "mom")
# =============================================================================


def test_mom_role_routing_access_and_shared_worker_queue(tmp_path, monkeypatch):
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))

    # Проверяем конфиг по умолчанию
    assert MOM_CHROME_PROFILE_DIR.endswith("chrome_profile_mom")
    assert MOM_COOKIES_FILE.endswith("mom_cookies.json")
    assert MOM_TG_USER_ID is None or isinstance(MOM_TG_USER_ID, int)

    # 1. Проверяем определение ролей и AllowedUsersMiddleware
    admin_id = 100100
    mom_id = 200200
    stranger_id = 999999
    assert resolve_user_role(admin_id, {admin_id}, mom_user_id=mom_id) == ROLE_ADMIN
    assert resolve_user_role(mom_id, {admin_id}, mom_user_id=mom_id) == ROLE_MOM
    assert resolve_user_role(stranger_id, {admin_id}, mom_user_id=mom_id) is None

    async def run_scenario():
        middleware = AllowedUsersMiddleware({admin_id}, mom_user_id=mom_id)
        received_roles = []

        async def fake_handler(event, data):
            received_roles.append(data.get("user_role"))
            return data.get("user_role")

        admin_res = await middleware(
            fake_handler,
            SimpleNamespace(from_user=SimpleNamespace(id=admin_id)),
            {},
        )
        mom_res = await middleware(
            fake_handler,
            SimpleNamespace(from_user=SimpleNamespace(id=mom_id)),
            {},
        )
        stranger_res = await middleware(
            fake_handler,
            SimpleNamespace(from_user=SimpleNamespace(id=stranger_id)),
            {},
        )
        assert admin_res == ROLE_ADMIN
        assert mom_res == ROLE_MOM
        assert stranger_res is None
        assert received_roles == [ROLE_ADMIN, ROLE_MOM]

        # 2. Проверяем маршрутизацию в роутере (роль mom vs admin)
        queue_file = str(tmp_path / "tg_queue.json")
        queue_store = TgQueueStore(queue_file)
        profile_store = ProfileStore()
        profile_store.save_profile("elena_tet", {})

        mock_worker = MagicMock()
        mock_worker.bot = MagicMock()
        mock_worker.enqueue_isolated_relist = AsyncMock()
        mock_worker.enqueue_audit = AsyncMock()
        mock_worker.enqueue_scan_my_items = AsyncMock()
        mock_worker.current_task_title = None
        mock_worker.queued_tasks_count = 0

        mock_debouncer = MagicMock()
        mock_debouncer.buffered_urls_count.return_value = 0
        mock_power = MagicMock()
        mock_power.is_sleep_blocked = True

        mom_profile_dir = str(tmp_path / "chrome_profile_mom")
        mom_cookies_file = str(tmp_path / "mom_cookies.json")

        router = create_bot_router(
            queue_store=queue_store,
            profile_store=profile_store,
            worker=mock_worker,
            debouncer=mock_debouncer,
            power_controller=mock_power,
            mom_user_id=mom_id,
            mom_chrome_profile_dir=mom_profile_dir,
            mom_cookies_file=mom_cookies_file,
        )

        async def dispatch_message(user_id: int, text_val: str):
            msg = SimpleNamespace(
                text=text_val,
                caption=None,
                entities=None,
                caption_entities=None,
                chat=SimpleNamespace(id=user_id),
                from_user=SimpleNamespace(id=user_id),
                answer=AsyncMock(),
            )
            for h in router.message.handlers:
                passed, data = await h.check(msg, bot=mock_worker.bot)
                if passed:
                    await h.call(msg, **data)
                    return msg
            raise AssertionError(f"Handler not found for {text_val}")

        async def dispatch_callback(user_id: int, cb_data: str):
            cb = SimpleNamespace(
                data=cb_data,
                from_user=SimpleNamespace(id=user_id),
                message=SimpleNamespace(
                    chat=SimpleNamespace(id=user_id),
                    edit_text=AsyncMock(),
                ),
                answer=AsyncMock(),
            )
            for h in router.callback_query.handlers:
                passed, data = await h.check(cb, bot=mock_worker.bot)
                if passed:
                    await h.call(cb, **data)
                    return cb
            raise AssertionError(f"Callback handler not found for {cb_data}")

        # /start для мамы: короткое приветствие без админских кнопок
        mom_start_msg = await dispatch_message(mom_id, "/start")
        assert mom_start_msg.answer.await_count == 1
        mom_start_args = mom_start_msg.answer.await_args
        assert mom_start_args.args[0] == MOM_START_GREETING
        assert isinstance(mom_start_args.kwargs.get("reply_markup"), ReplyKeyboardRemove)

        # /start для админа: полное меню с кнопками
        admin_start_msg = await dispatch_message(admin_id, "/start")
        assert admin_start_msg.answer.await_count == 1
        assert isinstance(
            admin_start_msg.answer.await_args.kwargs.get("reply_markup"),
            ReplyKeyboardMarkup,
        )

        # Попытка мамы нажать админские кнопки или callback не запускает админские задачи
        mom_audit_msg = await dispatch_message(mom_id, BTN_AUDIT_SOLD)
        assert mom_audit_msg.answer.await_args.args[0] == MOM_START_GREETING
        mom_relist_msg = await dispatch_message(mom_id, BTN_RELIST_OLD)
        assert mom_relist_msg.answer.await_args.args[0] == MOM_START_GREETING
        mom_status_msg = await dispatch_message(mom_id, BTN_STATUS_QUEUE)
        assert mom_status_msg.answer.await_args.args[0] == MOM_START_GREETING
        assert mock_worker.enqueue_scan_my_items.await_count == 0

        mom_cb = await dispatch_callback(mom_id, "audit_run:__all__")
        assert mom_cb.answer.await_count == 1
        assert mock_worker.enqueue_audit.await_count == 0

        # Сообщение со ссылками от мамы ставится в isolated_relist и НЕ трогает tg_queue.json
        mom_links_text = (
            "https://shafa.ua/uk/women/platya/501-mom-suknya\n"
            "https://shafa.ua/uk/women/kofty/502-mom-kofta"
        )
        mom_links_msg = await dispatch_message(mom_id, mom_links_text)
        assert mom_links_msg.answer.await_count == 1
        assert isinstance(
            mom_links_msg.answer.await_args.kwargs.get("reply_markup"),
            ReplyKeyboardRemove,
        )
        assert mock_worker.enqueue_isolated_relist.await_count == 1
        enq_kwargs = mock_worker.enqueue_isolated_relist.await_args.kwargs
        assert enq_kwargs["chat_id"] == mom_id
        assert enq_kwargs["urls"] == [
            "https://shafa.ua/uk/women/platya/501-mom-suknya",
            "https://shafa.ua/uk/women/kofty/502-mom-kofta",
        ]
        assert enq_kwargs["chrome_profile_dir"] == mom_profile_dir
        assert enq_kwargs["cookies_file"] == mom_cookies_file
        assert queue_store.pending_count() == 0
        assert mock_debouncer.record_message_links.call_count == 0

        # 3. Проверяем общую последовательную очередь TgWorkerManager (Lock / отсутствие конфликтов)
        real_bot = MagicMock()
        real_bot.send_message = AsyncMock()
        real_worker = TgWorkerManager(
            bot=real_bot,
            queue_store=queue_store,
            profile_store=profile_store,
            lock_path=str(tmp_path / "shared_worker.lock"),
            runner_state_path=str(tmp_path / "state.json"),
        )

        trace = []

        def fake_admin_audit(prof):
            trace.append(f"start_admin:{prof}")
            import time as _time
            _time.sleep(0.03)
            trace.append(f"end_admin:{prof}")
            return "Admin audit ok"

        def fake_mom_isolated(urls, profile_dir, cookies_file):
            trace.append(f"start_mom:{len(urls)}")
            import time as _time
            _time.sleep(0.03)
            trace.append(f"end_mom:{len(urls)}")
            return build_isolated_relist_report({
                "authorized": True,
                "relisted_items": [{
                    "title": "Сукня мами",
                    "my_item_url": "https://shafa.ua/uk/women/platya/9501-mom-suknya",
                    "donor_url": urls[0],
                }],
                "rejected_items": [{
                    "title": "Кофта мами",
                    "my_item_url": "https://shafa.ua/uk/women/kofty/9502-mom-kofta",
                    "donor_url": urls[1],
                }],
                "failed_items": [],
                "stopped": False,
            })

        real_worker._execute_audit_sync = fake_admin_audit
        real_worker._execute_isolated_relist_sync = fake_mom_isolated

        real_worker.start()
        try:
            await real_worker.enqueue_audit(chat_id=admin_id, profile_name="elena_tet")
            await real_worker.enqueue_isolated_relist(
                chat_id=mom_id,
                urls=[
                    "https://shafa.ua/uk/women/platya/501-mom-suknya",
                    "https://shafa.ua/uk/women/kofty/502-mom-kofta",
                ],
                chrome_profile_dir=mom_profile_dir,
                cookies_file=mom_cookies_file,
            )
            await asyncio.wait_for(real_worker._task_queue.join(), timeout=3.0)
        finally:
            await real_worker.stop()

        assert trace == [
            "start_admin:elena_tet",
            "end_admin:elena_tet",
            "start_mom:2",
            "end_mom:2",
        ]
        assert real_bot.send_message.await_count == 2
        mom_report_text = real_bot.send_message.await_args_list[1].kwargs["text"]
        assert "https://shafa.ua/uk/women/platya/9501-mom-suknya" in mom_report_text
        assert "Відхилено" in mom_report_text
        assert "https://shafa.ua/uk/women/kofty/9502-mom-kofta" in mom_report_text

    asyncio.run(run_scenario())


def test_run_isolated_relist_by_urls_isolation_and_deactivation_guard(tmp_path, monkeypatch):
    # Подготавливаем файлы основного аккаунта, которые НЕ ДОЛЖНЫ изменяться или читаться
    profiles_dir = tmp_path / "sync_profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    main_profile_file = profiles_dir / "elena_tet.json"
    main_state_file = tmp_path / "state.json"
    main_meta_file = tmp_path / "my_items_meta.json"

    initial_profile_raw = json.dumps(
        {"777": {"item_id": "777", "my_item_id": "101", "status": "published"}},
        ensure_ascii=False,
    )
    initial_state_raw = json.dumps(
        {"urls": [], "completed_urls": {"https://shafa.ua/uk/p/101": {"status": "success"}}},
        ensure_ascii=False,
    )
    initial_meta_raw = json.dumps(
        {"101": {"published_at": "2026-01-01T10:00:00", "published_date": "01.01.2026"}},
        ensure_ascii=False,
    )

    main_profile_file.write_text(initial_profile_raw, encoding="utf-8")
    main_state_file.write_text(initial_state_raw, encoding="utf-8")
    main_meta_file.write_text(initial_meta_raw, encoding="utf-8")

    monkeypatch.setattr(profile_store_module, "SYNC_PROFILES_DIR", str(profiles_dir))
    monkeypatch.setattr(profile_store_module, "MY_ITEMS_META_PATH", str(main_meta_file))
    monkeypatch.setattr(state_manager_module, "STATE_FILE_PATH", str(main_state_file))

    mom_profile_dir = str(tmp_path / "chrome_profile_mom")
    mom_cookies_file = str(tmp_path / "mom_cookies.json")

    call_log = []
    captured_gql_cookies_path = []
    captured_browser_profile_path = []

    class FakeGqlClient:
        def __init__(self, cookies_path=None, auto_load_cookies=True):
            captured_gql_cookies_path.append(cookies_path)
            self.cookies_path = cookies_path
            self.session = SimpleNamespace(cookies={"sessionid": "mom_cookie"})

        def sync_cookies_from_driver(self, driver, save_to_file=True):
            return 1

        def close(self):
            pass

    class FakeApiPoster:
        def __init__(self, client=None):
            self.client = client

    class FakeBrowser:
        def __init__(
            self,
            use_secondary_monitor=False,
            hidden_mode=False,
            profile_path=None,
            auto_start=True,
            headless=True,
        ):
            captured_browser_profile_path.append(profile_path)
            self.driver = None

        def is_authorized(self):
            return True

        def close(self):
            pass

    class FakeParser:
        def parse_item(self, url, fallback_driver=None):
            call_log.append(f"parse:{url}")
            return Product(
                title=f"Товар {url.rsplit('/', 1)[-1]}",
                price="500",
                description="Опис",
                condition="Ідеальний",
                brand="Zara",
                original_url=url,
                downloaded_images=["img1.jpg"],
            )

        def close(self):
            pass

    class FakePoster:
        def __init__(
            self,
            use_secondary_monitor=False,
            hidden_mode=False,
            browser_manager=None,
            headless=True,
            api_poster=None,
        ):
            self._api_poster = api_poster

        def is_api_authorized(self):
            return True

        def deactivate_my_item(self, driver=None, my_item_id=None, my_item_url=None):
            call_log.append(f"deactivate:{my_item_id}")
            if my_item_id == "102":
                return False
            return True

        def publish(self, product, images, deactivate_original=False, auto_publish=True):
            call_log.append(f"publish:{product.original_url}")
            if "101-" in product.original_url:
                return "https://shafa.ua/uk/women/platya/9101-mom-suknya"
            if "103-" in product.original_url:
                return "https://shafa.ua/uk/women/kofty/9103-mom-kofta"
            return "https://shafa.ua/uk/women/9999-unexpected"

    def fake_check_status(new_url, cookies=None):
        call_log.append(f"check_status:{new_url}")
        assert cookies == {"sessionid": "mom_cookie"}
        if "9103-" in new_url:
            return "rejected"
        return "active"

    urls_input = [
        "https://shafa.ua/uk/women/platya/101-mom-suknya",
        "https://shafa.ua/uk/women/kurtki/102-mom-kurtka",
        "https://shafa.ua/uk/women/kofty/103-mom-kofta",
    ]

    with patch("src.sync.pipeline_runner.prepare_image_folder"), \
         patch("src.sync.pipeline_runner.prepare_images_for_upload", return_value=["crop.jpg"]), \
         patch("src.sync.pipeline_runner.ShafaGraphQLClient", FakeGqlClient), \
         patch("src.sync.pipeline_runner.ShafaApiPoster", FakeApiPoster), \
         patch("src.sync.pipeline_runner.BrowserManager", FakeBrowser), \
         patch("src.sync.pipeline_runner.ShafaPoster", FakePoster), \
         patch("src.sync.pipeline_runner.ShafaParser", FakeParser), \
         patch("src.sync.pipeline_runner.POST_PUBLISH_STATUS_CHECK_DELAY", 0.0), \
         patch("src.sync.pipeline_runner.check_published_item_status", side_effect=fake_check_status):
        summary = run_isolated_relist_by_urls(
            urls=urls_input,
            chrome_profile_dir=mom_profile_dir,
            cookies_file=mom_cookies_file,
            pause_min=0.0,
            pause_max=0.0,
        )

    # 1. Использованы строго переданные профиль Chrome и файл cookies
    assert captured_gql_cookies_path == [mom_cookies_file]
    assert captured_browser_profile_path == [mom_profile_dir]

    # 2. Порядок операций: при сбое деактивации 102 публикация НЕ вызывалась
    assert call_log == [
        "parse:https://shafa.ua/uk/women/platya/101-mom-suknya",
        "deactivate:101",
        "publish:https://shafa.ua/uk/women/platya/101-mom-suknya",
        "check_status:https://shafa.ua/uk/women/platya/9101-mom-suknya",
        "parse:https://shafa.ua/uk/women/kurtki/102-mom-kurtka",
        "deactivate:102",
        "parse:https://shafa.ua/uk/women/kofty/103-mom-kofta",
        "deactivate:103",
        "publish:https://shafa.ua/uk/women/kofty/103-mom-kofta",
        "check_status:https://shafa.ua/uk/women/kofty/9103-mom-kofta",
    ]

    # 3. Корректная структура отчёта
    assert summary["authorized"] is True
    assert summary["total"] == 3
    assert summary["relisted"] == 1
    assert summary["rejected"] == 1
    assert summary["failed"] == 1
    assert summary["relisted_items"][0]["my_item_url"] == "https://shafa.ua/uk/women/platya/9101-mom-suknya"
    assert summary["rejected_items"][0]["my_item_url"] == "https://shafa.ua/uk/women/kofty/9103-mom-kofta"
    assert summary["failed_items"][0]["old_my_item_id"] == "102"

    # 4. Полная изоляция: файлы основного аккаунта не изменились и новые не появились
    assert main_profile_file.read_text(encoding="utf-8") == initial_profile_raw
    assert main_state_file.read_text(encoding="utf-8") == initial_state_raw
    assert main_meta_file.read_text(encoding="utf-8") == initial_meta_raw
    saved_profile_names = []
    for entry in profiles_dir.iterdir():
        saved_profile_names.append(entry.name)
    assert saved_profile_names == ["elena_tet.json"]

    # 5. Отчёт для мамы содержит новую ссылку, предупреждение про «Відхилено» и ошибку снятия
    report_text = build_isolated_relist_report(summary)
    assert "https://shafa.ua/uk/women/platya/9101-mom-suknya" in report_text
    assert "Відхилено" in report_text
    assert "https://shafa.ua/uk/women/kofty/9103-mom-kofta" in report_text
    assert "https://shafa.ua/uk/women/kurtki/102-mom-kurtka" in report_text

