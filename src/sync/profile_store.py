import json
import os
import re
import threading
import time
from datetime import datetime

import src.config as app_config
from src.config import (
    HASH_IMAGES_ON_PUBLISH,
    SAVE_PROFILE_MAX_RETRIES,
    SAVE_PROFILE_RETRY_DELAY,
    SYNC_PROFILES_DIR,
)
from src.sync.category_utils import (
    DEFAULT_CATEGORY_KEY,
    ensure_entry_category,
    format_category_label,
    parse_category_from_url,
)
from src.sync.matching import (
    clean_item_title,
    find_best_item_match,
    is_relisted_match,
    is_valid_item_title,
    normalize_slug,
    normalize_title,
)
from src.utils.image_hash_utils import get_gallery_phashes
from src.utils.logger import logger

DONOR_HASH_CACHE_KEY = "_donor_image_hashes"
_INITIAL_HASH_ON_PUBLISH_FLAG = HASH_IMAGES_ON_PUBLISH

MY_ITEMS_META_PATH = os.path.join(app_config.DATA_DIR, "my_items_meta.json")
_MY_ITEMS_META_LOCK = threading.Lock()


def _resolve_my_items_meta_path(meta_path: str = None) -> str:
    if meta_path is not None and str(meta_path).strip() != "":
        return str(meta_path).strip()
    return MY_ITEMS_META_PATH


def _read_my_items_meta_unlocked(target_path: str) -> dict:
    if not target_path or not os.path.isfile(target_path):
        return {}
    try:
        with open(target_path, "r", encoding="utf-8") as meta_file:
            raw_data = json.load(meta_file)
        if isinstance(raw_data, dict):
            return raw_data
    except Exception as err:
        logger.debug(f"load_my_items_meta: не удалось прочитать {target_path}: {err}")
    return {}


def _write_my_items_meta_unlocked(data: dict, target_path: str) -> None:
    parent_dir = os.path.dirname(target_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    tmp_path = target_path + ".tmp"
    last_err = None
    for attempt in range(SAVE_PROFILE_MAX_RETRIES):
        try:
            with open(tmp_path, "w", encoding="utf-8") as tmp_file:
                json.dump(data, tmp_file, ensure_ascii=False, indent=2)
            os.replace(tmp_path, target_path)
            return
        except Exception as err:
            last_err = err
            if attempt < SAVE_PROFILE_MAX_RETRIES - 1:
                time.sleep(SAVE_PROFILE_RETRY_DELAY)
    if last_err is not None:
        logger.warning(f"save_my_items_meta: ошибка записи {target_path}: {last_err}")


def load_my_items_meta(meta_path: str = None) -> dict:
    """Потокобезопасно загружает локальную БД дат публикации data/my_items_meta.json."""
    target_path = _resolve_my_items_meta_path(meta_path)
    with _MY_ITEMS_META_LOCK:
        return dict(_read_my_items_meta_unlocked(target_path))


def save_my_item_published_date(
    item_id,
    published_at: str = None,
    published_date: str = None,
    likes_count: int = None,
    meta_path: str = None,
) -> dict | None:
    """
    Потокобезопасно и атомарно сохраняет дату публикации товара в data/my_items_meta.json.
    Хранит по ключу str(item_id): published_at (ISO), published_date (DD.MM.YYYY) и опционально likes_count.
    """
    if item_id is None:
        return None
    item_key = str(item_id).strip()
    if not item_key:
        return None

    iso_val = ""
    if published_at is not None:
        iso_val = str(published_at).strip()

    dmy_val = ""
    if published_date is not None:
        dmy_val = str(published_date).strip()

    if not iso_val and not dmy_val:
        now_dt = datetime.now()
        iso_val = now_dt.isoformat(timespec="seconds")
        dmy_val = now_dt.strftime("%d.%m.%Y")
    elif iso_val and not dmy_val:
        iso_date_match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", iso_val)
        if iso_date_match:
            dmy_val = f"{iso_date_match.group(3)}.{iso_date_match.group(2)}.{iso_date_match.group(1)}"
    elif dmy_val and not iso_val:
        dmy_match = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})$", dmy_val)
        if dmy_match:
            iso_val = f"{dmy_match.group(3)}-{dmy_match.group(2)}-{dmy_match.group(1)}"

    target_path = _resolve_my_items_meta_path(meta_path)
    with _MY_ITEMS_META_LOCK:
        meta_data = _read_my_items_meta_unlocked(target_path)
        existing = meta_data.get(item_key)
        if isinstance(existing, dict):
            record = dict(existing)
        else:
            record = {}

        if iso_val:
            record["published_at"] = iso_val
        if dmy_val:
            record["published_date"] = dmy_val
        if likes_count is not None:
            try:
                parsed_likes = int(likes_count)
                if parsed_likes >= 0:
                    record["likes_count"] = parsed_likes
            except (ValueError, TypeError):
                pass

        meta_data[item_key] = record
        _write_my_items_meta_unlocked(meta_data, target_path)
        return dict(record)


def remove_my_item_meta(item_id, meta_path: str = None) -> bool:
    """Потокобезопасно удаляет запись товара из data/my_items_meta.json."""
    if item_id is None:
        return False
    item_key = str(item_id).strip()
    if not item_key:
        return False

    target_path = _resolve_my_items_meta_path(meta_path)
    with _MY_ITEMS_META_LOCK:
        meta_data = _read_my_items_meta_unlocked(target_path)
        if item_key not in meta_data:
            return False
        del meta_data[item_key]
        _write_my_items_meta_unlocked(meta_data, target_path)
        return True


class ProfileStore:
    def __init__(self, gallery_hash_fetcher=None):
        os.makedirs(SYNC_PROFILES_DIR, exist_ok=True)
        if gallery_hash_fetcher is not None:
            self.gallery_hash_fetcher = gallery_hash_fetcher
        else:
            self.gallery_hash_fetcher = get_gallery_phashes

    def _is_hash_images_on_publish_enabled(self) -> bool:
        if HASH_IMAGES_ON_PUBLISH != _INITIAL_HASH_ON_PUBLISH_FLAG:
            return bool(HASH_IMAGES_ON_PUBLISH)
        return bool(getattr(app_config, "HASH_IMAGES_ON_PUBLISH", False))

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

    def profile_exists(self, username_or_url: str) -> bool:
        """Проверяет, существует ли уже JSON-файл профиля донора в data/sync_profiles/."""
        if not username_or_url:
            return False
        username = self._clean_username(username_or_url)
        if not username:
            return False
        filepath = self.get_profile_path(username)
        return os.path.exists(filepath)

    def find_existing_profile_by_item_id(
        self,
        donor_item_id: str,
        exclude_profiles: tuple = ("tg_manual",),
    ) -> str | None:
        """
        Ищет среди уже существующих профилей data/sync_profiles/*.json профиль,
        в котором присутствует карточка с указанным donor_item_id.
        """
        if not donor_item_id:
            return None
        target_id = str(donor_item_id).strip()
        if not target_id:
            return None

        excluded = set()
        if exclude_profiles:
            for name in exclude_profiles:
                excluded.add(self._clean_username(str(name)))

        saved_profiles = self.get_saved_profiles()
        for prof_name in saved_profiles:
            if prof_name in excluded:
                continue
            prof_items = self.load_profile(prof_name)
            if target_id in prof_items:
                return prof_name

        return None

    def find_published_duplicate(
        self,
        donor_item_id: str,
        state_path: str = None,
    ) -> dict | None:
        """
        Проверяет, числится ли указанный donor_item_id уже как активный published
        (с непустым my_item_id) в любом data/sync_profiles/*.json или в data/state.json.
        Возвращает словарь с данными существующей публикации или None.
        """
        if donor_item_id is None:
            return None
        target_id = str(donor_item_id).strip()
        if not target_id:
            return None

        saved_profiles = self.get_saved_profiles()
        for prof_name in saved_profiles:
            prof_items = self.load_profile(prof_name)
            entry = prof_items.get(target_id)
            if not isinstance(entry, dict):
                continue
            if entry.get("status") != "published":
                continue
            donor_state = entry.get("donor_state")
            if donor_state is not None and str(donor_state).strip().lower() == "sold_or_deleted":
                continue
            raw_my_id = entry.get("my_item_id")
            if raw_my_id is None:
                continue
            my_id_str = str(raw_my_id).strip()
            if not my_id_str:
                continue
            raw_my_url = entry.get("my_item_url")
            if raw_my_url is not None and str(raw_my_url).strip() != "":
                my_url_str = str(raw_my_url).strip()
            else:
                my_url_str = f"https://shafa.ua/uk/p/{my_id_str}"
            return {
                "source": prof_name,
                "donor_item_id": target_id,
                "my_item_id": my_id_str,
                "my_item_url": my_url_str,
            }

        resolved_state_path = state_path
        if not resolved_state_path:
            resolved_state_path = os.path.join(app_config.DATA_DIR, "state.json")

        if resolved_state_path and os.path.isfile(resolved_state_path):
            try:
                with open(resolved_state_path, "r", encoding="utf-8") as state_file:
                    state_data = json.load(state_file)
            except Exception:
                state_data = None

            if isinstance(state_data, dict):
                state_containers = []
                for container_key in ("completed_urls", "items"):
                    container_val = state_data.get(container_key)
                    if isinstance(container_val, dict):
                        state_containers.append(container_val)

                for state_items in state_containers:
                    for item_url, item_info in state_items.items():
                        if not isinstance(item_info, dict):
                            continue
                        item_status = str(item_info.get("status", "") or "").strip().lower()
                        if item_status not in ("success", "published"):
                            continue

                        url_str = str(item_url or "").strip()
                        matched_id = ""
                        slug_match = re.search(r"/(\d+)-[a-zA-Z0-9_-]+", url_str)
                        if slug_match:
                            matched_id = slug_match.group(1)
                        else:
                            short_match = re.search(r"/p/(\d+)", url_str)
                            if short_match:
                                matched_id = short_match.group(1)

                        if matched_id != target_id:
                            continue

                        state_my_url = str(item_info.get("my_item_url", "") or "").strip()
                        state_my_id = str(item_info.get("my_item_id", "") or "").strip()
                        if not state_my_id and state_my_url:
                            my_slug_m = re.search(r"/(\d+)-[a-zA-Z0-9_-]+", state_my_url)
                            if my_slug_m:
                                state_my_id = my_slug_m.group(1)
                            else:
                                my_short_m = re.search(r"/p/(\d+)", state_my_url)
                                if my_short_m:
                                    state_my_id = my_short_m.group(1)

                        if not state_my_id:
                            continue

                        if not state_my_url:
                            state_my_url = f"https://shafa.ua/uk/p/{state_my_id}"

                        return {
                            "source": "state.json",
                            "donor_item_id": target_id,
                            "my_item_id": state_my_id,
                            "my_item_url": state_my_url,
                        }

        return None

    def upsert_published_item(
        self,
        username_or_url: str,
        donor_item_id: str,
        donor_url: str,
        my_item_url: str,
        my_item_id: str = None,
        title: str = "",
        price: str = "",
        donor_username: str = None,
        my_image_hashes: list[str] = None,
    ) -> str:
        """
        Создаёт или обновляет запись опубликованного товара в указанном JSON-профиле
        (например, существующем профиле донора или tg_manual.json).
        Возвращает нормализованное имя профиля, в который сохранена запись.
        """
        target_profile = self._clean_username(username_or_url)
        if not target_profile:
            target_profile = "tg_manual"

        if donor_item_id is not None and str(donor_item_id).strip() != "":
            key_id = str(donor_item_id).strip()
        else:
            fallback_slug = normalize_slug(donor_url)
            if fallback_slug:
                key_id = fallback_slug
            else:
                key_id = str(donor_url).strip()

        resolved_my_id = None
        if my_item_id is not None and str(my_item_id).strip() != "":
            resolved_my_id = str(my_item_id).strip()
        elif my_item_url:
            id_match = re.search(r"/(\d+)-[a-zA-Z0-9_-]+", str(my_item_url))
            if id_match:
                resolved_my_id = id_match.group(1)
            else:
                short_match = re.search(r"/p/(\d+)", str(my_item_url))
                if short_match:
                    resolved_my_id = short_match.group(1)

        cleaned_title = clean_item_title(title)
        if not cleaned_title:
            cleaned_title = self._fallback_title_from_url(donor_url)

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        profile_data = self.load_profile(target_profile)
        existing_entry = profile_data.get(key_id)

        if isinstance(existing_entry, dict):
            entry = existing_entry
            if donor_url:
                entry["url"] = donor_url
                cat_key, cat_label = parse_category_from_url(donor_url)
                entry["category_key"] = cat_key
                entry["category_label"] = cat_label
            else:
                ensure_entry_category(entry)
            if cleaned_title:
                entry["title"] = cleaned_title
            if price is not None and str(price).strip() != "":
                entry["price"] = str(price).strip()
            entry["status"] = "published"
            entry["donor_state"] = "active"
            entry["my_item_url"] = my_item_url
            entry["my_item_id"] = resolved_my_id
            entry["published_at"] = now_str
            entry["error"] = None
        else:
            if price is not None:
                price_str = str(price).strip()
            else:
                price_str = ""
            cat_key, cat_label = parse_category_from_url(donor_url)
            entry = {
                "item_id": key_id,
                "url": donor_url,
                "title": cleaned_title,
                "price": price_str,
                "category_key": cat_key,
                "category_label": cat_label,
                "status": "published",
                "donor_state": "active",
                "my_item_url": my_item_url,
                "my_item_id": resolved_my_id,
                "discovered_at": now_str,
                "published_at": now_str,
                "error": None,
            }
            profile_data[key_id] = entry

        if donor_username:
            clean_donor = self._clean_username(donor_username)
            if clean_donor and clean_donor != target_profile:
                entry["donor_username"] = clean_donor

        if my_image_hashes:
            entry["my_image_hashes"] = list(my_image_hashes)
        elif self._is_hash_images_on_publish_enabled():
            if my_item_url and not entry.get("my_image_hashes"):
                computed_hashes = self.gallery_hash_fetcher(my_item_url)
                if computed_hashes:
                    entry["my_image_hashes"] = list(computed_hashes)

        self.save_profile(target_profile, profile_data)
        return target_profile

    def save_manual_published_item(
        self,
        donor_url: str,
        my_item_url: str,
        donor_item_id: str = None,
        my_item_id: str = None,
        title: str = "",
        price: str = "",
        donor_username: str = None,
        fallback_profile: str = "tg_manual",
        my_image_hashes: list[str] = None,
    ) -> str:
        """
        Сохраняет опубликованный по прямой ссылке товар в базу профилей:
        - если известен донорский профиль и его файл уже существует в data/sync_profiles/,
          либо товар с таким donor_item_id уже числится в одном из существующих профилей — пишет туда;
        - иначе сохраняет связку в data/sync_profiles/tg_manual.json.
        Возвращает имя профиля, куда была записана связка.
        """
        resolved_donor_id = None
        if donor_item_id is not None and str(donor_item_id).strip() != "":
            resolved_donor_id = str(donor_item_id).strip()
        elif donor_url:
            slug_match = re.search(r"/(\d+)-[a-zA-Z0-9_-]+", str(donor_url))
            if slug_match:
                resolved_donor_id = slug_match.group(1)
            else:
                short_match = re.search(r"/p/(\d+)", str(donor_url))
                if short_match:
                    resolved_donor_id = short_match.group(1)

        clean_fallback = self._clean_username(fallback_profile)
        if not clean_fallback:
            clean_fallback = "tg_manual"

        target_profile = None
        if donor_username:
            cand_profile = self._clean_username(donor_username)
            if cand_profile and cand_profile != clean_fallback:
                if self.profile_exists(cand_profile):
                    target_profile = cand_profile

        if target_profile is None and resolved_donor_id:
            existing_prof = self.find_existing_profile_by_item_id(
                resolved_donor_id,
                exclude_profiles=(clean_fallback,),
            )
            if existing_prof:
                target_profile = existing_prof

        if target_profile is None:
            target_profile = clean_fallback

        return self.upsert_published_item(
            username_or_url=target_profile,
            donor_item_id=resolved_donor_id,
            donor_url=donor_url,
            my_item_url=my_item_url,
            my_item_id=my_item_id,
            title=title,
            price=price,
            donor_username=donor_username,
            my_image_hashes=my_image_hashes,
        )

    def get_saved_profiles(self) -> list[str]:
        """Возвращает список всех сохраненных профилей в базе."""
        if not os.path.exists(SYNC_PROFILES_DIR):
            return []
        profiles = []
        for fname in os.listdir(SYNC_PROFILES_DIR):
            if fname.endswith(".json"):
                profiles.append(fname[:-5])
        return sorted(profiles)

    def _load_raw_profile_json(self, username_or_url: str) -> dict:
        """Загружает сырой JSON-словарь профиля с диска (включая служебный кэш хешей)."""
        filepath = self.get_profile_path(username_or_url)
        if not os.path.exists(filepath):
            return {}
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                return loaded
            return {}
        except Exception as e:
            logger.error(f"Ошибка чтения базы профиля {filepath}: {e}")
            return {}

    def _split_raw_profile_data(self, raw_data: dict) -> tuple[dict[str, dict], dict[str, list[str]]]:
        """Отделяет записи товаров от служебного кэша хешей несканированных товаров донора."""
        items_map = {}
        donor_hash_cache = {}
        if not isinstance(raw_data, dict):
            return items_map, donor_hash_cache

        raw_cache = raw_data.get(DONOR_HASH_CACHE_KEY)
        if isinstance(raw_cache, dict):
            for cand_id, cand_hashes in raw_cache.items():
                if isinstance(cand_hashes, list) and len(cand_hashes) > 0:
                    donor_hash_cache[str(cand_id)] = list(cand_hashes)

        for key, value in raw_data.items():
            key_str = str(key)
            if key_str == DONOR_HASH_CACHE_KEY or key_str.startswith("_"):
                continue
            if isinstance(value, dict):
                items_map[key_str] = value

        return items_map, donor_hash_cache

    def load_profile(self, username_or_url: str) -> dict[str, dict]:
        """Загружает базу товаров для указанного профиля и автоматически заполняет категории (backfill)."""
        raw_data = self._load_raw_profile_json(username_or_url)
        items_map, donor_cache = self._split_raw_profile_data(raw_data)

        backfilled = False
        for entry in items_map.values():
            if ensure_entry_category(entry):
                backfilled = True

        if backfilled and len(items_map) > 0:
            filepath = self.get_profile_path(username_or_url)
            if os.path.exists(filepath):
                self.save_profile(username_or_url, items_map, donor_hash_cache=donor_cache)

        return items_map

    def _fallback_title_from_url(self, url: str) -> str:
        """Извлекает читаемый заголовок из слага URL, если исходный заголовок пуст или является плашкой."""
        if not url:
            return ""
        match = re.search(r"/\d+-([a-zA-Z0-9_-]+)", str(url))
        if match:
            return match.group(1).replace("-", " ").strip()
        return ""

    def save_profile(self, username_or_url: str, data: dict, donor_hash_cache: dict = None):
        """Атомарно сохраняет базу товаров на диск через os.replace с повторами при блокировке в Windows."""
        filepath = self.get_profile_path(username_or_url)
        temp_filepath = filepath + ".tmp"

        if donor_hash_cache is not None:
            merged_cache = dict(donor_hash_cache)
        else:
            existing_raw = self._load_raw_profile_json(username_or_url)
            _existing_items, merged_cache = self._split_raw_profile_data(existing_raw)

        clean_items = {}
        if isinstance(data, dict):
            for key, val in data.items():
                key_str = str(key)
                if key_str == DONOR_HASH_CACHE_KEY or key_str.startswith("_"):
                    continue
                if isinstance(val, dict):
                    clean_items[key_str] = val

        for cached_donor_id in list(merged_cache.keys()):
            if cached_donor_id in clean_items:
                cached_hashes = merged_cache.pop(cached_donor_id)
                if not clean_items[cached_donor_id].get("donor_image_hashes") and cached_hashes:
                    clean_items[cached_donor_id]["donor_image_hashes"] = list(cached_hashes)

        payload = dict(clean_items)
        if merged_cache:
            payload[DONOR_HASH_CACHE_KEY] = merged_cache

        try:
            with open(temp_filepath, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)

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

    def upsert_scanned_items(
        self,
        username_or_url: str,
        scanned_items: list[dict],
        is_full_scan: bool = True,
    ) -> tuple[int, int]:
        """
        Добавляет новые отсканированные товары в базу.
        При полном успешном сканировании (is_full_scan=True и непустом списке scanned_items)
        помечает пропавшие с витрины pending-записи как donor_state='sold_or_deleted' и status='skipped'.
        Возвращает (количество_новых_товаров, общее_количество).
        """
        username = self._clean_username(username_or_url)
        profile_data = self.load_profile(username)
        new_count = 0
        relinked_count = 0
        stale_pending_count = 0

        scanned_ids = set()
        for scanned in scanned_items:
            raw_id = scanned.get("item_id")
            if raw_id:
                scanned_ids.add(str(raw_id))

        disappeared_published = {}
        for old_id, entry in profile_data.items():
            if not isinstance(entry, dict):
                continue
            if entry.get("audit_ignored") is True:
                continue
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
                    relinked_url = item.get("url", relinked_entry.get("url", ""))
                    relinked_entry["url"] = relinked_url
                    relinked_cat_key, relinked_cat_label = parse_category_from_url(relinked_url)
                    relinked_entry["category_key"] = relinked_cat_key
                    relinked_entry["category_label"] = relinked_cat_label
                    candidate_title = clean_item_title(item.get("title", ""))
                    if candidate_title:
                        relinked_entry["title"] = candidate_title
                    new_price_val = item.get("price")
                    if new_price_val is not None and str(new_price_val).strip() != "":
                        relinked_entry["price"] = str(new_price_val).strip()
                    relinked_entry["donor_state"] = "active"
                    relinked_entry.pop("donor_image_hashes", None)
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

                    item_url = item.get("url", "")
                    cat_key, cat_label = parse_category_from_url(item_url)

                    profile_data[item_id] = {
                        "item_id": item_id,
                        "url": item_url,
                        "title": final_title,
                        "price": str(item.get("price", "")),
                        "category_key": cat_key,
                        "category_label": cat_label,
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
                    upd_cat_key, upd_cat_label = parse_category_from_url(new_url)
                    profile_data[item_id]["category_key"] = upd_cat_key
                    profile_data[item_id]["category_label"] = upd_cat_label
                else:
                    ensure_entry_category(profile_data[item_id])

                new_title = item.get("title", "")
                if is_valid_item_title(new_title):
                    cleaned_existing_title = clean_item_title(new_title)
                    if cleaned_existing_title:
                        profile_data[item_id]["title"] = cleaned_existing_title

                new_price = item.get("price")
                if new_price is not None and str(new_price).strip() != "":
                    profile_data[item_id]["price"] = str(new_price).strip()

                profile_data[item_id]["donor_state"] = "active"

        if is_full_scan and len(scanned_ids) > 0:
            for existing_id, existing_entry in profile_data.items():
                if not isinstance(existing_entry, dict):
                    continue
                if existing_entry.get("audit_ignored") is True:
                    continue
                if existing_entry.get("status") == "pending" and existing_id not in scanned_ids:
                    existing_entry["donor_state"] = "sold_or_deleted"
                    existing_entry["status"] = "skipped"
                    existing_entry["error"] = "Товар продан или удален у донора (отсутствует на витрине при сканировании)"
                    stale_pending_count += 1

        self.save_profile(username, profile_data)
        msg = f"Профиль '{username}': добавлено новых: {new_count}"
        if relinked_count > 0:
            msg += f", перепривязано перевыставленных: {relinked_count}"
        if stale_pending_count > 0:
            msg += f", списано пропавших pending: {stale_pending_count}"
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
        my_image_hashes: list[str] = None,
        donor_state: str = None,
        published_at: str = None,
    ):
        """Обновляет статус конкретного товара и опционально привязывает ссылку на опубликованный товар."""
        username = self._clean_username(username_or_url)
        item_id = str(item_id)
        profile_data = self.load_profile(username)

        if item_id in profile_data:
            profile_data[item_id]["status"] = status
            if donor_state is not None:
                profile_data[item_id]["donor_state"] = donor_state
            if status == "published":
                if published_at is not None and str(published_at).strip() != "":
                    profile_data[item_id]["published_at"] = str(published_at).strip()
                else:
                    profile_data[item_id]["published_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                profile_data[item_id]["error"] = None
                if my_item_url:
                    profile_data[item_id]["my_item_url"] = my_item_url
                if my_item_id:
                    profile_data[item_id]["my_item_id"] = my_item_id

                if my_image_hashes:
                    profile_data[item_id]["my_image_hashes"] = list(my_image_hashes)
                elif self._is_hash_images_on_publish_enabled():
                    target_my_url = profile_data[item_id].get("my_item_url")
                    if target_my_url and not profile_data[item_id].get("my_image_hashes"):
                        computed_hashes = self.gallery_hash_fetcher(target_my_url)
                        if computed_hashes:
                            profile_data[item_id]["my_image_hashes"] = list(computed_hashes)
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

    def update_item_mapping(
        self,
        username_or_url: str,
        item_id: str,
        my_item_url: str,
        my_item_id: str = None,
        my_image_hashes: list[str] = None,
        compute_hashes_if_enabled: bool = True,
    ):
        """Привязывает ссылку и ID товара в личном кабинете к товару донора."""
        username = self._clean_username(username_or_url)
        item_id = str(item_id)
        profile_data = self.load_profile(username)

        if item_id in profile_data:
            profile_data[item_id]["my_item_url"] = my_item_url
            if my_item_id:
                profile_data[item_id]["my_item_id"] = str(my_item_id)

            if my_image_hashes:
                profile_data[item_id]["my_image_hashes"] = list(my_image_hashes)
            elif compute_hashes_if_enabled and self._is_hash_images_on_publish_enabled():
                if my_item_url and not profile_data[item_id].get("my_image_hashes"):
                    computed_hashes = self.gallery_hash_fetcher(my_item_url)
                    if computed_hashes:
                        profile_data[item_id]["my_image_hashes"] = list(computed_hashes)

            self.save_profile(username, profile_data)

    def get_my_image_hashes(self, username_or_url: str, item_id: str) -> list[str] | None:
        """Возвращает сохранённые pHash нашего товара из JSON профиля (если они уже закэшированы)."""
        username = self._clean_username(username_or_url)
        profile_data = self.load_profile(username)
        entry = profile_data.get(str(item_id))
        if not isinstance(entry, dict):
            return None
        saved_hashes = entry.get("my_image_hashes")
        if isinstance(saved_hashes, list) and len(saved_hashes) > 0:
            return list(saved_hashes)
        return None

    def save_my_image_hashes(self, username_or_url: str, item_id: str, hashes: list[str]):
        """Сохраняет вычисленные pHash нашего товара в запись профиля JSON."""
        if not hashes:
            return
        username = self._clean_username(username_or_url)
        key_id = str(item_id)
        profile_data = self.load_profile(username)
        if key_id in profile_data:
            profile_data[key_id]["my_image_hashes"] = list(hashes)
            self.save_profile(username, profile_data)

    def get_donor_image_hashes(self, username_or_url: str, donor_item_id: str) -> list[str] | None:
        """Возвращает закэшированные pHash товара донора по его ID из JSON профиля."""
        username = self._clean_username(username_or_url)
        donor_id = str(donor_item_id)
        raw_data = self._load_raw_profile_json(username)
        items_map, donor_cache = self._split_raw_profile_data(raw_data)

        entry = items_map.get(donor_id)
        if isinstance(entry, dict):
            entry_hashes = entry.get("donor_image_hashes")
            if isinstance(entry_hashes, list) and len(entry_hashes) > 0:
                return list(entry_hashes)

        cached_hashes = donor_cache.get(donor_id)
        if isinstance(cached_hashes, list) and len(cached_hashes) > 0:
            return list(cached_hashes)

        return None

    def save_donor_image_hashes(self, username_or_url: str, donor_item_id: str, hashes: list[str]):
        """Сохраняет pHash галереи товара донора в JSON профиля (в запись товара или кэш по ID донора)."""
        if not hashes:
            return
        username = self._clean_username(username_or_url)
        donor_id = str(donor_item_id)
        raw_data = self._load_raw_profile_json(username)
        items_map, donor_cache = self._split_raw_profile_data(raw_data)

        if donor_id in items_map:
            items_map[donor_id]["donor_image_hashes"] = list(hashes)
            donor_cache.pop(donor_id, None)
        else:
            donor_cache[donor_id] = list(hashes)

        self.save_profile(username, items_map, donor_hash_cache=donor_cache)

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
        raw_data = self._load_raw_profile_json(username)
        profile_data, donor_cache = self._split_raw_profile_data(raw_data)

        if old_id in profile_data:
            existing_new_entry = profile_data.get(new_id)
            existing_new_hashes = None
            if isinstance(existing_new_entry, dict):
                existing_new_hashes = existing_new_entry.get("donor_image_hashes")

            entry = profile_data.pop(old_id)
            entry["item_id"] = new_id
            relinked_url = new_item_data.get("url", entry.get("url", ""))
            entry["url"] = relinked_url
            cat_key, cat_label = parse_category_from_url(relinked_url)
            entry["category_key"] = cat_key
            entry["category_label"] = cat_label

            new_title = clean_item_title(new_item_data.get("title", ""))
            if new_title:
                entry["title"] = new_title

            new_price = new_item_data.get("price")
            if new_price is not None and str(new_price).strip() != "":
                entry["price"] = str(new_price).strip()

            resolved_donor_hashes = new_item_data.get("donor_image_hashes")
            if not resolved_donor_hashes:
                resolved_donor_hashes = existing_new_hashes
            if not resolved_donor_hashes:
                resolved_donor_hashes = donor_cache.pop(new_id, None)
            else:
                donor_cache.pop(new_id, None)

            if isinstance(resolved_donor_hashes, list) and len(resolved_donor_hashes) > 0:
                entry["donor_image_hashes"] = list(resolved_donor_hashes)
            else:
                entry.pop("donor_image_hashes", None)

            entry["donor_state"] = "active"
            profile_data[new_id] = entry
            self.save_profile(username, profile_data, donor_hash_cache=donor_cache)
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

    def get_pending_categories_summary(self, username_or_url: str) -> list[dict]:
        """
        Возвращает сводку категорий с количеством pending-товаров (> 0),
        отсортированную по убыванию количества (при равенстве — по названию).
        """
        username = self._clean_username(username_or_url)
        profile_data = self.load_profile(username)

        counts = {}
        labels = {}
        for item in profile_data.values():
            if not isinstance(item, dict):
                continue
            if item.get("status") != "pending":
                continue
            cat_key = item.get("category_key")
            if not cat_key:
                cat_key = DEFAULT_CATEGORY_KEY
            cat_label = item.get("category_label")
            if not cat_label:
                cat_label = format_category_label(cat_key)

            if cat_key in counts:
                counts[cat_key] += 1
            else:
                counts[cat_key] = 1
                labels[cat_key] = cat_label

        summary = []
        for cat_key, cnt in counts.items():
            if cnt > 0:
                summary.append({
                    "category_key": cat_key,
                    "category_label": labels[cat_key],
                    "count": cnt,
                })

        summary.sort(key=lambda rec: (-rec["count"], rec["category_label"]))
        return summary

    def get_published_categories_summary(self, username_or_url: str) -> list[dict]:
        """
        Возвращает сводку категорий с количеством published-товаров (> 0),
        отсортированную по убыванию количества (при равенстве — по названию).
        """
        username = self._clean_username(username_or_url)
        profile_data = self.load_profile(username)

        counts = {}
        labels = {}
        for item in profile_data.values():
            if not isinstance(item, dict):
                continue
            if item.get("status") != "published":
                continue
            cat_key = item.get("category_key")
            if not cat_key:
                cat_key = DEFAULT_CATEGORY_KEY
            cat_label = item.get("category_label")
            if not cat_label:
                cat_label = format_category_label(cat_key)

            if cat_key in counts:
                counts[cat_key] += 1
            else:
                counts[cat_key] = 1
                labels[cat_key] = cat_label

        summary = []
        for cat_key, cnt in counts.items():
            if cnt > 0:
                summary.append({
                    "category_key": cat_key,
                    "category_label": labels[cat_key],
                    "count": cnt,
                })

        summary.sort(key=lambda rec: (-rec["count"], rec["category_label"]))
        return summary

    def _parse_published_at_sort_key(self, raw_published_at, item_id: str = "") -> tuple:
        """
        Возвращает ключ сортировки для поля published_at от самых старых к новым.
        Записи без published_at (или с нераспознанной датой) получают приоритет 0 и считаются самыми старыми.
        """
        id_str = str(item_id or "")
        if raw_published_at is None:
            return (0, datetime.min, id_str)

        raw_text = str(raw_published_at).strip()
        if not raw_text:
            return (0, datetime.min, id_str)

        # Убираем возможный суффикс вроде " (автосверка)"
        clean_text = raw_text
        if " (" in clean_text:
            clean_text = clean_text.split(" (", 1)[0].strip()

        iso_candidate = clean_text
        if iso_candidate.endswith("Z"):
            iso_candidate = iso_candidate[:-1] + "+00:00"

        parsed_dt = None
        try:
            parsed_dt = datetime.fromisoformat(iso_candidate)
        except ValueError:
            parsed_dt = None

        if parsed_dt is None:
            dt_match = re.match(
                r"^(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?)?)",
                clean_text,
            )
            if dt_match:
                try:
                    parsed_dt = datetime.fromisoformat(dt_match.group(1))
                except ValueError:
                    parsed_dt = None

        if parsed_dt is None:
            return (0, datetime.min, id_str)

        if parsed_dt.tzinfo is not None:
            parsed_dt = parsed_dt.replace(tzinfo=None)

        return (1, parsed_dt, id_str)

    def get_oldest_published_items(
        self,
        username_or_url: str,
        category_key: str = None,
        limit: int = None,
    ) -> list[dict]:
        """
        Возвращает published-товары профиля, отсортированные по published_at от самых старых к новым.
        Записи без published_at считаются самыми старыми.
        """
        username = self._clean_username(username_or_url)
        profile_data = self.load_profile(username)

        filter_by_cat = False
        target_key = None
        if category_key is not None:
            cleaned_key = str(category_key).strip().lower()
            if cleaned_key and cleaned_key != "__all__":
                filter_by_cat = True
                target_key = cleaned_key

        candidates = []
        for entry_key, item in profile_data.items():
            if not isinstance(item, dict):
                continue
            if item.get("status") != "published":
                continue
            if filter_by_cat:
                item_cat = str(item.get("category_key", "") or "").strip().lower()
                if item_cat != target_key:
                    continue

            resolved_id = item.get("item_id")
            if resolved_id is None or str(resolved_id).strip() == "":
                resolved_id = entry_key

            sort_key = self._parse_published_at_sort_key(
                item.get("published_at"),
                item_id=str(resolved_id),
            )
            candidates.append((sort_key, item))

        candidates.sort(key=lambda pair: pair[0])

        items = []
        for _sort_key, item in candidates:
            items.append(item)

        if limit and limit > 0:
            return items[:limit]
        return items

    def update_my_item_across_profiles(
        self,
        old_my_item_id: str,
        new_my_item_id: str,
        new_my_item_url: str,
        published_at: str = None,
        my_image_hashes: list[str] = None,
    ) -> list[str]:
        """
        Ищет старый my_item_id во всех файлах data/sync_profiles/*.json и обновляет
        my_item_id, my_item_url и published_at (ISO), чтобы «Аудит проданных» продолжал отслеживать товар.
        Возвращает список имён обновлённых профилей.
        """
        if old_my_item_id is None:
            return []
        target_old_id = str(old_my_item_id).strip()
        if not target_old_id:
            return []

        if published_at is not None and str(published_at).strip() != "":
            resolved_pub_at = str(published_at).strip()
        else:
            resolved_pub_at = datetime.now().isoformat(timespec="seconds")

        resolved_new_id = None
        if new_my_item_id is not None and str(new_my_item_id).strip() != "":
            resolved_new_id = str(new_my_item_id).strip()

        updated_profiles = []
        saved_profiles = self.get_saved_profiles()
        for prof_name in saved_profiles:
            profile_data = self.load_profile(prof_name)
            changed = False
            for entry in profile_data.values():
                if not isinstance(entry, dict):
                    continue
                entry_my_id = entry.get("my_item_id")
                if entry_my_id is None:
                    continue
                if str(entry_my_id).strip() != target_old_id:
                    continue

                if resolved_new_id is not None:
                    entry["my_item_id"] = resolved_new_id
                if new_my_item_url:
                    entry["my_item_url"] = new_my_item_url
                entry["published_at"] = resolved_pub_at
                entry["status"] = "published"
                entry["error"] = None
                if my_image_hashes:
                    entry["my_image_hashes"] = list(my_image_hashes)
                changed = True

            if changed:
                self.save_profile(prof_name, profile_data)
                updated_profiles.append(prof_name)
                logger.info(
                    f"🔄 Обновлена связка в профиле '{prof_name}.json': "
                    f"мой #{target_old_id} ➔ #{resolved_new_id} ({new_my_item_url})"
                )

        return updated_profiles

    def get_published_at_map_by_my_item_id(self) -> dict[str, str]:
        """
        Собирает словарь {my_item_id: published_at} по всем локальным профилям data/sync_profiles/*.json.
        Используется как резервный источник даты публикации для списка моих объявлений.
        """
        result = {}
        saved_profiles = self.get_saved_profiles()
        for prof_name in saved_profiles:
            raw_data = self._load_raw_profile_json(prof_name)
            items_map, _donor_cache = self._split_raw_profile_data(raw_data)
            for entry in items_map.values():
                if not isinstance(entry, dict):
                    continue
                raw_my_id = entry.get("my_item_id")
                if raw_my_id is None:
                    continue
                my_id_str = str(raw_my_id).strip()
                if not my_id_str:
                    continue
                raw_pub = entry.get("published_at")
                if raw_pub is None:
                    continue
                pub_str = str(raw_pub).strip()
                if not pub_str:
                    continue
                if my_id_str not in result:
                    result[my_id_str] = pub_str
        return result

    def get_pending_items_by_category(
        self,
        username_or_url: str,
        category_key: str = None,
        limit: int = None,
    ) -> list[dict]:
        """Возвращает список pending-товаров профиля для указанной category_key (или всех категорий)."""
        username = self._clean_username(username_or_url)
        profile_data = self.load_profile(username)

        filter_by_cat = False
        target_key = None
        if category_key is not None:
            cleaned_key = str(category_key).strip().lower()
            if cleaned_key and cleaned_key != "__all__":
                filter_by_cat = True
                target_key = cleaned_key

        items = []
        for item in profile_data.values():
            if not isinstance(item, dict):
                continue
            if item.get("status") != "pending":
                continue
            if filter_by_cat:
                item_cat = str(item.get("category_key", "") or "").strip().lower()
                if item_cat != target_key:
                    continue
            items.append(item)

        if limit and limit > 0:
            return items[:limit]
        return items

    def get_pending_items_by_ids(
        self,
        username_or_url: str,
        item_ids: list[str],
    ) -> list[dict]:
        """Возвращает pending-товары профиля строго по переданному списку item_id (в порядке списка)."""
        if not item_ids:
            return []

        username = self._clean_username(username_or_url)
        profile_data = self.load_profile(username)

        seen_ids = set()
        result = []
        for raw_id in item_ids:
            if raw_id is None:
                continue
            str_id = str(raw_id).strip()
            if not str_id or str_id in seen_ids:
                continue
            seen_ids.add(str_id)
            entry = profile_data.get(str_id)
            if isinstance(entry, dict) and entry.get("status") == "pending":
                result.append(entry)

        return result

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
        for _existing_id, existing_item in profile_data.items():
            if not isinstance(existing_item, dict):
                continue
            raw_existing_my_id = existing_item.get("my_item_id")
            if raw_existing_my_id is not None:
                existing_my_id = str(raw_existing_my_id).strip()
                if existing_my_id:
                    claimed_target_ids.add(existing_my_id)

        matched_count = 0
        hashes_updated = False
        hash_on_publish = self._is_hash_images_on_publish_enabled()

        for _item_id, item in profile_data.items():
            if not isinstance(item, dict):
                continue
            if item.get("audit_ignored") is True:
                continue
            raw_item_my_id = item.get("my_item_id")
            if item.get("status") == "published" and raw_item_my_id is not None:
                if str(raw_item_my_id).strip():
                    continue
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

                if hash_on_publish and item.get("my_item_url") and not item.get("my_image_hashes"):
                    computed_hashes = self.gallery_hash_fetcher(item["my_item_url"])
                    if computed_hashes:
                        item["my_image_hashes"] = list(computed_hashes)
                        hashes_updated = True

                if is_new_match:
                    matched_count += 1

        if matched_count > 0 or hashes_updated:
            self.save_profile(username, profile_data)
        if matched_count > 0:
            logger.info(f"Автосверка для '{username}': сопоставлено и привязано товаров: {matched_count} шт.")

        return matched_count
