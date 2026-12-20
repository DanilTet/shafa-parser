import time
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from src.config import (
    SELECTOR_CATEGORY_MODAL_XPATH,
    SELECTOR_DROPDOWN_MENU_CSS,
    SELENIUM_WAIT_TIMEOUT,
)
from src.utils.logger import logger


def escape_xpath_literal(value: str) -> str:
    """
    Безопасно экранирует произвольную строку для подстановки в XPath-выражение.
    Корректно обрабатывает одинарные кавычки ('), двойные кавычки (") и их одновременное присутствие.
    """
    text = ""
    if value is not None:
        text = str(value)

    if "'" not in text:
        return f"'{text}'"

    if '"' not in text:
        return f'"{text}"'

    raw_parts = text.split("'")
    concat_args = []
    total_parts = len(raw_parts)
    for index in range(total_parts):
        part = raw_parts[index]
        if part != "":
            concat_args.append(f"'{part}'")
        if index < total_parts - 1:
            concat_args.append("\"'\"")

    joined = ", ".join(concat_args)
    return f"concat({joined})"


def safe_react_input(driver, element, text) -> bool:
    """
    Универсальный ввод текста в контролируемый React input/textarea
    через нативный setter прототипа и генерацию событий input/change.
    """
    str_value = ""
    if text is not None:
        str_value = str(text)

    js_script = """
    const el = arguments[0];
    const val = arguments[1];
    el.scrollIntoView({block: 'center'});

    const isTextarea = el.tagName.toLowerCase() === 'textarea';
    const proto = isTextarea ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
    const nativeSetter = Object.getOwnPropertyDescriptor(proto, 'value').set;

    nativeSetter.call(el, val);
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    """
    try:
        driver.execute_script(js_script, element, str_value)
        time.sleep(0.3)
        return True
    except Exception:
        try:
            element.clear()
            element.send_keys(str_value)
            return True
        except Exception:
            return False


def close_escape_popup(driver, pre_wait_seconds: float = 2.0):
    """Закрывает всплывающее ИИ-окно или подсказку Шафы отправкой клавиши Escape в body."""
    logger.info("Ожидание и закрытие всплывающего окна ИИ...")
    if pre_wait_seconds > 0:
        time.sleep(pre_wait_seconds)
    try:
        body = driver.find_element(By.TAG_NAME, "body")
        body.send_keys(Keys.ESCAPE)
        time.sleep(0.5)
        body.send_keys(Keys.ESCAPE)
    except Exception:
        pass


def close_modal_by_xpath(driver, modal_xpath: str = SELECTOR_CATEGORY_MODAL_XPATH) -> bool:
    """Закрывает активное модальное окно через Escape, если оно отображается на странице."""
    try:
        modals = driver.find_elements(By.XPATH, modal_xpath)
        for modal in modals:
            if modal.is_displayed():
                logger.info("Закрытие активного модального окна через Escape...")
                body = driver.find_element(By.TAG_NAME, "body")
                body.send_keys(Keys.ESCAPE)
                time.sleep(0.5)
                return True
    except Exception:
        pass
    return False


def extract_combobox_dropdown_options(dropdown) -> list[tuple]:
    """
    Извлекает список листовых пунктов (element, text) из открытого меню React-Select,
    отсеивая родительские контейнеры со склеенным многострочным текстом.
    Использует быстрый одноразовый JS-проход при наличии реального WebDriver (dropdown.parent)
    и безопасный Selenium-фоллбэк для совместимости с моками.
    """
    result = []
    if dropdown is None:
        return result

    driver = getattr(dropdown, "parent", None)
    if driver is not None and hasattr(driver, "execute_script"):
        try:
            js_extract = """
            const root = arguments[0];
            const divs = root.querySelectorAll('div');
            const out = [];
            for (let i = 0; i < divs.length; i++) {
                const el = divs[i];
                const rawText = (typeof el.innerText === 'string') ? el.innerText : (el.textContent || '');
                const txt = rawText.trim();
                if (!txt || txt.indexOf('\\n') !== -1) {
                    continue;
                }
                const children = el.querySelectorAll('div');
                let hasTextChild = false;
                for (let j = 0; j < children.length; j++) {
                    const child = children[j];
                    const childRaw = (typeof child.innerText === 'string') ? child.innerText : (child.textContent || '');
                    if (childRaw.trim()) {
                        hasTextChild = true;
                        break;
                    }
                }
                if (!hasTextChild) {
                    out.push([el, txt]);
                }
            }
            return out;
            """
            js_options = driver.execute_script(js_extract, dropdown)
            if isinstance(js_options, (list, tuple)):
                for pair in js_options:
                    if isinstance(pair, (list, tuple)) and len(pair) == 2:
                        option_el = pair[0]
                        raw_pair_text = pair[1]
                        if option_el is not None and raw_pair_text is not None:
                            clean_pair_text = str(raw_pair_text).strip()
                            if clean_pair_text:
                                result.append((option_el, clean_pair_text))
                return result
        except Exception:
            pass

    raw_divs = dropdown.find_elements(By.XPATH, ".//div")
    if not isinstance(raw_divs, (list, tuple)):
        return result

    for option in raw_divs:
        try:
            raw_text = option.text
            if raw_text is None:
                continue
            opt_text = str(raw_text).strip()
            if not opt_text:
                continue
            if "\n" in opt_text:
                continue

            has_text_child_div = False
            try:
                child_divs = option.find_elements(By.XPATH, ".//div")
                if isinstance(child_divs, (list, tuple)) and len(child_divs) > 0:
                    for child in child_divs:
                        child_txt = child.text
                        if child_txt is not None and str(child_txt).strip():
                            has_text_child_div = True
                            break
            except Exception:
                has_text_child_div = False

            if has_text_child_div:
                continue

            result.append((option, opt_text))
        except Exception:
            continue

    return result


def select_react_combobox_option(
    driver,
    input_element,
    value: str,
    wait=None,
    use_safe_input: bool = False,
    fallback_enter: bool = False,
    dropdown_css: str = SELECTOR_DROPDOWN_MENU_CSS,
    type_pause: float = 0.8,
) -> bool:
    """
    Общий метод ввода значения и выбора точного совпадения из выпадающего меню React-Select (combobox).
    Возвращает True, если пункт найден в меню (или подтверждён через Enter при fallback_enter=True).
    """
    clean_val = ""
    if value is not None:
        clean_val = str(value).strip()
    if not clean_val:
        return False

    active_wait = wait
    if active_wait is None:
        active_wait = WebDriverWait(driver, SELENIUM_WAIT_TIMEOUT)

    if use_safe_input:
        safe_react_input(driver, input_element, clean_val)
    else:
        try:
            input_element.click()
        except Exception:
            driver.execute_script("arguments[0].click();", input_element)
        input_element.send_keys(clean_val)

    if type_pause > 0:
        time.sleep(type_pause)

    target_lower = clean_val.lower()
    try:
        dropdown = active_wait.until(
            EC.visibility_of_element_located((By.CSS_SELECTOR, dropdown_css))
        )
        options_with_text = extract_combobox_dropdown_options(dropdown)
        for option, opt_text in options_with_text:
            try:
                if opt_text.lower() == target_lower:
                    driver.execute_script(
                        "arguments[0].scrollIntoView({block: 'center'});",
                        option,
                    )
                    time.sleep(0.2)
                    option.click()
                    return True
            except Exception:
                continue

        if fallback_enter:
            input_element.send_keys(Keys.ENTER)
            return True
    except Exception:
        if fallback_enter:
            try:
                input_element.send_keys(Keys.ENTER)
                return True
            except Exception:
                return False

    return False
