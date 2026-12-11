import concurrent.futures
import io
import os
import re
import threading
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit

import imagehash
import requests
from PIL import Image

import src.config as app_config
from src.config import (
    HTTP_IMAGE_TIMEOUT,
    HTTP_PAGE_TIMEOUT,
    IMAGE_HASH_MIN_SIZE_PX,
    PHASH_MEDIUM_DISTANCE_THRESHOLD,
    PHASH_MEDIUM_MAX_MIN_DISTANCE,
    PHASH_MEDIUM_MIN_MATCHES,
    PHASH_STRONG_DISTANCE_THRESHOLD,
    PHASH_STRONG_MAX_MIN_DISTANCE,
)
from src.scraper.image_downloader import create_retry_session
from src.scraper.parser import extract_apollo_state_from_html
from src.utils.logger import logger

GALLERY_DOWNLOAD_MAX_WORKERS = 6
ORIGINAL_IMAGE_PRIORITY_SCORE = 100_000_000
PHASH_STRONG_MIN_MATCHES = 2
PHASH_SINGLE_PHOTO_MAX_DISTANCE = 4
PHASH_MEDIUM_STRICT_DISTANCE_THRESHOLD = PHASH_MEDIUM_DISTANCE_THRESHOLD
PHASH_MEDIUM_STRICT_MIN_MATCHES = PHASH_MEDIUM_MIN_MATCHES
PHASH_MEDIUM_STRICT_MAX_MIN_DISTANCE = PHASH_MEDIUM_MAX_MIN_DISTANCE

_SHARED_HTTP_SESSION = None
_SHARED_SESSION_LOCK = threading.Lock()


def get_shared_http_session() -> requests.Session:
    """Возвращает общий requests.Session() (HTTP Keep-Alive) для скачивания страниц и фото галерей."""
    global _SHARED_HTTP_SESSION
    if _SHARED_HTTP_SESSION is None:
        with _SHARED_SESSION_LOCK:
            if _SHARED_HTTP_SESSION is None:
                shared_session = create_retry_session()
                if not isinstance(shared_session, requests.Session):
                    shared_session = requests.Session()
                _SHARED_HTTP_SESSION = shared_session
    return _SHARED_HTTP_SESSION

RESIZE_QUERY_PARAM_NAMES = {
    "w",
    "width",
    "h",
    "height",
    "size",
    "s",
    "resize",
    "fit",
    "dpr",
    "q",
    "quality",
}

DIMENSION_QUERY_PARAM_NAMES = {
    "w",
    "width",
    "h",
    "height",
    "size",
    "s",
}

IGNORED_URL_SUBSTRINGS = (
    "/avatars/",
    "/avatar/",
    "/favicon",
    "/sprites/",
    "/logo",
)


@dataclass
class GalleryMatchResult:
    """
    Результат сравнения двух галерей по pHash.
    Поддерживает:
    - булеву проверку: if are_galleries_matching(a, b):
    - доступ к полям: result.is_match, result.min_distance, result.strong_matches, result.medium_matches
    - распаковку кортежа: is_match, metrics = are_galleries_matching(a, b)
    - доступ по ключу словаря: result["min_distance"]
    """

    is_match: bool
    min_distance: int | None
    strong_matches: int
    medium_matches: int
    raw_strong_pairs: int = 0
    raw_medium_pairs: int = 0
    reason: str = "no_phash_match"

    def __bool__(self) -> bool:
        return bool(self.is_match)

    def to_dict(self) -> dict:
        return {
            "is_match": self.is_match,
            "min_distance": self.min_distance,
            "strong_matches": self.strong_matches,
            "medium_matches": self.medium_matches,
            "matching_pairs": self.medium_matches,
            "raw_strong_pairs": self.raw_strong_pairs,
            "raw_medium_pairs": self.raw_medium_pairs,
            "reason": self.reason,
        }

    def __iter__(self):
        yield self.is_match
        yield self.to_dict()

    def __getitem__(self, key: str):
        data = self.to_dict()
        return data[key]


def is_hash_images_on_publish_enabled(local_flag: bool = None) -> bool:
    """Проверяет, включено ли вычисление pHash галереи при публикации/привязке."""
    if local_flag is not None:
        return bool(local_flag)
    return bool(getattr(app_config, "HASH_IMAGES_ON_PUBLISH", False))


def _extract_item_id_from_url(item_url: str) -> str | None:
    if not item_url:
        return None
    text = str(item_url)
    slug_match = re.search(r"/(\d+)-[a-zA-Z0-9_-]+", text)
    if slug_match:
        return slug_match.group(1)
    short_match = re.search(r"/p/(\d+)", text)
    if short_match:
        return short_match.group(1)
    return None


def _analyze_image_url(raw_url: str, min_size: int = IMAGE_HASH_MIN_SIZE_PX) -> tuple[bool, str, int, str]:
    """
    Анализирует URL картинки для фильтрации мелких иконок (< min_size) и дедупликации размеров.
    Возвращает (is_accepted, canonical_key, resolution_score, normalized_url).
    """
    if not raw_url or not isinstance(raw_url, str):
        return False, "", 0, ""

    clean_url = raw_url.strip()
    if not clean_url:
        return False, "", 0, ""

    if clean_url.startswith("//"):
        clean_url = "https:" + clean_url

    lower_url = clean_url.lower()
    if not lower_url.startswith("http://") and not lower_url.startswith("https://"):
        return False, "", 0, ""

    for ignored_marker in IGNORED_URL_SUBSTRINGS:
        if ignored_marker in lower_url:
            return False, "", 0, ""

    parsed = urlsplit(clean_url)
    lower_path = parsed.path.lower()
    if lower_path.endswith(".svg") or lower_path.endswith(".ico") or lower_path.endswith(".gif"):
        return False, "", 0, ""

    # 1. Специальная обработка CDN Shafa (image.shafastatic.net / image-thumbs.shafastatic.net)
    host_lower = parsed.netloc.lower()
    if "shafastatic.net" in host_lower:
        path_filename = parsed.path.strip("/").split("/")[-1]
        if not path_filename:
            return False, "", 0, ""

        stem, _ext = os.path.splitext(path_filename)
        shafa_sized_match = re.fullmatch(r"(.+?)_(\d{2,4})_(\d{2,4})", stem)
        if shafa_sized_match:
            photo_id = shafa_sized_match.group(1)
            width_val = int(shafa_sized_match.group(2))
            height_val = int(shafa_sized_match.group(3))
            if width_val < min_size or height_val < min_size:
                return False, "", 0, ""
            score = width_val * height_val
            return True, f"shafa:{photo_id}", score, clean_url

        return True, f"shafa:{stem}", ORIGINAL_IMAGE_PRIORITY_SCORE, clean_url

    # 2. Проверка query-параметров ресайза
    kept_query_pairs = []
    query_dims = []
    has_resize_query = False

    for q_key, q_val in parse_qsl(parsed.query, keep_blank_values=True):
        q_key_low = q_key.lower()
        if q_key_low in RESIZE_QUERY_PARAM_NAMES:
            has_resize_query = True
            if q_key_low in DIMENSION_QUERY_PARAM_NAMES:
                wxh_match = re.fullmatch(r"(\d{2,4})[xX_](\d{2,4})", q_val.strip())
                if wxh_match:
                    qw = int(wxh_match.group(1))
                    qh = int(wxh_match.group(2))
                    if qw < min_size or qh < min_size:
                        return False, "", 0, ""
                    query_dims.append(qw)
                    query_dims.append(qh)
                elif re.fullmatch(r"\d{1,4}", q_val.strip()):
                    q_num = int(q_val.strip())
                    if q_num < min_size:
                        return False, "", 0, ""
                    query_dims.append(q_num)
        else:
            kept_query_pairs.append((q_key, q_val))

    # 3. Проверка сегментов пути и суффиксов размеров в имени файла
    canonical_path = parsed.path
    detected_score = None

    dir_size_match = re.search(r"/(\d{2,4})[xX](\d{2,4})(?=/)", canonical_path)
    if dir_size_match:
        dw = int(dir_size_match.group(1))
        dh = int(dir_size_match.group(2))
        if dw < min_size or dh < min_size:
            return False, "", 0, ""
        detected_score = dw * dh
        start_idx, end_idx = dir_size_match.span()
        canonical_path = canonical_path[:start_idx] + canonical_path[end_idx:]

    dir_part, file_part = os.path.split(canonical_path)
    stem, ext = os.path.splitext(file_part)

    file_wxh_match = re.fullmatch(r"(.+?)[_-](\d{2,4})[xX_](\d{2,4})", stem)
    if file_wxh_match:
        base_stem = file_wxh_match.group(1)
        fw = int(file_wxh_match.group(2))
        fh = int(file_wxh_match.group(3))
        if fw < min_size or fh < min_size:
            return False, "", 0, ""
        detected_score = fw * fh
        canonical_path = f"{dir_part}/{base_stem}{ext}"
    else:
        file_w_match = re.fullmatch(r"(.+?)[_-](\d{2,4})[wW]", stem)
        if file_w_match:
            base_stem = file_w_match.group(1)
            fw = int(file_w_match.group(2))
            if fw < min_size:
                return False, "", 0, ""
            detected_score = fw * fw
            canonical_path = f"{dir_part}/{base_stem}{ext}"

    if detected_score is None:
        if len(query_dims) >= 2:
            detected_score = query_dims[0] * query_dims[1]
        elif len(query_dims) == 1:
            detected_score = query_dims[0] * query_dims[0]
        elif has_resize_query:
            detected_score = ORIGINAL_IMAGE_PRIORITY_SCORE - 1
        else:
            detected_score = ORIGINAL_IMAGE_PRIORITY_SCORE

    normalized_canonical_path = re.sub(r"/{2,}", "/", canonical_path)
    canonical_query = urlencode(kept_query_pairs)
    if canonical_query:
        canonical_key = f"{host_lower}{normalized_canonical_path}?{canonical_query}"
    else:
        canonical_key = f"{host_lower}{normalized_canonical_path}"

    return True, canonical_key, detected_score, clean_url


def deduplicate_gallery_image_urls(
    photo_urls: list[str],
    min_size: int = IMAGE_HASH_MIN_SIZE_PX,
) -> list[str]:
    """
    Отфильтровывает мелкие иконки (< min_size px по параметрам URL)
    и дедуплицирует разные размеры одного и того же изображения,
    оставляя вариант с максимальным разрешением и сохраняя порядок галереи.
    """
    if not photo_urls:
        return []

    ordered_keys = []
    best_by_key = {}

    for raw_url in photo_urls:
        accepted, canonical_key, score, clean_url = _analyze_image_url(raw_url, min_size=min_size)
        if not accepted:
            continue

        if canonical_key not in best_by_key:
            ordered_keys.append(canonical_key)
            best_by_key[canonical_key] = (score, clean_url)
        else:
            prev_score, _prev_url = best_by_key[canonical_key]
            if score > prev_score:
                best_by_key[canonical_key] = (score, clean_url)

    deduplicated = []
    for key in ordered_keys:
        _score, chosen_url = best_by_key[key]
        deduplicated.append(chosen_url)

    return deduplicated


def extract_gallery_photo_urls_from_html(
    html: str,
    item_url: str = "",
    min_size: int = IMAGE_HASH_MIN_SIZE_PX,
) -> list[str]:
    """
    Извлекает список URL фотографий галереи из HTML карточки товара Shafa.ua:
    1) Основной путь — из window.__APOLLO_STATE__ (ProductDetails.photos).
    2) Резервный путь — из тегов <img> / meta og:image с фильтрацией иконок и дедупликацией размеров.
    """
    if not html or not isinstance(html, str):
        return []

    collected_urls = []

    # 1. Основной разбор через __APOLLO_STATE__
    try:
        apollo = extract_apollo_state_from_html(html)
        expected_id = _extract_item_id_from_url(item_url)
        prod_key = None

        if expected_id:
            candidate_key = f"ProductDetails:{expected_id}"
            if candidate_key in apollo:
                prod_key = candidate_key

        if not prod_key:
            for key in apollo:
                if str(key).startswith("ProductDetails:"):
                    prod_key = key
                    break

        if prod_key and isinstance(apollo.get(prod_key), dict):
            prod = apollo[prod_key]
            raw_photos = prod.get("photos")
            if isinstance(raw_photos, list):
                for photo_entry in raw_photos:
                    if not isinstance(photo_entry, dict):
                        continue
                    p_ref = photo_entry.get("__ref")
                    if p_ref and isinstance(apollo.get(p_ref), dict):
                        p_obj = apollo[p_ref]
                    else:
                        p_obj = photo_entry

                    raw_w = p_obj.get("width")
                    raw_h = p_obj.get("height")
                    if isinstance(raw_w, (int, float)) and raw_w > 0 and raw_w < min_size:
                        continue
                    if isinstance(raw_h, (int, float)) and raw_h > 0 and raw_h < min_size:
                        continue

                    candidates_for_photo = []
                    if p_obj.get("originalUrl"):
                        candidates_for_photo.append(p_obj["originalUrl"])
                    if p_obj.get("url"):
                        candidates_for_photo.append(p_obj["url"])
                    if p_obj.get("thumbnailUrl"):
                        candidates_for_photo.append(p_obj["thumbnailUrl"])

                    best_for_photo = deduplicate_gallery_image_urls(
                        candidates_for_photo,
                        min_size=min_size,
                    )
                    for best_url in best_for_photo:
                        collected_urls.append(best_url)
    except Exception:
        pass

    if collected_urls:
        return deduplicate_gallery_image_urls(collected_urls, min_size=min_size)

    # 2. Резервный разбор из HTML-разметки
    img_tags = re.findall(r"<img\b[^>]*>", html, flags=re.IGNORECASE)
    for tag in img_tags:
        tag_low = tag.lower()
        if "avatar" in tag_low or "logo" in tag_low or "icon" in tag_low:
            continue

        width_attr = re.search(r'\bwidth=["\']?(\d+)["\']?', tag, flags=re.IGNORECASE)
        if width_attr and int(width_attr.group(1)) < min_size:
            continue

        height_attr = re.search(r'\bheight=["\']?(\d+)["\']?', tag, flags=re.IGNORECASE)
        if height_attr and int(height_attr.group(1)) < min_size:
            continue

        srcset_match = re.search(r'\bsrcset=["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
        if srcset_match:
            srcset_parts = srcset_match.group(1).split(",")
            for part in srcset_parts:
                tokens = part.strip().split()
                if tokens:
                    collected_urls.append(tokens[0])

        src_match = re.search(r'\b(?:data-src|src)=["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
        if src_match:
            collected_urls.append(src_match.group(1))

    if not collected_urls:
        og_matches = re.findall(
            r'<meta\b[^>]*property=["\']og:image["\'][^>]*content=["\']([^"\']+)["\']',
            html,
            flags=re.IGNORECASE,
        )
        for og_url in og_matches:
            collected_urls.append(og_url)

    return deduplicate_gallery_image_urls(collected_urls, min_size=min_size)


def compute_image_phash_from_pil(
    img: Image.Image,
    min_size: int = IMAGE_HASH_MIN_SIZE_PX,
) -> str | None:
    """
    Вычисляет hex-строку pHash для объекта PIL.Image.
    Игнорирует мелкие изображения/иконки меньше min_size x min_size пикселей.
    """
    if img is None:
        return None

    width, height = img.size
    if width < min_size or height < min_size:
        return None

    working_img = img
    if working_img.mode not in ("RGB", "L"):
        working_img = working_img.convert("RGB")

    phash_obj = imagehash.phash(working_img)
    return str(phash_obj)


def compute_image_phash_from_bytes(
    raw_bytes: bytes,
    min_size: int = IMAGE_HASH_MIN_SIZE_PX,
    source_label: str = "",
) -> str | None:
    """Безопасно открывает изображение из байтов и возвращает hex pHash (или None при ошибке / < 200px)."""
    if not raw_bytes:
        return None

    try:
        stream = io.BytesIO(raw_bytes)
        with Image.open(stream) as img:
            img.load()
            return compute_image_phash_from_pil(img, min_size=min_size)
    except Exception as err:
        if source_label:
            logger.debug(f"Не удалось вычислить pHash изображения ({source_label}): {err}")
        return None


def compute_gallery_phashes_from_files(
    file_paths: list[str],
    min_size: int = IMAGE_HASH_MIN_SIZE_PX,
) -> list[str]:
    """Вычисляет дедуплицированный список hex-строк pHash по локальным путям фотографий."""
    if not file_paths:
        return []

    hashes = []
    seen_hashes = set()

    for path in file_paths:
        if not path or not os.path.isfile(path):
            continue
        try:
            with Image.open(path) as img:
                img.load()
                hex_hash = compute_image_phash_from_pil(img, min_size=min_size)
                if hex_hash and hex_hash not in seen_hashes:
                    seen_hashes.add(hex_hash)
                    hashes.append(hex_hash)
        except Exception as err:
            logger.warning(f"Ошибка вычисления pHash локального файла ({path}): {err}")

    return hashes


def _download_and_hash_single_photo(
    photo_url: str,
    active_session,
    timeout: int = HTTP_IMAGE_TIMEOUT,
    min_size: int = IMAGE_HASH_MIN_SIZE_PX,
) -> str | None:
    """Скачивает одно фото через общий requests.Session и вычисляет его hex pHash."""
    try:
        response = active_session.get(photo_url, timeout=timeout)
        if response.status_code != 200:
            logger.warning(
                f"Пропуск фото при расчёте pHash ({photo_url}): HTTP {response.status_code}"
            )
            return None

        return compute_image_phash_from_bytes(
            response.content,
            min_size=min_size,
            source_label=photo_url,
        )
    except Exception as err:
        logger.warning(f"Сетевая ошибка при скачивании фото для pHash ({photo_url}): {err}")
        return None


def compute_gallery_phashes_from_urls(
    photo_urls: list[str],
    session=None,
    timeout: int = HTTP_IMAGE_TIMEOUT,
    min_size: int = IMAGE_HASH_MIN_SIZE_PX,
) -> list[str]:
    """
    Параллельно скачивает фотографии галереи в память через общий requests.Session (Keep-Alive)
    и ThreadPoolExecutor(max_workers=6) без падения на 404 и сетевых ошибках,
    отбрасывает иконки < 200px, дедуплицирует размеры одного фото и возвращает список hex pHash.
    """
    dedup_urls = deduplicate_gallery_image_urls(photo_urls, min_size=min_size)
    if not dedup_urls:
        return []

    active_session = session
    if active_session is None:
        active_session = get_shared_http_session()

    hashes = []
    seen_hashes = set()
    futures = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        for photo_url in dedup_urls:
            future = executor.submit(
                _download_and_hash_single_photo,
                photo_url,
                active_session,
                timeout,
                min_size,
            )
            futures.append(future)

        for future in futures:
            hex_hash = future.result()
            if hex_hash and hex_hash not in seen_hashes:
                seen_hashes.add(hex_hash)
                hashes.append(hex_hash)

    return hashes


def fetch_item_gallery_phashes(
    item_url: str,
    session=None,
    timeout: int = HTTP_IMAGE_TIMEOUT,
    page_timeout: int = HTTP_PAGE_TIMEOUT,
    min_size: int = IMAGE_HASH_MIN_SIZE_PX,
) -> list[str]:
    """
    Получает список hex-строк pHash галереи товара по URL карточки товара (или прямому URL фото).
    Использует общий requests.Session() с HTTP Keep-Alive, если сессия не передана явно.
    Аккуратно обрабатывает 404 и сетевые ошибки без падения процесса.
    """
    if not item_url or not isinstance(item_url, str):
        return []

    clean_url = item_url.strip()
    if not clean_url:
        return []

    if os.path.isfile(clean_url):
        return compute_gallery_phashes_from_files([clean_url], min_size=min_size)

    active_session = session
    if active_session is None:
        active_session = get_shared_http_session()

    try:
        response = active_session.get(clean_url, timeout=page_timeout)
    except Exception as err:
        logger.warning(f"Сетевая ошибка загрузки страницы товара для pHash ({clean_url}): {err}")
        return []

    if response.status_code != 200:
        logger.warning(
            f"Страница товара недоступна при расчёте pHash ({clean_url}): HTTP {response.status_code}"
        )
        return []

    headers = getattr(response, "headers", None)
    content_type = ""
    if isinstance(headers, dict):
        content_type = str(headers.get("Content-Type", "") or "").lower()
    elif headers is not None and hasattr(headers, "get"):
        content_type = str(headers.get("Content-Type", "") or "").lower()

    if content_type.startswith("image/"):
        accepted, _key, _score, _norm = _analyze_image_url(clean_url, min_size=min_size)
        if not accepted:
            return []
        direct_hash = compute_image_phash_from_bytes(
            response.content,
            min_size=min_size,
            source_label=clean_url,
        )
        if direct_hash:
            return [direct_hash]
        return []

    html_text = getattr(response, "text", "") or ""
    photo_urls = extract_gallery_photo_urls_from_html(
        html_text,
        item_url=clean_url,
        min_size=min_size,
    )
    if photo_urls:
        return compute_gallery_phashes_from_urls(
            photo_urls,
            session=active_session,
            timeout=timeout,
            min_size=min_size,
        )

    # Резерв: если передан прямой URL картинки, но сервер/мок не вернул заголовок Content-Type
    raw_content = getattr(response, "content", b"")
    if raw_content and "<html" not in html_text.lower() and "__apollo_state__" not in html_text.lower():
        accepted, _key, _score, _norm = _analyze_image_url(clean_url, min_size=min_size)
        if accepted:
            direct_hash = compute_image_phash_from_bytes(
                raw_content,
                min_size=min_size,
                source_label=clean_url,
            )
            if direct_hash:
                return [direct_hash]

    return []


def get_gallery_phashes(
    url_or_urls,
    session=None,
    timeout: int = HTTP_IMAGE_TIMEOUT,
    page_timeout: int = HTTP_PAGE_TIMEOUT,
    min_size: int = IMAGE_HASH_MIN_SIZE_PX,
) -> list[str]:
    """
    Универсальная точка входа для получения списка hex-строк pHash галереи товара:
    - по URL карточки товара (str),
    - по прямому URL изображения (str),
    - по списку URL фотографий (list/tuple/set).
    """
    if not url_or_urls:
        return []

    if isinstance(url_or_urls, (list, tuple, set)):
        url_list = list(url_or_urls)
        return compute_gallery_phashes_from_urls(
            url_list,
            session=session,
            timeout=timeout,
            min_size=min_size,
        )

    if isinstance(url_or_urls, str):
        return fetch_item_gallery_phashes(
            url_or_urls,
            session=session,
            timeout=timeout,
            page_timeout=page_timeout,
            min_size=min_size,
        )

    return []


def _parse_unique_hashes(raw_hashes) -> list:
    """Преобразует список hex-строк в список уникальных объектов ImageHash."""
    if not raw_hashes:
        return []

    parsed_list = []
    seen_hex = set()

    for raw_val in raw_hashes:
        if raw_val is None:
            continue
        if isinstance(raw_val, imagehash.ImageHash):
            hex_key = str(raw_val).strip().lower()
            if hex_key and hex_key not in seen_hex:
                seen_hex.add(hex_key)
                parsed_list.append(raw_val)
            continue

        if not isinstance(raw_val, str):
            continue

        clean_hex = raw_val.strip().lower()
        if not clean_hex or clean_hex in seen_hex:
            continue

        try:
            hash_obj = imagehash.hex_to_hash(clean_hex)
            seen_hex.add(clean_hex)
            parsed_list.append(hash_obj)
        except Exception:
            continue

    return parsed_list


def _count_max_bipartite_matches(num_left: int, adjacency: dict[int, list[int]]) -> int:
    """
    Находит максимальное число непересекающихся пар 1-к-1 между фото галереи A и фото галереи B,
    чтобы одно и то же фото не засчитывалось дважды при правиле 2x <= 12.
    """
    matched_right = {}

    def try_augment(left_idx: int, visited_right: set) -> bool:
        neighbors = adjacency.get(left_idx, [])
        for right_idx in neighbors:
            if right_idx in visited_right:
                continue
            visited_right.add(right_idx)
            prev_left = matched_right.get(right_idx)
            if prev_left is None or try_augment(prev_left, visited_right):
                matched_right[right_idx] = left_idx
                return True
        return False

    total_matches = 0
    for left_idx in range(num_left):
        visited = set()
        if try_augment(left_idx, visited):
            total_matches += 1

    return total_matches


def hamming_distance(hash_a: str, hash_b: str) -> int | None:
    """Вычисляет Хэммингову дистанцию между двумя hex-строками pHash."""
    if not hash_a or not hash_b:
        return None
    try:
        obj_a = imagehash.hex_to_hash(str(hash_a).strip().lower())
        obj_b = imagehash.hex_to_hash(str(hash_b).strip().lower())
        return int(obj_a - obj_b)
    except Exception:
        return None


def is_strict_strong_phash_match(
    hashes_a_count: int,
    hashes_b_count: int,
    strong_matches: int,
    min_distance: int | None,
    min_strong_pairs: int = PHASH_STRONG_MIN_MATCHES,
    single_photo_max_distance: int = PHASH_SINGLE_PHOTO_MAX_DISTANCE,
    strong_max_min_distance: int = PHASH_STRONG_MAX_MIN_DISTANCE,
) -> bool:
    """
    Единая строгая проверка strong_phash_match для Прохода 1 и Прохода 2:
    - минимум min_strong_pairs (2) независимые пары с dist <= PHASH_STRONG_DISTANCE_THRESHOLD (8)
      И min_distance <= strong_max_min_distance (6), ИЛИ
    - 1 пара с dist <= single_photo_max_distance (4), только если в одной из галерей всего 1 хеш.
    """
    if strong_matches >= min_strong_pairs:
        if min_distance is not None and min_distance <= strong_max_min_distance:
            return True

    if hashes_a_count == 1 or hashes_b_count == 1:
        if strong_matches >= 1 and min_distance is not None:
            if min_distance <= single_photo_max_distance:
                return True

    return False


def are_galleries_matching(
    hashes_a: list[str],
    hashes_b: list[str],
    strong_threshold: int = PHASH_STRONG_DISTANCE_THRESHOLD,
    medium_threshold: int = PHASH_MEDIUM_DISTANCE_THRESHOLD,
    medium_min_matches: int = PHASH_MEDIUM_MIN_MATCHES,
    medium_max_min_distance: int = PHASH_MEDIUM_MAX_MIN_DISTANCE,
    strong_max_min_distance: int = PHASH_STRONG_MAX_MIN_DISTANCE,
) -> GalleryMatchResult:
    """
    Сравнивает каждый хеш из hashes_a с каждым хешем из hashes_b по Хэмминговой дистанции.
    Правило совпадения галерей:
    - strong_phash_match: минимум 2 независимые пары с dist <= 8 (strong_threshold)
      и min_distance <= 6 (strong_max_min_distance),
      ИЛИ 1 пара с dist <= 4, только если хотя бы в одной из галерей всего 1 хеш;
    - double_medium_phash_match: минимум 3 независимые пары с dist <= 10 (medium_threshold)
      и min_distance <= 6 (medium_max_min_distance).
    """
    parsed_a = _parse_unique_hashes(hashes_a)
    parsed_b = _parse_unique_hashes(hashes_b)

    if not parsed_a or not parsed_b:
        return GalleryMatchResult(
            is_match=False,
            min_distance=None,
            strong_matches=0,
            medium_matches=0,
            raw_strong_pairs=0,
            raw_medium_pairs=0,
            reason="empty_gallery",
        )

    min_distance = None
    raw_strong_pairs = 0
    raw_medium_pairs = 0
    strong_adj = {}
    medium_adj = {}

    for idx_a, hash_obj_a in enumerate(parsed_a):
        strong_adj[idx_a] = []
        medium_adj[idx_a] = []
        for idx_b, hash_obj_b in enumerate(parsed_b):
            dist = int(hash_obj_a - hash_obj_b)
            if min_distance is None or dist < min_distance:
                min_distance = dist

            if dist <= strong_threshold:
                raw_strong_pairs += 1
                strong_adj[idx_a].append(idx_b)

            if dist <= medium_threshold:
                raw_medium_pairs += 1
                medium_adj[idx_a].append(idx_b)

    strong_matches = _count_max_bipartite_matches(len(parsed_a), strong_adj)
    medium_matches = _count_max_bipartite_matches(len(parsed_a), medium_adj)

    if is_strict_strong_phash_match(
        len(parsed_a),
        len(parsed_b),
        strong_matches,
        min_distance,
        strong_max_min_distance=strong_max_min_distance,
    ):
        return GalleryMatchResult(
            is_match=True,
            min_distance=min_distance,
            strong_matches=strong_matches,
            medium_matches=medium_matches,
            raw_strong_pairs=raw_strong_pairs,
            raw_medium_pairs=raw_medium_pairs,
            reason="strong_phash_match",
        )

    if medium_matches >= medium_min_matches:
        if min_distance is not None and min_distance <= medium_max_min_distance:
            return GalleryMatchResult(
                is_match=True,
                min_distance=min_distance,
                strong_matches=strong_matches,
                medium_matches=medium_matches,
                raw_strong_pairs=raw_strong_pairs,
                raw_medium_pairs=raw_medium_pairs,
                reason="double_medium_phash_match",
            )

    return GalleryMatchResult(
        is_match=False,
        min_distance=min_distance,
        strong_matches=strong_matches,
        medium_matches=medium_matches,
        raw_strong_pairs=raw_strong_pairs,
        raw_medium_pairs=raw_medium_pairs,
        reason="no_phash_match",
    )
