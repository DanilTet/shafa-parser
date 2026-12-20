import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import src.sync.profile_store as profile_store_module
from src.browser.manager import BrowserManager
from src.config import TG_DEBOUNCE_SECONDS
from src.models import Product
from src.sync.profile_store import ProfileStore
from src.utils.display_utils import (
    ES_CONTINUOUS,
    ES_SYSTEM_REQUIRED,
    PowerSleepController,
)
from src.utils.lock_utils import InterProcessFileLock
from src.utils.state_manager import load_state
from tg_bot import (
    TG_MANUAL_PROFILE_NAME,
    AllowedUsersMiddleware,
    LinkDebounceCollector,
    TgQueueStore,
    TgWorkerManager,
    build_publication_report,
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
