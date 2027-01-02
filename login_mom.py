"""
Скрипт разового ручного входа в изолированный аккаунт Shafa.ua (аккаунт мамы).

Открывает видимый Chrome строго с --user-data-dir=MOM_CHROME_PROFILE_DIR
на странице https://shafa.ua/uk/login, ждёт нажатия Enter после входа,
сохраняет cookies в MOM_COOKIES_FILE и закрывает браузер.
"""
import os

from dotenv import load_dotenv
from selenium import webdriver
from selenium.webdriver.chrome.options import Options

from src.api.shafa_graphql import ShafaGraphQLClient
from src.config import (
    BASE_DIR,
    MOM_CHROME_PROFILE_DIR,
    MOM_COOKIES_FILE,
    SHAFA_LOGIN_URL,
    resolve_config_path,
)


def resolve_mom_paths(
    chrome_profile_dir: str | None = None,
    cookies_file: str | None = None,
) -> tuple[str, str]:
    """Определяет пути профиля Chrome и файла cookies для аккаунта мамы с учётом .env."""
    load_dotenv(os.path.join(BASE_DIR, ".env"))

    if chrome_profile_dir is not None and str(chrome_profile_dir).strip():
        resolved_profile = resolve_config_path(chrome_profile_dir, MOM_CHROME_PROFILE_DIR)
    else:
        resolved_profile = resolve_config_path(
            os.getenv("MOM_CHROME_PROFILE_DIR"),
            MOM_CHROME_PROFILE_DIR,
        )

    if cookies_file is not None and str(cookies_file).strip():
        resolved_cookies = resolve_config_path(cookies_file, MOM_COOKIES_FILE)
    else:
        resolved_cookies = resolve_config_path(
            os.getenv("MOM_COOKIES_FILE"),
            MOM_COOKIES_FILE,
        )

    return resolved_profile, resolved_cookies


def login_mom(
    chrome_profile_dir: str | None = None,
    cookies_file: str | None = None,
    input_fn=input,
) -> int:
    """
    Запускает видимый Chrome в изолированном профиле, открывает страницу входа Shafa.ua,
    после нажатия Enter сохраняет cookies в cookies_file и закрывает браузер.
    Возвращает количество сохранённых cookies.
    """
    profile_dir, cookies_path = resolve_mom_paths(
        chrome_profile_dir=chrome_profile_dir,
        cookies_file=cookies_file,
    )

    os.makedirs(profile_dir, exist_ok=True)
    cookies_parent = os.path.dirname(os.path.abspath(cookies_path))
    if cookies_parent:
        os.makedirs(cookies_parent, exist_ok=True)

    print(f"Профиль Chrome (изолированный): {profile_dir}")
    print(f"Файл cookies (изолированный): {cookies_path}")
    print(f"Открываем {SHAFA_LOGIN_URL} ...")

    options = Options()
    options.add_argument(f"--user-data-dir={profile_dir}")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-logging"])
    options.add_argument("--start-maximized")

    driver = None
    gql_client = None
    synced_count = 0

    try:
        driver = webdriver.Chrome(options=options)
        try:
            driver.maximize_window()
        except Exception:
            pass

        driver.get(SHAFA_LOGIN_URL)

        print("")
        print("1. Войдите вручную в аккаунт Shafa.ua в открывшемся окне Chrome.")
        print("2. Убедитесь, что вход выполнен успешно (виден личный кабинет).")
        input_fn("3. Нажмите Enter в этой консоли, чтобы сохранить cookies и закрыть браузер... ")

        gql_client = ShafaGraphQLClient(
            cookies_path=cookies_path,
            auto_load_cookies=False,
        )
        synced_count = gql_client.sync_cookies_from_driver(driver, save_to_file=True)

        if synced_count > 0:
            print(f"Сохранено {synced_count} cookies в {cookies_path}.")
            try:
                viewer = gql_client.check_auth()
                if isinstance(viewer, dict):
                    account_name = viewer.get("username")
                    if not account_name:
                        account_name = viewer.get("id")
                    if account_name:
                        print(f"Авторизация подтверждена для аккаунта: {account_name}")
                else:
                    print("Внимание: cookies сохранены, но GraphQL API не подтвердил активную сессию.")
            except Exception as err:
                print(f"Cookies сохранены, но не удалось проверить сессию через API: {err}")
        else:
            print("Внимание: не найдено cookies домена shafa.ua. Проверьте вход и повторите.")

        return synced_count
    finally:
        if gql_client is not None:
            try:
                gql_client.close()
            except Exception:
                pass
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass


if __name__ == "__main__":
    login_mom()
