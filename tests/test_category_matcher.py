from src.publisher.category_matcher import (
    detect_gender_profile,
    is_valid_category_candidate,
    score_category_candidate,
)

def test_detect_gender_profile():
    # Мужская одежда
    assert detect_gender_profile("Сорочка чоловіча boss блакитна m з ліоцеллу", ["Сорочки", "Чоловічий одяг"]) == "men"
    assert detect_gender_profile("Джинсы men levis 501", ["Джинсы"]) == "men"
    
    # Женская одежда
    assert detect_gender_profile("Сукня жіноча zara міді", ["Сукні", "Жіночий одяг"]) == "women"
    assert detect_gender_profile("Женская кофта atmosphere", ["Кофты"]) == "women"
    
    # Детская одежда (имеет приоритет даже если есть 'для мальчика')
    assert detect_gender_profile("Дитяча куртка для хлопчика", ["Куртки", "Дитячий одяг"]) == "kids"
    
    # Неопределенный
    assert detect_gender_profile("Шарф синий теплый", ["Аксессуары"]) == "unknown"


def test_user_case_mens_boss_shirt():
    """
    Тестирование точного случая пользователя:
    Товар: мужская сорочка
    Категории из парсера: ['Сорочки', 'Чоловічий одяг', 'Сорочки та теніски']
    Рекомендации от Шафы (на русском языке):
      1. Рубашки | Мужская одежда/Рубашки и тенниски/Рубашки
      2. Рубашки | Женская одежда/Рубашки и блузы/Рубашки
      3. Платья миди | Женская одежда/Платья/Платья миди
      4. Рубашки и блузы | Женская одежда/Для беременных/Рубашки и блузы
    """
    title = "Сорочка чоловіча boss блакитна m з ліоцеллу"
    target_cats = ["Сорочки", "Чоловічий одяг", "Сорочки та теніски"]
    gender = detect_gender_profile(title, target_cats)
    assert gender == "men"

    # Кандидат 1: Мужская рубашка (должен выиграть с большим отрывом)
    score1 = score_category_candidate(
        btn_title="Рубашки",
        btn_path="Мужская одежда/Рубашки и тенниски/Рубашки",
        target_categories=target_cats,
        gender=gender
    )
    assert score1 > 100.0

    # Кандидат 2: Женская рубашка (должна быть отклонена из-за несовместимого гендера)
    score2 = score_category_candidate(
        btn_title="Рубашки",
        btn_path="Женская одежда/Рубашки и блузы/Рубашки",
        target_categories=target_cats,
        gender=gender
    )
    assert score2 < 0

    # Кандидат 3: Платья миди
    score3 = score_category_candidate(
        btn_title="Платья миди",
        btn_path="Женская одежда/Платья/Платья миди",
        target_categories=target_cats,
        gender=gender
    )
    assert score3 < 0

    # Кандидат 4: Для беременных
    score4 = score_category_candidate(
        btn_title="Рубашки и блузы",
        btn_path="Женская одежда/Для беременных/Рубашки и блузы",
        target_categories=target_cats,
        gender=gender
    )
    assert score4 < 0

    # Кандидат 1 побеждает всех
    assert score1 > score2
    assert score1 > score3
    assert score1 > score4


def test_womens_dress():
    title = "Сукня жіноча чорна вечірня"
    target_cats = ["Сукні", "Жіночий одяг", "Плаття"]
    gender = detect_gender_profile(title, target_cats)
    assert gender == "women"

    score_dress = score_category_candidate(
        btn_title="Платья миди",
        btn_path="Женская одежда/Платья/Платья миди",
        target_categories=target_cats,
        gender=gender
    )
    assert score_dress > 100.0

    score_mens = score_category_candidate(
        btn_title="Рубашки",
        btn_path="Мужская одежда/Рубашки и тенниски/Рубашки",
        target_categories=target_cats,
        gender=gender
    )
    assert score_mens < 0


def test_detect_gender_profile_womens_mango_and_word_boundaries():
    """Женская рубашка Mango и слова с подстрокой man (mango, woman, roman) не должны давать 'men'."""
    title_mango = "Сорочка жіноча mango зелена m бавовна"
    cats_mango = ["Сорочки", "Жіночий одяг", "Сорочки та блузи"]
    assert detect_gender_profile(title_mango, cats_mango) == "women"

    # Даже без явной категории 'Жіночий одяг' подстрока 'man' в 'mango' не должна давать 'men'
    assert detect_gender_profile(title_mango, ["Сорочки"]) == "women"
    assert detect_gender_profile("Рубашка mango зеленая", ["Сорочки"]) == "unknown"
    assert detect_gender_profile("Платье roman originals", ["Сукні"]) == "unknown"
    assert detect_gender_profile("Shirt woman cotton", ["Сорочки"]) == "women"

    # Жёсткий приоритет явных категорий донора
    assert detect_gender_profile("Рубашка men style", ["Сорочки", "Жіночий одяг"]) == "women"
    assert detect_gender_profile("Куртка woman style", ["Куртки", "Чоловічий одяг"]) == "men"
    assert detect_gender_profile("Кофта women style", ["Кофти", "Дитячий одяг"]) == "kids"


def test_filter_empty_pathless_and_system_category_candidates():
    """Пустые элементы '' [], кнопки без пути и системные кнопки невалидны и не получают положительный балл."""
    target_cats = ["Сорочки", "Жіночий одяг", "Сорочки та блузи"]

    invalid_cases = [
        ("", ""),
        ("   ", "   "),
        ("Сорочки", ""),
        ("", "Жіночий одяг/Сорочки та блузи"),
        ("Додати товар", "Навігація"),
        ("Каталог", "Меню"),
        ("Додати річ", "Форма"),
    ]
    for btn_title, btn_path in invalid_cases:
        assert is_valid_category_candidate(btn_title, btn_path) is False
        score = score_category_candidate(
            btn_title=btn_title,
            btn_path=btn_path,
            target_categories=target_cats,
            gender="women",
        )
        assert score < 0

    assert is_valid_category_candidate("Сорочки", "Жіночий одяг/Сорочки та блузи/Сорочки") is True
