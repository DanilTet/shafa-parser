"""
Утилиты для очистки, нормализации, сверки и безопасного выбора брендов Shafa.ua:
- удаление мусорных префиксов бирок ('Design by ', 'Designed by ', 'Бренд:' и др.);
- нормализация строк для сравнения без учёта регистра, пробелов, диакритики и спецсимволов;
- подбор точного или безопасного близкого совпадения из выпадающего списка Шафы;
- извлечение явно указанного бренда из заголовка/описания и логирование расхождений при парсинге.
"""
import re
import unicodedata
from difflib import SequenceMatcher

from src.dictionaries import (
    BRAND_GARBAGE_PREFIXES,
    DROPDOWN_EMPTY_PLACEHOLDERS,
    FALLBACK_OTHER_BRANDS,
    LETTER_SIZES,
    NON_BRAND_GENERIC_WORDS,
    PLACEHOLDER_BRAND_KEYS,
    STOP_WORDS,
)
from src.utils.logger import logger

_QUOTE_AND_BRACKET_CHARS = "\"'«»“”„`‘’"

_QUOTED_BRAND_PATTERN = re.compile(
    r"(?iu)(?:^|[^\w])(?:від\s+|от\s+)?(?:бренд[ау]?|brend[au]?|фірм[иа]|фирм[ыа]|марк[иа]|brand)"
    r"\s*[:\-–—]?\s*"
    r"(?:"
    r"\"([^\"\n]{2,45})\""
    r"|«([^»\n]{2,45})»"
    r"|“([^”\n]{2,45})”"
    r"|„([^“”\n]{2,45})[“”]"
    r"|'([^'\n]{2,45})'"
    r")"
)

_COLON_BRAND_PATTERN = re.compile(
    r"(?imu)(?:^|[\n*•,;])\s*(?:[*•\-–—]\s*)?"
    r"(?:бренд|brend|фірма|фирма|марка|brand)"
    r"\s*[:\-–—]\s*"
    r"([^\n,;•*]{2,45})"
)

_UNQUOTED_LATIN_BRAND_PATTERN = re.compile(
    r"(?iu)(?:^|[^\w])(?:від\s+|от\s+)?(?:бренд[ау]?|brend[au]?)"
    r"\s+"
    r"([A-Za-z0-9][A-Za-z0-9&'’.\-]*(?:\s+[A-Za-z0-9&'’.\-]+){0,3})"
)

_TRAILING_NON_BRAND_TOKENS = {
    "regular",
    "slim",
    "fit",
    "relaxed",
    "loose",
    "oversize",
    "oversized",
    "stretch",
    "skinny",
    "straight",
    "classic",
    "casual",
    "sport",
    "man",
    "men",
    "woman",
    "women",
    "kids",
}


def _strip_surrounding_noise(text: str) -> str:
    """Убирает внешние пробелы, кавычки, дефисы и двоеточия."""
    result = text.strip()
    changed = True
    while changed and result:
        changed = False
        stripped_quotes = result.strip(_QUOTE_AND_BRACKET_CHARS).strip()
        if stripped_quotes != result:
            result = stripped_quotes
            changed = True

        stripped_punct = re.sub(r"^[\s:\-–—.,;|/]+|[\s:\-–—,;|/]+$", "", result)
        if stripped_punct != result:
            result = stripped_punct
            changed = True

    return result


def _normalize_ampersand_and_apostrophes(text: str) -> str:
    """
    Приводит фигурные апострофы к стандартному виду и выравнивает асимметричные пробелы
    вокруг '&' (например, 'marks& spencer' -> 'marks & spencer', сохраняя 'H&M' и 'C&A').
    """
    normalized = text.replace("’", "'").replace("‘", "'").replace("`", "'")
    normalized = re.sub(r"\s+", " ", normalized).strip()

    # Если с одной стороны '&' пробел уже есть, выравниваем пробелы с обеих сторон
    normalized = re.sub(r"([A-Za-zА-Яа-яІіЇїЄєҐґ0-9])&\s+([A-Za-zА-Яа-яІіЇїЄєҐґ0-9])", r"\1 & \2", normalized)
    normalized = re.sub(r"([A-Za-zА-Яа-яІіЇїЄєҐґ0-9])\s+&([A-Za-zА-Яа-яІіЇїЄєҐґ0-9])", r"\1 & \2", normalized)
    return normalized


def clean_brand_name(raw_brand: str) -> str:
    """
    Очищает название бренда от мусорных префиксов (например, 'Design by ', 'Designed by ',
    'Бренд: '), внешних кавычек и лишних пробелов перед поиском в списке Шафы.
    """
    if raw_brand is None:
        return ""

    text = str(raw_brand)
    text = text.replace("\xa0", " ")
    text = _strip_surrounding_noise(text)
    if not text:
        return ""

    prefix_removed = True
    while prefix_removed and text:
        prefix_removed = False
        lower_text = text.lower()
        for prefix in BRAND_GARBAGE_PREFIXES:
            pattern = rf"^(?:{re.escape(prefix)})(?:[:\-–—]\s*|\s+)(.+)$"
            match = re.match(pattern, text, flags=re.IGNORECASE)
            if match:
                candidate = _strip_surrounding_noise(match.group(1))
                if candidate:
                    text = candidate
                    prefix_removed = True
                    break
        if not prefix_removed and lower_text in BRAND_GARBAGE_PREFIXES:
            return ""

    text = _normalize_ampersand_and_apostrophes(text)
    text = _strip_surrounding_noise(text)
    return text


def normalize_brand_key(raw_brand: str) -> str:
    """
    Строит канонический ключ бренда для сравнения без учёта регистра, пробелов,
    апострофов, спецсимволов и латинских диакритических знаков ('Levi’s' -> 'levis',
    'Marks& Spencer' -> 'marksspencer', 'Bonmarché' -> 'bonmarche'),
    сохраняя кириллические буквы 'й' и 'ї'.
    """
    cleaned = clean_brand_name(raw_brand)
    if not cleaned:
        return ""

    normalized_chars = []
    for ch in cleaned:
        if "\u0400" <= ch <= "\u04ff":
            normalized_chars.append(ch)
        else:
            decomposed = unicodedata.normalize("NFKD", ch)
            for sub_ch in decomposed:
                if not unicodedata.combining(sub_ch):
                    normalized_chars.append(sub_ch)

    plain_text = "".join(normalized_chars).lower()
    key = re.sub(r"[^a-z0-9а-яіїєґ]", "", plain_text)
    return key


def is_placeholder_brand(raw_brand: str) -> bool:
    """Проверяет, является ли строка пустым значением или заглушкой вроде 'Інший бренд'."""
    key = normalize_brand_key(raw_brand)
    if not key:
        return True
    if key in PLACEHOLDER_BRAND_KEYS:
        return True
    return False


def is_dropdown_service_option(option_text: str) -> bool:
    """Проверяет, является ли пункт выпадающего списка служебной заглушкой ('Нічого не знайдено')."""
    if option_text is None:
        return True
    clean_opt = re.sub(r"\s+", " ", str(option_text)).strip().lower()
    if not clean_opt:
        return True
    if clean_opt in DROPDOWN_EMPTY_PLACEHOLDERS:
        return True
    return False


def score_brand_option(option_text: str, target_brand: str) -> float:
    """
    Оценивает совпадение варианта из выпадающего списка Шафы с целевым брендом.
    Возвращает балл > 0 только для точного или безопасного близкого совпадения,
    либо 0.0, если вариант не подходит (защита от клика по первому случайному элементу).
    """
    if is_dropdown_service_option(option_text):
        return 0.0

    target_clean = clean_brand_name(target_brand)
    target_key = normalize_brand_key(target_clean)
    if not target_key:
        return 0.0

    opt_raw_clean = re.sub(r"\s+", " ", str(option_text)).strip()
    opt_clean = clean_brand_name(opt_raw_clean)
    opt_key = normalize_brand_key(opt_raw_clean)
    if not opt_key:
        return 0.0

    target_is_placeholder = target_key in PLACEHOLDER_BRAND_KEYS
    opt_is_placeholder = opt_key in PLACEHOLDER_BRAND_KEYS

    # Заглушка 'Інший бренд' никогда не должна считаться совпадением для реального бренда
    if opt_is_placeholder and not target_is_placeholder:
        return 0.0

    # 1. Точное совпадение текста (без учёта регистра и лишних пробелов)
    if opt_raw_clean.lower() == target_clean.lower() or opt_clean.lower() == target_clean.lower():
        return 100.0

    # 2. Точное совпадение после удаления пробелов, спецсимволов, апострофов и диакритики
    if opt_key == target_key:
        return 95.0

    # 3. Безопасное близкое совпадение (опечатка на 1 символ в длинных брендах, например 'KappAhi' -> 'KappAhl')
    if not target_is_placeholder:
        if len(target_key) >= 6 and len(opt_key) >= 6:
            if target_key[0] == opt_key[0]:
                similarity = SequenceMatcher(None, target_key, opt_key).ratio()
                if similarity >= 0.85:
                    return round(80.0 + (similarity * 10.0), 2)

    return 0.0


def find_best_brand_option(options_with_text: list[tuple], target_brand: str):
    """
    Выбирает лучший подходящий элемент из списка пар (element, text).
    Возвращает кортеж (best_element, best_text, best_score) или (None, "", 0.0),
    если точного/близкого совпадения нет.
    """
    best_element = None
    best_text = ""
    best_score = 0.0

    for item in options_with_text:
        option_el = item[0]
        option_text = item[1]
        score = score_brand_option(option_text, target_brand)
        if score > best_score:
            best_score = score
            best_element = option_el
            best_text = re.sub(r"\s+", " ", str(option_text)).strip()

    return best_element, best_text, best_score


def build_brand_search_queries(raw_brand: str) -> list[str]:
    """
    Формирует упорядоченный список поисковых запросов для поля «Бренд» на Шафе:
    1) очищенный бренд без префиксов ('Design by KappAhl' -> 'KappAhl');
    2) вариант без апострофов/спецсимволов (если отличается);
    3) короткий префикс из первых 4 символов для длинных брендов (>= 6 букв),
       чтобы список Шафы раскрылся даже при опечатке в конце слова ('KappAhi' -> 'Kapp'),
       при этом итоговый клик всё равно проверяется по полному названию через score_brand_option.
    """
    cleaned = clean_brand_name(raw_brand)
    if not cleaned:
        return []

    queries = [cleaned]

    # Вариант с удалением апострофов (например, "Levi's" -> "Levis")
    without_apostrophe = cleaned.replace("'", "")
    if without_apostrophe and without_apostrophe not in queries:
        queries.append(without_apostrophe)

    # Короткий буквенно-цифровой префикс для раскрытия выпадающего списка при опечатке в конце
    key = normalize_brand_key(cleaned)
    if len(key) >= 6:
        first_token_match = re.match(r"^[A-Za-zА-Яа-яІіЇїЄєҐґ0-9]{4,}", cleaned)
        if first_token_match:
            prefix = first_token_match.group(0)[:4]
            if prefix not in queries and prefix.lower() != cleaned.lower():
                queries.append(prefix)

    return queries


def brands_are_equivalent(brand_a: str, brand_b: str) -> bool:
    """Проверяет, обозначают ли две строки один и тот же бренд (с учётом нормализации и опечаток)."""
    score = score_brand_option(brand_a, brand_b)
    if score >= 85.0:
        return True
    return False


def _trim_unquoted_brand_tokens(candidate: str) -> str:
    """Отсекает случайные хвостовые токены размера или стоп-слов у некавычечного латинского бренда."""
    tokens = candidate.strip().split()
    while len(tokens) > 1:
        last_low = tokens[-1].strip(".,;:!?-").lower()
        is_size_token = last_low in LETTER_SIZES or bool(re.fullmatch(r"\d{1,3}(?:-\d{1,3})?", last_low))
        is_stop_token = last_low in STOP_WORDS or last_low in _TRAILING_NON_BRAND_TOKENS
        if is_size_token or is_stop_token:
            tokens.pop()
        else:
            break
    return " ".join(tokens)


def _validate_extracted_brand_candidate(raw_candidate: str) -> str:
    """Очищает и проверяет кандидата бренда, извлечённого из текста заголовка или описания."""
    if not raw_candidate:
        return ""

    # Отсекаем пояснения в скобках вроде 'Marks & Spencer (Англія)'
    without_parens = raw_candidate.split("(")[0].strip()
    cleaned = clean_brand_name(without_parens)
    if not cleaned or len(cleaned) < 2:
        return ""

    low_cleaned = cleaned.lower()
    if low_cleaned in NON_BRAND_GENERIC_WORDS:
        return ""

    words = low_cleaned.split()
    if len(words) == 1 and words[0] in STOP_WORDS:
        return ""

    if is_placeholder_brand(cleaned):
        return ""

    key = normalize_brand_key(cleaned)
    if len(key) < 2:
        return ""

    return cleaned


def extract_explicit_brands_from_text(text: str) -> list[str]:
    """
    Извлекает явно указанные бренды из заголовка или описания товара:
    - в кавычках после слова 'бренд' / 'фірма' / 'марка' (например: бренд "KappAhl", бренд «George»);
    - после двоеточия или тире в характеристиках текста (например: * Бренд: Design by KappAhl);
    - латинское название сразу после 'бренд' / 'від бренду' / 'brend' (например: brend walbusch).
    """
    if not text:
        return []

    source = str(text)
    extracted = []
    seen_keys = set()

    # 1. Бренд в кавычках после ключевого слова
    for match in _QUOTED_BRAND_PATTERN.finditer(source):
        raw_val = ""
        for group_idx in range(1, 6):
            grp = match.group(group_idx)
            if grp:
                raw_val = grp
                break
        valid = _validate_extracted_brand_candidate(raw_val)
        if valid:
            key = normalize_brand_key(valid)
            if key not in seen_keys:
                seen_keys.add(key)
                extracted.append(valid)

    # 2. Структурированная строка 'Бренд: ...' или 'Бренд — ...'
    for match in _COLON_BRAND_PATTERN.finditer(source):
        raw_val = match.group(1)
        valid = _validate_extracted_brand_candidate(raw_val)
        if valid:
            key = normalize_brand_key(valid)
            if key not in seen_keys:
                seen_keys.add(key)
                extracted.append(valid)

    # 3. Некавычечное латинское название после 'бренд' / 'від бренду' / 'brend'
    for match in _UNQUOTED_LATIN_BRAND_PATTERN.finditer(source):
        trimmed = _trim_unquoted_brand_tokens(match.group(1))
        valid = _validate_extracted_brand_candidate(trimmed)
        if valid:
            key = normalize_brand_key(valid)
            if key not in seen_keys:
                seen_keys.add(key)
                extracted.append(valid)

    return extracted


def check_parsed_brand_consistency(
    title: str,
    description: str,
    card_brand: str,
    url: str = "",
) -> list[dict]:
    """
    Сверяет бренд из поля «Бренд» карточки донора с явно указанным брендом
    в заголовке и описании товара. При расхождении (или пустом поле «Бренд»)
    пишет предупреждение в лог и возвращает список найденных расхождений.
    """
    discrepancies = []
    raw_card_brand = ""
    if card_brand is not None:
        raw_card_brand = str(card_brand).strip()

    cleaned_card_brand = clean_brand_name(raw_card_brand)
    card_is_empty_or_placeholder = is_placeholder_brand(cleaned_card_brand)

    sources = [
        ("заголовке", title),
        ("описании", description),
    ]

    logged_keys = set()
    url_suffix = ""
    if url:
        url_suffix = f" ({url})"

    for source_name, source_text in sources:
        explicit_brands = extract_explicit_brands_from_text(source_text)
        for text_brand in explicit_brands:
            text_key = normalize_brand_key(text_brand)
            if not text_key or text_key in logged_keys:
                continue

            if card_is_empty_or_placeholder:
                logged_keys.add(text_key)
                card_display = "пусто"
                if raw_card_brand:
                    card_display = f"'{raw_card_brand}'"
                logger.warning(
                    f"⚠️ Расхождение бренда при парсинге{url_suffix}: "
                    f"в {source_name} товара явно указан бренд '{text_brand}', "
                    f"а в поле «Бренд» карточки донора — {card_display}."
                )
                discrepancies.append({
                    "source": source_name,
                    "text_brand": text_brand,
                    "card_brand": raw_card_brand,
                    "reason": "empty_or_placeholder_card_brand",
                })
            elif not brands_are_equivalent(text_brand, cleaned_card_brand):
                logged_keys.add(text_key)
                logger.warning(
                    f"⚠️ Расхождение бренда при парсинге{url_suffix}: "
                    f"в {source_name} товара явно указан бренд '{text_brand}', "
                    f"а в поле «Бренд» карточки донора стоит '{raw_card_brand}'."
                )
                discrepancies.append({
                    "source": source_name,
                    "text_brand": text_brand,
                    "card_brand": raw_card_brand,
                    "reason": "mismatched_card_brand",
                })

    return discrepancies


def get_fallback_other_brands() -> tuple[str, ...]:
    """Возвращает кортеж названий резервного бренда ('Інший бренд', 'Другой бренд')."""
    return FALLBACK_OTHER_BRANDS
