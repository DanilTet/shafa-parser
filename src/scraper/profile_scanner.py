import re
import time
from src.config import (
    CABINET_INITIAL_LOAD_SECONDS,
    CABINET_MAX_NO_NEW_SCROLLS,
    CABINET_MAX_SCROLLS,
    PAUSE_SCROLL_CABINET,
    PAUSE_SCROLL_DONOR,
    PROFILE_INITIAL_LOAD_SECONDS,
    PROFILE_MAX_NO_NEW_SCROLLS,
    PROFILE_MAX_SCROLLS,
    SHAFA_MEMBER_URL_TEMPLATE,
    SHAFA_MY_CLOTHES_URL,
)
from src.dictionaries import SHAFA_SERVICE_BADGE_WORDS
from src.utils.logger import logger

class ProfileScanner:
    def __init__(self):
        pass

    @staticmethod
    def extract_username(url_or_username: str) -> str:
        """Извлекает username продавца из URL или сырой строки."""
        raw = url_or_username.strip()
        match = re.search(r'/member/([^/?#]+)', raw)
        if match:
            return match.group(1).lower()
        clean = re.sub(r'[^a-zA-Z0-9_\-\.]', '', raw).lower()
        return clean

    @staticmethod
    def extract_price_digits(raw_text: str) -> str:
        """Извлекает числовое значение цены из строки карточки (например '1 250 грн' -> '1250')."""
        if not raw_text:
            return ""
        text = str(raw_text).strip()
        if not text:
            return ""

        currency_match = re.search(r'(\d[\d\s]*)\s*(?:грн|₴|uah|\$|€)', text, flags=re.IGNORECASE)
        if currency_match:
            digits = re.sub(r'\s+', '', currency_match.group(1))
            return digits

        if re.fullmatch(r'\d[\d\s]*', text):
            digits = re.sub(r'\s+', '', text)
            return digits

        return ""

    @staticmethod
    def is_noise_or_badge_line(line: str) -> bool:
        """Определяет, является ли строка карточки служебной плашкой, ценой, размером или счётчиком."""
        if not line:
            return True
        cleaned = str(line).strip()
        if len(cleaned) < 2:
            return True

        lower_val = cleaned.lower()
        if lower_val in SHAFA_SERVICE_BADGE_WORDS:
            return True
        if lower_val == "топ":
            return True
        if lower_val.startswith("заповнено"):
            return True
        if re.fullmatch(r'-?\d+\s*%', lower_val):
            return True
        if re.fullmatch(r'\d+', lower_val):
            return True
        if re.fullmatch(r'\d[\d\s.,]*\s*(?:грн|uah|₴|\$|€)\.?', lower_val, flags=re.IGNORECASE):
            return True
        if re.fullmatch(r'[a-zA-Zа-яА-ЯіІїЇєЄґҐ0-9\-\.]+\s*(?:/\s*[a-zA-Zа-яА-ЯіІїЇєЄґҐ0-9\-\.]+)+', cleaned):
            return True

        return False

    @classmethod
    def sanitize_scanned_item(cls, raw_item: dict) -> dict:
        """Очищает заголовок от служебных плашек ('РЕЗЕРВ' и др.) и нормализует цену карточки."""
        cleaned_item = dict(raw_item)
        url = str(cleaned_item.get("url", ""))
        slug = str(cleaned_item.get("slug", ""))

        if not slug and url:
            slug_match = re.search(r'/\d+-([a-zA-Z0-9_-]+)', url)
            if slug_match:
                slug = slug_match.group(1)
                cleaned_item["slug"] = slug

        raw_price = str(cleaned_item.get("price", "") or "")
        raw_title = str(cleaned_item.get("title", "") or "")

        price_digits = cls.extract_price_digits(raw_price)
        if not price_digits and raw_title:
            price_digits = cls.extract_price_digits(raw_title)
        cleaned_item["price"] = price_digits

        chosen_title = ""
        if raw_title:
            lines = raw_title.split("\n")
            for raw_line in lines:
                candidate = raw_line.strip()
                if not candidate:
                    continue
                if cls.is_noise_or_badge_line(candidate):
                    continue
                if len(candidate) > len(chosen_title):
                    chosen_title = candidate

        if not chosen_title:
            if slug:
                chosen_title = slug.replace("-", " ")

        cleaned_item["title"] = chosen_title
        return cleaned_item

    def scan_profile_items(self, url_or_username: str, driver, progress_callback=None) -> list[dict]:
        """
        Сверхбыстро сканирует все 100% активных объявлений из каталога продавца.
        """
        username = self.extract_username(url_or_username)
        if not username:
            raise ValueError(f"Не удалось определить имя пользователя из: {url_or_username}")

        logger.info(f"⚡ Запуск полного сканирования профиля '{username}'...")
        current_tab = driver.current_window_handle
        driver.execute_script("window.open('about:blank', '_blank');")
        driver.switch_to.window(driver.window_handles[-1])

        all_items = []
        badge_words_list = list(SHAFA_SERVICE_BADGE_WORDS)
        try:
            url = SHAFA_MEMBER_URL_TEMPLATE.format(username=username)
            logger.info(f"Загрузка каталога: {url}")
            driver.get(url)
            time.sleep(3)

            # Определяем целевое количество товаров из шапки профиля
            expected_total = 0
            try:
                js_get_total = r"""
                const m = document.body.innerText.match(/(?:Мої товари|Товари|товари)\s*(\d+)/i);
                return m ? parseInt(m[1]) : 0;
                """
                expected_total = driver.execute_script(js_get_total) or 0
                if expected_total:
                    logger.info(f"Целевое количество объявлений в профиле '{username}': {expected_total} шт.")
            except Exception:
                pass

            js_extract = r"""
            const badgeWords = new Set((arguments[0] || []).map(w => String(w).toLowerCase()));
            badgeWords.add('топ');

            const grouped = new Map();
            const links = document.querySelectorAll('a');

            for (const a of links) {
                const href = a.href;
                if (!href || href.includes('/member/') || href.includes('/help/') || href.includes('/about')) continue;

                const match = href.match(/\/(\d+)-([a-zA-Z0-9_-]+)/);
                if (match) {
                    const id = match[1];
                    const slug = match[2];
                    if (!grouped.has(id)) {
                        grouped.set(id, { id: id, url: href, slug: slug, anchors: [] });
                    }
                    grouped.get(id).anchors.push(a);
                }
            }

            function findCardContainer(anchor, itemId) {
                let current = anchor;
                for (let depth = 0; depth < 4; depth++) {
                    const parent = current.parentElement;
                    if (!parent) break;
                    const innerLinks = parent.querySelectorAll('a');
                    let hasOtherProduct = false;
                    for (const link of innerLinks) {
                        const m = (link.href || '').match(/\/(\d+)-[a-zA-Z0-9_-]+/);
                        if (m && m[1] !== itemId) {
                            hasOtherProduct = true;
                            break;
                        }
                    }
                    if (hasOtherProduct) break;
                    current = parent;
                }
                return current;
            }

            function isNoiseLine(line) {
                const s = line.trim();
                if (s.length < 2) return true;
                const low = s.toLowerCase();
                if (badgeWords.has(low)) return true;
                if (low.startsWith('заповнено')) return true;
                if (/^-?\d+\s*%$/.test(low)) return true;
                if (/^\d+$/.test(low)) return true;
                if (/^\d[\d\s.,]*\s*(?:грн|uah|₴|\$|€)\.?$/i.test(low)) return true;
                if (/^[a-zA-Zа-яА-ЯіІїЇєЄґҐ0-9\-\.]+\s*(?:\/\s*[a-zA-Zа-яА-ЯіІїЇєЄґҐ0-9\-\.]+)+$/.test(s)) return true;
                return false;
            }

            const results = [];
            for (const entry of grouped.values()) {
                const card = findCardContainer(entry.anchors[0], entry.id);

                let price = '';
                const priceNodes = card.querySelectorAll('p, span, div, strong, b');
                for (const node of priceNodes) {
                    if (node.children && node.children.length > 0) continue;
                    const txt = (node.innerText || '').trim();
                    const pm = txt.match(/^(\d[\d\s]*)\s*(?:грн|₴|uah)\.?$/i);
                    if (pm) {
                        const tag = node.tagName.toLowerCase();
                        const style = window.getComputedStyle(node);
                        if (tag !== 's' && tag !== 'del' && !(style.textDecorationLine || '').includes('line-through')) {
                            price = pm[1].replace(/\s+/g, '');
                            break;
                        }
                    }
                }
                if (!price) {
                    const fallbackPm = (card.innerText || '').match(/(\d[\d\s]*)\s*(?:грн|₴|uah)/i);
                    if (fallbackPm) {
                        price = fallbackPm[1].replace(/\s+/g, '');
                    }
                }

                let bestTitle = '';
                for (const a of entry.anchors) {
                    const lines = (a.innerText || '').split('\n');
                    for (const rawLine of lines) {
                        const line = rawLine.trim();
                        if (!isNoiseLine(line) && line.length > bestTitle.length) {
                            bestTitle = line;
                        }
                    }
                }
                if (!bestTitle) {
                    bestTitle = entry.slug.replace(/-/g, ' ');
                }

                results.push({
                    item_id: entry.id,
                    url: entry.url,
                    slug: entry.slug,
                    title: bestTitle,
                    price: price
                });
            }
            return results;
            """

            last_count = 0

            # Ожидаем появления первых товаров на странице
            for _ in range(PROFILE_INITIAL_LOAD_SECONDS):
                items = driver.execute_script(js_extract, badge_words_list)
                if items and len(items) > 0:
                    all_items = items
                    last_count = len(items)
                    break
                time.sleep(1.0)

            consecutive_no_new = 0
            max_scrolls = PROFILE_MAX_SCROLLS

            for step in range(1, max_scrolls + 1):
                # Прокручиваем страницу вниз
                driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
                time.sleep(PAUSE_SCROLL_DONOR)

                items = driver.execute_script(js_extract, badge_words_list)
                count = 0
                if items:
                    count = len(items)
                    all_items = items

                if progress_callback:
                    progress_callback(count, step)

                if count > last_count:
                    consecutive_no_new = 0
                    last_count = count
                    if step % 5 == 0 or count == expected_total:
                        logger.info(f"Шаг {step}: собрано {count}/{expected_total or '?'} товаров...")
                elif count > 0:
                    consecutive_no_new += 1
                    # Если собрали все 100% ожидаемых товаров
                    if expected_total and count >= expected_total:
                        logger.info(f"🎉 Собрано 100% объявлений ({count}/{expected_total})!")
                        break
                    # Если подряд нет новых данных — каталог точно закончился
                    if consecutive_no_new >= PROFILE_MAX_NO_NEW_SCROLLS:
                        break
                else:
                    consecutive_no_new += 1
                    if consecutive_no_new >= PROFILE_MAX_NO_NEW_SCROLLS:
                        break
                    time.sleep(0.5)

        finally:
            try:
                driver.close()
            except Exception:
                pass
            driver.switch_to.window(current_tab)

        sanitized_items = []
        for raw_item in all_items:
            sanitized_items.append(self.sanitize_scanned_item(raw_item))

        logger.info(f"✅ Полное сканирование завершено: успешно найдено {len(sanitized_items)} товаров продавца '{username}'.")
        return sanitized_items

    def scan_target_account_listings(self, driver) -> list[dict]:
        """
        Считывает список объявлений (URL, слагов и названий) из личного кабинета
        (https://shafa.ua/my/clothes) для автосверки.

        Улучшения:
        - Активное ожидание появления первого товара (до 20 сек) вместо слепого sleep(3)
        - Проверка редиректа на страницу входа
        - Повторная попытка прокрутки если страница ещё грузится
        """
        logger.info("Сканирование личного кабинета для автосверки...")
        target_items = []
        current_tab = driver.current_window_handle

        driver.execute_script(f"window.open('{SHAFA_MY_CLOTHES_URL}', '_blank');")
        driver.switch_to.window(driver.window_handles[-1])

        try:
            js_extract = r"""
            const items = [];
            const seen = new Set();
            const links = document.querySelectorAll("a[href*='-']");

            const apolloDates = new Map();
            const apolloImages = new Map();
            const apolloLikes = new Map();
            const apolloStatuses = new Map();
            try {
                const state = window.__APOLLO_STATE__;
                if (state && typeof state === 'object') {
                    for (const key of Object.keys(state)) {
                        const obj = state[key];
                        if (!obj || typeof obj !== 'object') continue;
                        const tname = String(obj.__typename || '').toLowerCase();
                        const keyLow = String(key || '').toLowerCase();
                        const isProductObj = (
                            tname.includes('product') ||
                            tname.includes('item') ||
                            tname.includes('listing') ||
                            keyLow.startsWith('product:') ||
                            keyLow.startsWith('productdetails:') ||
                            keyLow.startsWith('userproduct:') ||
                            keyLow.startsWith('catalogproduct:')
                        );
                        if (!isProductObj) continue;

                        let pid = '';
                        if (obj.id !== undefined && obj.id !== null) {
                            pid = String(obj.id).trim();
                        } else {
                            const km = key.match(/:(\d+)$/);
                            if (km) pid = km[1];
                        }
                        if (!pid || !/^\d+$/.test(pid)) continue;

                        const rawDate = (
                            obj.publishedAt ||
                            obj.published_at ||
                            obj.createdAt ||
                            obj.created_at ||
                            obj.dateCreated ||
                            obj.date_created ||
                            ''
                        );
                        if (rawDate && !apolloDates.has(pid)) {
                            apolloDates.set(pid, String(rawDate));
                        }

                        const likeFields = [
                            obj.likesCount,
                            obj.favoritesCount,
                            obj.favouriteCount,
                            obj.favouritesCount,
                            obj.wishlistCount,
                            obj.likes_count,
                            obj.favorites_count,
                            obj.inFavoritesCount
                        ];
                        for (const lv of likeFields) {
                            if (lv !== undefined && lv !== null && lv !== '' && !isNaN(Number(lv))) {
                                const numLikes = parseInt(lv, 10);
                                if (!isNaN(numLikes) && numLikes >= 0 && !apolloLikes.has(pid)) {
                                    apolloLikes.set(pid, numLikes);
                                }
                                break;
                            }
                        }

                        const rawImg = obj.mainPhotoUrl || obj.photoUrl || obj.thumbnailUrl || obj.imageUrl || (obj.mainPhoto && obj.mainPhoto.url) || '';
                        if (rawImg && typeof rawImg === 'string' && rawImg.startsWith('http') && !apolloImages.has(pid)) {
                            apolloImages.set(pid, rawImg);
                        }

                        const rawStatus = (
                            obj.status ||
                            obj.state ||
                            obj.moderationStatus ||
                            obj.moderation_status ||
                            (obj.isRejected ? 'rejected' : '') ||
                            ''
                        );
                        if (rawStatus && !apolloStatuses.has(pid)) {
                            apolloStatuses.set(pid, String(rawStatus));
                        }
                    }
                }
            } catch(e) {}

            function findCardContainer(anchor, itemId) {
                let current = anchor;
                for (let depth = 0; depth < 4; depth++) {
                    const parent = current.parentElement;
                    if (!parent) break;
                    const innerLinks = parent.querySelectorAll("a[href*='-']");
                    let hasOtherProduct = false;
                    for (const link of innerLinks) {
                        const m = (link.href || '').match(/\/(\d+)-[a-zA-Z0-9_-]+/);
                        if (m && m[1] !== itemId) {
                            hasOtherProduct = true;
                            break;
                        }
                    }
                    if (hasOtherProduct) break;
                    current = parent;
                }
                return current;
            }

            function extractImageUrl(card, itemId) {
                try {
                    const imgs = card.querySelectorAll('img');
                    for (const img of imgs) {
                        const candidates = [
                            img.currentSrc || '',
                            img.src || '',
                            img.getAttribute('data-src') || '',
                            img.getAttribute('data-lazy-src') || ''
                        ];
                        for (const cand of candidates) {
                            const s = String(cand || '').trim();
                            if (s && s.startsWith('http') && !s.includes('data:image')) {
                                return s;
                            }
                        }
                    }
                } catch(e) {}
                if (apolloImages.has(itemId)) {
                    return apolloImages.get(itemId);
                }
                return '';
            }

            function extractPrice(card) {
                try {
                    const nodes = card.querySelectorAll('p, span, div, strong, b');
                    for (const node of nodes) {
                        if (node.children && node.children.length > 0) continue;
                        const txt = (node.innerText || '').trim();
                        const pm = txt.match(/^(\d[\d\s]*)\s*(?:грн|₴|uah)\.?$/i);
                        if (pm) {
                            const tag = node.tagName.toLowerCase();
                            const style = window.getComputedStyle(node);
                            if (tag !== 's' && tag !== 'del' && !(style.textDecorationLine || '').includes('line-through')) {
                                return pm[1].replace(/\s+/g, '');
                            }
                        }
                    }
                    const fallbackPm = (card.innerText || '').match(/(\d[\d\s]*)\s*(?:грн|₴|uah)/i);
                    if (fallbackPm) {
                        return fallbackPm[1].replace(/\s+/g, '');
                    }
                } catch(e) {}
                return '';
            }

            function extractDate(itemId) {
                if (apolloDates.has(itemId)) {
                    return apolloDates.get(itemId);
                }
                return null;
            }

            function extractLikes(card, itemId) {
                if (apolloLikes.has(itemId)) {
                    return apolloLikes.get(itemId);
                }
                try {
                    const likeNodes = card.querySelectorAll(
                        "[class*='like'], [class*='fav'], [class*='heart'], [class*='wish'], " +
                        "[aria-label*='обране'], [aria-label*='избран'], [aria-label*='like'], [data-testid*='like'], [data-testid*='fav']"
                    );
                    for (const node of likeNodes) {
                        const txt = String(node.innerText || '').trim();
                        if (/^\d+$/.test(txt)) {
                            return parseInt(txt, 10);
                        }
                    }
                } catch(e) {}
                return null;
            }

            function extractStatus(card, itemId) {
                if (apolloStatuses.has(itemId)) {
                    return apolloStatuses.get(itemId);
                }
                try {
                    const cardText = String(card.innerText || '').toLowerCase();
                    if (cardText.includes('відхилено') || cardText.includes('отклонено')) {
                        return 'rejected';
                    }
                } catch(e) {}
                return '';
            }

            function isRejectedStatus(statusVal) {
                const low = String(statusVal || '').toLowerCase();
                return low.includes('reject') || low.includes('відхил') || low.includes('отклон');
            }

            for (const a of links) {
                const href = a.href;
                if (!href || href.includes('/dynamic-') || href.includes('/page/') || href.includes('/help') || href.includes('/member/')) continue;
                const match = href.match(/\/(\d+)-([a-zA-Z0-9_-]+)/);
                if (match) {
                    const id = match[1];
                    const slug = match[2];
                    if (!seen.has(id)) {
                        seen.add(id);
                        const card = findCardContainer(a, id);
                        const cardStatus = extractStatus(card, id);
                        if (isRejectedStatus(cardStatus)) {
                            continue;
                        }

                        let title = '';
                        try {
                            const lines = a.innerText.split('\n').map(l => l.trim()).filter(l => l.length > 0);
                            for (const line of lines) {
                                if (!line.match(/^\d+[\s]*(?:грн|uah|\$|€)/i) &&
                                    !line.match(/^(?:активно|неактивно|опубліковано|чернетка|деактивовано|резерв|промо|заповнено)/i) &&
                                    !line.match(/заповнено/i) &&
                                    !line.match(/^\d+%/i) &&
                                    line.length > title.length) {
                                    title = line;
                                }
                            }
                        } catch(e) {}
                        if (!title) {
                            title = slug.replace(/-/g, ' ');
                        }

                        items.push({
                            item_id: id,
                            url: href,
                            slug: slug,
                            title: title,
                            price: extractPrice(card),
                            image_url: extractImageUrl(card, id),
                            published_at: extractDate(id),
                            likes_count: extractLikes(card, id),
                            status: cardStatus
                        });
                    }
                }
            }
            return items;
            """

            # --- Шаг 1: Ждём загрузки страницы и проверяем авторизацию ---
            # Активное ожидание появления первого товара (до 20 секунд)
            logger.info("Ожидание загрузки страницы /my/clothes...")
            loaded = False
            for wait_step in range(CABINET_INITIAL_LOAD_SECONDS):
                time.sleep(1.0)

                # Проверяем, не произошёл ли редирект на страницу входа
                current_url = driver.current_url.lower()
                if "login" in current_url or "signup" in current_url or "auth" in current_url:
                    logger.error("❌ Страница /my/clothes перенаправила на форму входа — пользователь не авторизован.")
                    return []

                items = driver.execute_script(js_extract)
                count = len(items) if items else 0
                if count > 0:
                    target_items = items
                    logger.info(f"✅ Страница загружена: найдено {count} объявлений (за {wait_step + 1} сек)")
                    loaded = True
                    break

                if wait_step % 5 == 4:
                    logger.info(f"⏳ Ожидание загрузки /my/clothes... ({wait_step + 1}/20 сек)")

            if not loaded:
                logger.warning("⚠️ Страница /my/clothes не показала товаров за 20 секунд. Возможно, кабинет пуст или страница не загрузилась.")
                # Возвращаем пустой список — защита в sold_checker остановит аудит
                return []

            # --- Шаг 2: Прокручиваем страницу, подбирая все товары ---
            consecutive_no_new = 0
            last_count = len(target_items)

            for step in range(1, CABINET_MAX_SCROLLS):
                driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
                time.sleep(PAUSE_SCROLL_CABINET)

                items = driver.execute_script(js_extract)
                count = len(items) if items else 0
                if items:
                    target_items = items

                if count > last_count:
                    consecutive_no_new = 0
                    last_count = count
                    if step % 10 == 0:
                        logger.info(f"Прокрутка {step}: собрано {count} объявлений...")
                else:
                    consecutive_no_new += 1
                    if consecutive_no_new >= CABINET_MAX_NO_NEW_SCROLLS:
                        break

            filtered_target_items = []
            for entry in target_items:
                if not isinstance(entry, dict):
                    continue
                raw_status = str(entry.get("status", "") or "").strip().lower()
                if "reject" in raw_status or "відхил" in raw_status or "отклон" in raw_status:
                    continue
                filtered_target_items.append(entry)
            target_items = filtered_target_items

            logger.info(f"Личный кабинет: обнаружено {len(target_items)} активных объявлений для сверки.")
        except Exception as e:
            logger.error(f"Ошибка при сканировании личного кабинета: {e}")
        finally:
            try:
                driver.close()
            except:
                pass
            driver.switch_to.window(current_tab)

        return target_items

