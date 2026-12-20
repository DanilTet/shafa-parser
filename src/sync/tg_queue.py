import asyncio
import json
import os
import re
import time
from datetime import datetime

from src.config import (
    SAVE_PROFILE_MAX_RETRIES,
    SAVE_PROFILE_RETRY_DELAY,
    SHAFA_PRODUCT_SHORT_URL_TEMPLATE,
    TG_DEBOUNCE_SECONDS,
    TG_QUEUE_PATH,
)
from src.sync.pipeline_runner import extract_shafa_item_id
from src.utils.logger import logger

SHAFA_URL_REGEX = re.compile(
    r"(?:https?://)?(?:www\.)?shafa\.ua/[^\s<>\"'`]+",
    re.IGNORECASE,
)

TRAILING_URL_PUNCTUATION = ".,;:!?)]}'\"»>"

ACTIVE_OR_DONE_QUEUE_STATUSES = (
    "pending",
    "processing",
    "done",
    "published",
    "skipped",
)

TG_MANUAL_PROFILE_NAME = "tg_manual"

UNAVAILABLE_APOLLO_STATUSES = (
    "sold",
    "deleted",
    "deactivated",
    "inactive",
    "archived",
    "removed",
    "unavailable",
    "not_available",
    "blocked",
)


def format_short_title(
    raw_title: str | None,
    fallback_url: str = "",
    max_chars: int = 50,
) -> str:
    """
    Форматирует название товара для отчёта в Telegram (до ~50 символов).
    Если заголовок пустой или совпадает со ссылкой — извлекает читаемое имя из слага URL.
    """
    cleaned = ""
    if raw_title is not None:
        cleaned = re.sub(r"\s+", " ", str(raw_title)).strip()

    if cleaned and fallback_url and cleaned.lower() == str(fallback_url).strip().lower():
        cleaned = ""
    elif cleaned.lower().startswith("http://") or cleaned.lower().startswith("https://"):
        cleaned = ""

    if not cleaned and fallback_url:
        slug_match = re.search(r"/\d+-([a-zA-Z0-9_-]+)", str(fallback_url))
        if slug_match:
            cleaned = slug_match.group(1).replace("-", " ").strip().capitalize()

    if not cleaned:
        cleaned = "Товар"

    if max_chars > 1 and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars - 1].rstrip() + "…"

    return cleaned


def format_published_item_line(item: dict, max_title_chars: int = 50) -> str:
    """
    Форматирует строку успешно опубликованного товара:
    • Название (до ~50 символов) — https://shafa.ua/...
    """
    raw_title = item.get("title")
    donor_url = str(item.get("donor_url", "") or "")
    my_url = str(item.get("my_item_url", "") or "").strip()

    fallback_for_title = my_url
    if not fallback_for_title:
        fallback_for_title = donor_url

    short_title = format_short_title(
        raw_title,
        fallback_url=fallback_for_title,
        max_chars=max_title_chars,
    )
    return f"• {short_title} — {my_url}"


def summarize_error_reason(raw_error: str | None, max_chars: int = 140) -> str:
    """
    Извлекает короткую и понятную причину ошибки без многострочного Stacktrace Selenium.
    """
    if raw_error is None:
        return "Неизвестная ошибка"

    text = str(raw_error).strip()
    if not text:
        return "Неизвестная ошибка"

    before_trace = text.split("Stacktrace:", 1)[0]
    first_meaningful = ""
    for raw_line in before_trace.splitlines():
        candidate = raw_line.strip()
        if not candidate:
            continue
        if candidate.lower().startswith("message:"):
            candidate = candidate[len("message:"):].strip()
        if candidate:
            first_meaningful = candidate
            break

    if not first_meaningful:
        first_meaningful = "Таймаут или сбой взаимодействия с элементом страницы"

    compact = re.sub(r"\s+", " ", first_meaningful).strip()
    if max_chars > 1 and len(compact) > max_chars:
        compact = compact[:max_chars - 1].rstrip() + "…"

    return compact


def format_failed_item_line(item: dict, max_error_chars: int = 140) -> str:
    """Форматирует строку ошибки публикации: ссылка на донора и короткая причина сбоя."""
    donor_url = str(item.get("donor_url") or item.get("url") or "").strip()
    reason = summarize_error_reason(item.get("error"), max_chars=max_error_chars)
    if donor_url:
        return f"• {donor_url} — {reason}"
    return f"• {reason}"


def build_publication_report(
    header_lines: list[str],
    published_items: list[dict],
    failed_items: list[dict],
    footer_lines: list[str] = None,
) -> str:
    """
    Собирает единый текст отчёта после публикации прямых ссылок или «Скан и перенос»
    со списком созданных объявлений и расшифровкой ошибок.
    """
    parts = []
    if header_lines:
        for h_line in header_lines:
            parts.append(str(h_line))

    if published_items:
        parts.append("")
        parts.append(f"Опубликованные товары ({len(published_items)} шт.):")
        for pub_item in published_items:
            parts.append(format_published_item_line(pub_item))

    if failed_items:
        parts.append("")
        parts.append(f"❌ Детали ошибок ({len(failed_items)} шт.):")
        for fail_item in failed_items:
            parts.append(format_failed_item_line(fail_item))

    if footer_lines:
        parts.append("")
        for f_line in footer_lines:
            parts.append(str(f_line))

    return "\n".join(parts)


def _decode_apollo_from_html(html: str) -> dict | None:
    if not html or not isinstance(html, str):
        return None

    marker = re.search(r"window\.__APOLLO_STATE__\s*=\s*", html)
    if not marker:
        return None

    brace_idx = html.find("{", marker.end())
    if brace_idx == -1:
        return None

    try:
        decoder = json.JSONDecoder()
        apollo_obj, _end = decoder.raw_decode(html, brace_idx)
        if isinstance(apollo_obj, dict):
            return apollo_obj
    except Exception:
        return None

    return None


def extract_donor_username_from_html(html: str | None) -> str | None:
    """
    Извлекает логин продавца (username) со страницы карточки товара Shafa.ua
    (сначала из window.__APOLLO_STATE__, затем по ссылке /member/<username>).
    """
    if not html or not isinstance(html, str):
        return None

    apollo = _decode_apollo_from_html(html)
    if isinstance(apollo, dict):
        prod_obj = None
        for key, val in apollo.items():
            if str(key).startswith("ProductDetails:") and isinstance(val, dict):
                prod_obj = val
                break

        if prod_obj is not None:
            for owner_field in ("owner", "seller", "user", "author"):
                raw_owner = prod_obj.get(owner_field)
                owner_dict = None
                if isinstance(raw_owner, dict):
                    owner_ref = raw_owner.get("__ref")
                    if owner_ref and isinstance(apollo.get(owner_ref), dict):
                        owner_dict = apollo[owner_ref]
                    else:
                        owner_dict = raw_owner
                if isinstance(owner_dict, dict):
                    for name_key in ("username", "login", "nick"):
                        cand_name = owner_dict.get(name_key)
                        if isinstance(cand_name, str) and cand_name.strip():
                            return cand_name.strip().lower()
                    for url_key in ("publicSimpleUrl", "publicUrl", "url"):
                        cand_url = owner_dict.get(url_key)
                        if isinstance(cand_url, str) and "/member/" in cand_url:
                            m_url = re.search(r"/member/([a-zA-Z0-9_\-\.]+)", cand_url)
                            if m_url:
                                return m_url.group(1).lower()

        for key, val in apollo.items():
            if str(key).startswith("User:") and isinstance(val, dict):
                cand_user = val.get("username")
                if isinstance(cand_user, str) and cand_user.strip():
                    return cand_user.strip().lower()

    member_match = re.search(
        r"""href=["'](?:https?://(?:www\.)?shafa\.ua)?(?:/uk|/ru)?/member/([a-zA-Z0-9_\-\.]+)""",
        html,
        flags=re.IGNORECASE,
    )
    if member_match:
        return member_match.group(1).lower()

    return None


def check_donor_html_sold_or_unavailable(html: str | None, status_code: int = 200) -> bool | None:
    """
    Проверяет по HTTP-статусу и HTML карточки донора, продан/удалён ли товар:
    - True: товар подтверждённо продан, удалён или возвращает 404/410;
    - False: товар подтверждённо активен;
    - None: не удалось достоверно определить (например, временная ошибка сети или блок).
    """
    if status_code in (404, 410):
        return True
    if status_code != 200:
        return None
    if not html or not isinstance(html, str):
        return None

    apollo = _decode_apollo_from_html(html)
    if isinstance(apollo, dict):
        for key, val in apollo.items():
            if str(key).startswith("ProductDetails:") and isinstance(val, dict):
                if val.get("isSold") is True:
                    return True
                if val.get("isDeleted") is True:
                    return True
                if val.get("isArchived") is True:
                    return True
                if val.get("isActive") is False:
                    return True
                if val.get("isAvailable") is False:
                    return True
                for field_name in ("status", "state"):
                    raw_st = val.get(field_name)
                    if isinstance(raw_st, str):
                        if raw_st.strip().lower() in UNAVAILABLE_APOLLO_STATUSES:
                            return True
                return False

    return None


def parse_allowed_ids(raw_value: str | None) -> set[int]:
    """
    Разбирает строку TG_ALLOWED_IDS (список числовых Telegram user_id через запятую).
    Возвращает множество разрешённых целочисленных ID.
    """
    allowed = set()
    if raw_value is None:
        return allowed

    text = str(raw_value).strip()
    if not text:
        return allowed

    parts = text.split(",")
    for raw_part in parts:
        cleaned = raw_part.strip()
        if not cleaned:
            continue
        if cleaned.startswith("+"):
            cleaned = cleaned[1:].strip()
        if cleaned.isdigit():
            user_id = int(cleaned)
            if user_id > 0:
                allowed.add(user_id)
        else:
            logger.warning(f"Некорректный ID в TG_ALLOWED_IDS пропущен: '{raw_part}'")

    return allowed


def is_user_allowed(user_id: int | None, allowed_ids: set[int]) -> bool:
    """Проверяет, входит ли user_id в белый список TG_ALLOWED_IDS."""
    if user_id is None:
        return False
    if not allowed_ids:
        return False
    try:
        numeric_id = int(user_id)
    except (TypeError, ValueError):
        return False

    if numeric_id in allowed_ids:
        return True
    return False


def normalize_shafa_url(raw_url: str | None) -> str | None:
    """
    Очищает и нормализует найденную ссылку shafa.ua:
    - убирает хвостовую пунктуацию, якоря (#...) и query-параметры (?...);
    - приводит протокол к https:// и домен к shafa.ua (без www.).
    Возвращает None, если ссылка не содержит пути к странице на shafa.ua.
    """
    if not raw_url:
        return None

    cleaned = str(raw_url).strip()
    while cleaned and cleaned[-1] in TRAILING_URL_PUNCTUATION:
        cleaned = cleaned[:-1].strip()

    if not cleaned:
        return None

    lower_cleaned = cleaned.lower()
    if lower_cleaned.startswith("http://"):
        cleaned = "https://" + cleaned[7:]
    elif not lower_cleaned.startswith("https://"):
        cleaned = "https://" + cleaned

    cleaned = re.sub(
        r"^https://(?:www\.)?shafa\.ua",
        "https://shafa.ua",
        cleaned,
        flags=re.IGNORECASE,
    )

    hash_pos = cleaned.find("#")
    if hash_pos != -1:
        cleaned = cleaned[:hash_pos]

    query_pos = cleaned.find("?")
    if query_pos != -1:
        cleaned = cleaned[:query_pos]

    while cleaned.endswith("/"):
        cleaned = cleaned[:-1]

    if not cleaned.startswith("https://shafa.ua/"):
        return None

    path_part = cleaned[len("https://shafa.ua/"):].strip()
    if not path_part:
        return None

    return cleaned


def deduplicate_shafa_urls(urls: list[str]) -> list[str]:
    """
    Нормализует и удаляет дубликаты ссылок shafa.ua с сохранением порядка.
    Учитывает как совпадение полного URL, так и совпадение числового item_id товара.
    """
    unique_urls = []
    seen_lower_urls = set()
    seen_item_ids = set()

    if not urls:
        return unique_urls

    for raw_url in urls:
        norm_url = normalize_shafa_url(raw_url)
        if not norm_url:
            continue

        lower_url = norm_url.lower()
        if lower_url in seen_lower_urls:
            continue

        item_id = extract_shafa_item_id(norm_url)
        if item_id is not None and item_id in seen_item_ids:
            continue

        seen_lower_urls.add(lower_url)
        if item_id is not None:
            seen_item_ids.add(item_id)
        unique_urls.append(norm_url)

    return unique_urls


def extract_shafa_urls_from_text(text: str | None) -> list[str]:
    """Извлекает и дедуплицирует все ссылки shafa.ua из произвольного текста."""
    if not text or not isinstance(text, str):
        return []

    raw_matches = SHAFA_URL_REGEX.findall(text)
    return deduplicate_shafa_urls(raw_matches)


def _collect_entity_urls(entities, source_text: str | None) -> list[str]:
    """Извлекает скрытые (text_link) и явные (url) ссылки из массива MessageEntity."""
    collected = []
    if not entities:
        return collected

    for entity in entities:
        ent_url = getattr(entity, "url", None)
        if ent_url is None and isinstance(entity, dict):
            ent_url = entity.get("url")

        if isinstance(ent_url, str) and ent_url.strip():
            collected.append(ent_url.strip())
            continue

        ent_type = getattr(entity, "type", None)
        if ent_type is None and isinstance(entity, dict):
            ent_type = entity.get("type")

        if ent_type == "url" and isinstance(source_text, str):
            offset = getattr(entity, "offset", None)
            length = getattr(entity, "length", None)
            if offset is None and isinstance(entity, dict):
                offset = entity.get("offset")
                length = entity.get("length")
            if isinstance(offset, int) and isinstance(length, int) and offset >= 0 and length > 0:
                fragment = source_text[offset:offset + length]
                if fragment:
                    collected.append(fragment)

    return collected


def extract_shafa_urls_from_message(message) -> list[str]:
    """
    Достаёт и дедуплицирует ссылки shafa.ua из любого сообщения Telegram
    (обычного или пересланного): из text, caption, entities и caption_entities.
    """
    if message is None:
        return []

    candidates = []

    msg_text = getattr(message, "text", None)
    if isinstance(msg_text, str) and msg_text:
        found_in_text = SHAFA_URL_REGEX.findall(msg_text)
        for item in found_in_text:
            candidates.append(item)

    msg_entities = getattr(message, "entities", None)
    entity_urls = _collect_entity_urls(msg_entities, msg_text)
    for ent_item in entity_urls:
        found_in_ent = SHAFA_URL_REGEX.findall(ent_item)
        for item in found_in_ent:
            candidates.append(item)

    msg_caption = getattr(message, "caption", None)
    if isinstance(msg_caption, str) and msg_caption:
        found_in_caption = SHAFA_URL_REGEX.findall(msg_caption)
        for item in found_in_caption:
            candidates.append(item)

    msg_caption_entities = getattr(message, "caption_entities", None)
    caption_entity_urls = _collect_entity_urls(msg_caption_entities, msg_caption)
    for cap_ent_item in caption_entity_urls:
        found_in_cap_ent = SHAFA_URL_REGEX.findall(cap_ent_item)
        for item in found_in_cap_ent:
            candidates.append(item)

    return deduplicate_shafa_urls(candidates)


def filter_active_sold_audit_results(results: list[dict]) -> list[dict]:
    """
    Оставляет только позиции аудита со статусом «Активен у вас + Продан у донора»
    и гарантирует наличие прямой ссылки на объявление пользователя (my_item_url).
    """
    filtered = []
    if not results:
        return filtered

    for entry in results:
        if not isinstance(entry, dict):
            continue
        if entry.get("is_active_on_my_account") is not True:
            continue

        item_copy = dict(entry)
        my_url = item_copy.get("my_item_url")
        if not my_url or not str(my_url).strip():
            my_id = item_copy.get("my_item_id")
            if my_id and str(my_id).strip():
                item_copy["my_item_url"] = SHAFA_PRODUCT_SHORT_URL_TEMPLATE.format(
                    item_id=str(my_id).strip()
                )
            else:
                continue
        else:
            item_copy["my_item_url"] = str(my_url).strip()

        filtered.append(item_copy)

    return filtered


class TgQueueStore:
    """
    Атомарное файловое хранилище очереди ссылок Telegram-бота (data/tg_queue.json)
    с дедупликацией по URL и item_id.
    """

    def __init__(self, queue_path: str = None):
        if queue_path is not None:
            self.queue_path = queue_path
        else:
            self.queue_path = TG_QUEUE_PATH

    def load_items(self) -> list[dict]:
        """Читает список элементов очереди из JSON-файла."""
        if not os.path.exists(self.queue_path):
            return []

        try:
            with open(self.queue_path, "r", encoding="utf-8") as file_obj:
                raw_data = json.load(file_obj)
        except Exception as err:
            logger.error(f"Ошибка чтения файла очереди {self.queue_path}: {err}")
            return []

        raw_list = None
        if isinstance(raw_data, dict):
            raw_list = raw_data.get("items")
        elif isinstance(raw_data, list):
            raw_list = raw_data

        items = []
        if isinstance(raw_list, list):
            for entry in raw_list:
                if isinstance(entry, dict) and entry.get("url"):
                    items.append(dict(entry))
        return items

    def save_items(self, items: list[dict]):
        """Атомарно сохраняет список элементов очереди в data/tg_queue.json через os.replace."""
        parent_dir = os.path.dirname(self.queue_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        temp_path = self.queue_path + ".tmp"
        payload = {
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "items": items,
        }

        try:
            with open(temp_path, "w", encoding="utf-8") as file_obj:
                json.dump(payload, file_obj, ensure_ascii=False, indent=2)

            replaced = False
            last_error = None
            for attempt in range(1, SAVE_PROFILE_MAX_RETRIES + 1):
                try:
                    os.replace(temp_path, self.queue_path)
                    replaced = True
                    break
                except PermissionError as err:
                    last_error = err
                    if attempt < SAVE_PROFILE_MAX_RETRIES:
                        time.sleep(SAVE_PROFILE_RETRY_DELAY)

            if not replaced and last_error is not None:
                raise last_error
        except Exception as err:
            logger.error(f"Ошибка сохранения очереди {self.queue_path}: {err}")
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def add_urls(self, urls: list[str], chat_id: int = None) -> dict:
        """
        Дедуплицирует и добавляет новые ссылки shafa.ua в data/tg_queue.json.
        Ссылки со статусом failed при повторной отправке переводятся обратно в pending.
        Возвращает словарь с добавленными и пропущенными дубликатами.
        """
        normalized_input = deduplicate_shafa_urls(urls)
        items = self.load_items()

        existing_active_urls = set()
        existing_active_ids = set()
        failed_by_url = {}
        failed_by_id = {}

        for entry in items:
            entry_url = str(entry.get("url", "")).strip()
            if not entry_url:
                continue
            lower_entry_url = entry_url.lower()
            entry_id = entry.get("item_id")
            if not entry_id:
                entry_id = extract_shafa_item_id(entry_url)
            status = entry.get("status", "pending")

            if status in ACTIVE_OR_DONE_QUEUE_STATUSES:
                existing_active_urls.add(lower_entry_url)
                if entry_id:
                    existing_active_ids.add(str(entry_id))
            elif status == "failed":
                failed_by_url[lower_entry_url] = entry
                if entry_id:
                    failed_by_id[str(entry_id)] = entry

        added_urls = []
        duplicate_urls = []
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        changed = False

        for norm_url in normalized_input:
            lower_url = norm_url.lower()
            item_id = extract_shafa_item_id(norm_url)

            is_dup = False
            if lower_url in existing_active_urls:
                is_dup = True
            elif item_id is not None and item_id in existing_active_ids:
                is_dup = True

            if is_dup:
                duplicate_urls.append(norm_url)
                continue

            retry_entry = failed_by_url.get(lower_url)
            if retry_entry is None and item_id is not None:
                retry_entry = failed_by_id.get(item_id)

            if retry_entry is not None:
                retry_entry["url"] = norm_url
                retry_entry["item_id"] = item_id
                if chat_id is not None:
                    retry_entry["chat_id"] = chat_id
                retry_entry["status"] = "pending"
                retry_entry["added_at"] = now_str
                retry_entry["error"] = None
            else:
                items.append({
                    "url": norm_url,
                    "item_id": item_id,
                    "chat_id": chat_id,
                    "status": "pending",
                    "added_at": now_str,
                    "updated_at": now_str,
                    "my_item_url": None,
                    "error": None,
                })

            existing_active_urls.add(lower_url)
            if item_id is not None:
                existing_active_ids.add(item_id)
            added_urls.append(norm_url)
            changed = True

        if changed or not os.path.exists(self.queue_path):
            self.save_items(items)

        pending_total = 0
        for entry in items:
            if entry.get("status") == "pending":
                pending_total += 1

        return {
            "added": added_urls,
            "duplicates": duplicate_urls,
            "pending_total": pending_total,
        }

    def get_pending_items(self) -> list[dict]:
        """Возвращает все записи со статусом pending в порядке добавления."""
        items = self.load_items()
        pending = []
        for entry in items:
            if entry.get("status") == "pending":
                pending.append(entry)
        return pending

    def pending_count(self) -> int:
        """Возвращает количество ожидающих публикации ссылок."""
        return len(self.get_pending_items())

    def recover_interrupted(self) -> int:
        """Возвращает прерванные элементы (status='processing') обратно в 'pending' при старте бота."""
        items = self.load_items()
        recovered = 0
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for entry in items:
            if entry.get("status") == "processing":
                entry["status"] = "pending"
                entry["updated_at"] = now_str
                recovered += 1
        if recovered > 0:
            self.save_items(items)
        return recovered

    def update_status(
        self,
        url: str,
        status: str,
        my_item_url: str = None,
        error: str = None,
    ) -> bool:
        """Обновляет статус ссылки в очереди и сохраняет файл."""
        norm_target = normalize_shafa_url(url)
        if norm_target:
            target_lower = norm_target.lower()
        else:
            target_lower = str(url).strip().lower()

        items = self.load_items()
        updated = False
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        for entry in items:
            entry_url = str(entry.get("url", "")).strip().lower()
            if entry_url == target_lower:
                entry["status"] = status
                entry["updated_at"] = now_str
                if my_item_url is not None:
                    entry["my_item_url"] = my_item_url
                entry["error"] = error
                updated = True
                break

        if updated:
            self.save_items(items)
        return updated


class LinkDebounceCollector:
    """
    Склеивает пересланные или отправленные подряд сообщения со ссылками (debounce 6 сек).
    При каждом новом сообщении таймер сбрасывается; после паузы вызывается async-колбэк on_flush.
    """

    def __init__(self, on_flush, debounce_seconds: float = TG_DEBOUNCE_SECONDS):
        self.on_flush = on_flush
        self.debounce_seconds = float(debounce_seconds)
        self._buffers: dict[int, dict] = {}
        self._timers: dict[int, asyncio.Task] = {}

    def buffered_urls_count(self) -> int:
        """Возвращает суммарное число новых ссылок, ожидающих окончания окна склейки."""
        total = 0
        for buf in self._buffers.values():
            added_list = buf.get("added", [])
            total += len(added_list)
        return total

    def has_active_timers(self) -> bool:
        for task in self._timers.values():
            if not task.done():
                return True
        return False

    def record_message_links(
        self,
        chat_id: int,
        added_urls: list[str],
        duplicate_urls: list[str],
    ):
        """Добавляет результаты разбора одного сообщения в буфер чата и перезапускает таймер."""
        buf = self._buffers.get(chat_id)
        if buf is None:
            buf = {
                "added": [],
                "duplicates": [],
                "messages_count": 0,
            }
            self._buffers[chat_id] = buf

        for url in added_urls:
            buf["added"].append(url)
        for dup in duplicate_urls:
            buf["duplicates"].append(dup)
        buf["messages_count"] += 1

        existing_timer = self._timers.get(chat_id)
        if existing_timer is not None and not existing_timer.done():
            existing_timer.cancel()

        loop = asyncio.get_running_loop()
        self._timers[chat_id] = loop.create_task(self._wait_and_flush(chat_id))

    async def _wait_and_flush(self, chat_id: int):
        try:
            await asyncio.sleep(self.debounce_seconds)
        except asyncio.CancelledError:
            return

        self._timers.pop(chat_id, None)
        buf = self._buffers.pop(chat_id, None)
        if buf is None:
            return

        await self.on_flush(
            chat_id=chat_id,
            added_urls=buf["added"],
            duplicate_urls=buf["duplicates"],
            messages_count=buf["messages_count"],
        )

    async def cancel_all(self):
        """Отменяет активные таймеры при завершении работы бота."""
        tasks = list(self._timers.values())
        self._timers.clear()
        self._buffers.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
