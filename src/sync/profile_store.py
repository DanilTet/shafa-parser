import json
import os
import re
import time
from datetime import datetime

from src.config import SAVE_PROFILE_MAX_RETRIES, SAVE_PROFILE_RETRY_DELAY, SYNC_PROFILES_DIR
from src.sync.matching import (
    clean_item_title,
    find_best_item_match,
    is_relisted_match,
    is_valid_item_title,
    normalize_slug,
    normalize_title,
)
from src.utils.logger import logger


class ProfileStore:
    def __init__(self):
        os.makedirs(SYNC_PROFILES_DIR, exist_ok=True)

    def _clean_username(self, username_or_url: str) -> str:
        """Извлекает и нормализует имя пользователя из URL или строки."""
        raw = username_or_url.strip()
        match = re.search(r"/member/([^/?#]+)", raw)
        if match:
            return match.group(1).lower()
        clean = re.sub(r"[^a-zA-Z0-9_\-\.]", "", raw).lower()
        return clean

    def get_profile_path(self, username_or_url: str) -> str:
        username = self._clean_username(username_or_url)
        return os.path.join(SYNC_PROFILES_DIR, f"{username}.json")

    def get_saved_profiles(self) -> list[str]:
        """Возвращает список всех сохраненных профилей в базе."""
        if not os.path.exists(SYNC_PROFILES_DIR):
            return []
        profiles = []
        for fname in os.listdir(SYNC_PROFILES_DIR):
            if fname.endswith(".json"):
                profiles.append(fname[:-5])
        return sorted(profiles)

    def load_profile(self, username_or_url: str) -> dict[str, dict]:
        """Загружает базу товаров для указанного профиля."""
        filepath = self.get_profile_path(username_or_url)
        if not os.path.exists(filepath):
            return {}
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Ошибка чтения базы профиля {filepath}: {e}")
            return {}

    def _fallback_title_from_url(self, url: str) -> str:
        """Извлекает читаемый заголовок из слага URL, если исходный заголовок пуст или является плашкой."""
        if not url:
            return ""
        match = re.search(r"/\d+-([a-zA-Z0-9_-]+)", str(url))
        if match:
            return match.group(1).replace("-", " ").strip()
        return ""

    def save_profile(self, username_or_url: str, data: dict):
        """Атомарно сохраняет базу товаров на диск через os.replace с повторами при блокировке в Windows."""
        filepath = self.get_profile_path(username_or_url)
        temp_filepath = filepath + ".tmp"
        try:
            with open(temp_filepath, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)

            replaced = False
            last_error = None
            for attempt in range(1, SAVE_PROFILE_MAX_RETRIES + 1):
                try:
                    os.replace(temp_filepath, filepath)
                    replaced = True
                    break
                except PermissionError as err:
                    last_error = err
                    if attempt < SAVE_PROFILE_MAX_RETRIES:
                        logger.warning(
                            f"Файл базы профиля {filepath} временно заблокирован "
                            f"(попытка {attempt}/{SAVE_PROFILE_MAX_RETRIES}), повтор..."
                        )
                        time.sleep(SAVE_PROFILE_RETRY_DELAY)

            if not replaced and last_error is not None:
                raise last_error
        except Exception as e:
            logger.error(f"Ошибка сохранения базы профиля {filepath}: {e}")
            if os.path.exists(temp_filepath):
                try:
                    os.remove(temp_filepath)
                except OSError:
                    pass

    def upsert_scanned_items(self, username_or_url: str, scanned_items: list[dict]) -> tuple[int, int]:
        """
        Добавляет новые отсканированные товары в базу.
        Возвращает (количество_новых_товаров, общее_количество).
        """
        username = self._clean_username(username_or_url)
        profile_data = self.load_profile(username)
        new_count = 0
        relinked_count = 0

        scanned_ids = set()
        for scanned in scanned_items:
            raw_id = scanned.get("item_id")
            if raw_id:
                scanned_ids.add(str(raw_id))

        disappeared_published = {}
        for old_id, entry in profile_data.items():
            if entry.get("status") == "published" and old_id not in scanned_ids:
                disappeared_published[old_id] = entry

        for item in scanned_items:
            raw_item_id = item.get("item_id")
            if not raw_item_id:
                continue
            item_id = str(raw_item_id)

            if item_id not in profile_data:
                matched_old_id = None
                best_score = 0.0
                for old_id, old_entry in list(disappeared_published.items()):
                    is_match, score, _reason = is_relisted_match(old_entry, item)
                    if is_match and score > best_score:
                        best_score = score
                        matched_old_id = old_id

                if matched_old_id:
                    relinked_entry = profile_data.pop(matched_old_id)
                    relinked_entry["item_id"] = item_id
                    relinked_entry["url"] = item.get("url", relinked_entry.get("url", ""))
                    candidate_title = clean_item_title(item.get("title", ""))
                    if candidate_title:
                        relinked_entry["title"] = candidate_title
                    new_price_val = item.get("price")
                    if new_price_val is not None and str(new_price_val).strip() != "":
                        relinked_entry["price"] = str(new_price_val).strip()
                    relinked_entry["donor_state"] = "active"
                    profile_data[item_id] = relinked_entry
                    del disappeared_published[matched_old_id]
                    relinked_count += 1
                    logger.info(
                        f"🔄 При сканировании обнаружено перевыставление: донор обновил #{matched_old_id} ➔ #{item_id}. "
                        f"Связка сохранена без дублирования ({item.get('url')})"
                    )
                else:
                    raw_title = item.get("title", "")
                    cleaned_title = clean_item_title(raw_title)
                    if cleaned_title:
                        final_title = cleaned_title
                    else:
                        final_title = self._fallback_title_from_url(item.get("url", ""))

                    profile_data[item_id] = {
                        "item_id": item_id,
                        "url": item.get("url", ""),
                        "title": final_title,
                        "price": str(item.get("price", "")),
                        "status": "pending",
                        "donor_state": "active",
                        "my_item_url": None,
                        "my_item_id": None,
                        "discovered_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "published_at": None,
                        "error": None,
                    }
                    new_count += 1
            else:
                new_url = item.get("url")
                if new_url:
                    profile_data[item_id]["url"] = new_url

                new_title = item.get("title", "")
                if is_valid_item_title(new_title):
                    cleaned_existing_title = clean_item_title(new_title)
                    if cleaned_existing_title:
                        profile_data[item_id]["title"] = cleaned_existing_title

                new_price = item.get("price")
                if new_price is not None and str(new_price).strip() != "":
                    profile_data[item_id]["price"] = str(new_price).strip()

                profile_data[item_id]["donor_state"] = "active"

        self.save_profile(username, profile_data)
        msg = f"Профиль '{username}': добавлено новых: {new_count}"
        if relinked_count > 0:
            msg += f", перепривязано перевыставленных: {relinked_count}"
        msg += f", всего в базе: {len(profile_data)}"
        logger.info(msg)
        return new_count, len(profile_data)

    def mark_item_status(
        self,
        username_or_url: str,
        item_id: str,
        status: str,
        error: str = None,
        my_item_url: str = None,
        my_item_id: str = None,
    ):
        """Обновляет статус конкретного товара и опционально привязывает ссылку на опубликованный товар."""
        username = self._clean_username(username_or_url)
        item_id = str(item_id)
        profile_data = self.load_profile(username)

        if item_id in profile_data:
            profile_data[item_id]["status"] = status
            if status == "published":
                profile_data[item_id]["published_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                profile_data[item_id]["error"] = None
                if my_item_url:
                    profile_data[item_id]["my_item_url"] = my_item_url
                if my_item_id:
                    profile_data[item_id]["my_item_id"] = my_item_id
            elif status == "failed":
                if error:
                    profile_data[item_id]["error"] = str(error)
                else:
                    profile_data[item_id]["error"] = "Неизвестная ошибка"
            elif status == "skipped":
                if error:
                    profile_data[item_id]["error"] = str(error)
                else:
                    profile_data[item_id]["error"] = "Пропущено"

            self.save_profile(username, profile_data)

    def update_item_mapping(self, username_or_url: str, item_id: str, my_item_url: str, my_item_id: str = None):
        """Привязывает ссылку и ID товара в личном кабинете к товару донора."""
        username = self._clean_username(username_or_url)
        item_id = str(item_id)
        profile_data = self.load_profile(username)

        if item_id in profile_data:
            profile_data[item_id]["my_item_url"] = my_item_url
            if my_item_id:
                profile_data[item_id]["my_item_id"] = str(my_item_id)
            self.save_profile(username, profile_data)

    def mark_donor_sold(self, username_or_url: str, item_id: str):
        """Помечает товар донора как проданный или удаленный."""
        username = self._clean_username(username_or_url)
        item_id = str(item_id)
        profile_data = self.load_profile(username)

        if item_id in profile_data:
            profile_data[item_id]["donor_state"] = "sold_or_deleted"
            self.save_profile(username, profile_data)

    def mark_donor_active(self, username_or_url: str, item_id: str):
        """Помечает товар донора как активный."""
        username = self._clean_username(username_or_url)
        item_id = str(item_id)
        profile_data = self.load_profile(username)

        if item_id in profile_data:
            profile_data[item_id]["donor_state"] = "active"
            self.save_profile(username, profile_data)

    def relink_donor_item(self, username_or_url: str, old_id: str, new_item_data: dict):
        """Перепривязывает товар к новому ID и ссылке донора (при перевыставлении продавцом)."""
        username = self._clean_username(username_or_url)
        old_id = str(old_id)
        new_id = str(new_item_data.get("item_id"))
        profile_data = self.load_profile(username)

        if old_id in profile_data:
            entry = profile_data.pop(old_id)
            entry["item_id"] = new_id
            entry["url"] = new_item_data.get("url", entry.get("url", ""))

            new_title = clean_item_title(new_item_data.get("title", ""))
            if new_title:
                entry["title"] = new_title

            new_price = new_item_data.get("price")
            if new_price is not None and str(new_price).strip() != "":
                entry["price"] = str(new_price).strip()

            entry["donor_state"] = "active"
            profile_data[new_id] = entry
            self.save_profile(username, profile_data)
            logger.info(
                f"🔄 Товар профиля '{username}' перепривязан со старого ID #{old_id} "
                f"на новый актуальный ID #{new_id} ({entry['url']})"
            )

    def get_items_by_status(self, username_or_url: str, status: str = "pending", limit: int = None) -> list[dict]:
        """Возвращает список товаров с указанным статусом."""
        username = self._clean_username(username_or_url)
        profile_data = self.load_profile(username)
        items = []
        for item in profile_data.values():
            if item.get("status") == status:
                items.append(item)

        if limit and limit > 0:
            return items[:limit]
        return items

    def get_stats(self, username_or_url: str) -> dict:
        """Возвращает статистику по статусам товаров в профиле."""
        username = self._clean_username(username_or_url)
        profile_data = self.load_profile(username)

        stats = {
            "total": len(profile_data),
            "pending": 0,
            "published": 0,
            "skipped": 0,
            "failed": 0,
            "donor_sold": 0,
        }
        for item in profile_data.values():
            s = item.get("status", "pending")
            if s in stats:
                stats[s] += 1
            else:
                stats["pending"] += 1

            if item.get("donor_state") == "sold_or_deleted":
                stats["donor_sold"] += 1
        return stats

    def _normalize_title(self, title: str) -> str:
        """Нормализует заголовок для сравнения."""
        return normalize_title(title)

    def _normalize_slug(self, url_or_slug: str) -> str:
        """Извлекает и нормализует слаг из URL товара."""
        return normalize_slug(url_or_slug)

    def reconcile_listings(self, username_or_url: str, target_listings: list[dict]) -> int:
        """
        Сверяет товары источника с уже опубликованными на целевом аккаунте по единым правилам matching.py:
        с обязательной проверкой типа одежды (GARMENT_TYPES), размеров, близости цены,
        фильтрацией служебных слов ('РЕЗЕРВ' и др.) и защитой 1-к-1.
        """
        username = self._clean_username(username_or_url)
        profile_data = self.load_profile(username)
        if not profile_data or not target_listings:
            return 0

        claimed_target_ids = set()
        matched_count = 0

        for _item_id, item in profile_data.items():
            matched_target_item, _score, _reason = find_best_item_match(
                item,
                target_listings,
                claimed_ids=claimed_target_ids,
                mode="reconcile",
                allow_cached_my_id=False,
            )

            if matched_target_item:
                target_id = str(matched_target_item.get("item_id", "") or "")
                if target_id:
                    claimed_target_ids.add(target_id)

                is_new_match = False
                if item.get("status") != "published":
                    is_new_match = True
                elif not item.get("my_item_url"):
                    is_new_match = True

                item["status"] = "published"
                if not item.get("published_at"):
                    item["published_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S") + " (автосверка)"
                item["my_item_url"] = matched_target_item.get("url")
                item["my_item_id"] = target_id
                item["error"] = None
                if is_new_match:
                    matched_count += 1

        if matched_count > 0:
            self.save_profile(username, profile_data)
            logger.info(f"Автосверка для '{username}': сопоставлено и привязано товаров: {matched_count} шт.")

        return matched_count
