import os
import time
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from src.config import (
    CHROME_PROFILE_PATH,
    HIDDEN_WINDOW_HEIGHT,
    HIDDEN_WINDOW_WIDTH,
    HIDDEN_WINDOW_X,
    HIDDEN_WINDOW_Y,
    HTTP_USER_AGENT,
    SELECTOR_AUTH_FORM_OR_PROFILE_XPATH,
    SELECTOR_AUTH_LOGIN_BUTTON_XPATH,
    SELENIUM_WAIT_TIMEOUT,
    SHAFA_NEW_ITEM_URL,
)
from src.utils.display_utils import get_secondary_monitor
from src.utils.logger import logger


def check_chrome_profile_lock(profile_path: str):
    """
    Проверяет, не занят ли профиль Chrome другим активным процессом
    (через SingletonLock или заблокированный файл lockfile в Windows).
    """
    if not profile_path:
        return
    if not os.path.exists(profile_path):
        return

    singleton_lock_path = os.path.join(profile_path, "SingletonLock")
    if os.path.lexists(singleton_lock_path):
        raise RuntimeError(
            "Профиль браузера бота уже занят (обнаружен SingletonLock). "
            "Закройте ранее открытое окно браузера бота и повторите попытку."
        )

    win_lockfile_path = os.path.join(profile_path, "lockfile")
    if os.path.exists(win_lockfile_path):
        try:
            os.remove(win_lockfile_path)
        except PermissionError as err:
            raise RuntimeError(
                "Профиль браузера бота уже используется другим запущенным окном Chrome. "
                "Закройте открытое окно браузера бота и повторите попытку."
            ) from err


class BrowserManager:
    """
    Управляет жизненным циклом Chrome WebDriver независимо от модуля публикации:
    - проверка блокировки профиля (SingletonLock / lockfile);
    - запуск и позиционирование окна (основной монитор, 2-й монитор, скрытый режим);
    - проверка авторизации на Shafa.ua (is_authorized);
    - открытие и автоматическое закрытие отработанных вкладок.
    """

    def __init__(
        self,
        use_secondary_monitor: bool = True,
        hidden_mode: bool = False,
        profile_path: str = None,
        auto_start: bool = True,
        headless: bool = False,
    ):
        self.driver = None
        self.wait = None
        self.headless = bool(headless)
        self.hidden_mode = hidden_mode
        self.use_secondary_monitor = use_secondary_monitor
        if profile_path is None:
            self.profile_path = CHROME_PROFILE_PATH
        else:
            self.profile_path = profile_path
        self._initial_tab_consumed = False

        if auto_start:
            self.start()

    def start(self):
        """Запускает Chrome с пользовательским профилем и настраивает положение окна."""
        if self.driver is not None:
            return self.driver

        logger.info("Запуск браузера Chrome...")
        check_chrome_profile_lock(self.profile_path)

        options = Options()
        if self.profile_path:
            options.add_argument(f"--user-data-dir={self.profile_path}")
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_experimental_option("excludeSwitches", ["enable-logging"])

        target_monitor = None
        if self.headless:
            logger.info("👻 Headless-режим: Chrome запущен без графического окна.")
            options.add_argument("--headless=new")
            options.add_argument("--window-size=1920,1080")
            options.add_argument(f"--user-agent={HTTP_USER_AGENT}")
        elif self.hidden_mode:
            logger.info("🫥 Скрытый режим: браузер запущен в фоне (без отображения на экране).")
            options.add_argument(f"--window-position={HIDDEN_WINDOW_X},{HIDDEN_WINDOW_Y}")
            options.add_argument(f"--window-size={HIDDEN_WINDOW_WIDTH},{HIDDEN_WINDOW_HEIGHT}")
        elif self.use_secondary_monitor:
            target_monitor = get_secondary_monitor()
            if target_monitor:
                logger.info(
                    f"🖥️ Обнаружен второй монитор (x={target_monitor['x']}, y={target_monitor['y']}). "
                    f"Открываем браузер на дополнительном экране!"
                )
                options.add_argument(f"--window-position={target_monitor['x']},{target_monitor['y']}")
                options.add_argument(f"--window-size={target_monitor['width']},{target_monitor['height']}")
                options.add_argument("--start-maximized")
            else:
                options.add_argument("--start-maximized")
        else:
            options.add_argument("--start-maximized")

        try:
            self.driver = webdriver.Chrome(options=options)
        except Exception as err:
            self.close()
            error_text = str(err)
            if (
                "DevToolsActivePort" in error_text
                or "user data directory is already in use" in error_text
                or "profile appears to be in use" in error_text
                or "SingletonLock" in error_text
            ):
                user_msg = (
                    "Не удалось запустить браузер: профиль Chrome бота занят другим окном. "
                    "Закройте ранее открытое окно браузера бота и повторите попытку."
                )
                logger.error(user_msg)
                raise RuntimeError(user_msg) from err
            raise

        if self.headless:
            pass
        elif self.hidden_mode:
            try:
                self.driver.set_window_position(HIDDEN_WINDOW_X, HIDDEN_WINDOW_Y)
            except Exception:
                pass
        elif target_monitor:
            try:
                self.driver.set_window_position(target_monitor["x"], target_monitor["y"])
                self.driver.maximize_window()
            except Exception:
                pass
        else:
            try:
                self.driver.maximize_window()
            except Exception:
                pass

        self.wait = WebDriverWait(self.driver, SELENIUM_WAIT_TIMEOUT)
        self._initial_tab_consumed = False
        return self.driver

    def reveal_window(self, use_secondary_monitor: bool = None):
        """Мгновенно перемещает и разворачивает скрытый браузер на целевой монитор."""
        if self.driver is None:
            return
        if self.headless:
            return

        use_secondary = self.use_secondary_monitor
        if use_secondary_monitor is not None:
            use_secondary = use_secondary_monitor

        logger.info("🪄 Раскрытие окна браузера на экране...")
        try:
            target_monitor = None
            if use_secondary:
                target_monitor = get_secondary_monitor()

            if target_monitor:
                self.driver.set_window_position(target_monitor["x"], target_monitor["y"])
            else:
                self.driver.set_window_position(0, 0)

            self.driver.maximize_window()

            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass

            logger.info("✅ Браузер успешно отображен на экране!")
        except Exception as err:
            logger.error(f"Не удалось развернуть окно браузера: {err}")

    def is_authorized(self) -> bool:
        """Проверяет, авторизован ли пользователь на Shafa.ua."""
        if self.driver is None:
            return False

        try:
            logger.info("Проверка статуса авторизации на Shafa.ua...")
            self.driver.get(SHAFA_NEW_ITEM_URL)
            time.sleep(2)
            current_url = (self.driver.current_url or "").lower()

            if "login" in current_url or "signup" in current_url or "auth" in current_url:
                logger.warning("Сессия отсутствует или истекла (редирект на страницу входа).")
                return False

            form_elements = self.driver.find_elements(
                By.XPATH,
                SELECTOR_AUTH_FORM_OR_PROFILE_XPATH,
            )
            if form_elements:
                logger.info("✅ Авторизация подтверждена!")
                return True

            login_buttons = self.driver.find_elements(
                By.XPATH,
                SELECTOR_AUTH_LOGIN_BUTTON_XPATH,
            )
            if login_buttons:
                logger.warning("Найдена кнопка входа: пользователь не авторизован.")
                return False

            if "/new" in current_url:
                logger.info("✅ Авторизация подтверждена!")
                return True

            return False
        except Exception as err:
            logger.error(f"Ошибка при проверке авторизации: {err}")
            return False

    def open_new_tab(self, url: str = "about:blank") -> str:
        """Открывает новую вкладку с указанным URL и переключает фокус на неё."""
        self.driver.execute_script("window.open(arguments[0], '_blank');", url)
        handles = self.driver.window_handles
        new_handle = handles[-1]
        self.driver.switch_to.window(new_handle)
        return new_handle

    def prepare_work_tab(self, target_url: str) -> str:
        """
        Готовит вкладку для работы с формой объявления:
        первую вкладку переиспользует, для следующих открывает новую.
        """
        if not self._initial_tab_consumed:
            logger.info("Использование текущей вкладки для создания объявления...")
            current_url = (self.driver.current_url or "").lower()
            if "/new" not in current_url:
                self.driver.get(target_url)
            self._initial_tab_consumed = True
            return self.driver.current_window_handle

        logger.info("Открытие новой вкладки для создания следующего объявления...")
        return self.open_new_tab(target_url)

    def close_current_tab_and_switch(self, fallback_handle: str = None):
        """
        Безопасно закрывает текущую вкладку (если открыто больше одной)
        и переключается на fallback_handle или последнюю оставшуюся вкладку.
        """
        if self.driver is None:
            return

        try:
            handles = list(self.driver.window_handles)
        except Exception:
            return

        if len(handles) <= 1:
            return

        try:
            self.driver.close()
        except Exception:
            pass

        try:
            remaining = list(self.driver.window_handles)
            if not remaining:
                return
            if fallback_handle and fallback_handle in remaining:
                self.driver.switch_to.window(fallback_handle)
            else:
                self.driver.switch_to.window(remaining[-1])
        except Exception:
            pass

    def cleanup_extra_tabs(self, keep_current: bool = True):
        """
        Закрывает лишние накопленные вкладки, чтобы браузер не расходовал ОЗУ
        на длинных пачках при auto_publish=True. Оставляет ровно одну активную вкладку.
        """
        if self.driver is None:
            return

        try:
            handles = list(self.driver.window_handles)
        except Exception:
            return

        if len(handles) <= 1:
            return

        handle_to_keep = None
        if keep_current:
            try:
                current = self.driver.current_window_handle
                if current in handles:
                    handle_to_keep = current
            except Exception:
                handle_to_keep = None

        if not handle_to_keep:
            handle_to_keep = handles[-1]

        closed_count = 0
        for handle in handles:
            if handle == handle_to_keep:
                continue
            try:
                self.driver.switch_to.window(handle)
                self.driver.close()
                closed_count += 1
            except Exception:
                pass

        try:
            remaining = list(self.driver.window_handles)
            if handle_to_keep in remaining:
                self.driver.switch_to.window(handle_to_keep)
            elif remaining:
                self.driver.switch_to.window(remaining[-1])
        except Exception:
            pass

        if closed_count > 0:
            logger.info(f"🧹 Закрыто отработанных вкладок: {closed_count} (для экономии ОЗУ).")

    def is_alive(self) -> bool:
        """Проверяет, живо ли окно браузера и есть ли хотя бы одна открытая вкладка."""
        if self.driver is None:
            return False
        try:
            handles = self.driver.window_handles
            if handles and len(handles) > 0:
                return True
            return False
        except Exception:
            return False

    def close(self):
        """Аккуратно закрывает только собственный экземпляр драйвера браузера."""
        if getattr(self, "driver", None) is not None:
            try:
                self.driver.quit()
            except Exception as err:
                logger.warning(f"Предупреждение при закрытии драйвера браузера: {err}")
            finally:
                self.driver = None
                self.wait = None
