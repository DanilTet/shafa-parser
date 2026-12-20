"""
Утилиты извлечения и форматирования категорий товаров Shafa.ua из URL.
Работает полностью локально без дополнительных HTTP-запросов.
"""
import re
from urllib.parse import urlparse

DEFAULT_CATEGORY_KEY = "other"
DEFAULT_CATEGORY_LABEL = "Інше"

SECTION_LABELS = {
    "women": "Жін",
    "men": "Чол",
    "kids": "Дит",
    "children": "Дит",
    "clothes": "Одяг",
    "shoes": "Взуття",
    "aksessuary": "Аксесуари",
    "accessories": "Аксесуари",
    "cosmetics": "Косметика",
    "beauty": "Краса",
    "home": "Дім",
    "sport": "Спорт",
    "electronics": "Електроніка",
    "toys": "Іграшки",
    "books": "Книги",
    "zoo": "Зоотовари",
    "other": "Інше",
}

GROUP_LABELS = {
    # Верхняя одежда
    "verhnyaya-odezhda": "Верхній одяг",
    "verkhniy-odyah": "Верхній одяг",
    "kurtki": "Куртки",
    "palto": "Пальто",
    "puhoviki": "Пуховики",
    "shuby": "Шуби",
    "zhiletki": "Жилетки",
    "plaschi": "Плащі",
    "vetrovki": "Вітровки",
    # Платья и юбки
    "platya": "Сукні",
    "sukni": "Сукні",
    "yubki": "Спідниці",
    "spidnici": "Спідниці",
    "sarafany": "Сарафани",
    "kombinezony": "Комбінезони",
    # Свитера, кофты, худи
    "kofty": "Светри/Кофти",
    "svitera": "Светри/Кофти",
    "svitery": "Светри/Кофти",
    "svitshoty": "Світшоти/Худі",
    "hudi": "Худі",
    "tolstovki": "Толстовки/Худі",
    "kardigany": "Кардигани",
    "dzhempery": "Джемпери",
    "reglany": "Реглани",
    "vodolazki": "Водолазки",
    # Рубашки, блузки, футболки, топы
    "rubashki": "Сорочки",
    "sorochki": "Сорочки",
    "bluzki": "Блузки/Сорочки",
    "rubashki-i-bluzki": "Сорочки/Блузки",
    "majki-i-futbolki": "Футболки/Майки",
    "futbolki": "Футболки",
    "mayki": "Майки",
    "topy": "Топи",
    "polo": "Поло",
    "tuniki": "Туніки",
    # Джинсы, штаны, шорты
    "shtany": "Джинси/Штани",
    "bryuki": "Джинси/Штани",
    "dzhinsy": "Джинси/Штани",
    "dzhinsi": "Джинси/Штани",
    "shorty": "Шорти",
    "losiny": "Лосіни/Легінси",
    "legginsy": "Легінси",
    "sportivnye-shtany": "Спорт. штани",
    # Костюмы и пиджаки
    "kostyumy": "Костюми",
    "pidzhaki": "Піджаки",
    "zhakety": "Жакети",
    "sportivnye-kostyumy": "Спорт. костюми",
    # Обувь
    "zhenskaya-obuv": "Взуття",
    "muzhskaya-obuv": "Взуття",
    "obuv": "Взуття",
    "vzuttya": "Взуття",
    "krossovki": "Кросівки",
    "kedy": "Кеди",
    "botinki": "Черевики",
    "sapogi": "Чоботи",
    "tufli": "Туфлі",
    "bosonozhki": "Босоніжки",
    "sandalii": "Сандалії",
    "shlepancy": "Шльопанці",
    "lofery": "Лофери",
    "mokasiny": "Мокасини",
    # Сумки и аксессуары
    "aksessuary": "Аксесуари",
    "sumki": "Сумки",
    "ryukzaki": "Рюкзаки",
    "koshelki": "Гаманці",
    "golovnye-ubory": "Головні убори",
    "shapki": "Шапки",
    "sharfy": "Шарфи",
    "remni": "Ремені",
    "ochki": "Окуляри",
    "chasy": "Годинники",
    "ukrasheniya": "Прикраси",
    "bizhuteriya": "Біжутерія",
    # Бельё, дом, спорт
    "nizhnee-bele": "Білизна",
    "bele": "Білизна",
    "kupalniki": "Купальники",
    "odezhda-dlya-doma": "Одяг для дому",
    "odezhda-dlya-doma-i-sna": "Одяг для дому",
    "pizhamy": "Піжами",
    "sportivnaya-odezhda": "Спорт. одяг",
    "odezhda-dlya-sporta": "Спорт. одяг",
    "odezhda-dlya-beremennyh": "Для вагітних",
    "dlya-beremennyh": "Для вагітних",
    "noski": "Шкарпетки",
    "kolgotki": "Колготки",
    # Детское
    "odezhda-dlya-devochek": "Для дівчаток",
    "odezhda-dlya-malchikov": "Для хлопчиків",
    "dlya-malyshej": "Для малюків",
    "detskaya-obuv": "Дитяче взуття",
    "igrushki": "Іграшки",
    # Косметика
    "parfyumeriya": "Парфумерія",
    "uhod-za-licom": "Догляд за обличчям",
    "makiyazh": "Макіяж",
    "uhod-za-volosami": "Догляд за волоссям",
    "uhod-za-telom": "Догляд за тілом",
    # Прочее
    "drugaya-odezhda": "Інший одяг",
    "drugoe": "Інше",
    "other": "Інше",
}

_ITEM_SLUG_RE = re.compile(r"^\d+-")
_DIGITS_ONLY_RE = re.compile(r"^\d+$")


def format_slug_fallback(slug: str) -> str:
    """Формирует аккуратное читаемое название из неизвестного слага."""
    if not slug:
        return DEFAULT_CATEGORY_LABEL
    cleaned = str(slug).replace("-", " ").replace("_", " ").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return DEFAULT_CATEGORY_LABEL
    return cleaned[:1].upper() + cleaned[1:]


def format_category_label(category_key: str) -> str:
    """Преобразует category_key (например, women/verhnyaya-odezhda) в короткое читаемое название."""
    if not category_key:
        return DEFAULT_CATEGORY_LABEL

    raw_key = str(category_key).strip().lower()
    if not raw_key or raw_key == DEFAULT_CATEGORY_KEY:
        return DEFAULT_CATEGORY_LABEL

    parts = raw_key.split("/", 1)
    section = parts[0].strip()
    if not section or section == DEFAULT_CATEGORY_KEY:
        return DEFAULT_CATEGORY_LABEL

    section_label = SECTION_LABELS.get(section)
    if not section_label:
        section_label = format_slug_fallback(section)

    if len(parts) < 2 or not parts[1].strip():
        return f"{section_label}: Інше"

    group = parts[1].strip()
    group_label = GROUP_LABELS.get(group)
    if not group_label:
        group_label = format_slug_fallback(group)

    return f"{section_label}: {group_label}"


def parse_category_from_url(url: str) -> tuple[str, str]:
    """
    Извлекает (category_key, category_label) напрямую из URL товара Shafa.ua:
    /{uk|ru?}/{section}/{group}/{subcategory?}/{item_id}-...
    """
    if not url or not isinstance(url, str):
        return DEFAULT_CATEGORY_KEY, DEFAULT_CATEGORY_LABEL

    raw_url = url.strip()
    if not raw_url:
        return DEFAULT_CATEGORY_KEY, DEFAULT_CATEGORY_LABEL

    parse_target = raw_url
    if "://" not in parse_target and not parse_target.startswith("/"):
        parse_target = "https://" + parse_target

    try:
        parsed = urlparse(parse_target)
        path = parsed.path or ""
    except Exception:
        return DEFAULT_CATEGORY_KEY, DEFAULT_CATEGORY_LABEL

    raw_segments = path.split("/")
    segments = []
    for seg in raw_segments:
        stripped = seg.strip()
        if stripped:
            segments.append(stripped)

    if not segments:
        return DEFAULT_CATEGORY_KEY, DEFAULT_CATEGORY_LABEL

    if segments[0].lower() in ("uk", "ru"):
        segments = segments[1:]

    if not segments:
        return DEFAULT_CATEGORY_KEY, DEFAULT_CATEGORY_LABEL

    if segments[0].lower() == "p":
        return DEFAULT_CATEGORY_KEY, DEFAULT_CATEGORY_LABEL

    item_idx = -1
    for idx, seg in enumerate(segments):
        if _ITEM_SLUG_RE.match(seg) or _DIGITS_ONLY_RE.match(seg):
            item_idx = idx
            break

    if item_idx <= 0:
        return DEFAULT_CATEGORY_KEY, DEFAULT_CATEGORY_LABEL

    cat_segments = segments[:item_idx]
    section = cat_segments[0].lower()
    if len(cat_segments) >= 2:
        group = cat_segments[1].lower()
        category_key = f"{section}/{group}"
    else:
        category_key = section

    category_label = format_category_label(category_key)
    return category_key, category_label


def ensure_entry_category(entry: dict) -> bool:
    """
    Гарантирует наличие непустых category_key и category_label в карточке товара.
    Возвращает True, если поля были добавлены или обновлены.
    """
    if not isinstance(entry, dict):
        return False

    existing_key = entry.get("category_key")
    existing_label = entry.get("category_label")

    has_key = isinstance(existing_key, str) and existing_key.strip() != ""
    has_label = isinstance(existing_label, str) and existing_label.strip() != ""

    if has_key and has_label:
        return False

    if has_key and not has_label:
        entry["category_label"] = format_category_label(existing_key)
        return True

    url = entry.get("url", "")
    parsed_key, parsed_label = parse_category_from_url(url)
    entry["category_key"] = parsed_key
    entry["category_label"] = parsed_label
    return True
