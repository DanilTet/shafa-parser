"""
Единый модуль нормализации, распознавания типов одежды, размеров, цен
и многофакторного сопоставления товаров Shafa.ua.

Используется одновременно в:
- защите от перевыставлений при сканировании (ProfileStore.upsert_scanned_items);
- автосверке с личным кабинетом (ProfileStore.reconcile_listings);
- аудите проданных товаров (SoldChecker.find_relisted_donor_item и match_missing_items).
"""
import difflib
import re

from src.config import (
    AUDIT_FUZZY_TITLE_THRESHOLD,
    AUDIT_SLUG_WORDS_THRESHOLD,
    PRICE_MAX_DIFF_RATIO,
    RELIST_FUZZY_TITLE_THRESHOLD,
    RELIST_SLUG_OVERLAP_THRESHOLD,
    RELIST_TITLE_WORDS_THRESHOLD,
)
from src.dictionaries import (
    GARMENT_TYPES,
    LETTER_SIZES,
    SHAFA_SERVICE_BADGE_WORDS,
    STOP_WORDS,
)

SLUG_SERVICE_WORDS = {
    "rezerv",
    "prodano",
    "bron",
    "zapovneno",
    "zapovnena",
    "chernovik",
    "chernetka",
}

UNISEX_GENDER_PREFIXES = (
    "унісекс",
    "унисекс",
    "unisex",
    "uniseks",
)

MALE_GENDER_PREFIXES = (
    "чоловіч",
    "cholovich",
    "мужск",
    "muzhsk",
)

MALE_GENDER_EXACT_TOKENS = {
    "men",
    "mens",
}

FEMALE_GENDER_PREFIXES = (
    "жіноч",
    "zhinoch",
    "женск",
    "zhensk",
)

FEMALE_GENDER_EXACT_TOKENS = {
    "women",
    "womens",
}

POPULAR_BRAND_ALIASES = {
    "marks_spencer": (
        "marks & spencer",
        "marks spencer",
        "m&s collection",
        "m&s man",
        "ms collection",
        "m&s",
        "blue harbour",
        "autograph",
        "per una",
        "ms",
    ),
    "ff": (
        "tailoring by ff",
        "f&f",
        "ff",
    ),
    "levis": (
        "levi's",
        "levi’s",
        "levi_s",
        "levis",
    ),
    "hm": (
        "h&m",
        "divided",
        "hm",
    ),
    "ca": (
        "c&a",
        "ca",
    ),
    "next": (
        "next signature",
        "next",
    ),
    "ralph_lauren": (
        "polo ralph lauren",
        "ralph lauren",
    ),
    "tommy_hilfiger": ("tommy hilfiger",),
    "charles_tyrwhitt": ("charles tyrwhitt",),
    "burton": ("burton",),
    "twisted_tailor": ("twisted tailor",),
    "moss": ("moss",),
    "french_connection": (
        "french connection",
        "fcuk",
    ),
    "ted_baker": ("ted baker",),
    "hugo_boss": (
        "hugo boss",
        "boss",
    ),
    "zara": ("zara",),
    "uniqlo": ("uniqlo",),
    "massimo_dutti": ("massimo dutti",),
    "primark": ("primark",),
    "shein": ("shein",),
    "asos": ("asos",),
    "yours": ("yours",),
    "george": ("george",),
    "new_look": ("new look",),
    "river_island": ("river island",),
    "topshop": ("topshop",),
    "topman": ("topman",),
    "mango": ("mango",),
    "bershka": ("bershka",),
    "pull_bear": (
        "pull&bear",
        "pull bear",
    ),
    "stradivarius": ("stradivarius",),
    "reserved": ("reserved",),
    "adidas": ("adidas",),
    "nike": ("nike",),
    "puma": ("puma",),
    "reebok": ("reebok",),
    "columbia": ("columbia",),
    "the_north_face": ("the north face",),
    "lacoste": ("lacoste",),
    "calvin_klein": ("calvin klein",),
    "diesel": ("diesel",),
    "wrangler": ("wrangler",),
    "lee": ("lee",),
    "gap": ("gap",),
    "esprit": ("esprit",),
    "s_oliver": (
        "s.oliver",
        "s oliver",
    ),
    "tom_tailor": ("tom tailor",),
    "jack_jones": (
        "jack & jones",
        "jack jones",
    ),
    "selected": ("selected",),
    "only": ("only",),
    "vero_moda": ("vero moda",),
    "vila": ("vila",),
    "cos": ("cos",),
    "monki": ("monki",),
    "weekday": ("weekday",),
    "arket": ("arket",),
    "hollister": ("hollister",),
    "abercrombie": ("abercrombie",),
    "gant": ("gant",),
    "barbour": ("barbour",),
    "ben_sherman": ("ben sherman",),
    "fred_perry": ("fred perry",),
    "superdry": ("superdry",),
    "allsaints": (
        "all saints",
        "allsaints",
    ),
    "karen_millen": ("karen millen",),
    "hobbs": ("hobbs",),
    "whistles": ("whistles",),
    "phase_eight": ("phase eight",),
    "monsoon": ("monsoon",),
    "accessorize": ("accessorize",),
    "oasis": ("oasis",),
    "warehouse": ("warehouse",),
    "wallis": ("wallis",),
    "dorothy_perkins": ("dorothy perkins",),
    "evans": ("evans",),
    "boohoo": ("boohoo",),
    "prettylittlething": ("prettylittlething",),
    "missguided": ("missguided",),
    "nasty_gal": ("nasty gal",),
    "collusion": ("collusion",),
}


def _build_brand_alias_regex(alias: str) -> re.Pattern:
    """Строит регулярное выражение со строгими границами токенов/фраз для алиаса бренда."""
    parts = alias.lower().split()
    regex_pieces = []
    for part in parts:
        if part == "&":
            regex_pieces.append(r"[\s\-_]*&[\s\-_]*")
        else:
            if "&" in part:
                sub_parts = part.split("&")
                escaped_subs = []
                for sub in sub_parts:
                    escaped_subs.append(re.escape(sub))
                piece = r"\s*&\s*".join(escaped_subs)
            else:
                piece = re.escape(part)
            if regex_pieces and not regex_pieces[-1].endswith(r"[\s\-_]*"):
                regex_pieces.append(r"[\s\-_]+")
            regex_pieces.append(piece)

    body = "".join(regex_pieces)
    pattern_str = r"(?<![a-zа-яіїєґ0-9])" + body + r"(?![a-zа-яіїєґ0-9])"
    return re.compile(pattern_str, flags=re.IGNORECASE)


def _compile_popular_brand_patterns() -> list[tuple[str, list[re.Pattern]]]:
    compiled = []
    for canonical_brand, aliases in POPULAR_BRAND_ALIASES.items():
        patterns = []
        for alias in aliases:
            patterns.append(_build_brand_alias_regex(alias))
        compiled.append((canonical_brand, patterns))
    return compiled


COMPILED_BRAND_PATTERNS = _compile_popular_brand_patterns()


def is_valid_item_title(title: str) -> bool:
    """
    Проверяет, что заголовок товара не пустой и не является
    служебной плашкой Шафы ('РЕЗЕРВ', 'ПРОДАНО', 'ТОП', 'Заповнено на 96%' и т.п.).
    """
    if not title:
        return False
    if not isinstance(title, str):
        return False

    cleaned = title.strip()
    if not cleaned:
        return False

    lower_val = cleaned.lower()
    if lower_val in SHAFA_SERVICE_BADGE_WORDS:
        return False
    if lower_val == "топ":
        return False
    if lower_val.startswith("заповнено"):
        return False
    if re.fullmatch(r"-?\d+\s*%", lower_val):
        return False

    return True


def clean_item_title(title: str) -> str:
    """
    Очищает заголовок от служебных плашек ('РЕЗЕРВ', 'ПРОДАНО', 'БРОНЬ', 'Заповнено на 96%' и др.).
    Если заголовок состоит только из служебных слов — возвращает пустую строку.
    """
    if not title:
        return ""
    if not isinstance(title, str):
        return ""

    raw_lines = title.split("\n")
    valid_lines = []
    for raw_line in raw_lines:
        candidate = raw_line.strip()
        if not candidate:
            continue
        if not is_valid_item_title(candidate):
            continue
        valid_lines.append(candidate)

    if not valid_lines:
        return ""

    joined = " ".join(valid_lines)
    joined = re.sub(r"(?i)\bзаповнено(?:\s+на)?\s*\d*\s*%?", " ", joined)

    tokens = re.split(r"(\s+)", joined)
    filtered_parts = []
    for token in tokens:
        if not token.strip():
            filtered_parts.append(token)
            continue
        stripped_word = re.sub(r"^[^a-zA-Zа-яА-ЯіІїЇєЄґҐ0-9]+|[^a-zA-Zа-яА-ЯіІїЇєЄґҐ0-9]+$", "", token)
        if stripped_word.lower() in SHAFA_SERVICE_BADGE_WORDS:
            continue
        filtered_parts.append(token)

    result = "".join(filtered_parts)
    result = re.sub(r"\s+", " ", result).strip()
    result = result.strip(" -–—|,.;:!?[]()")

    if not is_valid_item_title(result):
        return ""

    return result


def extract_raw_slug(url_or_slug: str) -> str:
    """
    Безопасно извлекает товарный слаг из URL вида /<id>-<slug> или из чистого слага.
    Для коротких URL без слага (/uk/p/123, /my/901) возвращает пустую строку.
    """
    if not url_or_slug:
        return ""

    text = str(url_or_slug).strip()
    if not text:
        return ""

    match = re.search(r"/\d+-([a-zA-Z0-9_-]+)", text)
    if match:
        return match.group(1)

    if "://" in text or "/" in text:
        return ""

    cleaned_bare = re.sub(r"^\d+-", "", text)
    return cleaned_bare


def normalize_slug(url_or_slug: str) -> str:
    """
    Извлекает и нормализует слаг товара (удаляет ID, служебные слова и спецсимволы).
    """
    raw_slug = extract_raw_slug(url_or_slug)
    if not raw_slug:
        return ""

    raw_parts = re.findall(r"[a-z0-9]+", raw_slug.lower())
    clean_parts = []
    for part in raw_parts:
        if part in SLUG_SERVICE_WORDS:
            continue
        clean_parts.append(part)

    return "".join(clean_parts)


def normalize_title(title: str) -> str:
    """
    Нормализует заголовок для сравнения с предварительной фильтрацией служебных слов ('РЕЗЕРВ' и др.).
    """
    cleaned = clean_item_title(title)
    if not cleaned:
        return ""
    return re.sub(r"[^a-zA-Zа-яА-ЯіІїЇєЄґҐ0-9]", "", cleaned.lower())


def extract_slug_words(url_or_slug: str) -> set[str]:
    """Извлекает значимые слова (длиной >= 3 символов, без стоп-слов) из слага товара."""
    raw_slug = extract_raw_slug(url_or_slug)
    if not raw_slug:
        return set()

    found_words = re.findall(r"[a-zA-Z0-9]{3,}", raw_slug.lower())
    result = set()
    for word in found_words:
        if word in STOP_WORDS:
            continue
        if word in SLUG_SERVICE_WORDS:
            continue
        result.add(word)
    return result


def extract_title_words(title: str) -> set[str]:
    """Извлекает значимые слова (кириллица + латиница, без стоп-слов и плашек) из заголовка."""
    cleaned = clean_item_title(title)
    if not cleaned:
        return set()

    found_words = re.findall(r"[a-zA-Zа-яА-ЯіІїЇєЄґҐ0-9]{3,}", cleaned.lower())
    result = set()
    for word in found_words:
        if word in STOP_WORDS:
            continue
        if word in SHAFA_SERVICE_BADGE_WORDS:
            continue
        result.add(word)
    return result


def _match_garment_type_in_text(text: str) -> str | None:
    """Ищет тип одежды по целым токенам текста согласно приоритету GARMENT_TYPES."""
    if not text:
        return None

    prepared = str(text).lower().replace("t-shirt", "tshirt")
    tokens = set(re.findall(r"[a-zа-яіїєґ0-9]+", prepared))
    if not tokens:
        return None

    for gtype, keywords in GARMENT_TYPES.items():
        for kw in keywords:
            if kw in tokens:
                return gtype

    return None


def _strip_compound_url_categories(text: str) -> str:
    """
    Убирает составные родительские разделы URL вида '/rubashki-i-bluzy/' или '/futbolki-i-mayki/',
    чтобы первое слово родительской папки не перебивало реальную подкатегорию товара.
    """
    return re.sub(r"/[a-z]+-(?:i|ta)-[a-z-]+(?=/)" , "/", text, flags=re.IGNORECASE)


def detect_garment_type(text: str) -> str | None:
    """Определяет тип одежды (GARMENT_TYPES) по заголовку и/или URL товара."""
    if not text:
        return None

    raw = str(text)
    slug_match = re.search(r"/\d+-([a-zA-Z0-9_-]+)", raw)
    if slug_match:
        slug_part = slug_match.group(1)
        non_url_part = re.sub(r"https?://\S+", " ", raw)
        primary_type = _match_garment_type_in_text(f"{slug_part} {non_url_part}")
        if primary_type is not None:
            return primary_type

    cleaned_url_text = _strip_compound_url_categories(raw)
    return _match_garment_type_in_text(cleaned_url_text)


def detect_item_garment_type(item: dict) -> str | None:
    """
    Определяет тип одежды для словаря товара:
    сначала по очищенному заголовку и слагу товара, затем по пути URL.
    """
    if not item:
        return None

    clean_title = clean_item_title(item.get("title", ""))
    raw_slug = extract_raw_slug(item.get("slug") or item.get("url", ""))

    primary_text = f"{clean_title} {raw_slug}".strip()
    primary_type = _match_garment_type_in_text(primary_text)
    if primary_type is not None:
        return primary_type

    url = str(item.get("url", ""))
    if url:
        return detect_garment_type(url)

    return None


def extract_item_sizes(text: str) -> set[str]:
    """Извлекает нормализованные размеры (международные, джинсовые, числовые) из текста."""
    if not text:
        return set()

    s = str(text).lower()
    found = set()

    # 1. Буквенные размеры (отдельные токены, исключая притяжательное 's в Levi's и бренды H&M / M&S)
    # Склеиваем размеры с пробелом/дефисом вида '2 xl', '3 xl', '4 xl', '5 xl' -> '2xl'..'5xl',
    # чтобы '3 xl 54' определялся как 3xl ('xxxl'), а не как обычный 'xl'.
    s_for_letters = re.sub(r"[a-z0-9]['’`]s\b", " ", s)
    s_for_letters = re.sub(r"\b[a-z]\s*&\s*[a-z]\b", " ", s_for_letters)
    s_for_letters = re.sub(r"\b([2-5])[\s\-_]+xl\b", r"\1xl", s_for_letters)
    tokens = re.split(r"[^a-z0-9]", s_for_letters)
    for t in tokens:
        if t in LETTER_SIZES:
            found.add(LETTER_SIZES[t])

    # 2. Джинсовые W-размеры (например: w30, w32, 30w, 32w, 30w30l)
    w_matches = re.findall(r"(?:w(\d{2})|(\d{2})w)", s)
    for m in w_matches:
        val = m[0]
        if not val:
            val = m[1]
        num_val = int(val)
        if 24 <= num_val <= 46:
            found.add(f"w{val}")

    # 3. Числовые размеры после 'розмір'/'size'/etc
    num_matches = re.findall(r"(?:розмір|rozmir|size|р\.?)\s*[:\-]?\s*(\d{2})\b", s)
    for n in num_matches:
        num_val = int(n)
        if 32 <= num_val <= 64:
            found.add(f"num_{n}")

    return found


def parse_price_value(raw_price) -> float | None:
    """
    Корректно разбирает цену из строки или числа.
    Поддерживает разделители тысяч ('1.200 грн', '1 200', '1,200 грн')
    и копейки ('350.50 грн', '350,50', '1.200,50 грн'), не превращая '1.200' в 1.2.
    """
    if raw_price is None:
        return None

    if isinstance(raw_price, (int, float)):
        val = float(raw_price)
        if val > 0:
            return val
        return None

    text = str(raw_price).strip()
    if not text:
        return None

    match = re.search(r"\d(?:[\d\s.,\u00a0]*\d)?", text)
    if not match:
        return None

    num_str = re.sub(r"[\s\u00a0]+", "", match.group(0))
    if not num_str:
        return None

    has_dot = "." in num_str
    has_comma = "," in num_str

    if has_dot and has_comma:
        last_dot = num_str.rfind(".")
        last_comma = num_str.rfind(",")
        if last_dot > last_comma:
            last_sep = last_dot
        else:
            last_sep = last_comma

        left_part = re.sub(r"[.,]", "", num_str[:last_sep])
        right_part = re.sub(r"[.,]", "", num_str[last_sep + 1:])
        if len(right_part) == 3:
            normalized = left_part + right_part
        else:
            normalized = left_part + "." + right_part
    elif has_dot or has_comma:
        if has_dot:
            sep = "."
        else:
            sep = ","
        parts = num_str.split(sep)
        if len(parts) > 2:
            normalized = "".join(parts)
        else:
            left_part = parts[0]
            right_part = parts[1]
            if len(right_part) == 3 and left_part != "0":
                normalized = left_part + right_part
            else:
                normalized = left_part + "." + right_part
    else:
        normalized = num_str

    try:
        value = float(normalized)
    except ValueError:
        return None

    if value <= 0:
        return None

    return value


def check_price_proximity(p1_str, p2_str, max_ratio: float = PRICE_MAX_DIFF_RATIO) -> bool:
    """
    Проверяет, не отличается ли цена двух товаров сильнее допустимого порога (по умолчанию 35%).
    Если у одного из товаров цена отсутствует — не блокирует сопоставление.
    """
    p1 = parse_price_value(p1_str)
    p2 = parse_price_value(p2_str)
    if p1 is None or p2 is None:
        return True

    max_price = max(p1, p2)
    diff = abs(p1 - p2) / max_price
    return diff <= max_ratio


def compare_items(
    item_a: dict,
    item_b: dict,
    mode: str = "relist",
    allow_cached_my_id: bool = False,
) -> tuple[bool, float, str]:
    """
    Единый алгоритм многофакторного сравнения двух товаров:
    1. Обязательная проверка совместимости типа одежды (GARMENT_TYPES).
    2. Опциональная проверка сохраненного my_item_id (для аудита кабинета).
    3. Проверка совместимости размеров (если указаны у обоих).
    4. Проверка близости цены.
    5. Точное и нечёткое сравнение нормализованных слагов и очищенных заголовков.

    Параметр mode: 'relist' | 'reconcile' | 'audit'.
    Возвращает (is_match: bool, score: float, reason: str).
    """
    if not item_a or not item_b:
        return False, 0.0, "empty_item"

    # 1. Обязательная проверка типа одежды (GARMENT_TYPES)
    type_a = detect_item_garment_type(item_a)
    type_b = detect_item_garment_type(item_b)
    if type_a is not None and type_b is not None and type_a != type_b:
        return False, 0.0, "different_garment_type"

    # 2. Проверка конфликта пола (male vs female; unisex и неопределённый пол не блокируются)
    gender_a = detect_item_gender(item_a)
    gender_b = detect_item_gender(item_b)
    if gender_a is not None and gender_b is not None and gender_a != gender_b:
        return False, 0.0, "different_genders"

    # 3. Проверка уже привязанного my_item_id (с защитой по типу одежды и полу выше)
    if allow_cached_my_id:
        saved_my_id = item_a.get("my_item_id")
        candidate_id = item_b.get("item_id")
        if saved_my_id and candidate_id and str(saved_my_id) == str(candidate_id):
            return True, 1.0, "cached_id"

    slug_source_a = item_a.get("slug") or item_a.get("url", "")
    slug_source_b = item_b.get("slug") or item_b.get("url", "")

    raw_slug_a = extract_raw_slug(slug_source_a)
    raw_slug_b = extract_raw_slug(slug_source_b)

    clean_title_a = clean_item_title(item_a.get("title", ""))
    clean_title_b = clean_item_title(item_b.get("title", ""))

    # 3. Проверка размеров (если оба содержат размеры и они не пересекаются — разные вещи)
    sizes_a = extract_item_sizes(f"{raw_slug_a} {clean_title_a}")
    sizes_b = extract_item_sizes(f"{raw_slug_b} {clean_title_b}")
    if sizes_a and sizes_b:
        common_sizes = sizes_a.intersection(sizes_b)
        if not common_sizes:
            return False, 0.0, "different_sizes"

    # 4. Проверка близости цены
    price_a = item_a.get("price")
    price_b = item_b.get("price")
    if not check_price_proximity(price_a, price_b, max_ratio=PRICE_MAX_DIFF_RATIO):
        return False, 0.0, "wildly_different_price"

    # Пороги в зависимости от режима
    if mode == "audit":
        slug_words_threshold = AUDIT_SLUG_WORDS_THRESHOLD
        fuzzy_title_threshold = AUDIT_FUZZY_TITLE_THRESHOLD
        title_words_threshold = AUDIT_FUZZY_TITLE_THRESHOLD
    else:
        slug_words_threshold = RELIST_SLUG_OVERLAP_THRESHOLD
        fuzzy_title_threshold = RELIST_FUZZY_TITLE_THRESHOLD
        title_words_threshold = RELIST_TITLE_WORDS_THRESHOLD

    # 5. Точное совпадение нормализованного слага
    slug_a_norm = normalize_slug(slug_source_a)
    slug_b_norm = normalize_slug(slug_source_b)
    if slug_a_norm and slug_b_norm and len(slug_a_norm) > 3 and slug_a_norm == slug_b_norm:
        return True, 1.0, "exact_slug"

    # 6. Точное совпадение нормализованного заголовка (уже без 'РЕЗЕРВ' и служебных плашек)
    title_a_norm = normalize_title(clean_title_a)
    title_b_norm = normalize_title(clean_title_b)
    if title_a_norm and title_b_norm and len(title_a_norm) > 3 and title_a_norm == title_b_norm:
        return True, 1.0, "exact_title"

    # Для частичных и нечётких совпадений: если у одного товара тип одежды распознан,
    # а у другого отсутствует вовсе — не склеиваем во избежание ложных срабатываний.
    if (type_a is not None and type_b is None) or (type_a is None and type_b is not None):
        return False, 0.0, "different_garment_type"

    # 7. Вхождение длинного специфичного слага (усечение длины URL Шафой или дописка в конце)
    if slug_a_norm and slug_b_norm:
        min_slug_len = min(len(slug_a_norm), len(slug_b_norm))
        max_slug_len = max(len(slug_a_norm), len(slug_b_norm))
        if min_slug_len >= 14 and max_slug_len > 0:
            if slug_a_norm in slug_b_norm or slug_b_norm in slug_a_norm:
                sub_ratio = min_slug_len / max_slug_len
                if sub_ratio >= slug_words_threshold:
                    return True, 0.95, "substring_slug"

    # 8. Пересечение значимых слов в слаге (бренды, модели)
    words_slug_a = extract_slug_words(slug_source_a)
    words_slug_b = extract_slug_words(slug_source_b)
    if words_slug_a and words_slug_b:
        common_slug = words_slug_a.intersection(words_slug_b)
        if len(common_slug) >= 2:
            score = len(common_slug) / min(len(words_slug_a), len(words_slug_b))
            if score >= slug_words_threshold:
                return True, score, f"slug_overlap_{int(score * 100)}"

    # 9. Нечёткое совпадение очищенных названий (Fuzzy SequenceMatcher)
    if title_a_norm and title_b_norm and len(title_a_norm) > 8 and len(title_b_norm) > 8:
        ratio = difflib.SequenceMatcher(None, title_a_norm, title_b_norm).ratio()
        if ratio >= fuzzy_title_threshold:
            return True, ratio, f"fuzzy_title_{int(ratio * 100)}"

    # 10. Пересечение значимых слов в очищенном названии (кириллица + латиница)
    words_title_a = extract_title_words(clean_title_a)
    words_title_b = extract_title_words(clean_title_b)
    if words_title_a and words_title_b:
        common_title = words_title_a.intersection(words_title_b)
        if len(common_title) >= 2:
            min_words = min(len(words_title_a), len(words_title_b))
            score = len(common_title) / min_words
            if score >= title_words_threshold:
                return True, score, f"title_words_{int(score * 100)}"

    return False, 0.0, "no_match"


def is_relisted_match(item_a: dict, item_b: dict) -> tuple[bool, float, str]:
    """
    Проверяет, является ли item_b перевыставленной донором версией item_a.
    Возвращает (is_match: bool, score: float, reason: str).
    """
    return compare_items(item_a, item_b, mode="relist", allow_cached_my_id=False)


def detect_gender(text: str) -> str | None:
    """
    Извлекает пол товара ('male' | 'female' | None) из заголовка или URL.
    Если явно указано унісекс/unisex, присутствуют оба пола или пол не определён — возвращает None.
    """
    if not text:
        return None

    tokens = re.findall(r"[a-zа-яіїєґ0-9]+", str(text).lower())
    if not tokens:
        return None

    has_male = False
    has_female = False

    for token in tokens:
        for unisex_prefix in UNISEX_GENDER_PREFIXES:
            if token.startswith(unisex_prefix):
                return None

        if token in MALE_GENDER_EXACT_TOKENS:
            has_male = True
        else:
            for male_prefix in MALE_GENDER_PREFIXES:
                if token.startswith(male_prefix):
                    has_male = True
                    break

        if token in FEMALE_GENDER_EXACT_TOKENS:
            has_female = True
        else:
            for female_prefix in FEMALE_GENDER_PREFIXES:
                if token.startswith(female_prefix):
                    has_female = True
                    break

    if has_male and has_female:
        return None
    if has_male:
        return "male"
    if has_female:
        return "female"
    return None


def detect_item_gender(item: dict) -> str | None:
    """
    Определяет пол товара ('male' | 'female' | None) по заголовку, слагу и URL.
    При отсутствии явного пола в основных полях дополнительно проверяет my_item_url.
    """
    if not item:
        return None

    clean_title = clean_item_title(item.get("title", ""))
    raw_slug = str(item.get("slug", "") or "")
    item_url = str(item.get("url", "") or "")
    primary_text = f"{clean_title} {raw_slug} {item_url}".strip()

    primary_gender = detect_gender(primary_text)
    if primary_gender is not None:
        return primary_gender

    my_item_url = str(item.get("my_item_url", "") or "")
    if my_item_url:
        return detect_gender(my_item_url)

    return None


def detect_brand(text: str) -> str | None:
    """
    Извлекает канонический ключ популярного бренда из текста (заголовок / слаг).
    Если найдено 0 или более 1 разного бренда — возвращает None.
    """
    if not text:
        return None

    lower_text = str(text).lower()
    matched_brands = set()

    for canonical_brand, patterns in COMPILED_BRAND_PATTERNS:
        for pattern in patterns:
            if pattern.search(lower_text):
                matched_brands.add(canonical_brand)
                break
        if len(matched_brands) > 1:
            return None

    if len(matched_brands) == 1:
        for brand_key in matched_brands:
            return brand_key

    return None


def detect_item_brand(item_dict: dict) -> str | None:
    """
    Определяет канонический бренд товара по title, raw_slug/url и с фоллбеком на my_item_url.
    Если найдено 0 или более 1 разного бренда — возвращает None.
    """
    if not item_dict:
        return None

    clean_title = clean_item_title(item_dict.get("title", ""))
    slug_source = item_dict.get("slug") or item_dict.get("url", "")
    raw_slug = extract_raw_slug(slug_source)
    primary_text = f"{clean_title} {raw_slug}".strip()

    primary_brand = detect_brand(primary_text)
    if primary_brand is not None:
        return primary_brand

    my_item_url = str(item_dict.get("my_item_url", "") or "")
    if my_item_url:
        my_raw_slug = extract_raw_slug(my_item_url)
        if my_raw_slug:
            return detect_brand(my_raw_slug)
        return detect_brand(my_item_url)

    return None


def is_phash_candidate_compatible(source_item: dict, candidate_item: dict) -> bool:
    """
    Проверяет предварительную совместимость кандидата для фото-сверки (pHash) в аудите:
    1) Тот же тип одежды GARMENT_TYPES (если тип определён у обоих товаров).
    2) Отсутствие конфликта пола (male vs female; unisex и неопределённый пол не блокируются).
    3) Отсутствие конфликта бренда (если бренд определён у обоих товаров и различается).
    4) Совместимый размер (если размер определён у обоих товаров).
    Ценовой фильтр намеренно не применяется, так как при перевыставлении цена может сильно меняться.
    """
    if not source_item or not candidate_item:
        return False

    type_a = detect_item_garment_type(source_item)
    if type_a is None and source_item.get("my_item_url"):
        type_a = detect_garment_type(str(source_item.get("my_item_url")))

    type_b = detect_item_garment_type(candidate_item)
    if type_a is not None and type_b is not None and type_a != type_b:
        return False

    gender_a = detect_item_gender(source_item)
    gender_b = detect_item_gender(candidate_item)
    if gender_a is not None and gender_b is not None and gender_a != gender_b:
        return False

    brand_a = detect_item_brand(source_item)
    brand_b = detect_item_brand(candidate_item)
    if brand_a is not None and brand_b is not None and brand_a != brand_b:
        return False

    slug_source_a = source_item.get("slug") or source_item.get("url", "")
    raw_slug_a = extract_raw_slug(slug_source_a)
    clean_title_a = clean_item_title(source_item.get("title", ""))
    sizes_a = extract_item_sizes(f"{raw_slug_a} {clean_title_a}")
    if not sizes_a and source_item.get("my_item_url"):
        my_raw_slug = extract_raw_slug(str(source_item.get("my_item_url")))
        sizes_a = extract_item_sizes(my_raw_slug)

    slug_source_b = candidate_item.get("slug") or candidate_item.get("url", "")
    raw_slug_b = extract_raw_slug(slug_source_b)
    clean_title_b = clean_item_title(candidate_item.get("title", ""))
    sizes_b = extract_item_sizes(f"{raw_slug_b} {clean_title_b}")

    if sizes_a and sizes_b:
        common_sizes = sizes_a.intersection(sizes_b)
        if not common_sizes:
            return False

    return True


def find_best_item_match(
    source_item: dict,
    candidates: list[dict],
    claimed_ids: set = None,
    mode: str = "relist",
    allow_cached_my_id: bool = False,
) -> tuple[dict | None, float, str]:
    """
    Ищет наилучшую пару для source_item среди списка candidates (1-к-1 с учетом claimed_ids).
    Возвращает (matched_candidate | None, best_score, best_reason).
    """
    if not source_item or not candidates:
        return None, 0.0, "no_candidates"

    used_ids = set()
    if claimed_ids is not None:
        used_ids = claimed_ids

    best_candidate = None
    best_score = 0.0
    best_reason = "no_match"

    for candidate in candidates:
        cand_id = str(candidate.get("item_id", "") or "")
        if cand_id and cand_id in used_ids:
            continue

        matched, score, reason = compare_items(
            source_item,
            candidate,
            mode=mode,
            allow_cached_my_id=allow_cached_my_id,
        )
        if matched and score > best_score:
            best_candidate = candidate
            best_score = score
            best_reason = reason
            if score >= 1.0 and reason in ("cached_id", "exact_slug"):
                break

    return best_candidate, best_score, best_reason
