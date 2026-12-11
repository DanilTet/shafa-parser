from src.config import (
    AUDIT_MIN_DONOR_CATALOG_RATIO,
    AUDIT_MIN_TRACKED_FOR_RATIO_GUARD,
    PHASH_MEDIUM_DISTANCE_THRESHOLD,
    PHASH_STRONG_DISTANCE_THRESHOLD,
)
from src.scraper.profile_scanner import ProfileScanner
from src.sync.matching import (
    detect_item_garment_type,
    find_best_item_match,
    is_phash_candidate_compatible,
)
from src.sync.profile_store import ProfileStore
from src.utils.image_hash_utils import (
    GalleryMatchResult,
    are_galleries_matching,
    get_gallery_phashes,
    get_shared_http_session,
)
from src.utils.logger import logger

PHASH_CACHE_FLUSH_BATCH_SIZE = 15
PHASH_PROGRESS_PULSE_STEP = 5


def _has_non_empty_my_item_id(entry: dict) -> bool:
    """Проверяет, что у записи профиля заполнен реальный непустой my_item_id."""
    if not isinstance(entry, dict):
        return False
    raw_my_id = entry.get("my_item_id")
    if raw_my_id is None:
        return False
    if str(raw_my_id).strip() == "":
        return False
    return True


def _is_audit_ignored(entry: dict) -> bool:
    """Проверяет, исключена ли запись профиля из аудита флагом audit_ignored."""
    if not isinstance(entry, dict):
        return False
    if entry.get("audit_ignored") is True:
        return True
    return False


class SoldChecker:
    def __init__(
        self,
        profile_store: ProfileStore = None,
        profile_scanner: ProfileScanner = None,
        gallery_hash_fetcher=None,
    ):
        if profile_store is not None:
            self.profile_store = profile_store
        else:
            self.profile_store = ProfileStore()

        if profile_scanner is not None:
            self.profile_scanner = profile_scanner
        else:
            self.profile_scanner = ProfileScanner()

        self.gallery_hash_fetcher = gallery_hash_fetcher

    def _fetch_gallery_hashes(self, target_url: str, session=None) -> list[str]:
        """Загружает и вычисляет pHash галереи через кастомный провайдер или штатный get_gallery_phashes."""
        if not target_url:
            return []
        if self.gallery_hash_fetcher is not None:
            result = self.gallery_hash_fetcher(target_url)
            if isinstance(result, list):
                return result
            return []
        return get_gallery_phashes(target_url, session=session)

    def _hydrate_cached_donor_hashes(self, username: str, live_donor_items: list[dict]) -> bool:
        """Однократно подгружает уже закэшированные в JSON хеши донора в карточки live_donor_items."""
        if not live_donor_items:
            return False

        if not (
            hasattr(self.profile_store, "_load_raw_profile_json")
            and hasattr(self.profile_store, "_split_raw_profile_data")
        ):
            return False

        raw_data = self.profile_store._load_raw_profile_json(username)
        items_map, donor_cache = self.profile_store._split_raw_profile_data(raw_data)

        for live_item in live_donor_items:
            if not isinstance(live_item, dict):
                continue
            existing_inline = live_item.get("donor_image_hashes")
            if isinstance(existing_inline, list) and len(existing_inline) > 0:
                continue

            cand_id = str(live_item.get("item_id", "") or "")
            if not cand_id:
                continue

            resolved_hashes = None
            stored_entry = items_map.get(cand_id)
            if isinstance(stored_entry, dict):
                entry_hashes = stored_entry.get("donor_image_hashes")
                if isinstance(entry_hashes, list) and len(entry_hashes) > 0:
                    resolved_hashes = list(entry_hashes)

            if not resolved_hashes:
                cached_hashes = donor_cache.get(cand_id)
                if isinstance(cached_hashes, list) and len(cached_hashes) > 0:
                    resolved_hashes = list(cached_hashes)

            if resolved_hashes:
                live_item["donor_image_hashes"] = resolved_hashes

        return True

    def _flush_pending_donor_hashes(self, username: str, pending_donor_hashes: dict) -> int:
        """Сохраняет накопленный батч новых pHash карточек донора в JSON профиля одним обращением к диску."""
        if not pending_donor_hashes:
            return 0

        flushed_count = len(pending_donor_hashes)
        if (
            hasattr(self.profile_store, "_load_raw_profile_json")
            and hasattr(self.profile_store, "_split_raw_profile_data")
            and hasattr(self.profile_store, "save_profile")
        ):
            raw_data = self.profile_store._load_raw_profile_json(username)
            items_map, donor_cache = self.profile_store._split_raw_profile_data(raw_data)
            for donor_id, hashes in pending_donor_hashes.items():
                if not hashes:
                    continue
                key_id = str(donor_id)
                if key_id in items_map:
                    items_map[key_id]["donor_image_hashes"] = list(hashes)
                    if key_id in donor_cache:
                        donor_cache.pop(key_id, None)
                else:
                    donor_cache[key_id] = list(hashes)
            self.profile_store.save_profile(username, items_map, donor_hash_cache=donor_cache)
        else:
            for donor_id, hashes in pending_donor_hashes.items():
                if hashes:
                    self.profile_store.save_donor_image_hashes(username, str(donor_id), list(hashes))

        pending_donor_hashes.clear()
        logger.info(f"💾 Закешовано фото донора: +{flushed_count} карток")
        return flushed_count

    def select_phash_candidates(
        self,
        username: str,
        tracked_item: dict,
        live_donor_items: list[dict],
        claimed_ids: set = None,
        only_claimed: bool = False,
        prehydrated: bool = False,
    ) -> list[dict]:
        """
        Отбирает кандидатов среди активных товаров донора
        того же типа вещи (если определён) и совместимого размера (если определён).
        По умолчанию (only_claimed=False) возвращает только свободные (не занятые) карточки;
        при only_claimed=True возвращает только уже занятые активные карточки для проверки дублей.
        В начало списка помещает кандидатов, у которых уже есть закэшированные хеши в JSON,
        затем кандидатов с точно совпавшим типом одежды.
        """
        if not tracked_item or not live_donor_items:
            return []

        used_ids = set()
        if claimed_ids is not None:
            used_ids = claimed_ids

        tracked_id = str(tracked_item.get("item_id", "") or "")
        source_type = detect_item_garment_type(tracked_item)
        cached_candidates = []
        exact_type_candidates = []
        fallback_candidates = []

        for candidate in live_donor_items:
            cand_id = str(candidate.get("item_id", "") or "")
            if not cand_id:
                continue
            if tracked_id and cand_id == tracked_id:
                continue
            if only_claimed:
                if cand_id not in used_ids:
                    continue
            else:
                if cand_id in used_ids:
                    continue
            if not is_phash_candidate_compatible(tracked_item, candidate):
                continue

            has_cached_hashes = False
            inline_hashes = candidate.get("donor_image_hashes")
            if isinstance(inline_hashes, list) and len(inline_hashes) > 0:
                has_cached_hashes = True
            elif not prehydrated:
                stored_hashes = self.profile_store.get_donor_image_hashes(username, cand_id)
                if stored_hashes:
                    candidate["donor_image_hashes"] = list(stored_hashes)
                    has_cached_hashes = True

            if has_cached_hashes:
                cached_candidates.append(candidate)
            else:
                cand_type = detect_item_garment_type(candidate)
                if source_type is not None and cand_type == source_type:
                    exact_type_candidates.append(candidate)
                else:
                    fallback_candidates.append(candidate)

        ordered = []
        for item in cached_candidates:
            ordered.append(item)
        for item in exact_type_candidates:
            ordered.append(item)
        for item in fallback_candidates:
            ordered.append(item)

        return ordered

    def _resolve_donor_candidate_hashes(
        self,
        username: str,
        candidate: dict,
        session=None,
        transient_failed_ids: set = None,
        pending_donor_hashes: dict = None,
        prehydrated: bool = False,
    ) -> list[str]:
        """Возвращает pHash галереи кандидата донора из кэша или скачивает и накапливает их в батче."""
        cand_id = str(candidate.get("item_id", "") or "")
        if not cand_id:
            return []

        cand_hashes = candidate.get("donor_image_hashes")
        if not isinstance(cand_hashes, list) or len(cand_hashes) == 0:
            if not prehydrated:
                stored_hashes = self.profile_store.get_donor_image_hashes(username, cand_id)
                if stored_hashes:
                    cand_hashes = list(stored_hashes)
                    candidate["donor_image_hashes"] = cand_hashes

        if not cand_hashes:
            if transient_failed_ids is not None and cand_id in transient_failed_ids:
                return []

            cand_url = candidate.get("url", "")
            if not cand_url:
                return []

            fetched_cand_hashes = self._fetch_gallery_hashes(cand_url, session=session)
            if fetched_cand_hashes:
                cand_hashes = list(fetched_cand_hashes)
                candidate["donor_image_hashes"] = cand_hashes
                if pending_donor_hashes is not None:
                    pending_donor_hashes[cand_id] = cand_hashes
                    if len(pending_donor_hashes) >= PHASH_CACHE_FLUSH_BATCH_SIZE:
                        self._flush_pending_donor_hashes(username, pending_donor_hashes)
                else:
                    self.profile_store.save_donor_image_hashes(username, cand_id, cand_hashes)
            else:
                if transient_failed_ids is not None:
                    transient_failed_ids.add(cand_id)
                return []

        return list(cand_hashes)

    def find_relisted_donor_item_by_phash(
        self,
        username: str,
        tracked_item: dict,
        live_donor_items: list[dict],
        claimed_ids: set = None,
        session=None,
        transient_failed_ids: set = None,
        pending_donor_hashes: dict = None,
        prehydrated: bool = False,
    ) -> tuple[dict | None, GalleryMatchResult | None]:
        """
        Ленивый fallback-поиск перевыставления по pHash галереи фотографий.
        1. Сначала ищет среди свободных совместимых кандидатов донора:
           strong_phash_match (минимум 2 пары с dist <= PHASH_STRONG_DISTANCE_THRESHOLD
           или 1 пара с dist <= 4, если в одной из галерей 1 фото) либо
           double_medium_phash_match (3x <= 10, min_dist <= 6).
        2. Если среди свободных совпадений нет — делает второй проход по уже занятым активным
           совместимым кандидатам донора по тому же строгому strong_phash_match,
           помечая результат флагом is_claimed_duplicate.
        Кэширует my_image_hashes и батчами сохраняет donor_image_hashes в JSON профиля.
        """
        if not tracked_item or not live_donor_items:
            return None, None

        free_candidates = self.select_phash_candidates(
            username=username,
            tracked_item=tracked_item,
            live_donor_items=live_donor_items,
            claimed_ids=claimed_ids,
            only_claimed=False,
            prehydrated=prehydrated,
        )
        claimed_candidates = self.select_phash_candidates(
            username=username,
            tracked_item=tracked_item,
            live_donor_items=live_donor_items,
            claimed_ids=claimed_ids,
            only_claimed=True,
            prehydrated=prehydrated,
        )
        if not free_candidates and not claimed_candidates:
            return None, None

        item_id = str(tracked_item.get("item_id", "") or "")
        my_hashes = tracked_item.get("my_image_hashes")
        if not isinstance(my_hashes, list) or len(my_hashes) == 0:
            my_hashes = self.profile_store.get_my_image_hashes(username, item_id)

        if not my_hashes:
            my_item_url = tracked_item.get("my_item_url")
            if not my_item_url:
                return None, None

            fetched_my_hashes = self._fetch_gallery_hashes(my_item_url, session=session)
            if not fetched_my_hashes:
                return None, None

            my_hashes = list(fetched_my_hashes)
            tracked_item["my_image_hashes"] = my_hashes
            if item_id:
                self.profile_store.save_my_image_hashes(username, item_id, my_hashes)

        owns_pending_batch = False
        active_pending_hashes = pending_donor_hashes
        if active_pending_hashes is None:
            active_pending_hashes = {}
            owns_pending_batch = True

        try:
            # Проход 1: свободные совместимые кандидаты донора (strong_phash_match или 3x <= 10, min_dist <= 6)
            for candidate in free_candidates:
                cand_hashes = self._resolve_donor_candidate_hashes(
                    username=username,
                    candidate=candidate,
                    session=session,
                    transient_failed_ids=transient_failed_ids,
                    pending_donor_hashes=active_pending_hashes,
                    prehydrated=prehydrated,
                )
                if not cand_hashes:
                    continue

                match_result = are_galleries_matching(
                    my_hashes,
                    cand_hashes,
                    strong_threshold=PHASH_STRONG_DISTANCE_THRESHOLD,
                )
                if match_result.is_match:
                    matched_candidate = dict(candidate)
                    matched_candidate["donor_image_hashes"] = list(cand_hashes)
                    matched_candidate["is_claimed_duplicate"] = False
                    return matched_candidate, match_result

            # Проход 2: занятые активные совместимые кандидаты донора (только строгий strong_phash_match)
            for candidate in claimed_candidates:
                cand_hashes = self._resolve_donor_candidate_hashes(
                    username=username,
                    candidate=candidate,
                    session=session,
                    transient_failed_ids=transient_failed_ids,
                    pending_donor_hashes=active_pending_hashes,
                    prehydrated=prehydrated,
                )
                if not cand_hashes:
                    continue

                match_result = are_galleries_matching(
                    my_hashes,
                    cand_hashes,
                    strong_threshold=PHASH_STRONG_DISTANCE_THRESHOLD,
                )
                if match_result.is_match and match_result.reason == "strong_phash_match":
                    matched_candidate = dict(candidate)
                    matched_candidate["donor_image_hashes"] = list(cand_hashes)
                    matched_candidate["is_claimed_duplicate"] = True
                    return matched_candidate, match_result

            return None, None
        finally:
            if owns_pending_batch and active_pending_hashes:
                self._flush_pending_donor_hashes(username, active_pending_hashes)

    def find_relisted_donor_item(
        self,
        tracked_item: dict,
        live_donor_items: list[dict],
        claimed_ids: set = None,
    ) -> dict | None:
        """
        Проверяет, не перевыставил ли донор этот товар под новым ID/ссылкой.
        Использует единый модуль matching.py (тип одежды, размер, цена, слаг, заголовок)
        и гарантирует сопоставление 1-к-1.
        """
        best_match, _score, _reason = find_best_item_match(
            tracked_item,
            live_donor_items,
            claimed_ids=claimed_ids,
            mode="relist",
            allow_cached_my_id=False,
        )
        return best_match

    def audit_donor_profile(self, donor_username: str, driver, progress_callback=None) -> list[dict]:
        """
        Выполняет полный аудит одного донора:
        1. Загружает локальную базу перенесенных товаров.
        2. Сканирует витрину донора, чтобы узнать, какие товары активны сейчас.
        3. Отличает реально проданные вещи от перевыставленных с новым ID:
           - если нашлась пара по типу одежды + размеру + цене + слагу/заголовку — обновляет donor_id в базе;
           - если пары нет — помечает товар проданным у донора.
        4. Сканирует личный кабинет пользователя (/uk/my/clothes).
        5. Сопоставляет реально проданные товары донора с объявлениями пользователя.
        """
        username = self.profile_store._clean_username(donor_username)
        profile_data = self.profile_store.load_profile(username)

        if not profile_data:
            logger.warning(f"База профиля '{username}' пуста или не найдена.")
            return []

        bound_tracked_items = []
        unbound_tracked_items = []
        audit_ignored_count = 0
        for entry in profile_data.values():
            if not isinstance(entry, dict):
                continue
            if entry.get("status") == "published":
                if _is_audit_ignored(entry):
                    audit_ignored_count += 1
                    continue
                if _has_non_empty_my_item_id(entry):
                    bound_tracked_items.append(entry)
                else:
                    unbound_tracked_items.append(entry)

        tracked_items = []
        for entry in bound_tracked_items:
            tracked_items.append(entry)
        for entry in unbound_tracked_items:
            tracked_items.append(entry)

        if not tracked_items:
            if audit_ignored_count > 0:
                logger.info(
                    f"В профиле '{username}' нет активных для аудита (published) товаров "
                    f"(пропущено по audit_ignored: {audit_ignored_count} шт.)."
                )
            else:
                logger.info(f"В профиле '{username}' нет перенесенных (published) товаров для проверки.")
            return []

        # Этап 1 (0–35%): сканирование каталога донора
        if progress_callback:
            progress_callback(f"Сканирование каталога донора '{username}'...", 0.05)

        def on_donor_scan_step(count, step):
            if not progress_callback:
                return
            denom = len(tracked_items)
            if count + 20 > denom:
                denom = count + 20
            if denom <= 0:
                denom = 1
            ratio = count / denom
            if ratio > 1.0:
                ratio = 1.0
            stage_frac = 0.05 + (0.28 * ratio)
            progress_callback(
                f"Сканирование каталога донора '{username}': найдено {count} товаров (шаг {step})...",
                stage_frac,
            )

        try:
            scanned_live_items = self.profile_scanner.scan_profile_items(
                username,
                driver,
                progress_callback=on_donor_scan_step,
            )
        except TypeError:
            scanned_live_items = self.profile_scanner.scan_profile_items(username, driver)
        live_donor_items = []
        live_donor_ids = set()
        for live_entry in scanned_live_items:
            if isinstance(live_entry, dict):
                live_copy = dict(live_entry)
                live_donor_items.append(live_copy)
                raw_live_id = live_copy.get("item_id")
                if raw_live_id:
                    live_donor_ids.add(str(raw_live_id))

        # ЗАЩИТА: Если каталог донора не загрузился (0 товаров)
        if len(live_donor_ids) == 0 and len(tracked_items) > 0:
            logger.error(
                f"❌ Каталог донора '{username}' не загрузился (найдено 0 товаров на сайте). "
                f"Проверьте интернет/страницу. Аудит безопасно остановлен."
            )
            if progress_callback:
                progress_callback("Ошибка: страница донора не загрузилась. Аудит отменен.", 1.0)
            return []

        if (
            len(live_donor_ids) < len(tracked_items) * AUDIT_MIN_DONOR_CATALOG_RATIO
            and len(tracked_items) > AUDIT_MIN_TRACKED_FOR_RATIO_GUARD
        ):
            logger.error(
                f"⚠️ Каталог донора '{username}' загрузился не полностью "
                f"({len(live_donor_ids)} из {len(tracked_items)}). Аудит отменен для безопасности."
            )
            if progress_callback:
                progress_callback("Ошибка: каталог загружен не полностью. Повторите попытку.", 1.0)
            return []

        if audit_ignored_count > 0:
            logger.info(
                f"Донор '{username}': активных товаров на сайте: {len(live_donor_ids)}, "
                f"в нашей базе перенесено: {len(tracked_items)} "
                f"(пропущено по audit_ignored: {audit_ignored_count} шт.)"
            )
        else:
            logger.info(
                f"Донор '{username}': активных товаров на сайте: {len(live_donor_ids)}, "
                f"в нашей базе перенесено: {len(tracked_items)}"
            )

        # Этап 2 (35–85%): текстовая сверка и фото-аудит (pHash)
        if progress_callback:
            progress_callback(
                f"Сверка каталога донора '{username}' ({len(live_donor_ids)} товаров)...",
                0.35,
            )

        # Резервируем ID тех перенесенных товаров, которые активны на витрине донора
        # и имеют реальную непустую привязку my_item_id, чтобы проданный похожий товар
        # не «украл» чужой живой ID, а пустые записи (my_item_id: null) оставались свободными.
        # Также резервируем donor_id замороженных (audit_ignored) записей, если они живы на витрине донора.
        claimed_relisted_ids = set()
        for tracked in tracked_items:
            raw_tracked_id = tracked.get("item_id")
            if raw_tracked_id is not None:
                tracked_id = str(raw_tracked_id).strip()
            else:
                tracked_id = ""
            if tracked_id and tracked_id in live_donor_ids:
                if _has_non_empty_my_item_id(tracked):
                    claimed_relisted_ids.add(tracked_id)

        for entry_id, entry in profile_data.items():
            if not isinstance(entry, dict):
                continue
            if _is_audit_ignored(entry):
                raw_ignored_id = entry.get("item_id")
                if raw_ignored_id is not None and str(raw_ignored_id).strip() != "":
                    ignored_donor_id = str(raw_ignored_id).strip()
                else:
                    ignored_donor_id = str(entry_id).strip()
                if ignored_donor_id and ignored_donor_id in live_donor_ids:
                    claimed_relisted_ids.add(ignored_donor_id)

        missing_donor_items = []
        relisted_count = 0
        phash_relisted_count = 0
        duplicate_confirmed_count = 0
        unmatched_after_text = []

        # Шаг 1: Быстрый текстовый поиск перевыставлений для всех пропавших ID (без сетевых запросов к фото)
        for item in tracked_items:
            item_id = str(item.get("item_id"))
            if item_id not in live_donor_ids:
                relisted_item = self.find_relisted_donor_item(
                    item,
                    live_donor_items,
                    claimed_ids=claimed_relisted_ids,
                )
                if relisted_item:
                    relisted_count += 1
                    relisted_id = str(relisted_item.get("item_id"))
                    claimed_relisted_ids.add(relisted_id)
                    logger.info(
                        f"🔄 Товар #{item_id} перевыставлен донором под новым ID #{relisted_id} "
                        f"({relisted_item.get('url')}). Товар активен!"
                    )
                    self.profile_store.relink_donor_item(username, item_id, relisted_item)
                else:
                    unmatched_after_text.append(item)
            else:
                self.profile_store.mark_donor_active(username, item_id)

        # Шаг 2: Ленивый fallback-поиск по pHash галереи только для кандидатов на sold_or_deleted
        if unmatched_after_text:
            total_phash = len(unmatched_after_text)
            logger.info(f"🖼️ Старт фото-аудиту (pHash): {total_phash} товарів...")
            if progress_callback:
                progress_callback(f"Фото-аудит (pHash): 0/{total_phash}...", 0.35)

            http_session = get_shared_http_session()
            transient_failed_donor_ids = set()
            pending_donor_hashes = {}
            prehydrated = self._hydrate_cached_donor_hashes(username, live_donor_items)
            try:
                for idx, item in enumerate(unmatched_after_text, 1):
                    item_id = str(item.get("item_id"))
                    phash_candidate, match_metrics = self.find_relisted_donor_item_by_phash(
                        username=username,
                        tracked_item=item,
                        live_donor_items=live_donor_items,
                        claimed_ids=claimed_relisted_ids,
                        session=http_session,
                        transient_failed_ids=transient_failed_donor_ids,
                        pending_donor_hashes=pending_donor_hashes,
                        prehydrated=prehydrated,
                    )
                    if phash_candidate and match_metrics:
                        relisted_id = str(phash_candidate.get("item_id"))
                        is_claimed_duplicate = False
                        if phash_candidate.get("is_claimed_duplicate"):
                            is_claimed_duplicate = True
                        elif relisted_id in claimed_relisted_ids:
                            is_claimed_duplicate = True

                        if is_claimed_duplicate:
                            duplicate_confirmed_count += 1
                            item["donor_state"] = "active"
                            self.profile_store.mark_donor_active(username, item_id)
                            logger.info(
                                f"🖼️ Фото-аудит (pHash): товар #{item_id} ('{item.get('title', '')}') "
                                f"не списан в проданные, так как у донора подтверждён активный дубль "
                                f"#{relisted_id} ('{phash_candidate.get('title', '')}', "
                                f"{phash_candidate.get('url', '')}) по strong_phash_match | "
                                f"min_dist={match_metrics.min_distance}, "
                                f"пар<=8: {match_metrics.strong_matches}. Привязка #{relisted_id} не изменена."
                            )
                        else:
                            relisted_count += 1
                            phash_relisted_count += 1
                            claimed_relisted_ids.add(relisted_id)
                            logger.info(
                                f"🖼️ Фото-аудит (pHash): обнаружено перевыставление товара #{item_id} "
                                f"('{item.get('title', '')}') под новым ID #{relisted_id} "
                                f"('{phash_candidate.get('title', '')}', {phash_candidate.get('url', '')}) | "
                                f"min_dist={match_metrics.min_distance}, "
                                f"пар<={PHASH_STRONG_DISTANCE_THRESHOLD}: {match_metrics.strong_matches}, "
                                f"пар<={PHASH_MEDIUM_DISTANCE_THRESHOLD}: {match_metrics.medium_matches} ({match_metrics.reason})"
                            )
                            self.profile_store.relink_donor_item(username, item_id, phash_candidate)
                    else:
                        missing_donor_items.append(item)
                        self.profile_store.mark_donor_sold(username, item_id)

                    phash_frac = 0.35 + (0.50 * (idx / total_phash))
                    if progress_callback:
                        progress_callback(f"Фото-аудит (pHash): {idx}/{total_phash}...", phash_frac)
                    if idx % PHASH_PROGRESS_PULSE_STEP == 0:
                        logger.info(f"🖼️ Фото-аудит (pHash): перевірено {idx}/{total_phash}...")
            finally:
                if pending_donor_hashes:
                    self._flush_pending_donor_hashes(username, pending_donor_hashes)

        if relisted_count > 0:
            logger.info(
                f"✨ Распознано и автоматически обновлено перевыставленных донором товаров: "
                f"{relisted_count} шт. (из них по pHash галереи: {phash_relisted_count} шт.)"
            )

        if duplicate_confirmed_count > 0:
            logger.info(
                f"🛡️ Оставлено активными за счёт подтверждённых активных дублей у донора (strong_phash_match): "
                f"{duplicate_confirmed_count} шт."
            )

        if not missing_donor_items:
            if audit_ignored_count > 0:
                logger.info(
                    f"🎉 У донора '{username}' все перенесенные товары ({len(tracked_items)} шт.) "
                    f"по-прежнему активны (включая {relisted_count} перевыставленных; "
                    f"пропущено по audit_ignored: {audit_ignored_count} шт.)!"
                )
            else:
                logger.info(
                    f"🎉 У донора '{username}' все перенесенные товары ({len(tracked_items)} шт.) "
                    f"по-прежнему активны (включая {relisted_count} перевыставленных)!"
                )
            if progress_callback:
                progress_callback(
                    f"Все товары донора '{username}' активны (перевыставлено: {relisted_count}). Проданных не найдено.",
                    1.0,
                )
            return []

        if audit_ignored_count > 0:
            logger.info(
                f"⚠️ Обнаружено {len(missing_donor_items)} товаров донора, которые проданы или удалены "
                f"(пропущено по audit_ignored: {audit_ignored_count} шт.)!"
            )
        else:
            logger.info(f"⚠️ Обнаружено {len(missing_donor_items)} товаров донора, которые проданы или удалены!")

        # Этап 3 (85–100%): сканирование личного кабинета /my/clothes и финальное сопоставление
        if progress_callback:
            progress_callback(
                f"Найдено {len(missing_donor_items)} пропавших у донора. Сканирование /my/clothes...",
                0.85,
            )

        user_listings = self.profile_scanner.scan_target_account_listings(driver)
        logger.info(f"Личный кабинет пользователя: обнаружено {len(user_listings)} активных объявлений.")

        # ЗАЩИТА: Если кабинет не загрузился (0 объявлений), но есть пропавшие товары
        if len(user_listings) == 0 and len(missing_donor_items) > 0:
            logger.error(
                f"❌ Личный кабинет вернул 0 объявлений при {len(missing_donor_items)} пропавших товарах донора. "
                f"Возможно, страница /uk/my/clothes не загрузилась или требует входа. "
                f"Аудит безопасно остановлен — повторите попытку."
            )
            if progress_callback:
                progress_callback(
                    "Ошибка: кабинет вернул 0 объявлений. Проверьте авторизацию и повторите аудит.",
                    1.0,
                )
            return []

        if progress_callback:
            progress_callback("Сопоставление объявлений с /my/clothes...", 0.95)

        results = self.match_missing_items(username, missing_donor_items, user_listings)

        if progress_callback:
            progress_callback(f"Аудит завершен: {len(results)} проданных позиций требуют внимания.", 1.0)

        return results

    def audit_all_saved_profiles(self, driver, progress_callback=None) -> list[dict]:
        """Проводит аудит всех сохраненных профилей доноров."""
        saved_profiles = self.profile_store.get_saved_profiles()
        if not saved_profiles:
            logger.warning("Нет сохраненных профилей для аудита.")
            return []

        all_results = []
        total_profiles = len(saved_profiles)

        for idx, username in enumerate(saved_profiles, 1):
            base_frac = (idx - 1) / total_profiles
            if progress_callback:
                progress_callback(
                    f"Проверка профиля {idx}/{total_profiles}: '{username}'...",
                    base_frac,
                )

            profile_cb = None
            if progress_callback:
                def make_profile_progress_cb(profile_index, profile_name):
                    def _on_sub_progress(sub_msg, sub_frac):
                        clamped_sub = float(sub_frac)
                        if clamped_sub < 0.0:
                            clamped_sub = 0.0
                        elif clamped_sub > 1.0:
                            clamped_sub = 1.0
                        overall_frac = ((profile_index - 1) + clamped_sub) / total_profiles
                        if total_profiles == 1:
                            display_msg = sub_msg
                        elif str(sub_msg).startswith("Фото-аудит (pHash):"):
                            display_msg = sub_msg
                        else:
                            display_msg = f"[{profile_index}/{total_profiles} {profile_name}] {sub_msg}"
                        progress_callback(display_msg, overall_frac)

                    return _on_sub_progress

                profile_cb = make_profile_progress_cb(idx, username)

            res = self.audit_donor_profile(username, driver, progress_callback=profile_cb)
            all_results.extend(res)

        if progress_callback:
            progress_callback(
                f"Аудит всех профилей завершен! Всего найдено {len(all_results)} проданных позиций.",
                1.0,
            )

        return all_results

    def match_missing_items(
        self,
        donor_username: str,
        missing_items: list[dict],
        user_listings: list[dict],
    ) -> list[dict]:
        """
        Сопоставляет пропавшие товары донора с активными объявлениями пользователя
        через единый модуль matching.py (с проверкой типа одежды, размеров, цены и защитой 1-к-1).
        """
        missing_donor_ids = set()
        missing_own_my_ids = set()
        for m_item in missing_items:
            m_donor_id = m_item.get("item_id")
            if m_donor_id:
                missing_donor_ids.add(str(m_donor_id))
            m_my_id = m_item.get("my_item_id")
            if m_my_id:
                missing_own_my_ids.add(str(m_my_id))

        # Защищаем товары в личном кабинете, которые привязаны к другим АКТИВНЫМ вещам донора
        # или к замороженным записям (audit_ignored), чтобы пропавшие товары не перехватили их my_item_id.
        claimed_user_ids = set()
        profile_data = self.profile_store.load_profile(donor_username)
        for entry_id, entry in profile_data.items():
            if not isinstance(entry, dict):
                continue
            if str(entry_id) in missing_donor_ids:
                continue
            is_ignored = _is_audit_ignored(entry)
            if not is_ignored:
                if entry.get("status") != "published":
                    continue
                if entry.get("donor_state") == "sold_or_deleted":
                    continue
            active_my_id = entry.get("my_item_id")
            if active_my_id is not None:
                active_my_id_str = str(active_my_id).strip()
                if active_my_id_str and active_my_id_str not in missing_own_my_ids:
                    claimed_user_ids.add(active_my_id_str)

        results = []

        for missing in missing_items:
            donor_id = str(missing.get("item_id", ""))
            donor_title = missing.get("title", "")
            donor_url = missing.get("url", "")
            donor_price = missing.get("price", "")

            matched_user_item, _score, match_reason = find_best_item_match(
                missing,
                user_listings,
                claimed_ids=claimed_user_ids,
                mode="audit",
                allow_cached_my_id=True,
            )

            if matched_user_item:
                my_url = matched_user_item.get("url", "")
                my_id = str(matched_user_item.get("item_id", "") or "")
                my_title = matched_user_item.get("title", "")

                if my_id:
                    claimed_user_ids.add(my_id)

                self.profile_store.update_item_mapping(
                    donor_username,
                    donor_id,
                    my_url,
                    my_id,
                    compute_hashes_if_enabled=False,
                )

                results.append({
                    "donor_username": donor_username,
                    "donor_item_id": donor_id,
                    "donor_title": donor_title,
                    "donor_url": donor_url,
                    "donor_price": donor_price,
                    "my_item_id": my_id,
                    "my_item_title": my_title,
                    "my_item_url": my_url,
                    "is_active_on_my_account": True,
                    "match_type": match_reason,
                })
            else:
                cached_url = missing.get("my_item_url")
                if cached_url:
                    safe_cached_url = cached_url
                else:
                    safe_cached_url = ""

                results.append({
                    "donor_username": donor_username,
                    "donor_item_id": donor_id,
                    "donor_title": donor_title,
                    "donor_url": donor_url,
                    "donor_price": donor_price,
                    "my_item_id": missing.get("my_item_id", ""),
                    "my_item_title": donor_title,
                    "my_item_url": safe_cached_url,
                    "is_active_on_my_account": False,
                    "match_type": "not_in_cabinet",
                })

        return results
