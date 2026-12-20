"""
Утилиты извлечения и форматирования категорий товаров Shafa.ua из URL и заголовка.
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
    "forkids": "Дит",
    "clothes": "Одяг",
    "shoes": "Взуття",
    "aksessuary": "Аксесуари",
    "aksesuary": "Аксесуари",
    "accessories": "Аксесуари",
    "cosmetics": "Косметика",
    "beauty": "Краса",
    "home": "Дім",
    "sport": "Спорт",
    "electronics": "Електроніка",
    "toys": "Іграшки",
    "books": "Книги",
    "zoo": "Зоотовари",
    "pet": "Зоотовари",
    "auto": "Авто",
    "garden": "Дача/Сад",
    "building": "Ремонт",
    "intimate": "Інтим",
    "other": "Інше",
}

GROUP_LABELS = {
    # Верхняя одежда
    "verhnyaya-odezhda": "Верхній одяг",
    "verkhniy-odyah": "Верхній одяг",
    "verkhniaia-odezhda": "Верхній одяг",
    "verhnya-odyah": "Верхній одяг",
    "kurtki": "Куртки",
    "palto": "Пальто",
    "puhoviki": "Пуховики",
    "shuby": "Шуби",
    "zhiletki": "Жилетки",
    "plaschi": "Плащі",
    "vetrovki": "Вітровки",
    # Платья и юбки
    "platya": "Сукні",
    "plattya": "Сукні",
    "sukni": "Сукні",
    "sukni-ta-sarafany": "Сукні",
    "yubki": "Спідниці",
    "spidnici": "Спідниці",
    "spidnytsi": "Спідниці",
    "sarafany": "Сарафани",
    "kombinezony": "Комбінезони",
    # Свитера, кофты, худи
    "kofty": "Светри/Кофти",
    "kofty-i-svitera": "Светри/Кофти",
    "svitera": "Светри/Кофти",
    "svitery": "Светри/Кофти",
    "svetry": "Светри/Кофти",
    "svitshoty": "Світшоти/Худі",
    "hudi": "Худі",
    "tolstovki": "Толстовки/Худі",
    "tolstovky": "Толстовки/Худі",
    "kardigany": "Кардигани",
    "dzhempery": "Джемпери",
    "reglany": "Реглани",
    "vodolazki": "Водолазки",
    # Рубашки, блузки, футболки, топы
    "rubashki": "Сорочки",
    "sorochki": "Сорочки",
    "sorochky": "Сорочки",
    "bluzki": "Блузки/Сорочки",
    "rubashki-i-bluzki": "Сорочки та блузи",
    "rubashki-i-bluzy": "Сорочки та блузи",
    "sorochky-ta-bluzy": "Сорочки та блузи",
    "majki-i-futbolki": "Футболки та майки",
    "mayki-i-futbolki": "Футболки та майки",
    "futbolki-i-maiki": "Футболки та майки",
    "futbolki-i-mayki": "Футболки та майки",
    "futbolky-ta-maiky": "Футболки та майки",
    "futbolki": "Футболки",
    "futbolky": "Футболки",
    "mayki": "Майки",
    "topy": "Топи",
    "polo": "Поло",
    "tuniki": "Туніки",
    # Джинсы, штаны, шорты
    "shtany": "Джинси/Штани",
    "shtany-i-shorty": "Штани та шорти",
    "shtany-ta-shorty": "Штани та шорти",
    "bryuki": "Джинси/Штани",
    "bryuky": "Джинси/Штани",
    "dzhinsy": "Джинси/Штани",
    "dzhinsi": "Джинси/Штани",
    "dzhynsy": "Джинси/Штани",
    "shorty": "Шорти",
    "losiny": "Лосіни/Легінси",
    "legginsy": "Легінси",
    "sportivnye-shtany": "Спорт. штани",
    # Костюмы и пиджаки
    "kostyumy": "Костюми",
    "kostiumy": "Костюми",
    "pidzhaki": "Піджаки",
    "pidzhaky-ta-zhakety": "Піджаки/Жакети",
    "zhakety": "Жакети",
    "sportivnye-kostyumy": "Спорт. костюми",
    # Обувь
    "zhenskaya-obuv": "Взуття",
    "muzhskaya-obuv": "Взуття",
    "zhinoche-vzuttya": "Взуття",
    "choloviche-vzuttya": "Взуття",
    "obuv": "Взуття",
    "vzuttya": "Взуття",
    "vzuttia": "Взуття",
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
    "aksesuary": "Аксесуари",
    "sumki": "Сумки",
    "sumky": "Сумки",
    "vsi-sumky": "Сумки",
    "ryukzaki": "Рюкзаки",
    "ryukzaky": "Рюкзаки",
    "koshelki": "Гаманці",
    "hamantsi": "Гаманці",
    "golovnye-ubory": "Головні убори",
    "holovni-ubory": "Головні убори",
    "shapki": "Шапки",
    "sharfy": "Шарфи",
    "sharfy-khustky": "Шарфи та хустки",
    "sharfy-i-platki": "Шарфи та хустки",
    "remni": "Ремені",
    "remeni": "Ремені",
    "ochki": "Окуляри",
    "okulyary": "Окуляри",
    "chasy": "Годинники",
    "godynnyky": "Годинники",
    "ukrasheniya": "Прикраси",
    "prykrasy": "Прикраси",
    "bizhuteriya": "Біжутерія",
    # Бельё, дом, спорт
    "nizhnee-bele": "Білизна",
    "nizhnee-bele-i-kupalniki": "Білизна та купальники",
    "bilyzna": "Білизна",
    "bilizna": "Білизна",
    "bele": "Білизна",
    "kupalniki": "Купальники",
    "kupalnyky": "Купальники",
    "odezhda-dlya-doma": "Одяг для дому",
    "odezhda-dlya-doma-i-sna": "Одяг для дому",
    "odyah-dlya-domu": "Одяг для дому",
    "pizhamy": "Піжами",
    "sportivnaya-odezhda": "Спорт. одяг",
    "odezhda-dlya-sporta": "Спорт. одяг",
    "sport-otdyh": "Спорт і відпочинок",
    "sport-i-otdyh": "Спорт і відпочинок",
    "sport-i-vidpochynok": "Спорт і відпочинок",
    "odezhda-dlya-beremennyh": "Для вагітних",
    "dlya-beremennyh": "Для вагітних",
    "noski": "Шкарпетки",
    "kolgotki": "Колготки",
    # Детское
    "odezhda-dlya-devochek": "Для дівчаток",
    "odezhda-dlya-malchikov": "Для хлопчиків",
    "dlya-devochek": "Для дівчаток",
    "dlya-malchikov": "Для хлопчиків",
    "dlya-divchatok": "Для дівчаток",
    "dlya-khlopchykiv": "Для хлопчиків",
    "dlya-malyshej": "Для малюків",
    "dlya-malyukiv": "Для малюків",
    "dlya-tvorchestva": "Для творчості",
    "dlya-tvorchosti": "Для творчості",
    "detskaya-obuv": "Дитяче взуття",
    "igrushki": "Іграшки",
    "ihrashky": "Іграшки",
    # Дом, электроника, книги
    "dlya-spalni": "Для спальні",
    "dlya-kuhni": "Для кухні",
    "dlya-vannoi": "Для ванної",
    "tekstyl": "Текстиль",
    "dekor": "Декор",
    "pobutova": "Побутова техніка",
    "pobutova-tekhnika": "Побутова техніка",
    "knyhy": "Книги",
    "knigi": "Книги",
    # Косметика и здоровье
    "parfyumeriya": "Парфумерія",
    "parfumeriya": "Парфумерія",
    "uhod-za-licom": "Догляд за обличчям",
    "dohlyad-za-oblychchyam": "Догляд за обличчям",
    "makiyazh": "Макіяж",
    "uhod-za-volosami": "Догляд за волоссям",
    "dohlyad-za-volossyam": "Догляд за волоссям",
    "uhod-za-telom": "Догляд за тілом",
    "dohlyad-za-tilom": "Догляд за тілом",
    "hihiyena": "Гігієна",
    "gigiena": "Гігієна",
    "domashnyaya-apteka": "Домашня аптека",
    "domashnya-apteka": "Домашня аптека",
    "ortopedicheskie-izdeliya": "Ортопедичні вироби",
    # Прочее
    "drugaya-odezhda": "Інший одяг",
    "drugoe": "Інше",
    "other": "Інше",
}

_ITEM_SLUG_RE = re.compile(r"^\d+-")
_DIGITS_ONLY_RE = re.compile(r"^\d+$")
_HAS_ASCII_LETTERS_RE = re.compile(r"[A-Za-z]")

_TITLE_GROUP_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("rubashki", ("сорочк", "рубаш", "блуз", "sorochk", "rubash", "bluz")),
    ("platya", ("сукн", "платт", "плать", "сарафан", "sukn", "platt", "sarafan")),
    ("yubki", ("спідниц", "юбк", "spidn", "yubk")),
    ("shtany", ("штани", "штанів", "брюк", "джинс", "лосін", "легінс", "shtan", "bryuk", "dzhins", "dzhyns")),
    ("shorty", ("шорт", "short")),
    ("futbolki", ("футболк", "майк", "поло", "топ ", "топік", "futbolk", "maik", "mayk", "polo")),
    ("verhnyaya-odezhda", ("куртк", "пальт", "пуховик", "плащ", "вітровк", "жилет", "шуб", "дублянк", "парка", "kurtk", "palto", "puhovik", "vetrovk", "zhilet")),
    ("kofty", ("светр", "світер", "кофт", "джемпер", "кардиган", "худі", "світшот", "толстовк", "водолазк", "гольф", "реглан", "пуловер", "svetr", "sviter", "koft", "dzhemper", "kardigan", "hudi", "svitshot")),
    ("kostyumy", ("костюм", "піджак", "пиджак", "жакет", "блейзер", "kostyum", "kostium", "pidzhak", "zhaket")),
    ("obuv", ("кросівк", "кроссовк", "кеди", "кед ", "черевик", "ботинк", "чобіт", "чобот", "сапог", "туфл", "босоніж", "сандал", "лофер", "мокасин", "шльопан", "взутт", "обув", "krosivk", "krossovk", "kedy", "cherevyk", "tufli", "vzuttya")),
    ("nizhnee-bele", ("білизн", "белье", "піжам", "пижам", "халат", "бюстгальтер", "трус", "купальник", "плавки", "боді", "корсет", "ночнуш", "нічн", "pizham", "kupalnyk", "bilyzn")),
    ("sumki", ("сумк", "рюкзак", "клатч", "гаманець", "кошелек", "барсетк", "sumk", "ryukzak", "haman")),
    ("golovnye-ubory", ("шапк", "кепк", "бейсболк", "панам", "берет", "капелюх", "шляп", "shapk", "kepk")),
    ("sharfy", ("шарф", "хустк", "платок", "палантин", "снуд", "sharf", "khustk")),
    ("aksessuary", ("ремінь", "ремень", "пояс", "окуляр", "очки", "годинник", "часы", "браслет", "сережк", "ланцюж", "кольє", "підвіск", "каблучк", "прикрас")),
    ("hihiyena", ("парфум", "духи", "крем ", "шампунь", "гель ", "помад", "туш ", "пудр", "тіні ", "косметик", "сироватк", "лосьйон")),
]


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
    if not raw_key or raw_key in (DEFAULT_CATEGORY_KEY, "item", "p"):
        return DEFAULT_CATEGORY_LABEL

    parts = raw_key.split("/", 1)
    section = parts[0].strip()
    if not section or section in (DEFAULT_CATEGORY_KEY, "item", "p"):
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


def infer_category_from_title_and_slug(title: str = "", url: str = "") -> tuple[str, str]:
    """
    Определяет (category_key, category_label) по названию товара и слагу URL,
    когда в ссылке Shafa нет пути категории (например, /uk/item/12345-slug).
    """
    combined = f"{title or ''} {url or ''}".lower()
    if not combined.strip():
        return DEFAULT_CATEGORY_KEY, DEFAULT_CATEGORY_LABEL

    # 1. Определяем раздел (пол/возраст)
    section = ""
    if any(w in combined for w in ("дитяч", "детск", "для хлопч", "для дівч", "для мальч", "для девоч", "малюк", "малыш", "dityach", "dytyach")):
        section = "kids"
    elif any(w in combined for w in ("чоловіч", "мужск", "cholovich", "muzhsk")):
        section = "men"
    elif any(w in combined for w in ("жіноч", "женск", "zhinoch", "zhensk", "сукн", "платт", "спідниц", "бюстгальтер", "блуз", "sukn", "spidn")):
        section = "women"

    # 2. Определяем группу товара
    group = ""
    for group_key, keywords in _TITLE_GROUP_RULES:
        if any(kw in combined for kw in keywords):
            group = group_key
            break

    if group in ("sumki", "golovnye-ubory", "sharfy", "aksessuary") and not section:
        section = "aksesuary"
    elif group == "hihiyena" and not section:
        section = "cosmetics"

    if section and group:
        key = f"{section}/{group}"
        return key, format_category_label(key)
    if group:
        key = f"clothes/{group}"
        return key, format_category_label(key)
    if section:
        return section, format_category_label(section)

    return DEFAULT_CATEGORY_KEY, DEFAULT_CATEGORY_LABEL


def parse_category_from_url(url: str, title: str = "") -> tuple[str, str]:
    """
    Извлекает (category_key, category_label) напрямую из URL товара Shafa.ua:
    /{uk|ru?}/{section}/{group}/{subcategory?}/{item_id}-...
    Для коротких ссылок (/uk/item/... или /uk/p/...) определяет категорию по title и слагу.
    """
    if not url or not isinstance(url, str):
        if title:
            return infer_category_from_title_and_slug(title, "")
        return DEFAULT_CATEGORY_KEY, DEFAULT_CATEGORY_LABEL

    raw_url = url.strip()
    if not raw_url:
        if title:
            return infer_category_from_title_and_slug(title, "")
        return DEFAULT_CATEGORY_KEY, DEFAULT_CATEGORY_LABEL

    parse_target = raw_url
    if "://" not in parse_target and not parse_target.startswith("/"):
        parse_target = "https://" + parse_target

    try:
        parsed = urlparse(parse_target)
        path = parsed.path or ""
    except Exception:
        return infer_category_from_title_and_slug(title, raw_url)

    raw_segments = path.split("/")
    segments = [seg.strip() for seg in raw_segments if seg.strip()]

    if not segments:
        return infer_category_from_title_and_slug(title, raw_url)

    if segments[0].lower() in ("uk", "ru"):
        segments = segments[1:]

    if not segments:
        return infer_category_from_title_and_slug(title, raw_url)

    # Короткие ссылки Shafa (/p/123 и /item/123-slug) не содержат категорию в пути
    if segments[0].lower() in ("p", "item"):
        return infer_category_from_title_and_slug(title, raw_url)

    item_idx = -1
    for idx, seg in enumerate(segments):
        if _ITEM_SLUG_RE.match(seg) or _DIGITS_ONLY_RE.match(seg):
            item_idx = idx
            break

    if item_idx <= 0:
        return infer_category_from_title_and_slug(title, raw_url)

    cat_segments = segments[:item_idx]
    section = cat_segments[0].lower()
    if section in ("p", "item"):
        return infer_category_from_title_and_slug(title, raw_url)

    if len(cat_segments) >= 2:
        group = cat_segments[1].lower()
        category_key = f"{section}/{group}"
    else:
        category_key = section

    category_label = format_category_label(category_key)
    return category_key, category_label


def ensure_entry_category(entry: dict) -> bool:
    """
    Гарантирует наличие понятных локализованных category_key и category_label в карточке товара.
    Автоматически пересчитывает устаревшие 'item' ключи и транслитерированные подписи.
    Возвращает True, если поля были добавлены или обновлены.
    """
    if not isinstance(entry, dict):
        return False

    existing_key = entry.get("category_key")
    existing_label = entry.get("category_label")

    has_key = isinstance(existing_key, str) and existing_key.strip() != ""
    has_label = isinstance(existing_label, str) and existing_label.strip() != ""

    needs_reparse = (
        not has_key
        or existing_key.strip().lower() in ("item", "p")
        or existing_key.strip().lower().startswith("item/")
    )

    if needs_reparse:
        url = entry.get("url", "")
        title = entry.get("title", "")
        parsed_key, parsed_label = parse_category_from_url(url, title=title)
        changed = (parsed_key != existing_key) or (parsed_label != existing_label)
        entry["category_key"] = parsed_key
        entry["category_label"] = parsed_label
        return changed

    # Переформатируем подпись, если её нет или в ней остался старый транслит латиницей
    if not has_label or _HAS_ASCII_LETTERS_RE.search(existing_label):
        new_label = format_category_label(existing_key)
        if new_label != existing_label:
            entry["category_label"] = new_label
            return True

    return False
