import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.browser.manager import BrowserManager
from src.config import TG_DEBOUNCE_SECONDS
from src.utils.display_utils import (
    ES_CONTINUOUS,
    ES_SYSTEM_REQUIRED,
    PowerSleepController,
)
from src.utils.lock_utils import InterProcessFileLock
from tg_bot import (
    AllowedUsersMiddleware,
    LinkDebounceCollector,
    TgQueueStore,
    TgWorkerManager,
    extract_shafa_urls_from_message,
    extract_shafa_urls_from_text,
    filter_active_sold_audit_results,
    is_user_allowed,
    normalize_shafa_url,
    parse_allowed_ids,
    split_telegram_message,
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
