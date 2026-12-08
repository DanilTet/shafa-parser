from src.config import (
    AUDIT_MIN_DONOR_CATALOG_RATIO,
    AUDIT_MIN_TRACKED_FOR_RATIO_GUARD,
)
from src.scraper.profile_scanner import ProfileScanner
from src.sync.matching import find_best_item_match
from src.sync.profile_store import ProfileStore
from src.utils.logger import logger


class SoldChecker:
    def __init__(self, profile_store: ProfileStore = None, profile_scanner: ProfileScanner = None):
        if profile_store is not None:
            self.profile_store = profile_store
        else:
            self.profile_store = ProfileStore()

        if profile_scanner is not None:
            self.profile_scanner = profile_scanner
        else:
            self.profile_scanner = ProfileScanner()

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

        tracked_items = []
        for entry in profile_data.values():
            if entry.get("status") == "published":
                tracked_items.append(entry)

        if not tracked_items:
            logger.info(f"В профиле '{username}' нет перенесенных (published) товаров для проверки.")
            return []

        if progress_callback:
            progress_callback(f"Сканирование каталога донора '{username}'...", 0.1)

        live_donor_items = self.profile_scanner.scan_profile_items(username, driver)
        live_donor_ids = set()
        for live_entry in live_donor_items:
            raw_live_id = live_entry.get("item_id")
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

        logger.info(
            f"Донор '{username}': активных товаров на сайте: {len(live_donor_ids)}, "
            f"в нашей базе перенесено: {len(tracked_items)}"
        )

        # Резервируем ID тех перенесенных товаров, которые сами по себе активны на витрине донора,
        # чтобы проданный похожий товар не «украл» чужой живой ID.
        claimed_relisted_ids = set()
        for tracked in tracked_items:
            tracked_id = str(tracked.get("item_id", ""))
            if tracked_id and tracked_id in live_donor_ids:
                claimed_relisted_ids.add(tracked_id)

        missing_donor_items = []
        relisted_count = 0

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
                    missing_donor_items.append(item)
                    self.profile_store.mark_donor_sold(username, item_id)
            else:
                self.profile_store.mark_donor_active(username, item_id)

        if relisted_count > 0:
            logger.info(f"✨ Распознано и автоматически обновлено перевыставленных донором товаров: {relisted_count} шт.")

        if not missing_donor_items:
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

        logger.info(f"⚠️ Обнаружено {len(missing_donor_items)} товаров донора, которые проданы или удалены!")

        if progress_callback:
            progress_callback(
                f"Найдено {len(missing_donor_items)} пропавших у донора. Сканирование вашего кабинета...",
                0.5,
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
            progress_callback("Сопоставление объявлений...", 0.8)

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
            if progress_callback:
                progress_callback(
                    f"Проверка профиля {idx}/{total_profiles}: '{username}'...",
                    (idx - 1) / total_profiles,
                )

            res = self.audit_donor_profile(username, driver)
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
        claimed_user_ids = set()
        profile_data = self.profile_store.load_profile(donor_username)
        for entry_id, entry in profile_data.items():
            if str(entry_id) in missing_donor_ids:
                continue
            if entry.get("status") != "published":
                continue
            if entry.get("donor_state") == "sold_or_deleted":
                continue
            active_my_id = entry.get("my_item_id")
            if active_my_id:
                active_my_id_str = str(active_my_id)
                if active_my_id_str not in missing_own_my_ids:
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

                self.profile_store.update_item_mapping(donor_username, donor_id, my_url, my_id)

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
