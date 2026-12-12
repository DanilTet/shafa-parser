"""
Модуль для умного сопоставления категорий Shafa.ua с поддержкой двуязычия (RU/UK),
проверки гендера (хлебных крошек) и оценки релевантности рекомендаций.
"""

import re

from src.dictionaries import CATEGORY_SYNONYMS, ROOT_CATEGORY_MAPPINGS


SYSTEM_CATEGORY_BUTTON_TEXTS = (
    "додати товар",
    "каталог",
    "додати річ",
    "добавить товар",
    "добавить вещь",
)

KIDS_CYRILLIC_MARKERS = (
    "дитяч",
    "діт",
    "детск",
    "детям",
    "хлопчик",
    "дівчат",
    "мальчик",
    "девочк",
)

WOMEN_CYRILLIC_MARKERS = (
    "жіноч",
    "жінк",
    "женск",
    "женщин",
)

MEN_CYRILLIC_MARKERS = (
    "чоловіч",
    "чоловік",
    "мужск",
    "мужчин",
)


def _contains_any_substring(text: str, markers: tuple[str, ...]) -> bool:
    for marker in markers:
        if marker in text:
            return True
    return False


def _detect_gender_in_text(text: str) -> str | None:
    clean_text = str(text or "").strip().lower()
    if not clean_text:
        return None

    # Дети имеют высший приоритет (детская одежда для мальчика/девочки)
    if _contains_any_substring(clean_text, KIDS_CYRILLIC_MARKERS):
        return "kids"
    if re.search(r"\bkids\b", clean_text):
        return "kids"

    if _contains_any_substring(clean_text, WOMEN_CYRILLIC_MARKERS):
        return "women"
    if re.search(r"\b(?:women|woman)\b", clean_text):
        return "women"

    if _contains_any_substring(clean_text, MEN_CYRILLIC_MARKERS):
        return "men"
    if re.search(r"\b(?:men|man)\b", clean_text):
        return "men"

    return None


def detect_gender_profile(title: str, categories: list[str]) -> str:
    """
    Определяет гендерную направленность товара ('men', 'women', 'kids', 'unknown')
    по явным категориям донора (приоритет) и названию.
    """
    # 1. Жёсткий приоритет явных категорий донора (Жіночий одяг / Чоловічий одяг / Дитячий одяг)
    if categories:
        cat_parts = []
        for cat in categories:
            cat_str = str(cat or "").strip()
            if cat_str:
                cat_parts.append(cat_str)
        categories_text = " ".join(cat_parts)
        cat_gender = _detect_gender_in_text(categories_text)
        if cat_gender is not None:
            return cat_gender

    # 2. Резервное определение по заголовку товара
    title_gender = _detect_gender_in_text(title)
    if title_gender is not None:
        return title_gender

    return "unknown"


def is_valid_category_candidate(btn_title: str, btn_path: str) -> bool:
    """
    Проверяет, является ли кнопка валидным кандидатом рекомендованной категории.
    Отбрасывает пустые элементы, элементы без пути категорий и системные кнопки.
    """
    title_clean = str(btn_title or "").strip()
    path_clean = str(btn_path or "").strip()

    if not title_clean:
        return False
    if not path_clean:
        return False

    title_lower = title_clean.lower()
    path_lower = path_clean.lower()
    for sys_text in SYSTEM_CATEGORY_BUTTON_TEXTS:
        if title_lower == sys_text or path_lower == sys_text:
            return False

    return True


def get_category_synonyms(cat_name: str) -> set[str]:
    """Возвращает набор форм и синонимов для имени категории."""
    clean = str(cat_name).strip().lower()
    synonyms = {clean}

    # Ищем прямое совпадение в словаре
    if clean in CATEGORY_SYNONYMS:
        synonyms.update(s.lower() for s in CATEGORY_SYNONYMS[clean])

    # Ищем совпадения по частям фразы (например 'Сорочки та теніски')
    for k, syn_list in CATEGORY_SYNONYMS.items():
        if k in clean or clean in k:
            synonyms.update(s.lower() for s in syn_list)

    # Проверяем корневые категории
    if clean in ROOT_CATEGORY_MAPPINGS:
        synonyms.add(ROOT_CATEGORY_MAPPINGS[clean])
    for uk, ru in ROOT_CATEGORY_MAPPINGS.items():
        if clean == ru:
            synonyms.add(uk)

    return synonyms


def score_category_candidate(btn_title: str, btn_path: str, target_categories: list[str], gender: str) -> float:
    """
    Оценивает релевантность кнопки категории.
    Возвращает числовой балл. Если балл < 0 — кандидат не подходит (невалидный или несовместимый гендер).
    """
    if not is_valid_category_candidate(btn_title, btn_path):
        return -1000.0

    title_clean = str(btn_title).strip().lower()
    path_clean = str(btn_path).strip().lower()
    combined = f"{title_clean} {path_clean}"

    # 1. Проверка гендера / раздела по хлебным крошкам
    if gender == "men":
        # Если товар строго мужской, исключаем женские и детские разделы
        forbidden_men = ("женск", "жіноч", "детск", "дитяч", "беременных", "вагітних", "дівчат", "девоч")
        if _contains_any_substring(combined, forbidden_men):
            return -100.0
    elif gender == "women":
        forbidden_women = ("мужск", "чоловіч", "детск", "дитяч", "хлопчик", "мальчик")
        if _contains_any_substring(combined, forbidden_women):
            return -100.0
    elif gender == "kids":
        # Для детских вещей разделы только для взрослых не подходят
        kids_path_markers = ("детск", "дитяч", "діт", "мальчик", "девоч", "хлопчик", "дівчат")
        is_kids_candidate = _contains_any_substring(combined, kids_path_markers)
        if not is_kids_candidate and re.search(r"\bkids\b", combined):
            is_kids_candidate = True
        if not is_kids_candidate:
            adult_markers = ("мужск", "чоловіч", "женск", "жіноч")
            if _contains_any_substring(combined, adult_markers):
                return -50.0

    score = 0.0

    # Бонус за прямое указание гендера в пути
    if gender == "men":
        if _contains_any_substring(path_clean, ("мужск", "чоловіч")) or re.search(r"\bmen\b", path_clean):
            score += 40.0
    elif gender == "women":
        if _contains_any_substring(path_clean, ("женск", "жіноч")) or re.search(r"\bwomen\b", path_clean):
            score += 40.0
    elif gender == "kids":
        if _contains_any_substring(path_clean, ("детск", "дитяч", "діт")) or re.search(r"\bkids\b", path_clean):
            score += 40.0

    # 2. Сопоставление целевых категорий
    if not target_categories:
        return score

    leaf_cat = target_categories[0]
    leaf_synonyms = get_category_synonyms(leaf_cat)

    # 2.1 Проверка соответствия заголовка кнопки (листовой категории)
    if title_clean in leaf_synonyms:
        score += 100.0
    else:
        partial_leaf_match = False
        for syn in leaf_synonyms:
            if len(syn) >= 4:
                if syn in title_clean or title_clean in syn:
                    partial_leaf_match = True
                    break
        if partial_leaf_match:
            score += 80.0

    # 2.2 Проверка наличия целевых категорий в полном пути (хлебных крошках)
    for cat in target_categories:
        cat_synonyms = get_category_synonyms(cat)
        matched = False
        for syn in cat_synonyms:
            if syn in path_clean:
                score += 30.0
                matched = True
                break
            part_matched = False
            for part in syn.split():
                clean_part = part.strip()
                if len(clean_part) >= 5 and clean_part in path_clean:
                    part_matched = True
                    break
            if part_matched:
                score += 15.0
                matched = True
                break
        if matched and cat == leaf_cat:
            score += 20.0

    return score
