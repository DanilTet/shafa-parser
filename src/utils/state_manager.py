import json
import os
import time

from src.config import BASE_DIR, SAVE_PROFILE_MAX_RETRIES, SAVE_PROFILE_RETRY_DELAY
from src.utils.logger import logger

STATE_FILE_PATH = os.path.join(BASE_DIR, "data", "state.json")

COMPLETED_MANUAL_STATUSES = (
    "success",
    "published",
    "filled_awaiting_manual",
)


def _resolve_state_path(state_path: str = None) -> str:
    if state_path is not None:
        return state_path
    return STATE_FILE_PATH


def load_state(state_path: str = None) -> dict | None:
    target_path = _resolve_state_path(state_path)
    if not os.path.exists(target_path):
        return None
    try:
        with open(target_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        return None
    except Exception as err:
        logger.error(f"Ошибка чтения файла прогресса {target_path}: {err}")
        return None


def save_state(state: dict, state_path: str = None):
    target_path = _resolve_state_path(state_path)
    parent_dir = os.path.dirname(target_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)

    temp_path = target_path + ".tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=4)

        replaced = False
        last_error = None
        for attempt in range(1, SAVE_PROFILE_MAX_RETRIES + 1):
            try:
                os.replace(temp_path, target_path)
                replaced = True
                break
            except PermissionError as err:
                last_error = err
                if attempt < SAVE_PROFILE_MAX_RETRIES:
                    time.sleep(SAVE_PROFILE_RETRY_DELAY)

        if not replaced and last_error is not None:
            raise last_error
    except Exception as err:
        logger.error(f"Ошибка сохранения файла прогресса {target_path}: {err}")
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _recalculate_stats(url_entries: list[dict]) -> dict:
    success_count = 0
    failed_count = 0
    processed_count = 0
    times_sum = 0.0
    times_count = 0

    for item in url_entries:
        status = item.get("status", "pending")
        if status in COMPLETED_MANUAL_STATUSES:
            success_count += 1
        elif status == "failed":
            failed_count += 1

        if status != "pending":
            processed_count += 1

        spent = item.get("time_spent", 0.0)
        if isinstance(spent, (int, float)) and spent > 0:
            times_sum += float(spent)
            times_count += 1

    if times_count > 0:
        avg_time = round(times_sum / times_count, 2)
    else:
        avg_time = 0.0

    return {
        "total_processed": processed_count,
        "total_success": success_count,
        "total_failed": failed_count,
        "avg_time_per_item": avg_time,
    }


def init_state(urls: list[str], state_path: str = None) -> dict:
    """Создает чистый файл состояния для переданного списка ссылок."""
    url_entries = []
    for raw_url in urls:
        clean_url = str(raw_url).strip()
        if not clean_url:
            continue
        url_entries.append({
            "url": clean_url,
            "status": "pending",
            "time_spent": 0.0,
            "my_item_url": None,
            "error": None,
        })

    state = {
        "urls": url_entries,
        "completed_urls": {},
        "stats": _recalculate_stats(url_entries),
    }
    save_state(state, state_path=state_path)
    return state


def get_completed_urls_map(state_path: str = None) -> dict[str, dict]:
    """
    Возвращает словарь уже успешно выставленных (или заполненных в черновик) ссылок
    из сохраненного файла state.json.
    """
    existing = load_state(state_path=state_path)
    completed = {}
    if not existing:
        return completed

    saved_completed = existing.get("completed_urls")
    if isinstance(saved_completed, dict):
        for saved_url, info in saved_completed.items():
            if isinstance(info, dict) and info.get("status") in COMPLETED_MANUAL_STATUSES:
                completed[saved_url] = dict(info)

    saved_list = existing.get("urls")
    if isinstance(saved_list, list):
        for entry in saved_list:
            if not isinstance(entry, dict):
                continue
            entry_url = entry.get("url")
            entry_status = entry.get("status")
            if entry_url and entry_status in COMPLETED_MANUAL_STATUSES:
                completed[entry_url] = {
                    "url": entry_url,
                    "status": entry_status,
                    "time_spent": entry.get("time_spent", 0.0),
                    "my_item_url": entry.get("my_item_url"),
                    "error": None,
                }

    return completed


def deduplicate_urls(urls: list[str]) -> list[str]:
    """Убирает дублирующиеся ссылки внутри одного запуска с сохранением порядка."""
    unique_urls = []
    seen = set()
    for raw_url in urls:
        if not raw_url:
            continue
        clean_url = str(raw_url).strip()
        if not clean_url:
            continue
        if clean_url in seen:
            continue
        seen.add(clean_url)
        unique_urls.append(clean_url)
    return unique_urls


def are_all_urls_completed(urls: list[str], state_path: str = None) -> bool:
    """Проверяет, все ли переданные ссылки уже были успешно обработаны ранее."""
    unique_urls = deduplicate_urls(urls)
    if not unique_urls:
        return False

    completed_map = get_completed_urls_map(state_path=state_path)
    for url in unique_urls:
        if url not in completed_map:
            return False
    return True


def prepare_manual_state(urls: list[str], state_path: str = None) -> tuple[dict, list[str], int]:
    """
    Готовит состояние очереди для Вкладки 1 с учетом прошлого прогресса:
    - уже выполненные ссылки ('success' / 'filled_awaiting_manual') сохраняют свой статус и пропускаются;
    - прерванные ('pending'), упавшие ('failed') и новые ссылки ставятся в очередь 'pending'.
    Возвращает (state, pending_urls, skipped_completed_count).
    """
    unique_urls = deduplicate_urls(urls)
    completed_map = get_completed_urls_map(state_path=state_path)

    url_entries = []
    pending_urls = []
    skipped_count = 0

    for url in unique_urls:
        if url in completed_map:
            prev = completed_map[url]
            url_entries.append({
                "url": url,
                "status": prev.get("status", "success"),
                "time_spent": prev.get("time_spent", 0.0),
                "my_item_url": prev.get("my_item_url"),
                "error": None,
            })
            skipped_count += 1
        else:
            url_entries.append({
                "url": url,
                "status": "pending",
                "time_spent": 0.0,
                "my_item_url": None,
                "error": None,
            })
            pending_urls.append(url)

    state = {
        "urls": url_entries,
        "completed_urls": completed_map,
        "stats": _recalculate_stats(url_entries),
    }
    save_state(state, state_path=state_path)
    return state, pending_urls, skipped_count


def update_item_status(
    url: str,
    status: str,
    time_spent: float = 0.0,
    error: str = None,
    my_item_url: str = None,
    state_path: str = None,
) -> dict | None:
    """Обновляет статус конкретной ссылки Вкладки 1 и пересчитывает статистику."""
    state = load_state(state_path=state_path)
    if not state:
        return None

    urls_list = state.get("urls")
    if not isinstance(urls_list, list):
        return None

    completed_map = state.get("completed_urls")
    if not isinstance(completed_map, dict):
        completed_map = {}
        state["completed_urls"] = completed_map

    updated = False
    for item in urls_list:
        if item.get("url") == url:
            item["status"] = status
            item["time_spent"] = time_spent
            item["error"] = error
            if my_item_url is not None:
                item["my_item_url"] = my_item_url
            updated = True
            break

    if updated:
        if status in COMPLETED_MANUAL_STATUSES:
            completed_map[url] = {
                "url": url,
                "status": status,
                "time_spent": time_spent,
                "my_item_url": my_item_url,
                "error": None,
            }

        state["stats"] = _recalculate_stats(urls_list)
        save_state(state, state_path=state_path)

    return state


def clear_state(state_path: str = None):
    """Удаляет сохраненный файл прогресса Вкладки 1."""
    target_path = _resolve_state_path(state_path)
    if os.path.exists(target_path):
        try:
            os.remove(target_path)
        except Exception as err:
            logger.warning(f"Не удалось удалить файл состояния {target_path}: {err}")
