import concurrent.futures
import io
import threading
import logging
import time
import re
import webbrowser
import tkinter as tk
import tkinter.messagebox as messagebox
import customtkinter as ctk
import requests
from PIL import Image

from src.config import (
    CHROME_WORKER_LOCK_PATH,
    CROPPED_FOLDER,
    GUI_LOG_MAX_LINES,
    SAVE_FOLDER,
)
from src.dictionaries import UI_PLACEHOLDER_TITLES
from src.utils.file_utils import prepare_image_folder
from src.utils.image_utils import prepare_images_for_upload
from src.utils.lock_utils import InterProcessFileLock
from src.browser.manager import BrowserManager
from src.scraper.parser import ShafaParser
from src.scraper.profile_scanner import ProfileScanner
from src.sync.pipeline_runner import (
    PipelineRunner,
    fetch_my_item_live_stats,
    filter_my_active_items,
    format_short_published_date,
    summarize_my_active_categories,
)
from src.sync.profile_store import ProfileStore, load_my_items_meta
from src.sync.sold_checker import SoldChecker
from src.publisher.poster import ShafaPoster
from src.utils.display_utils import prevent_sleep, allow_sleep
from src.utils.logger import logger
from src.utils.state_manager import are_all_urls_completed, clear_state

class TextboxHandler(logging.Handler):
    def __init__(self, textbox, max_lines: int = GUI_LOG_MAX_LINES):
        super().__init__()
        self.textbox = textbox
        self.max_lines = max_lines

    def emit(self, record):
        msg = self.format(record)

        def append():
            if not self.textbox.winfo_exists():
                return

            self.textbox.configure(state="normal")
            self.textbox.insert("end", msg + "\n")

            end_index = self.textbox.index("end-1c")
            current_lines = int(end_index.split(".")[0]) - 1
            if current_lines > self.max_lines:
                excess_lines = current_lines - self.max_lines
                self.textbox.delete("1.0", f"{excess_lines + 1}.0")

            self.textbox.see("end")
            self.textbox.configure(state="disabled")

        try:
            self.textbox.after(0, append)
        except (RuntimeError, tk.TclError):
            pass

class ShafaApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("Shafa.ua Автоматизация & Синхронизация Профилей")
        self.geometry("950x800")
        
        # Модули синхронизации и аудита
        self.profile_store = ProfileStore()
        self.profile_scanner = ProfileScanner()
        self.sold_checker = SoldChecker(self.profile_store, self.profile_scanner)
        self.audit_results = []
        self.my_active_items = []
        self.relist_selected_ids = set()
        self.relist_current_page = 0
        self.relist_items_per_page = 50
        self.relist_item_vars = {}
        self.relist_thumb_cache = {}
        self.relist_thumb_executor = concurrent.futures.ThreadPoolExecutor(max_workers=6)
        self.relist_placeholder_image = self._create_relist_placeholder_image()
        self.relist_render_generation = 0
        self.relist_live_stats_cache = {}
        self.relist_live_stats_executor = concurrent.futures.ThreadPoolExecutor(max_workers=6)
        self.relist_session_cookies = {}

        # Настройка главной сетки
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=0)

        # Переменные управления
        self.is_running = False
        self.should_stop = False
        self.active_browser = None
        self.protocol("WM_DELETE_WINDOW", self.on_app_closing)

        # --- ВКЛАДКИ ПРИЛОЖЕНИЯ ---
        self.tabview = ctk.CTkTabview(self)
        self.tabview.grid(row=0, column=0, padx=10, pady=(5, 5), sticky="nsew")
        
        self.tab_manual = self.tabview.add("📋 Парсинг по ссылкам")
        self.tab_sync = self.tabview.add("🔄 Синхронизация профилей")
        self.tab_audit = self.tabview.add("🔍 Аудит проданных")
        self.tab_relist = self.tabview.add("♻️ Поднять старые")

        # Инициализация интерфейса всех вкладок
        self._setup_manual_tab()
        self._setup_sync_tab()
        self._setup_audit_tab()
        self._setup_relist_tab()

        # --- ОБЩИЙ БЛОК ЛОГОВ ---
        self.log_frame = ctk.CTkFrame(self)
        self.log_frame.grid(row=1, column=0, padx=10, pady=(0, 10), sticky="ew")
        self.log_frame.grid_columnconfigure(0, weight=1)

        self.log_label = ctk.CTkLabel(self.log_frame, text="Логи работы в реальном времени:")
        self.log_label.grid(row=0, column=0, padx=10, pady=(5, 0), sticky="w")
        
        self.log_textbox = ctk.CTkTextbox(self.log_frame, height=140, state="disabled")
        self.log_textbox.grid(row=1, column=0, padx=10, pady=(0, 5), sticky="nsew")

        # Настройка логгера
        self.setup_logging()

    def setup_logging(self):
        handler = TextboxHandler(self.log_textbox)
        handler.setLevel(logging.INFO)
        formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        handler.setFormatter(formatter)
        logger.addHandler(handler)

    def _cleanup_closed_browser(self):
        """Освобождает прошлый экземпляр браузера, если его окно уже было закрыто пользователем."""
        active_browser = self.__dict__.get("active_browser")
        if active_browser is None:
            return
        if not active_browser.is_alive():
            active_browser.close()
            self.active_browser = None

    def on_app_closing(self):
        """Корректно закрывает собственный экземпляр браузера при выходе из приложения."""
        thumb_executor = self.__dict__.get("relist_thumb_executor")
        if thumb_executor is not None:
            try:
                thumb_executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
        stats_executor = self.__dict__.get("relist_live_stats_executor")
        if stats_executor is not None:
            try:
                stats_executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
        active_browser = self.__dict__.get("active_browser")
        if active_browser is not None:
            active_browser.close()
            self.active_browser = None
        self.destroy()

    # =========================================================================
    # ВКЛАДКА 1: ПОШТУЧНЫЙ ПАРСИНГ ПО ССЫЛКАМ
    # =========================================================================
    def _setup_manual_tab(self):
        tab = self.tab_manual
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)

        # Поле ввода ссылок
        self.input_frame = ctk.CTkFrame(tab)
        self.input_frame.grid(row=0, column=0, padx=5, pady=5, sticky="nsew")
        self.input_frame.grid_columnconfigure(0, weight=1)
        self.input_frame.grid_rowconfigure(1, weight=1)

        self.url_label = ctk.CTkLabel(self.input_frame, text="Список ссылок на товары (каждая с новой строки):")
        self.url_label.grid(row=0, column=0, padx=10, pady=(5, 0), sticky="w")
        
        self.url_textbox = ctk.CTkTextbox(self.input_frame, height=100)
        self.url_textbox.grid(row=1, column=0, padx=10, pady=(0, 5), sticky="nsew")

        # Настройки
        self.settings_frame = ctk.CTkFrame(tab)
        self.settings_frame.grid(row=1, column=0, padx=5, pady=5, sticky="ew")
        self.settings_frame.grid_columnconfigure((0, 1), weight=1)
        
        self.deactivate_var = ctk.BooleanVar(value=False)
        self.deactivate_checkbox = ctk.CTkCheckBox(self.settings_frame, text="Деактивировать оригинал", variable=self.deactivate_var)
        self.deactivate_checkbox.grid(row=0, column=0, padx=10, pady=(8, 2), sticky="w")
        
        self.autopublish_var = ctk.BooleanVar(value=True)
        self.autopublish_checkbox = ctk.CTkCheckBox(self.settings_frame, text="Опубликовывать автоматически", variable=self.autopublish_var)
        self.autopublish_checkbox.grid(row=0, column=1, padx=10, pady=(8, 2), sticky="w")
        
        self.deactivate_desc = ctk.CTkLabel(self.settings_frame, text="Скрывает исходный товар после успешного копирования", text_color="gray", font=("Arial", 10))
        self.deactivate_desc.grid(row=1, column=0, padx=10, pady=(0, 4), sticky="w")
        
        self.autopublish_desc = ctk.CTkLabel(self.settings_frame, text="ВКЛ: сразу публикует. ВЫКЛ: сохраняет как Черновик", text_color="gray", font=("Arial", 10))
        self.autopublish_desc.grid(row=1, column=1, padx=10, pady=(0, 4), sticky="w")

        self.secondary_monitor_var = ctk.BooleanVar(value=True)
        self.secondary_monitor_checkbox = ctk.CTkCheckBox(self.settings_frame, text="Запускать на 2-м мониторе", variable=self.secondary_monitor_var)
        self.secondary_monitor_checkbox.grid(row=2, column=0, padx=10, pady=(4, 2), sticky="w")

        self.hidden_mode_var = ctk.BooleanVar(value=False)
        self.hidden_mode_checkbox = ctk.CTkCheckBox(self.settings_frame, text="Скрытый режим (показ в конце)", variable=self.hidden_mode_var)
        self.hidden_mode_checkbox.grid(row=2, column=1, padx=10, pady=(4, 2), sticky="w")

        self.secondary_monitor_desc = ctk.CTkLabel(self.settings_frame, text="Перемещает Chrome на второй экран (если подключен)", text_color="gray", font=("Arial", 10))
        self.secondary_monitor_desc.grid(row=3, column=0, padx=10, pady=(0, 8), sticky="w")

        self.hidden_mode_desc = ctk.CTkLabel(self.settings_frame, text="Работает без окна и разворачивает браузер в финале", text_color="gray", font=("Arial", 10))
        self.hidden_mode_desc.grid(row=3, column=1, padx=10, pady=(0, 8), sticky="w")

        # Панель управления конвейером
        self.control_frame = ctk.CTkFrame(tab)
        self.control_frame.grid(row=2, column=0, padx=5, pady=5, sticky="ew")

        self.start_button = ctk.CTkButton(
            self.control_frame, text="Запустить конвейер", command=self.start_pipeline,
            fg_color="#2eb82e", hover_color="#208020", text_color="white"
        )
        self.start_button.pack(side="left", padx=10, pady=8)

        self.stop_button = ctk.CTkButton(
            self.control_frame, text="Закончить выставляние", command=self.stop_pipeline,
            fg_color="#d32f2f", hover_color="#c2185b", text_color="white",
            state="disabled"
        )
        self.stop_button.pack(side="left", padx=10, pady=8)

        self.reset_state_button = ctk.CTkButton(
            self.control_frame, text="🧹 Сбросить прогресс", command=self.reset_manual_progress,
            fg_color="#555555", hover_color="#333333", text_color="white"
        )
        self.reset_state_button.pack(side="left", padx=10, pady=8)

        # Статистика и Прогресс Бар
        self.stats_frame = ctk.CTkFrame(tab)
        self.stats_frame.grid(row=3, column=0, padx=5, pady=5, sticky="ew")

        self.progress_bar = ctk.CTkProgressBar(self.stats_frame)
        self.progress_bar.pack(fill="x", padx=10, pady=(8, 4))
        self.progress_bar.set(0)

        self.stats_label = ctk.CTkLabel(self.stats_frame, text="Всего: 0/0 | Успешно: 0 | Ошибок: 0 | Среднее время: 0 сек.")
        self.stats_label.pack(side="left", padx=10, pady=4)

    # =========================================================================
    # ВКЛАДКА 2: СИНХРОНИЗАЦИЯ ПРОФИЛЕЙ
    # =========================================================================
    def _setup_sync_tab(self):
        tab = self.tab_sync
        tab.grid_columnconfigure(0, weight=1)

        # 1. Блок выбора и сканирования источника
        self.source_frame = ctk.CTkFrame(tab)
        self.source_frame.grid(row=0, column=0, padx=5, pady=5, sticky="ew")
        self.source_frame.grid_columnconfigure(1, weight=1)

        self.sync_url_label = ctk.CTkLabel(self.source_frame, text="Профиль-источник:")
        self.sync_url_label.grid(row=0, column=0, padx=10, pady=5, sticky="w")

        self.sync_url_entry = ctk.CTkEntry(
            self.source_frame,
            placeholder_text="https://shafa.ua/member/username или просто имя продавца"
        )
        self.sync_url_entry.grid(row=0, column=1, padx=5, pady=5, sticky="ew")

        # Сохраненные профили
        saved_profiles = self.profile_store.get_saved_profiles()
        self.sync_saved_combo = ctk.CTkComboBox(
            self.source_frame,
            values=saved_profiles if saved_profiles else ["(Нет сохраненных)"],
            command=self.on_saved_profile_selected,
            width=160
        )
        self.sync_saved_combo.grid(row=0, column=2, padx=5, pady=5)

        self.sync_scan_button = ctk.CTkButton(
            self.source_frame, text="🔍 Сканировать", command=self.start_profile_scan,
            fg_color="#1f77b4", hover_color="#145a86", text_color="white", width=120
        )
        self.sync_scan_button.grid(row=0, column=3, padx=10, pady=5)

        self.sync_scan_hidden_var = ctk.BooleanVar(value=True)
        self.sync_scan_hidden_cb = ctk.CTkCheckBox(
            self.source_frame, text="Скрытое сканирование (быстрее и без окон)",
            variable=self.sync_scan_hidden_var
        )
        self.sync_scan_hidden_cb.grid(row=1, column=1, columnspan=2, padx=5, pady=(0, 5), sticky="w")

        # 2. Информационные карточки статистики профиля
        self.profile_stats_frame = ctk.CTkFrame(tab)
        self.profile_stats_frame.grid(row=1, column=0, padx=5, pady=5, sticky="ew")
        self.profile_stats_frame.grid_columnconfigure((0, 1, 2, 3), weight=1)

        self.stat_total_card = ctk.CTkLabel(self.profile_stats_frame, text="Всего в каталоге: 0", font=("Arial", 12, "bold"))
        self.stat_total_card.grid(row=0, column=0, padx=5, pady=8)

        self.stat_pending_card = ctk.CTkLabel(self.profile_stats_frame, text="Ожидают переноса: 0", font=("Arial", 12, "bold"), text_color="#e6b800")
        self.stat_pending_card.grid(row=0, column=1, padx=5, pady=8)

        self.stat_published_card = ctk.CTkLabel(self.profile_stats_frame, text="Уже перенесено: 0", font=("Arial", 12, "bold"), text_color="#2eb82e")
        self.stat_published_card.grid(row=0, column=2, padx=5, pady=8)

        self.stat_failed_card = ctk.CTkLabel(self.profile_stats_frame, text="Ошибок/Пропущено: 0", font=("Arial", 12, "bold"), text_color="#d32f2f")
        self.stat_failed_card.grid(row=0, column=3, padx=5, pady=8)

        # 3. Настройки переноса и автосверки
        self.sync_settings_frame = ctk.CTkFrame(tab)
        self.sync_settings_frame.grid(row=2, column=0, padx=5, pady=5, sticky="ew")
        self.sync_settings_frame.grid_columnconfigure((0, 1, 2, 3), weight=1)

        # Порция переноса
        self.batch_size_label = ctk.CTkLabel(self.sync_settings_frame, text="Размер порции:")
        self.batch_size_label.grid(row=0, column=0, padx=10, pady=(6, 2), sticky="w")
        
        self.batch_size_combo = ctk.CTkComboBox(
            self.sync_settings_frame,
            values=["Все оставшиеся", "10 товаров", "20 товаров", "50 товаров"],
            width=150
        )
        self.batch_size_combo.set("Все оставшиеся")
        self.batch_size_combo.grid(row=1, column=0, padx=10, pady=(0, 6), sticky="w")

        # Выбор категории
        self.sync_category_key_map = {"Все категории": None}
        self.sync_category_label = ctk.CTkLabel(self.sync_settings_frame, text="Категория:")
        self.sync_category_label.grid(row=0, column=1, padx=10, pady=(6, 2), sticky="w")

        self.sync_category_menu = ctk.CTkOptionMenu(
            self.sync_settings_frame,
            values=["Все категории"],
            width=220,
        )
        self.sync_category_menu.set("Все категории")
        self.sync_category_menu.grid(row=1, column=1, padx=10, pady=(0, 6), sticky="w")

        # Кнопка автосверки
        self.reconcile_button = ctk.CTkButton(
            self.sync_settings_frame, text="✨ Сверить с моим аккаунтом",
            command=self.start_reconciliation,
            fg_color="#8e44ad", hover_color="#6c3483", text_color="white"
        )
        self.reconcile_button.grid(row=1, column=2, padx=10, pady=(0, 6), sticky="w")

        # Чекбоксы синхронизации
        self.sync_autopublish_var = ctk.BooleanVar(value=True)
        self.sync_autopublish_cb = ctk.CTkCheckBox(self.sync_settings_frame, text="Опубликовывать сразу", variable=self.sync_autopublish_var)
        self.sync_autopublish_cb.grid(row=0, column=3, padx=10, pady=(6, 2), sticky="w")

        self.sync_hidden_var = ctk.BooleanVar(value=False)
        self.sync_hidden_cb = ctk.CTkCheckBox(self.sync_settings_frame, text="Скрытый режим", variable=self.sync_hidden_var)
        self.sync_hidden_cb.grid(row=1, column=3, padx=10, pady=(0, 6), sticky="w")

        # 4. Панель управления миграцией
        self.sync_control_frame = ctk.CTkFrame(tab)
        self.sync_control_frame.grid(row=3, column=0, padx=5, pady=5, sticky="ew")

        self.sync_start_button = ctk.CTkButton(
            self.sync_control_frame, text="🚀 Начать перенос товаров", command=self.start_profile_migration,
            fg_color="#2eb82e", hover_color="#208020", text_color="white", width=200
        )
        self.sync_start_button.pack(side="left", padx=10, pady=8)

        self.sync_stop_button = ctk.CTkButton(
            self.sync_control_frame, text="Закончить выставляние", command=self.stop_pipeline,
            fg_color="#d32f2f", hover_color="#c2185b", text_color="white",
            state="disabled"
        )
        self.sync_stop_button.pack(side="left", padx=10, pady=8)

        # Прогресс миграции
        self.sync_progress_frame = ctk.CTkFrame(tab)
        self.sync_progress_frame.grid(row=4, column=0, padx=5, pady=5, sticky="ew")

        self.sync_progress_bar = ctk.CTkProgressBar(self.sync_progress_frame)
        self.sync_progress_bar.pack(fill="x", padx=10, pady=(8, 4))
        self.sync_progress_bar.set(0)

        self.sync_status_label = ctk.CTkLabel(self.sync_progress_frame, text="Готов к работе. Выберите профиль и нажмите 'Сканировать'.")
        self.sync_status_label.pack(side="left", padx=10, pady=4)

        # 5. Панель живой телеметрии (Live Telemetry Dashboard)
        tab.grid_rowconfigure(5, weight=1)
        self.sync_telemetry_frame = ctk.CTkFrame(tab, fg_color="transparent")
        self.sync_telemetry_frame.grid(row=5, column=0, padx=5, pady=(6, 4), sticky="nsew")
        self.sync_telemetry_frame.grid_columnconfigure((0, 1, 2, 3), weight=1)

        def _make_kpi_card(parent, col, title, default_val, default_sub, accent_color):
            card = ctk.CTkFrame(
                parent,
                fg_color="#1b1f26",
                border_width=1,
                border_color="#2e3542",
                corner_radius=10,
            )
            card.grid(row=0, column=col, padx=5, pady=4, sticky="nsew")
            lbl_title = ctk.CTkLabel(
                card, text=title, font=("Arial", 11), text_color="#8b95a5"
            )
            lbl_title.pack(anchor="w", padx=12, pady=(8, 0))
            lbl_val = ctk.CTkLabel(
                card, text=default_val, font=("Arial", 20, "bold"), text_color=accent_color
            )
            lbl_val.pack(anchor="w", padx=12, pady=(2, 0))
            lbl_sub = ctk.CTkLabel(
                card, text=default_sub, font=("Arial", 11), text_color="#7f8c9b"
            )
            lbl_sub.pack(anchor="w", padx=12, pady=(2, 8))
            return lbl_val, lbl_sub

        from src.config import PUBLISHER_MODE
        engine_label = "GraphQL API" if PUBLISHER_MODE == "api" else "Selenium"

        self.kpi_speed_val, self.kpi_speed_sub = _make_kpi_card(
            self.sync_telemetry_frame, 0, "⚡ СР. СКОРОСТЬ", "—", "Последний: — · Рекорд: —", "#2ecc71"
        )
        self.kpi_batch_val, self.kpi_batch_sub = _make_kpi_card(
            self.sync_telemetry_frame, 1, "📦 ПАЧКА", "0 / 0", "OK: 0 · Ошибок: 0", "#3498db"
        )
        self.kpi_eta_val, self.kpi_eta_sub = _make_kpi_card(
            self.sync_telemetry_frame, 2, "⏱️ ОСТАЛОСЬ (ETA)", "—", "Прошло: 00:00", "#f39c12"
        )
        self.kpi_value_val, self.kpi_value_sub = _make_kpi_card(
            self.sync_telemetry_frame, 3, "💰 СУММА СЕССИИ", "0 грн", f"Движок: {engine_label}", "#a29bfe"
        )

        # Нижняя лента: текущий/последний товар и история скорости
        self.sync_timeline_frame = ctk.CTkFrame(
            self.sync_telemetry_frame,
            fg_color="#1b1f26",
            border_width=1,
            border_color="#2e3542",
            corner_radius=10,
        )
        self.sync_timeline_frame.grid(row=1, column=0, columnspan=4, padx=5, pady=(6, 4), sticky="ew")

        self.telemetry_current_label = ctk.CTkLabel(
            self.sync_timeline_frame,
            text=f"Режим: {engine_label} (3 потока + Prefetch) · Ожидание запуска",
            font=("Arial", 12),
            text_color="#d2dae2",
            anchor="w",
        )
        self.telemetry_current_label.pack(fill="x", padx=12, pady=(8, 2))

        self.telemetry_history_label = ctk.CTkLabel(
            self.sync_timeline_frame,
            text="Лента скорости: появится после первого опубликованного товара",
            font=("Consolas", 11),
            text_color="#7f8c9b",
            anchor="w",
        )
        self.telemetry_history_label.pack(fill="x", padx=12, pady=(0, 8))

    # =========================================================================
    # ВКЛАДКА 3: АУДИТ ПРОДАННЫХ ТОВАРОВ
    # =========================================================================
    def _setup_audit_tab(self):
        tab = self.tab_audit
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(2, weight=1)

        # 1. Верхняя панель управления аудитом
        self.audit_control_frame = ctk.CTkFrame(tab)
        self.audit_control_frame.grid(row=0, column=0, padx=5, pady=5, sticky="ew")
        self.audit_control_frame.grid_columnconfigure(1, weight=1)

        self.audit_label = ctk.CTkLabel(self.audit_control_frame, text="Профиль донора:", font=("Arial", 12, "bold"))
        self.audit_label.grid(row=0, column=0, padx=10, pady=8, sticky="w")

        saved_profiles = self.profile_store.get_saved_profiles()
        if saved_profiles:
            combo_values = ["🔍 Проверить ВСЕ сохраненные профили"] + saved_profiles
        else:
            combo_values = ["(Нет сохраненных профилей)"]
        self.audit_profile_combo = ctk.CTkComboBox(
            self.audit_control_frame,
            values=combo_values,
            width=260
        )
        self.audit_profile_combo.set(combo_values[0])
        self.audit_profile_combo.grid(row=0, column=1, padx=5, pady=8, sticky="w")

        self.audit_start_button = ctk.CTkButton(
            self.audit_control_frame, text="🔍 Найти проданные товары", command=self.start_sold_audit,
            fg_color="#e67e22", hover_color="#d35400", text_color="white", font=("Arial", 12, "bold"), width=180
        )
        self.audit_start_button.grid(row=0, column=2, padx=8, pady=8)

        self.audit_hidden_var = ctk.BooleanVar(value=True)
        self.audit_hidden_cb = ctk.CTkCheckBox(
            self.audit_control_frame, text="Скрытый режим браузера", variable=self.audit_hidden_var
        )
        self.audit_hidden_cb.grid(row=0, column=3, padx=10, pady=8, sticky="w")

        # Кнопки действий
        self.audit_action_frame = ctk.CTkFrame(self.audit_control_frame, fg_color="transparent")
        self.audit_action_frame.grid(row=1, column=0, columnspan=4, padx=10, pady=(0, 8), sticky="ew")

        self.audit_open_all_btn = ctk.CTkButton(
            self.audit_action_frame, text="🌐 Открыть все найденные во вкладках", command=self.open_all_audit_items,
            fg_color="#1f77b4", hover_color="#145a86", text_color="white", state="disabled"
        )
        self.audit_open_all_btn.pack(side="left", padx=(0, 10))

        self.audit_copy_btn = ctk.CTkButton(
            self.audit_action_frame, text="📋 Копировать список ссылок", command=self.copy_audit_links,
            fg_color="#555555", hover_color="#333333", text_color="white", state="disabled"
        )
        self.audit_copy_btn.pack(side="left", padx=5)

        # 2. Информационные карточки статистики и прогресс
        self.audit_stats_frame = ctk.CTkFrame(tab)
        self.audit_stats_frame.grid(row=1, column=0, padx=5, pady=5, sticky="ew")
        self.audit_stats_frame.grid_columnconfigure((0, 1), weight=1)

        self.audit_stat_sold_card = ctk.CTkLabel(
            self.audit_stats_frame, text="Продано/удалено у донора: 0 шт.",
            font=("Arial", 12, "bold"), text_color="#d32f2f"
        )
        self.audit_stat_sold_card.grid(row=0, column=0, padx=10, pady=6, sticky="w")

        self.audit_stat_active_card = ctk.CTkLabel(
            self.audit_stats_frame, text="Активно у вас (требуют снятия): 0 шт.",
            font=("Arial", 12, "bold"), text_color="#e6b800"
        )
        self.audit_stat_active_card.grid(row=0, column=1, padx=10, pady=6, sticky="e")

        self.audit_progress_bar = ctk.CTkProgressBar(self.audit_stats_frame)
        self.audit_progress_bar.grid(row=1, column=0, columnspan=2, sticky="ew", padx=10, pady=(2, 4))
        self.audit_progress_bar.set(0)

        self.audit_status_label = ctk.CTkLabel(
            self.audit_stats_frame, text="Готов к проверке. Выберите профиль и нажмите 'Найти проданные товары'."
        )
        self.audit_status_label.grid(row=2, column=0, columnspan=2, padx=10, pady=(0, 6), sticky="w")

        # 3. Интерактивный список найденных товаров (Scrollable Frame)
        self.audit_results_scroll = ctk.CTkScrollableFrame(tab, height=270, label_text="Список найденных проданных товаров")
        self.audit_results_scroll.grid(row=2, column=0, padx=5, pady=5, sticky="nsew")
        self.audit_results_scroll.grid_columnconfigure(0, weight=1)

        self.audit_placeholder = ctk.CTkLabel(
            self.audit_results_scroll,
            text="Здесь появится интерактивный список проданных у донора товаров со ссылками на ваш магазин.",
            text_color="gray", font=("Arial", 12)
        )
        self.audit_placeholder.pack(pady=40)

    # =========================================================================
    # ВКЛАДКА 4: ПОДНЯТЬ СТАРЫЕ ТОВАРЫ (МОЙ КАБИНЕТ /uk/my/clothes)
    # =========================================================================
    def _setup_relist_tab(self):
        tab = self.tab_relist
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(3, weight=1)

        # 1. Панель управления: загрузка, категория, поиск, быстрый выбор и запуск
        self.relist_control_frame = ctk.CTkFrame(tab)
        self.relist_control_frame.grid(row=0, column=0, padx=5, pady=(5, 3), sticky="ew")
        self.relist_control_frame.grid_columnconfigure(1, weight=1)

        # Строка 0: Загрузка + Категория + Скрытый режим
        top_row = ctk.CTkFrame(self.relist_control_frame, fg_color="transparent")
        top_row.grid(row=0, column=0, columnspan=4, padx=8, pady=(6, 4), sticky="ew")

        self.relist_load_button = ctk.CTkButton(
            top_row,
            text="🔄 Загрузить мои товары",
            command=self.start_load_my_items,
            fg_color="#1f77b4",
            hover_color="#145a86",
            text_color="white",
            font=("Arial", 12, "bold"),
            width=190,
        )
        self.relist_load_button.pack(side="left", padx=(0, 10))

        relist_cat_lbl = ctk.CTkLabel(
            top_row, text="Категория:", font=("Arial", 12, "bold")
        )
        relist_cat_lbl.pack(side="left", padx=(4, 4))

        self.relist_category_key_map = {"Все категории": None}
        self.relist_category_menu = ctk.CTkOptionMenu(
            top_row,
            values=["Все категории"],
            command=self.on_relist_category_changed,
            width=240,
        )
        self.relist_category_menu.set("Все категории")
        self.relist_category_menu.pack(side="left", padx=(0, 12))

        self.relist_hidden_var = ctk.BooleanVar(value=True)
        self.relist_hidden_cb = ctk.CTkCheckBox(
            top_row,
            text="Скрытый режим",
            variable=self.relist_hidden_var,
        )
        self.relist_hidden_cb.pack(side="left", padx=4)

        # Строка 1: Поиск + Быстрый выбор + Счётчик
        search_row = ctk.CTkFrame(self.relist_control_frame, fg_color="transparent")
        search_row.grid(row=1, column=0, columnspan=4, padx=8, pady=(2, 4), sticky="ew")

        self.relist_search_entry = ctk.CTkEntry(
            search_row,
            placeholder_text="Поиск по названию / ID...",
            width=240,
        )
        self.relist_search_entry.pack(side="left", padx=(0, 8))
        self.relist_search_entry.bind("<KeyRelease>", self.on_relist_search_changed)

        self.relist_select5_btn = ctk.CTkButton(
            search_row,
            text="Выбрать 5 старых",
            command=lambda: self.select_oldest_relist_items(5),
            fg_color="#3b5998",
            hover_color="#2d4373",
            text_color="white",
            width=125,
            height=28,
        )
        self.relist_select5_btn.pack(side="left", padx=(0, 6))

        self.relist_select10_btn = ctk.CTkButton(
            search_row,
            text="Выбрать 10 старых",
            command=lambda: self.select_oldest_relist_items(10),
            fg_color="#3b5998",
            hover_color="#2d4373",
            text_color="white",
            width=135,
            height=28,
        )
        self.relist_select10_btn.pack(side="left", padx=(0, 6))

        self.relist_clear_sel_btn = ctk.CTkButton(
            search_row,
            text="Снять выбор",
            command=self.clear_relist_selection,
            fg_color="#555555",
            hover_color="#3a3a3a",
            text_color="white",
            width=105,
            height=28,
        )
        self.relist_clear_sel_btn.pack(side="left", padx=(0, 10))

        self.relist_selected_count_label = ctk.CTkLabel(
            search_row,
            text="Выбрано: 0 шт.",
            font=("Arial", 12, "bold"),
            text_color="#2ecc71",
        )
        self.relist_selected_count_label.pack(side="left", padx=4)

        # Строка 2: Запуск и остановка
        relist_btn_frame = ctk.CTkFrame(self.relist_control_frame, fg_color="transparent")
        relist_btn_frame.grid(row=2, column=0, columnspan=4, padx=8, pady=(2, 6), sticky="ew")

        self.relist_start_button = ctk.CTkButton(
            relist_btn_frame,
            text="♻️ Поднять старые товары",
            command=self.start_profile_relist,
            fg_color="#2eb82e",
            hover_color="#208020",
            text_color="white",
            font=("Arial", 12, "bold"),
            width=210,
        )
        self.relist_start_button.pack(side="left", padx=(0, 10))

        self.relist_stop_button = ctk.CTkButton(
            relist_btn_frame,
            text="⏹️ Остановить",
            command=self.stop_pipeline,
            fg_color="#d32f2f",
            hover_color="#c2185b",
            text_color="white",
            state="disabled",
            width=140,
        )
        self.relist_stop_button.pack(side="left", padx=5)

        # 2. Прогресс и статус
        self.relist_progress_frame = ctk.CTkFrame(tab)
        self.relist_progress_frame.grid(row=1, column=0, padx=5, pady=3, sticky="ew")

        self.relist_progress_bar = ctk.CTkProgressBar(self.relist_progress_frame)
        self.relist_progress_bar.pack(fill="x", padx=10, pady=(6, 3))
        self.relist_progress_bar.set(0)

        self.relist_status_label = ctk.CTkLabel(
            self.relist_progress_frame,
            text="Нажмите «🔄 Загрузить мои товары» для сканирования /uk/my/clothes.",
        )
        self.relist_status_label.pack(side="left", padx=10, pady=(0, 5))

        # 3. Панель пагинации списка
        self.relist_pagination_frame = ctk.CTkFrame(tab)
        self.relist_pagination_frame.grid(row=2, column=0, padx=5, pady=(3, 2), sticky="ew")

        self.relist_prev_page_btn = ctk.CTkButton(
            self.relist_pagination_frame,
            text="◀️ Пред.",
            command=self.prev_relist_page,
            width=80,
            height=26,
            state="disabled",
        )
        self.relist_prev_page_btn.pack(side="left", padx=(8, 6), pady=4)

        self.relist_page_label = ctk.CTkLabel(
            self.relist_pagination_frame,
            text="Стр. 1/1 (товаров: 0)",
            font=("Arial", 11),
        )
        self.relist_page_label.pack(side="left", padx=6, pady=4)

        self.relist_next_page_btn = ctk.CTkButton(
            self.relist_pagination_frame,
            text="След. ▶️",
            command=self.next_relist_page,
            width=80,
            height=26,
            state="disabled",
        )
        self.relist_next_page_btn.pack(side="left", padx=6, pady=4)

        # 4. Прокручиваемый список моих активных объявлений
        self.relist_items_scroll = ctk.CTkScrollableFrame(
            tab,
            height=240,
            label_text="Мои активные объявления (от самых старых к новым)",
        )
        self.relist_items_scroll.grid(row=3, column=0, padx=5, pady=(2, 5), sticky="nsew")
        self.relist_items_scroll.grid_columnconfigure(0, weight=1)

        placeholder = ctk.CTkLabel(
            self.relist_items_scroll,
            text="Здесь появится список ваших активных объявлений после нажатия «🔄 Загрузить мои товары».",
            text_color="gray",
            font=("Arial", 12),
        )
        placeholder.pack(pady=40)

    def get_selected_relist_category_key(self) -> str | None:
        selected_label = self.relist_category_menu.get()
        return self.relist_category_key_map.get(selected_label, None)

    def _get_filtered_relist_items(self) -> list[dict]:
        """Возвращает список моих товаров, отфильтрованных по категории и строке поиска (от старых к новым)."""
        if not self.my_active_items:
            return []

        category_key = self.get_selected_relist_category_key()
        cat_items = filter_my_active_items(self.my_active_items, category_key=category_key)

        query = self.relist_search_entry.get().strip().lower()
        if not query:
            return cat_items

        matched = []
        for item in cat_items:
            title_low = str(item.get("title", "") or "").lower()
            id_low = str(item.get("item_id", "") or "").lower()
            if query in title_low or query in id_low:
                matched.append(item)
        return matched

    def _update_relist_selected_counter(self):
        count = len(self.relist_selected_ids)
        self.relist_selected_count_label.configure(text=f"Выбрано: {count} шт.")

    def _create_relist_placeholder_image(self):
        """Создаёт аккуратную 48x48 заглушку для мини-превью товара на время загрузки."""
        pil_placeholder = Image.new("RGB", (48, 48), (45, 50, 60))
        return ctk.CTkImage(
            light_image=pil_placeholder,
            dark_image=pil_placeholder,
            size=(48, 48),
        )

    def _schedule_relist_thumbnail_load(
        self,
        item_id: str,
        image_url: str,
        thumb_label,
        generation: int,
    ):
        """Асинхронно загружает мини-превью 48x48 в фоновом потоке и обновляет виджет через self.after."""
        if not image_url or not item_id:
            return

        def _download_worker():
            try:
                resp = requests.get(image_url, timeout=8)
                if resp.status_code != 200 or not resp.content:
                    return
                raw_img = Image.open(io.BytesIO(resp.content)).convert("RGB")
                width, height = raw_img.size
                if width > 0 and height > 0:
                    side = min(width, height)
                    left = (width - side) // 2
                    top = (height - side) // 2
                    cropped = raw_img.crop((left, top, left + side, top + side))
                    pil_thumb = cropped.resize((48, 48))
                else:
                    pil_thumb = raw_img.resize((48, 48))
            except Exception:
                return

            def _apply_on_ui(img_obj=pil_thumb):
                try:
                    ctk_img = ctk.CTkImage(
                        light_image=img_obj,
                        dark_image=img_obj,
                        size=(48, 48),
                    )
                    self.relist_thumb_cache[item_id] = ctk_img
                    if generation != self.relist_render_generation:
                        return
                    if thumb_label.winfo_exists():
                        thumb_label.configure(image=ctk_img)
                except (RuntimeError, tk.TclError):
                    pass

            try:
                self.after(0, _apply_on_ui)
            except (RuntimeError, tk.TclError):
                pass

        try:
            self.relist_thumb_executor.submit(_download_worker)
        except Exception:
            pass

    def _schedule_relist_live_stats_load(
        self,
        item: dict,
        full_url: str,
        text_label,
        generation: int,
    ):
        """
        Асинхронно подгружает реальную дату публикации и лайки с HTML карточки товара
        в фоновом ThreadPoolExecutor, кэширует по item_id и обновляет текст строки через self.after.
        """
        item_id = str(item.get("item_id", "") or "").strip()
        if not item_id or not full_url:
            return

        cookies_copy = dict(self.relist_session_cookies)

        def _fetch_worker():
            stats = fetch_my_item_live_stats(full_url, cookies=cookies_copy, timeout=8.0)

            def _apply_stats_on_ui(fetched=stats):
                self.relist_live_stats_cache[item_id] = fetched
                if fetched.get("published_date"):
                    item["published_date"] = fetched["published_date"]
                if fetched.get("published_at"):
                    item["published_at"] = fetched["published_at"]
                if fetched.get("likes_count") is not None:
                    item["likes_count"] = fetched["likes_count"]

                if generation != self.relist_render_generation:
                    return
                try:
                    if text_label.winfo_exists():
                        updated_text = self._format_relist_item_checkbox_text(item)
                        text_label.configure(text=updated_text)
                except (RuntimeError, tk.TclError):
                    pass

            try:
                self.after(0, _apply_stats_on_ui)
            except (RuntimeError, tk.TclError):
                pass

        try:
            self.relist_live_stats_executor.submit(_fetch_worker)
        except Exception:
            pass

    def _build_full_shafa_item_url(self, raw_url: str, item_id: str = "") -> str:
        """Гарантирует полный URL вида https://shafa.ua/... для надёжного открытия в браузере."""
        cleaned = str(raw_url or "").strip()
        if cleaned:
            if cleaned.startswith("http://") or cleaned.startswith("https://"):
                return cleaned
            if cleaned.startswith("/"):
                return "https://shafa.ua" + cleaned
            return "https://shafa.ua/" + cleaned.lstrip("/")

        clean_id = str(item_id or "").strip()
        if clean_id:
            return f"https://shafa.ua/uk/p/{clean_id}"
        return ""

    def _format_relist_item_checkbox_text(self, item: dict) -> str:
        item_id = str(item.get("item_id", "") or "").strip()
        raw_title = str(item.get("title", "") or "").strip()
        if not raw_title:
            raw_title = f"Товар #{item_id}"
        if len(raw_title) > 50:
            raw_title = raw_title[:49] + "…"

        raw_price = item.get("price")
        price_str = ""
        if raw_price is not None:
            cleaned_price = str(raw_price).strip()
            if cleaned_price:
                if "грн" in cleaned_price.lower():
                    price_str = cleaned_price
                else:
                    price_str = f"{cleaned_price} грн"

        likes_count = item.get("likes_count")
        if likes_count is not None:
            likes_part = f"❤️ {likes_count}"
        else:
            likes_part = "❤️ —"

        short_date = str(item.get("published_date", "") or "").strip()
        if not short_date:
            short_date = format_short_published_date(item.get("published_at"))

        if short_date:
            date_part = f"📅 {short_date}"
        else:
            date_part = "📅 —"

        parts = [raw_title]
        if price_str:
            parts.append(price_str)
        parts.append(likes_part)
        parts.append(f"{date_part} [#{item_id}]")
        return " • ".join(parts)

    def render_relist_items_list(self):
        """Отрисовывает текущую страницу отфильтрованного списка товаров с чекбоксами, превью 48x48 и кнопками 🔗."""
        self.relist_render_generation += 1
        current_gen = self.relist_render_generation

        for widget in self.relist_items_scroll.winfo_children():
            widget.destroy()
        self.relist_item_vars = {}

        filtered = self._get_filtered_relist_items()
        total_count = len(filtered)
        per_page = self.relist_items_per_page

        if total_count == 0:
            self.relist_current_page = 0
            self.relist_page_label.configure(text="Стр. 1/1 (товаров: 0)")
            self.relist_prev_page_btn.configure(state="disabled")
            self.relist_next_page_btn.configure(state="disabled")

            if self.my_active_items:
                empty_msg = "По выбранной категории и запросу поиска ничего не найдено."
            else:
                empty_msg = "Здесь появится список ваших активных объявлений после нажатия «🔄 Загрузить мои товары»."

            lbl = ctk.CTkLabel(
                self.relist_items_scroll,
                text=empty_msg,
                text_color="gray",
                font=("Arial", 12),
            )
            lbl.pack(pady=35)
            self._update_relist_selected_counter()
            return

        total_pages = (total_count + per_page - 1) // per_page
        if self.relist_current_page < 0:
            self.relist_current_page = 0
        if self.relist_current_page >= total_pages:
            self.relist_current_page = total_pages - 1

        start_idx = self.relist_current_page * per_page
        end_idx = start_idx + per_page
        if end_idx > total_count:
            end_idx = total_count

        self.relist_page_label.configure(
            text=f"Стр. {self.relist_current_page + 1}/{total_pages} (показано {start_idx + 1}–{end_idx} из {total_count})"
        )
        if self.relist_current_page > 0:
            self.relist_prev_page_btn.configure(state="normal")
        else:
            self.relist_prev_page_btn.configure(state="disabled")

        if self.relist_current_page < total_pages - 1:
            self.relist_next_page_btn.configure(state="normal")
        else:
            self.relist_next_page_btn.configure(state="disabled")

        local_meta_map = load_my_items_meta()

        for idx in range(start_idx, end_idx):
            item = filtered[idx]
            item_id = str(item.get("item_id", "") or "").strip()
            item_url = str(item.get("url", "") or "").strip()
            image_url = str(item.get("image_url", "") or "").strip()
            full_url = self._build_full_shafa_item_url(item_url, item_id=item_id)

            local_meta = local_meta_map.get(item_id)
            if isinstance(local_meta, dict):
                if not str(item.get("published_date", "") or "").strip():
                    meta_date = str(local_meta.get("published_date", "") or "").strip()
                    if meta_date:
                        item["published_date"] = meta_date
                if not item.get("published_at"):
                    meta_at = local_meta.get("published_at")
                    if meta_at is not None and str(meta_at).strip() != "":
                        item["published_at"] = str(meta_at).strip()
                if item.get("likes_count") is None and local_meta.get("likes_count") is not None:
                    item["likes_count"] = local_meta.get("likes_count")

            cached_live = self.relist_live_stats_cache.get(item_id)
            if isinstance(cached_live, dict):
                if cached_live.get("published_date"):
                    item["published_date"] = cached_live["published_date"]
                if cached_live.get("published_at"):
                    item["published_at"] = cached_live["published_at"]
                if cached_live.get("likes_count") is not None:
                    item["likes_count"] = cached_live["likes_count"]

            row_text = self._format_relist_item_checkbox_text(item)

            row_frame = ctk.CTkFrame(self.relist_items_scroll, fg_color="transparent")
            row_frame.pack(fill="x", padx=4, pady=3)

            is_checked = item_id in self.relist_selected_ids
            cb_var = ctk.BooleanVar(value=is_checked)
            self.relist_item_vars[item_id] = cb_var

            cb = ctk.CTkCheckBox(
                row_frame,
                text="",
                variable=cb_var,
                width=24,
                command=lambda iid=item_id, v=cb_var: self.on_relist_item_toggled(iid, v),
            )
            cb.pack(side="left", padx=(2, 6))

            cached_thumb = self.relist_thumb_cache.get(item_id)
            if cached_thumb is not None:
                initial_thumb = cached_thumb
            else:
                initial_thumb = self.relist_placeholder_image

            thumb_lbl = ctk.CTkLabel(
                row_frame,
                text="",
                image=initial_thumb,
                width=48,
                height=48,
            )
            thumb_lbl.pack(side="left", padx=(0, 8))

            text_lbl = ctk.CTkLabel(
                row_frame,
                text=row_text,
                anchor="w",
                justify="left",
                font=("Arial", 12),
            )
            text_lbl.pack(side="left", fill="x", expand=True, padx=(0, 6))

            def _toggle_from_row(_event, iid=item_id, v=cb_var):
                v.set(not v.get())
                self.on_relist_item_toggled(iid, v)

            thumb_lbl.bind("<Button-1>", _toggle_from_row)
            text_lbl.bind("<Button-1>", _toggle_from_row)

            if cached_thumb is None and image_url:
                self._schedule_relist_thumbnail_load(
                    item_id=item_id,
                    image_url=image_url,
                    thumb_label=thumb_lbl,
                    generation=current_gen,
                )

            has_published_date = False
            if str(item.get("published_date", "") or "").strip():
                has_published_date = True
            elif format_short_published_date(item.get("published_at")):
                has_published_date = True

            needs_likes_refresh = item.get("likes_count") is None
            if cached_live is None and full_url and (not has_published_date or needs_likes_refresh):
                self._schedule_relist_live_stats_load(
                    item=item,
                    full_url=full_url,
                    text_label=text_lbl,
                    generation=current_gen,
                )

            if full_url:
                link_btn = ctk.CTkButton(
                    row_frame,
                    text="🔗 Открыть",
                    command=lambda u=full_url: webbrowser.open(u),
                    width=96,
                    height=28,
                    fg_color="#1f77b4",
                    hover_color="#145a86",
                    text_color="white",
                    font=("Arial", 11, "bold"),
                )
                link_btn.pack(side="right", padx=(4, 4))

        self._update_relist_selected_counter()

    def on_relist_item_toggled(self, item_id: str, cb_var: ctk.BooleanVar):
        if cb_var.get():
            self.relist_selected_ids.add(item_id)
        else:
            if item_id in self.relist_selected_ids:
                self.relist_selected_ids.remove(item_id)
        self._update_relist_selected_counter()

    def on_relist_category_changed(self, _choice):
        self.relist_current_page = 0
        self.render_relist_items_list()

    def on_relist_search_changed(self, _event=None):
        self.relist_current_page = 0
        self.render_relist_items_list()

    def prev_relist_page(self):
        if self.relist_current_page > 0:
            self.relist_current_page -= 1
            self.render_relist_items_list()

    def next_relist_page(self):
        self.relist_current_page += 1
        self.render_relist_items_list()

    def select_oldest_relist_items(self, count: int):
        """Отмечает первые count самых старых товаров из текущего отфильтрованного списка."""
        filtered = self._get_filtered_relist_items()
        if not filtered:
            return

        added = 0
        for item in filtered:
            if added >= count:
                break
            item_id = str(item.get("item_id", "") or "").strip()
            if item_id:
                self.relist_selected_ids.add(item_id)
                added += 1

        for iid, cb_var in self.relist_item_vars.items():
            cb_var.set(iid in self.relist_selected_ids)
        self._update_relist_selected_counter()

    def clear_relist_selection(self):
        """Снимает все отметки чекбоксов."""
        self.relist_selected_ids.clear()
        for cb_var in self.relist_item_vars.values():
            cb_var.set(False)
        self._update_relist_selected_counter()

    def refresh_relist_categories_dropdown(self, items: list[dict], preserve_selection: bool = False):
        prev_key = None
        if preserve_selection:
            prev_key = self.get_selected_relist_category_key()

        summary = summarize_my_active_categories(items)

        total_active = 0
        for cat in summary:
            total_active += int(cat.get("count", 0))

        if total_active > 0:
            all_label = f"Все категории (всего {total_active})"
        else:
            all_label = "Все категории"

        options = [all_label]
        key_map = {all_label: None}
        restored_label = all_label

        for cat in summary:
            cat_key = cat.get("category_key")
            cat_label = str(cat.get("category_label", "Інше"))
            cat_count = int(cat.get("count", 0))
            option_text = f"{cat_label} ({cat_count} шт.)"
            options.append(option_text)
            key_map[option_text] = cat_key
            if preserve_selection and prev_key is not None and cat_key == prev_key:
                restored_label = option_text

        self.relist_category_key_map = key_map
        self.relist_category_menu.configure(values=options)
        self.relist_category_menu.set(restored_label)

    def start_load_my_items(self):
        if self.is_running:
            messagebox.showwarning("Внимание", "Конвейер уже выполняется!")
            return

        self.is_running = True
        self.relist_load_button.configure(state="disabled")
        self.relist_start_button.configure(state="disabled")
        self.relist_status_label.configure(text="⏳ Сканирование ваших активных объявлений (/uk/my/clothes)...")

        hidden_flag = self.relist_hidden_var.get()
        use_secondary_flag = self.secondary_monitor_var.get()
        threading.Thread(
            target=self._run_load_my_items_thread,
            args=(use_secondary_flag, hidden_flag),
            daemon=True,
        ).start()

    def _run_load_my_items_thread(self, use_secondary_flag: bool, hidden_flag: bool):
        browser = None
        worker_lock = InterProcessFileLock(CHROME_WORKER_LOCK_PATH)
        prevent_sleep()
        try:
            if not worker_lock.acquire(blocking=False):
                msg = "⚠️ Профиль Chrome занят фоновой задачей (Telegram-ботом). Подождите завершения."
                logger.warning(msg)
                self.after(0, lambda m=msg: self.relist_status_label.configure(text=m))
                return

            self._cleanup_closed_browser()
            browser = BrowserManager(
                use_secondary_monitor=use_secondary_flag,
                hidden_mode=hidden_flag,
            )
            runner = PipelineRunner(
                browser=browser,
                poster=None,
                parser=None,
                profile_store=self.profile_store,
                profile_scanner=self.profile_scanner,
            )
            items = runner.scan_my_active_items(
                headless=False,
                use_secondary_monitor=use_secondary_flag,
                hidden_mode=hidden_flag,
                request_login_fn=self.request_login_dialog,
            )

            session_cookies = {}
            if browser is not None and getattr(browser, "driver", None) is not None:
                try:
                    raw_cookies = browser.driver.get_cookies()
                    if isinstance(raw_cookies, list):
                        for cookie_obj in raw_cookies:
                            if isinstance(cookie_obj, dict):
                                c_name = cookie_obj.get("name")
                                c_val = cookie_obj.get("value")
                                if c_name and c_val is not None:
                                    session_cookies[str(c_name)] = str(c_val)
                except Exception:
                    pass
            self.relist_session_cookies = session_cookies
            self.my_active_items = items

            def _apply_loaded(loaded_items=items):
                self.relist_selected_ids.clear()
                self.relist_live_stats_cache.clear()
                self.relist_current_page = 0
                self.refresh_relist_categories_dropdown(loaded_items)
                self.render_relist_items_list()
                self.relist_status_label.configure(
                    text=f"✅ Загружено моих активных товаров: {len(loaded_items)} шт. Отметьте нужные товары чекбоксами."
                )

            self.after(0, _apply_loaded)
        except Exception as err:
            logger.error(f"Ошибка загрузки моих товаров (/uk/my/clothes): {err}", exc_info=True)
            self.after(0, lambda e=str(err): self.relist_status_label.configure(text=f"❌ Ошибка: {e}"))
        finally:
            if browser is not None:
                browser.close()
            worker_lock.release()
            allow_sleep()
            self.is_running = False
            self.after(0, lambda: self.relist_load_button.configure(state="normal"))
            self.after(0, lambda: self.relist_start_button.configure(state="normal"))

    def start_profile_relist(self):
        if self.is_running:
            messagebox.showwarning("Внимание", "Конвейер уже выполняется!")
            return

        if not self.my_active_items:
            messagebox.showwarning(
                "Внимание",
                "Сначала нажмите «🔄 Загрузить мои товары» для загрузки списка объявлений!",
            )
            return

        # Формируем список выбранных ID в порядке от самых старых к новым
        selected_ids = []
        for item in self.my_active_items:
            iid = str(item.get("item_id", "") or "").strip()
            if iid and iid in self.relist_selected_ids:
                selected_ids.append(iid)

        if len(selected_ids) == 0:
            messagebox.showwarning(
                "Внимание",
                "Не выбрано ни одного товара! Отметьте чекбоксы или используйте кнопки «Выбрать 5/10 старых».",
            )
            return

        self.is_running = True
        self.should_stop = False
        self.relist_load_button.configure(state="disabled")
        self.relist_start_button.configure(state="disabled")
        self.relist_stop_button.configure(state="normal", text="⏹️ Остановить")
        self.start_button.configure(state="disabled")
        self.sync_start_button.configure(state="disabled")
        self.relist_progress_bar.set(0)
        self.relist_status_label.configure(
            text=f"⏳ Запуск перевыставления выбранных товаров ({len(selected_ids)} шт.)..."
        )

        hidden_flag = self.relist_hidden_var.get()
        use_secondary_flag = self.secondary_monitor_var.get()
        cached_items = list(self.my_active_items)

        threading.Thread(
            target=self._run_relist_thread,
            args=(selected_ids, cached_items, use_secondary_flag, hidden_flag),
            daemon=True,
        ).start()

    def _run_relist_thread(
        self,
        selected_ids: list[str],
        cached_items: list[dict],
        use_secondary_flag: bool,
        hidden_flag: bool,
    ):
        logger.info(
            f"=== ЗАПУСК ПЕРЕВЫСТАВЛЕНИЯ ВЫБРАННЫХ МОИХ ТОВАРОВ ({len(selected_ids)} шт.) ==="
        )
        worker_lock = InterProcessFileLock(CHROME_WORKER_LOCK_PATH)
        prevent_sleep()
        prepare_image_folder(SAVE_FOLDER)

        browser = None
        parser = None
        try:
            if not worker_lock.acquire(blocking=False):
                msg = "⚠️ Профиль Chrome занят фоновой задачей (Telegram-ботом). Подождите завершения."
                logger.warning(msg)
                self.after(0, lambda m=msg: self.relist_status_label.configure(text=m))
                return

            self._cleanup_closed_browser()
            browser = BrowserManager(
                use_secondary_monitor=use_secondary_flag,
                hidden_mode=hidden_flag,
            )
            self.active_browser = browser
            poster = ShafaPoster(
                use_secondary_monitor=use_secondary_flag,
                hidden_mode=hidden_flag,
                browser_manager=browser,
            )
            parser = ShafaParser()
            runner = PipelineRunner(
                browser=browser,
                poster=poster,
                parser=parser,
                profile_store=self.profile_store,
                prepare_images_fn=prepare_images_for_upload,
                cropped_folder=CROPPED_FOLDER,
                profile_scanner=self.profile_scanner,
            )

            def on_item_start(item, index_num, total_count):
                raw_title = item.get("title")
                if raw_title:
                    short_title = str(raw_title)[:60]
                else:
                    short_title = str(item.get("item_id", ""))
                self.after(
                    0,
                    lambda idx=index_num, tot=total_count, t=short_title: self.relist_status_label.configure(
                        text=f"♻️ Перевыставление ({idx}/{tot}): {t}..."
                    ),
                )

            def on_progress(processed, total, success, failed, avg_time):
                if total > 0:
                    prog_val = processed / total
                else:
                    prog_val = 0.0
                self.after(
                    0,
                    lambda pv=prog_val: self.relist_progress_bar.set(pv),
                )

            summary = runner.run_my_relist(
                item_ids=selected_ids,
                category_key=None,
                limit=None,
                headless=False,
                my_items=cached_items,
                use_secondary_monitor=use_secondary_flag,
                hidden_mode=hidden_flag,
                should_stop_fn=lambda: self.should_stop,
                request_login_fn=self.request_login_dialog,
                on_session_issue_fn=self.request_session_issue_dialog,
                on_item_start_fn=on_item_start,
                on_progress_fn=on_progress,
            )

            if summary.get("authorized", False):
                relisted = summary.get("relisted_items") or []
                failed_list = summary.get("failed_items") or []
                updated_profs = summary.get("updated_profiles") or []

                logger.info(
                    f"=== ПЕРЕВЫСТАВЛЕНИЕ ЗАВЕРШЕНО: успешно {len(relisted)} шт., ошибок {len(failed_list)} шт. ==="
                )
                if updated_profs:
                    logger.info(f"Обновлены связки в профилях (для аудита): {', '.join(updated_profs)}")

                relisted_old_ids = set()
                for rec in relisted:
                    old_id = str(rec.get("old_my_item_id", "") or "").strip()
                    if old_id:
                        relisted_old_ids.add(old_id)
                    logger.info(f"✅ Перевыставлен: {rec.get('title', '')} — {rec.get('my_item_url', '')}")

                for rec in failed_list:
                    logger.error(f"❌ Ошибка ({rec.get('old_my_item_url', '')}): {rec.get('error', '')}")

                status_msg = (
                    f"✅ Готово! Перевыставлено: {len(relisted)} шт., ошибок: {len(failed_list)} шт. (подробности в логах)"
                )

                def _apply_finish(done_ids=relisted_old_ids, m=status_msg):
                    for done_id in done_ids:
                        if done_id in self.relist_selected_ids:
                            self.relist_selected_ids.remove(done_id)
                    self.relist_status_label.configure(text=m)
                    self.render_relist_items_list()

                self.after(0, _apply_finish)

        except Exception as err:
            logger.error(f"Критическая ошибка перевыставления: {err}", exc_info=True)
            self.after(0, lambda e=str(err): self.relist_status_label.configure(text=f"❌ Ошибка: {e}"))
        finally:
            if parser is not None:
                parser.close()
            worker_lock.release()
            allow_sleep()
            self.is_running = False
            self.after(0, lambda: self.relist_load_button.configure(state="normal"))
            self.after(0, lambda: self.relist_start_button.configure(state="normal"))
            self.after(0, lambda: self.relist_stop_button.configure(state="disabled", text="⏹️ Остановить"))
            self.after(0, lambda: self.start_button.configure(state="normal"))
            self.after(0, lambda: self.sync_start_button.configure(state="normal"))

    # =========================================================================
    # ОБРАБОТЧИКИ СОБЫТИЙ АУДИТА И СИНХРОНИЗАЦИИ ПРОФИЛЕЙ
    # =========================================================================
    def start_sold_audit(self):
        if self.is_running:
            messagebox.showwarning("Внимание", "Конвейер или сканирование уже выполняется!")
            return

        choice = self.audit_profile_combo.get().strip()
        if not choice or choice == "(Нет сохраненных профилей)":
            messagebox.showwarning("Ошибка", "Нет сохраненных профилей для проверки. Сначала отсканируйте профиль донора!")
            return

        self.is_running = True
        self.audit_start_button.configure(state="disabled")
        self.audit_open_all_btn.configure(state="disabled")
        self.audit_copy_btn.configure(state="disabled")
        self.audit_progress_bar.set(0)
        self.audit_status_label.configure(text="⏳ Подготовка к аудиту проданных товаров...")

        for widget in self.audit_results_scroll.winfo_children():
            widget.destroy()
        loading_lbl = ctk.CTkLabel(
            self.audit_results_scroll, text="⏳ Выполняется сканирование донора и сверка с вашим кабинетом...",
            text_color="#1f77b4", font=("Arial", 12)
        )
        loading_lbl.pack(pady=30)

        hidden_mode = self.audit_hidden_var.get()
        threading.Thread(target=self._run_sold_audit_thread, args=(choice, hidden_mode), daemon=True).start()

    def _run_sold_audit_thread(self, choice: str, hidden_mode: bool):
        browser = None
        worker_lock = InterProcessFileLock(CHROME_WORKER_LOCK_PATH)
        prevent_sleep()
        try:
            if not worker_lock.acquire(blocking=False):
                msg = "⚠️ Профиль Chrome занят фоновой задачей (Telegram-ботом). Подождите завершения."
                logger.warning(msg)
                self.after(0, lambda m=msg: self.audit_status_label.configure(text=m))
                return
            self._cleanup_closed_browser()
            browser = BrowserManager(use_secondary_monitor=False, hidden_mode=hidden_mode)
            if not browser.is_authorized():
                browser.reveal_window(use_secondary_monitor=False)
                user_agreed = self.request_login_dialog()
                if not user_agreed or not browser.is_authorized():
                    logger.error("Авторизация не подтверждена. Аудит отменен.")
                    self.after(0, lambda: self.audit_status_label.configure(text="❌ Ошибка: Требуется авторизация в Шафе."))
                    return

            def on_progress(msg, frac):
                clamped_frac = float(frac)
                if clamped_frac < 0.0:
                    clamped_frac = 0.0
                elif clamped_frac > 1.0:
                    clamped_frac = 1.0

                def apply_audit_progress(status_text=msg, bar_value=clamped_frac):
                    self.audit_status_label.configure(text=status_text)
                    self.audit_progress_bar.set(bar_value)

                self.after(0, apply_audit_progress)

            results = []
            if "ВСЕ" in choice:
                results = self.sold_checker.audit_all_saved_profiles(browser.driver, progress_callback=on_progress)
            else:
                username = ProfileScanner.extract_username(choice)
                results = self.sold_checker.audit_donor_profile(username, browser.driver, progress_callback=on_progress)

            logger.info(f"✨ Аудит завершен: найдено {len(results)} позиций.")
            self.after(0, lambda r=results: self.render_audit_results(r))

        except Exception as e:
            logger.error(f"Ошибка аудита проданных товаров: {e}", exc_info=True)
            self.after(0, lambda err=str(e): self.audit_status_label.configure(text=f"❌ Ошибка: {err}"))
        finally:
            if browser:
                browser.close()
            worker_lock.release()
            allow_sleep()
            self.is_running = False
            self.after(0, lambda: self.audit_start_button.configure(state="normal"))

    def render_audit_results(self, results: list[dict]):
        self.audit_results = results
        for widget in self.audit_results_scroll.winfo_children():
            widget.destroy()

        sold_total = len(results)
        active_mine = sum(1 for r in results if r.get("is_active_on_my_account"))

        self.audit_stat_sold_card.configure(text=f"Продано/удалено у донора: {sold_total} шт.")
        self.audit_stat_active_card.configure(text=f"Активно у вас (требуют снятия): {active_mine} шт.")

        if not results:
            self.audit_status_label.configure(text="✅ Отлично! Проданных товаров, которые всё еще висят у вас, не обнаружено.")
            lbl = ctk.CTkLabel(
                self.audit_results_scroll,
                text="🎉 Все товары донора активны на сайте, либо уже сняты с продажи в вашем магазине!",
                text_color="#2eb82e", font=("Arial", 12, "bold")
            )
            lbl.pack(pady=40)
            return

        self.audit_open_all_btn.configure(state="normal" if active_mine > 0 else "disabled")
        self.audit_copy_btn.configure(state="normal")
        self.audit_status_label.configure(text=f"⚠️ Аудит завершен: найдено {active_mine} товаров, требующих снятия с продажи.")

        for idx, item in enumerate(results, 1):
            card = ctk.CTkFrame(self.audit_results_scroll)
            card.pack(fill="x", padx=5, pady=4)
            card.grid_columnconfigure(0, weight=1)

            top_box = ctk.CTkFrame(card, fg_color="transparent")
            top_box.pack(fill="x", padx=10, pady=(6, 2))

            # Формируем понятный и информативный заголовок вместо технического 'РЕЗЕРВ' или 'Заповнено на 96%'
            display_title = item.get("my_item_title") or item.get("donor_title") or f"Товар #{item.get('donor_item_id')}"
            if display_title.strip().lower() in UI_PLACEHOLDER_TITLES or "заповнено" in display_title.lower() or "%" in display_title:
                raw_slug = re.search(r'/\d+-([a-zA-Z0-9_-]+)', item.get("donor_url", "") or item.get("my_item_url", ""))
                if raw_slug:
                    display_title = raw_slug.group(1).replace("-", " ").capitalize()
                elif item.get("donor_title"):
                    display_title = item.get("donor_title")

            title_lbl = ctk.CTkLabel(
                top_box, text=f"{idx}. {display_title}", font=("Arial", 12, "bold"), anchor="w"
            )
            title_lbl.pack(side="left", fill="x", expand=True)

            donor_badge = ctk.CTkLabel(
                top_box, text="🔴 Продан у донора", text_color="#d32f2f", font=("Arial", 11, "bold")
            )
            donor_badge.pack(side="right", padx=(5, 0))

            if item.get("is_active_on_my_account"):
                my_badge = ctk.CTkLabel(
                    top_box, text="🟢 Активен у вас", text_color="#2eb82e", font=("Arial", 11, "bold")
                )
                my_badge.pack(side="right", padx=5)
            else:
                my_badge = ctk.CTkLabel(
                    top_box, text="⚪ Не найден в вашем кабинете (уже снят)", text_color="gray", font=("Arial", 11)
                )
                my_badge.pack(side="right", padx=5)

            bottom_box = ctk.CTkFrame(card, fg_color="transparent")
            bottom_box.pack(fill="x", padx=10, pady=(2, 6))

            # Ссылка на донора (серая вспомогательная кнопка)
            donor_url = item.get("donor_url")
            if donor_url:
                donor_btn = ctk.CTkButton(
                    bottom_box, text=f"🔗 Донор (#{item.get('donor_item_id')})",
                    command=lambda u=donor_url: webbrowser.open(u),
                    fg_color="#333333", hover_color="#444444", text_color="#bbbbbb", height=24, font=("Arial", 10)
                )
                donor_btn.pack(side="left", padx=(0, 8))

            # Кнопка открытия СВОЕГО товара (Главная зеленая кнопка)
            my_url = item.get("my_item_url")
            if my_url and item.get("is_active_on_my_account"):
                my_id_label = f"#{item.get('my_item_id')}" if item.get('my_item_id') else ""
                open_my_btn = ctk.CTkButton(
                    bottom_box, text=f"🌐 Открыть МОЙ товар ({my_id_label})",
                    command=lambda u=my_url: webbrowser.open(u),
                    fg_color="#2eb82e", hover_color="#208020", text_color="white", height=26, font=("Arial", 11, "bold")
                )
                open_my_btn.pack(side="right", padx=5)
            elif my_url:
                open_my_btn = ctk.CTkButton(
                    bottom_box, text="🌐 Открыть прошлую ссылку",
                    command=lambda u=my_url: webbrowser.open(u),
                    fg_color="#555555", hover_color="#666666", height=24, font=("Arial", 10)
                )
                open_my_btn.pack(side="right", padx=5)

    def open_all_audit_items(self):
        """Открывает все активные найденные товары пользователя во вкладках браузера."""
        if not self.audit_results:
            return
        
        urls_to_open = [
            r["my_item_url"] for r in self.audit_results
            if r.get("my_item_url") and r.get("is_active_on_my_account")
        ]
        
        if not urls_to_open:
            messagebox.showinfo("Инфо", "Нет активных ссылок на ваши товары для открытия.")
            return

        logger.info(f"Открытие {len(urls_to_open)} вкладок в браузере...")
        for url in urls_to_open:
            webbrowser.open(url)
            time.sleep(0.2)

    def copy_audit_links(self):
        """Копирует список ссылок на ваши товары в буфер обмена."""
        if not self.audit_results:
            return

        lines = []
        for r in self.audit_results:
            if r.get("my_item_url") and r.get("is_active_on_my_account"):
                lines.append(f"{r.get('donor_title')}: {r.get('my_item_url')}")

        if not lines:
            messagebox.showinfo("Инфо", "Нет активных ссылок для копирования.")
            return

        text = "\n".join(lines)
        self.clipboard_clear()
        self.clipboard_append(text)
        messagebox.showinfo("Успех", f"Скопировано {len(lines)} ссылок в буфер обмена!")
    def on_saved_profile_selected(self, choice):
        if choice and choice != "(Нет сохраненных)":
            self.sync_url_entry.delete(0, "end")
            self.sync_url_entry.insert(0, choice)
            self.update_profile_stats_display(choice)
            self.refresh_sync_categories_dropdown(choice)

    def get_selected_sync_category_key(self) -> str | None:
        """Возвращает category_key для выбранного пункта выпадающего списка категорий (или None для 'Все категории')."""
        selected_label = self.sync_category_menu.get()
        return self.sync_category_key_map.get(selected_label, None)

    def refresh_sync_categories_dropdown(self, username_or_url: str, preserve_selection: bool = False):
        """Подгружает список категорий с pending-товарами из ProfileStore в выпадающий список CTkOptionMenu."""
        prev_key = None
        if preserve_selection:
            prev_key = self.get_selected_sync_category_key()

        username = ProfileScanner.extract_username(username_or_url)
        summary = self.profile_store.get_pending_categories_summary(username)

        total_pending = 0
        for cat in summary:
            total_pending += int(cat.get("count", 0))

        if total_pending > 0:
            all_label = f"Все категории (всего {total_pending})"
        else:
            all_label = "Все категории"

        options = [all_label]
        key_map = {all_label: None}
        restored_label = all_label

        for cat in summary:
            cat_key = cat.get("category_key")
            cat_label = str(cat.get("category_label", "Інше"))
            cat_count = int(cat.get("count", 0))
            option_text = f"{cat_label} ({cat_count} шт.)"
            options.append(option_text)
            key_map[option_text] = cat_key
            if preserve_selection and prev_key is not None and cat_key == prev_key:
                restored_label = option_text

        self.sync_category_key_map = key_map
        self.sync_category_menu.configure(values=options)
        self.sync_category_menu.set(restored_label)

    def update_profile_stats_display(self, username_or_url: str):
        username = ProfileScanner.extract_username(username_or_url)
        stats = self.profile_store.get_stats(username)
        
        self.stat_total_card.configure(text=f"Всего в каталоге: {stats['total']}")
        self.stat_pending_card.configure(text=f"Ожидают переноса: {stats['pending']}")
        self.stat_published_card.configure(text=f"Уже перенесено: {stats['published']}")
        self.stat_failed_card.configure(text=f"Ошибок/Пропущено: {stats['failed'] + stats['skipped']}")

    def refresh_saved_profiles_dropdown(self):
        saved = self.profile_store.get_saved_profiles()
        values = saved if saved else ["(Нет сохраненных)"]
        self.sync_saved_combo.configure(values=values)

        audit_values = ["🔍 Проверить ВСЕ сохраненные профили"] + saved if saved else ["(Нет сохраненных профилей)"]
        self.audit_profile_combo.configure(values=audit_values)

    def start_profile_scan(self):
        if self.is_running:
            messagebox.showwarning("Внимание", "Конвейер уже выполняется!")
            return

        raw_input = self.sync_url_entry.get().strip()
        if not raw_input:
            messagebox.showwarning("Ошибка", "Введите ссылку на профиль продавца или его логин!")
            return

        self.is_running = True
        self.sync_scan_button.configure(state="disabled")
        self.sync_status_label.configure(text="🔍 Сканирование каталога продавца...")
        
        threading.Thread(target=self._run_profile_scan_thread, args=(raw_input,), daemon=True).start()

    def _run_profile_scan_thread(self, raw_input: str):
        browser = None
        worker_lock = InterProcessFileLock(CHROME_WORKER_LOCK_PATH)
        prevent_sleep()
        try:
            if not worker_lock.acquire(blocking=False):
                msg = "⚠️ Профиль Chrome занят фоновой задачей (Telegram-ботом). Подождите завершения."
                logger.warning(msg)
                self.after(0, lambda m=msg: self.sync_status_label.configure(text=m))
                return
            username = ProfileScanner.extract_username(raw_input)
            logger.info(f"Запуск сканирования профиля '{username}'...")

            use_secondary = self.secondary_monitor_var.get()
            hidden = self.sync_scan_hidden_var.get()

            self._cleanup_closed_browser()
            browser = BrowserManager(use_secondary_monitor=use_secondary, hidden_mode=hidden)
            scanned = self.profile_scanner.scan_profile_items(
                username,
                driver=browser.driver,
                progress_callback=lambda count, step: self.after(0, lambda: self.sync_status_label.configure(
                    text=f"🔍 Сканирование '{username}': найдено {count} объявлений..."
                ))
            )

            new_cnt, total_cnt = self.profile_store.upsert_scanned_items(username, scanned)
            logger.info(f"✅ Сканирование завершено: {total_cnt} товаров найдено ({new_cnt} новых добавлено в очередь).")

            self.after(0, lambda u=username: self.update_profile_stats_display(u))
            self.after(0, lambda u=username: self.refresh_sync_categories_dropdown(u))
            self.after(0, self.refresh_saved_profiles_dropdown)
            self.after(0, lambda: self.sync_status_label.configure(
                text=f"✅ Сканирование '{username}' завершено: всего {total_cnt} шт. (новых {new_cnt} шт.)"
            ))

        except Exception as e:
            logger.error(f"Ошибка при сканировании профиля: {e}", exc_info=True)
            self.after(0, lambda: self.sync_status_label.configure(text=f"❌ Ошибка сканирования: {e}"))
        finally:
            if browser:
                browser.close()
            worker_lock.release()
            allow_sleep()
            self.is_running = False
            self.after(0, lambda: self.sync_scan_button.configure(state="normal"))

    def start_reconciliation(self):
        if self.is_running:
            messagebox.showwarning("Внимание", "Конвейер уже выполняется!")
            return

        raw_input = self.sync_url_entry.get().strip()
        if not raw_input:
            messagebox.showwarning("Ошибка", "Сначала выберите или отсканируйте профиль!")
            return

        username = ProfileScanner.extract_username(raw_input)
        self.is_running = True
        self.reconcile_button.configure(state="disabled")
        self.sync_status_label.configure(text="✨ Сверка с вашим личным кабинетом...")

        threading.Thread(target=self._run_reconciliation_thread, args=(username,), daemon=True).start()

    def _run_reconciliation_thread(self, username: str):
        browser = None
        worker_lock = InterProcessFileLock(CHROME_WORKER_LOCK_PATH)
        try:
            if not worker_lock.acquire(blocking=False):
                msg = "⚠️ Профиль Chrome занят фоновой задачей (Telegram-ботом). Подождите завершения."
                logger.warning(msg)
                self.after(0, lambda m=msg: self.sync_status_label.configure(text=m))
                return
            self._cleanup_closed_browser()
            browser = BrowserManager(use_secondary_monitor=False, hidden_mode=True)
            if not browser.is_authorized():
                browser.reveal_window(use_secondary_monitor=False)
                user_agreed = self.request_login_dialog()
                if not user_agreed or not browser.is_authorized():
                    logger.error("Авторизация не подтверждена. Сверка отменена.")
                    return

            target_items = self.profile_scanner.scan_target_account_listings(browser.driver)
            matched = self.profile_store.reconcile_listings(username, target_items)

            logger.info(f"✨ Автосверка завершена! Автоматически помечено как опубликованные: {matched} шт.")
            self.after(0, lambda u=username: self.update_profile_stats_display(u))
            self.after(0, lambda u=username: self.refresh_sync_categories_dropdown(u, preserve_selection=True))
            self.after(0, lambda: self.sync_status_label.configure(
                text=f"✨ Сверка завершена: распознано {matched} ранее выставленных товаров."
            ))
        except Exception as e:
            logger.error(f"Ошибка при сверке аккаунтов: {e}", exc_info=True)
        finally:
            if browser:
                browser.close()
            worker_lock.release()
            self.is_running = False
            self.after(0, lambda: self.reconcile_button.configure(state="normal"))

    def start_profile_migration(self):
        if self.is_running:
            messagebox.showwarning("Внимание", "Конвейер уже выполняется!")
            return

        raw_input = self.sync_url_entry.get().strip()
        if not raw_input:
            messagebox.showwarning("Ошибка", "Сначала укажите профиль-источник!")
            return

        username = ProfileScanner.extract_username(raw_input)
        selected_category_key = self.get_selected_sync_category_key()
        if selected_category_key is not None:
            cat_pending = self.profile_store.get_pending_items_by_category(
                username,
                category_key=selected_category_key,
            )
            if len(cat_pending) == 0:
                messagebox.showinfo(
                    "Инфо",
                    f"В профиле '{username}' нет товаров со статусом 'Ожидают переноса' в выбранной категории!",
                )
                return
        else:
            stats = self.profile_store.get_stats(username)
            if stats["pending"] == 0:
                messagebox.showinfo("Инфо", f"В профиле '{username}' нет товаров со статусом 'Ожидают переноса'!")
                return

        # Парсим размер порции
        batch_choice = self.batch_size_combo.get()
        batch_limit = None
        if "10" in batch_choice:
            batch_limit = 10
        elif "20" in batch_choice:
            batch_limit = 20
        elif "50" in batch_choice:
            batch_limit = 50

        self.is_running = True
        self.should_stop = False
        self.sync_start_button.configure(state="disabled")
        self.sync_stop_button.configure(state="normal")
        self.start_button.configure(state="disabled")

        threading.Thread(
            target=self._run_migration_thread,
            args=(
                username,
                batch_limit,
                self.sync_autopublish_var.get(),
                self.secondary_monitor_var.get(),
                self.sync_hidden_var.get(),
                selected_category_key,
            ),
            daemon=True
        ).start()

    def _run_migration_thread(
        self,
        username,
        batch_limit,
        autopublish_flag,
        use_secondary_flag,
        hidden_flag,
        category_key=None,
    ):
        if category_key:
            logger.info(f"=== ЗАПУСК МИГРАЦИИ ПРОФИЛЯ '{username}' (категория: {category_key}) ===")
        else:
            logger.info(f"=== ЗАПУСК МИГРАЦИИ ПРОФИЛЯ '{username}' ===")
        worker_lock = InterProcessFileLock(CHROME_WORKER_LOCK_PATH)
        prevent_sleep()
        prepare_image_folder(SAVE_FOLDER)

        browser = None
        parser = None
        try:
            if not worker_lock.acquire(blocking=False):
                msg = "⚠️ Профиль Chrome занят фоновой задачей (Telegram-ботом). Подождите завершения."
                logger.warning(msg)
                self.after(0, lambda m=msg: self.sync_status_label.configure(text=m))
                return
            self._cleanup_closed_browser()
            from src.config import PUBLISHER_MODE
            lazy_browser = bool(autopublish_flag and PUBLISHER_MODE == "api")
            browser = BrowserManager(
                use_secondary_monitor=use_secondary_flag,
                hidden_mode=hidden_flag,
                auto_start=(not lazy_browser),
            )
            self.active_browser = browser
            poster = ShafaPoster(
                use_secondary_monitor=use_secondary_flag,
                hidden_mode=hidden_flag,
                browser_manager=browser,
            )
            parser = ShafaParser()

            runner = PipelineRunner(
                browser=browser,
                poster=poster,
                parser=parser,
                profile_store=self.profile_store,
                prepare_images_fn=prepare_images_for_upload,
                cropped_folder=CROPPED_FOLDER,
            )

            session_start_ts = time.perf_counter()
            recent_times: list[float] = []
            best_time_ref = [None]
            session_price_ref = [0]
            engine_name = "GraphQL API" if (autopublish_flag and PUBLISHER_MODE == "api") else "Selenium"

            def _fmt_duration(seconds: float) -> str:
                secs = max(0, int(round(seconds)))
                mins, rem = divmod(secs, 60)
                hrs, mins = divmod(mins, 60)
                if hrs > 0:
                    return f"{hrs:02d}:{mins:02d}:{rem:02d}"
                return f"{mins:02d}:{rem:02d}"

            def _reset_telemetry_ui():
                self.kpi_speed_val.configure(text="—")
                self.kpi_speed_sub.configure(text="Последний: — · Рекорд: —")
                self.kpi_batch_val.configure(text="0 / 0")
                self.kpi_batch_sub.configure(text="OK: 0 · Ошибок: 0")
                self.kpi_eta_val.configure(text="—")
                self.kpi_eta_sub.configure(text="Прошло: 00:00")
                self.kpi_value_val.configure(text="0 грн")
                self.kpi_value_sub.configure(text=f"Движок: {engine_name}")
                self.telemetry_current_label.configure(text=f"Запуск переноса ({engine_name})...")
                self.telemetry_history_label.configure(text="Лента скорости: ожидание первого товара...")

            self.after(0, _reset_telemetry_ui)

            def on_item_start(item, index_num, total_count):
                raw_title = item.get("title")
                if raw_title:
                    short_title = str(raw_title)[:65]
                else:
                    short_title = str(item.get("item_id", ""))
                self.after(
                    0,
                    lambda idx=index_num, tot=total_count, t=short_title: (
                        self.sync_status_label.configure(text=f"⏳ Выставление ({idx}/{tot}): {t}..."),
                        self.telemetry_current_label.configure(text=f"▶ Сейчас [{idx}/{tot}]: {t}"),
                    ),
                )

            def on_item_published(record: dict):
                t_spent = float(record.get("time_spent") or 0.0)
                if t_spent > 0:
                    recent_times.append(t_spent)
                    if best_time_ref[0] is None or t_spent < best_time_ref[0]:
                        best_time_ref[0] = t_spent

                raw_price = re.sub(r"[^\d]", "", str(record.get("price") or ""))
                item_price = int(raw_price) if raw_price else 0
                session_price_ref[0] += item_price

                last_title = str(record.get("title") or "")[:60]
                last_id = record.get("my_item_id") or ""
                history_slice = recent_times[-6:]
                history_str = " → ".join(f"{t:.1f}s" for t in history_slice)
                best_str = f"{best_time_ref[0]:.1f}s" if best_time_ref[0] is not None else "—"
                elapsed = max(0.1, time.perf_counter() - session_start_ts)
                rate_per_hour = int(round(len(recent_times) / elapsed * 3600))
                total_price_fmt = f"{session_price_ref[0]:,}".replace(",", " ") + " грн"
                price_note = f" ({item_price} грн)" if item_price > 0 else ""

                def _apply_pub():
                    self.kpi_speed_sub.configure(text=f"Последний: {t_spent:.1f} с · Рекорд: {best_str}")
                    self.kpi_value_val.configure(text=total_price_fmt)
                    self.telemetry_current_label.configure(
                        text=f"✓ Опубликован #{last_id}: {last_title}{price_note}"
                    )
                    self.telemetry_history_label.configure(
                        text=f"История: {history_str}   |   Темп: ~{rate_per_hour} шт/час"
                    )

                self.after(0, _apply_pub)

            def on_progress(processed, total, success, failed, avg_time):
                progress_val = (processed / total) if total > 0 else 0.0
                pct = int(round(progress_val * 100))
                elapsed = max(0.0, time.perf_counter() - session_start_ts)
                remaining = max(0, total - processed)
                if processed > 0 and remaining > 0:
                    sec_per_item = elapsed / processed
                    eta_text = f"~{_fmt_duration(sec_per_item * remaining)}"
                elif remaining == 0 and total > 0:
                    eta_text = "Готово"
                else:
                    eta_text = "—"

                speed_text = f"{avg_time:.2f} с" if avg_time > 0 else "—"
                elapsed_text = f"Прошло: {_fmt_duration(elapsed)}"

                def _apply_prog():
                    self.update_profile_stats_display(username)
                    self.sync_progress_bar.set(progress_val)
                    self.kpi_speed_val.configure(text=speed_text)
                    self.kpi_batch_val.configure(text=f"{processed} / {total} ({pct}%)")
                    self.kpi_batch_sub.configure(text=f"OK: {success} · Ошибок: {failed}")
                    self.kpi_eta_val.configure(text=eta_text)
                    self.kpi_eta_sub.configure(text=elapsed_text)

                self.after(0, _apply_prog)

            summary = runner.run_profile_migration(
                username=username,
                batch_limit=batch_limit,
                auto_publish=autopublish_flag,
                use_secondary_monitor=use_secondary_flag,
                hidden_mode=hidden_flag,
                should_stop_fn=lambda: self.should_stop,
                request_login_fn=self.request_login_dialog,
                on_session_issue_fn=self.request_session_issue_dialog,
                on_batch_pause_fn=self.request_batch_pause_dialog,
                on_item_start_fn=on_item_start,
                on_progress_fn=on_progress,
                on_item_published_fn=on_item_published,
                category_key=category_key,
            )

            self.after(0, lambda u=username: self.refresh_sync_categories_dropdown(u, preserve_selection=True))

            if summary.get("authorized", False):
                succ = summary["success"]
                fail = summary["failed"]
                logger.info(f"\n=== МИГРАЦИЯ ПРОФИЛЯ '{username}' ЗАВЕРШЕНА (Успешно: {succ}, Ошибок: {fail}) ===")
                self.after(
                    0,
                    lambda s=succ, f=fail: self.sync_status_label.configure(
                        text=f"✅ Готово! Успешно перенесено: {s}, Ошибок: {f}"
                    ),
                )

        except Exception as e:
            logger.error(f"Критическая ошибка миграции: {e}", exc_info=True)
        finally:
            if parser:
                parser.close()
            worker_lock.release()
            # Браузер намеренно оставляем открытым для проверки и дебага
            allow_sleep()
            self.is_running = False
            self.after(0, lambda: self.sync_start_button.configure(state="normal"))
            self.after(0, lambda: self.sync_stop_button.configure(state="disabled", text="Закончить выставляние"))
            self.after(0, lambda: self.start_button.configure(state="normal"))

    # =========================================================================
    # ОБЩИЕ МЕТОДЫ И ПОШТУЧНЫЙ КОНВЕЙЕР
    # =========================================================================
    def update_stats_display(self, processed, total, success, failed, avg_time):
        self.stats_label.configure(
            text=f"Всего: {processed}/{total} | Успешно: {success} | Ошибок: {failed} | Среднее время: {avg_time} сек."
        )
        if total > 0:
            self.progress_bar.set(processed / total)
        else:
            self.progress_bar.set(0)

    def request_login_dialog(self) -> bool:
        login_event = threading.Event()
        result = {"agreed": False}
        dialog = None

        def _destroy_dialog():
            if dialog is not None:
                try:
                    if dialog.winfo_exists():
                        dialog.destroy()
                except (RuntimeError, tk.TclError):
                    pass

        def on_continue():
            result["agreed"] = True
            login_event.set()
            _destroy_dialog()

        def on_cancel():
            result["agreed"] = False
            login_event.set()
            _destroy_dialog()

        def show_dialog():
            nonlocal dialog
            dialog = ctk.CTkToplevel(self)
            dialog.title("Требуется вход на Shafa.ua")
            dialog.geometry("460x220")
            dialog.resizable(False, False)
            dialog.attributes("-topmost", True)
            dialog.protocol("WM_DELETE_WINDOW", on_cancel)
            dialog.grab_set()

            label = ctk.CTkLabel(
                dialog,
                text="⚠️ Вы не авторизованы на Shafa.ua!\n\n"
                     "В открывшемся окне браузера войдите в свой аккаунт.\n"
                     "После успешного входа нажмите кнопку 'Я вошел, продолжить'.",
                font=("Arial", 13),
                wraplength=420,
                justify="center"
            )
            label.pack(pady=(20, 15), padx=20)

            btn_frame = ctk.CTkFrame(dialog, fg_color="transparent")
            btn_frame.pack(pady=10)

            btn_ok = ctk.CTkButton(btn_frame, text="✅ Я вошел, продолжить", command=on_continue, fg_color="#2eb82e", hover_color="#208020")
            btn_ok.pack(side="left", padx=10)

            btn_stop = ctk.CTkButton(btn_frame, text="❌ Отмена", command=on_cancel, fg_color="#d32f2f", hover_color="#c2185b")
            btn_stop.pack(side="left", padx=10)

        try:
            self.after(0, show_dialog)
        except (RuntimeError, tk.TclError):
            return False

        login_event.wait()
        return result["agreed"]

    def request_session_issue_dialog(self, issue_type: str) -> bool:
        """
        Ставит рабочий поток на паузу при слёте авторизации или появлении капчи/блока.
        Возвращает True (продолжить) или False (остановить конвейер).
        """
        if issue_type == "auth":
            return self.request_login_dialog()

        pause_event = threading.Event()
        result = {"agreed": False}
        dialog = None

        def _destroy_dialog():
            if dialog is not None:
                try:
                    if dialog.winfo_exists():
                        dialog.destroy()
                except (RuntimeError, tk.TclError):
                    pass

        def on_continue():
            result["agreed"] = True
            pause_event.set()
            _destroy_dialog()

        def on_stop():
            result["agreed"] = False
            pause_event.set()
            _destroy_dialog()

        def show_dialog():
            nonlocal dialog
            dialog = ctk.CTkToplevel(self)
            dialog.title("Обнаружена капча / проверка на Shafa.ua")
            dialog.geometry("480x240")
            dialog.resizable(False, False)
            dialog.attributes("-topmost", True)
            dialog.protocol("WM_DELETE_WINDOW", on_stop)
            dialog.grab_set()

            label = ctk.CTkLabel(
                dialog,
                text="🛑 Обнаружена антибот-проверка (капча) или временное ограничение!\n\n"
                     "Пройдите проверку в открытом окне браузера и убедитесь,\n"
                     "что сайт открывается нормально, затем нажмите «Продолжить».",
                font=("Arial", 13),
                wraplength=440,
                justify="center",
            )
            label.pack(pady=(20, 15), padx=20)

            btn_frame = ctk.CTkFrame(dialog, fg_color="transparent")
            btn_frame.pack(pady=10)

            btn_ok = ctk.CTkButton(
                btn_frame,
                text="▶️ Продолжить",
                command=on_continue,
                fg_color="#2eb82e",
                hover_color="#208020",
            )
            btn_ok.pack(side="left", padx=10)

            btn_cancel = ctk.CTkButton(
                btn_frame,
                text="⏹️ Остановить",
                command=on_stop,
                fg_color="#d32f2f",
                hover_color="#c2185b",
            )
            btn_cancel.pack(side="left", padx=10)

        try:
            self.after(0, show_dialog)
        except (RuntimeError, tk.TclError):
            return False

        pause_event.wait()
        return result["agreed"]

    def request_batch_pause_dialog(self, processed: int, total: int, batch_size: int) -> bool:
        """
        Вызывает модальный диалог «Продолжить / Остановить» после заполнения пачки черновиков
        при выключенной автопубликации (auto_publish=False).
        """
        batch_event = threading.Event()
        result = {"continue": False}
        dialog = None

        def _destroy_dialog():
            if dialog is not None:
                try:
                    if dialog.winfo_exists():
                        dialog.destroy()
                except (RuntimeError, tk.TclError):
                    pass

        def on_continue():
            result["continue"] = True
            batch_event.set()
            _destroy_dialog()

        def on_stop():
            result["continue"] = False
            batch_event.set()
            _destroy_dialog()

        def show_dialog():
            nonlocal dialog
            dialog = ctk.CTkToplevel(self)
            dialog.title("Пачка черновиков готова")
            dialog.geometry("500x250")
            dialog.resizable(False, False)
            dialog.attributes("-topmost", True)
            dialog.protocol("WM_DELETE_WINDOW", on_stop)
            dialog.grab_set()

            label = ctk.CTkLabel(
                dialog,
                text=f"⏸️ Заполнена пачка из {batch_size} товаров (готово {processed} из {total})!\n\n"
                     "Проверьте, опубликуйте и закройте отработанные вкладки в браузере.\n"
                     "Когда будете готовы к следующей пачке — нажмите «Продолжить»,\n"
                     "или «Остановить» для сохранения прогресса и выхода.",
                font=("Arial", 13),
                wraplength=460,
                justify="center",
            )
            label.pack(pady=(20, 15), padx=20)

            btn_frame = ctk.CTkFrame(dialog, fg_color="transparent")
            btn_frame.pack(pady=10)

            btn_next = ctk.CTkButton(
                btn_frame,
                text="▶️ Продолжить",
                command=on_continue,
                fg_color="#2eb82e",
                hover_color="#208020",
            )
            btn_next.pack(side="left", padx=10)

            btn_stop = ctk.CTkButton(
                btn_frame,
                text="⏹️ Остановить",
                command=on_stop,
                fg_color="#d32f2f",
                hover_color="#c2185b",
            )
            btn_stop.pack(side="left", padx=10)

        try:
            self.after(0, show_dialog)
        except (RuntimeError, tk.TclError):
            return False

        batch_event.wait()
        return result["continue"]

    def reset_manual_progress(self):
        if self.is_running:
            messagebox.showwarning("Внимание", "Нельзя сбрасывать прогресс во время работы конвейера!")
            return
        clear_state()
        self.progress_bar.set(0)
        self.stats_label.configure(text="Всего: 0/0 | Успешно: 0 | Ошибок: 0 | Среднее время: 0 сек.")
        logger.info("🧹 Сохраненный прогресс ручных ссылок (Вкладка 1) очищен.")
        messagebox.showinfo("Готово", "Сохраненный прогресс Вкладки 1 успешно очищен.")

    def start_pipeline(self):
        if self.is_running:
            messagebox.showwarning("Внимание", "Конвейер уже запущен!")
            return

        urls_raw = self.url_textbox.get("1.0", "end").strip()
        if not urls_raw:
            messagebox.showwarning("Ошибка", "Список ссылок пуст!")
            return

        urls = []
        for raw_line in urls_raw.split("\n"):
            cleaned_line = raw_line.strip()
            if cleaned_line and cleaned_line.startswith("http"):
                urls.append(cleaned_line)

        if not urls:
            messagebox.showwarning("Ошибка", "Не найдено валидных ссылок (должны начинаться с http)!")
            return

        if are_all_urls_completed(urls):
            restart_all = messagebox.askyesno(
                "Ссылки уже обработаны",
                "Все указанные ссылки уже были выставлены ранее (по данным сохраненного прогресса).\n\n"
                "Очистить историю прогресса и выставить их заново?",
            )
            if not restart_all:
                return
            clear_state()

        self.is_running = True
        self.should_stop = False
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.sync_start_button.configure(state="disabled")

        self.progress_bar.set(0)
        self.stats_label.configure(text=f"Всего: 0/{len(urls)} | Успешно: 0 | Ошибок: 0 | Среднее время: 0 сек.")

        threading.Thread(target=self.run_pipeline, args=(urls,), daemon=True).start()

    def stop_pipeline(self):
        if not self.is_running:
            return
        self.should_stop = True
        self.stop_button.configure(text="⏳ Завершаем текущий товар...", state="disabled")
        self.sync_stop_button.configure(text="⏳ Завершаем текущий товар...", state="disabled")
        self.relist_stop_button.configure(text="⏳ Завершаем...", state="disabled")
        logger.info("Получен сигнал остановки: конвейер завершит текущий товар и сохранит прогресс.")

    def run_pipeline(self, urls):
        logger.info("=== ЗАПУСК ПОТОКА АВТОМАТИЗАЦИИ ===")
        prevent_sleep()
        prepare_image_folder(SAVE_FOLDER)

        deactivate_flag = self.deactivate_var.get()
        autopublish_flag = self.autopublish_var.get()
        use_secondary_flag = self.secondary_monitor_var.get()
        hidden_flag = self.hidden_mode_var.get()

        browser = None
        parser = None
        worker_lock = InterProcessFileLock(CHROME_WORKER_LOCK_PATH)
        try:
            if not worker_lock.acquire(blocking=False):
                logger.warning("⚠️ Профиль Chrome занят фоновой задачей (Telegram-ботом). Подождите завершения.")
                return
            self._cleanup_closed_browser()
            from src.config import PUBLISHER_MODE
            lazy_browser = bool(autopublish_flag and PUBLISHER_MODE == "api")
            browser = BrowserManager(
                use_secondary_monitor=use_secondary_flag,
                hidden_mode=hidden_flag,
                auto_start=(not lazy_browser),
            )
            self.active_browser = browser
            poster = ShafaPoster(
                use_secondary_monitor=use_secondary_flag,
                hidden_mode=hidden_flag,
                browser_manager=browser,
            )
            parser = ShafaParser()

            runner = PipelineRunner(
                browser=browser,
                poster=poster,
                parser=parser,
                profile_store=self.profile_store,
                prepare_images_fn=prepare_images_for_upload,
                cropped_folder=CROPPED_FOLDER,
            )

            def on_progress(processed, total, success, failed, avg_time):
                self.after(
                    0,
                    lambda p=processed, t=total, s=success, f=failed, a=avg_time: self.update_stats_display(
                        p, t, s, f, a
                    ),
                )

            summary = runner.run_manual_urls(
                urls=urls,
                auto_publish=autopublish_flag,
                deactivate_original=deactivate_flag,
                use_secondary_monitor=use_secondary_flag,
                hidden_mode=hidden_flag,
                should_stop_fn=lambda: self.should_stop,
                request_login_fn=self.request_login_dialog,
                on_session_issue_fn=self.request_session_issue_dialog,
                on_batch_pause_fn=self.request_batch_pause_dialog,
                on_progress_fn=on_progress,
            )

            if summary.get("authorized", False):
                logger.info("\n=== КОНВЕЙЕР УСПЕШНО ЗАВЕРШЕН ===")

        except Exception as e:
            logger.error(f"Критическая ошибка конвейера: {e}", exc_info=True)
        finally:
            if parser:
                parser.close()
            worker_lock.release()
            allow_sleep()
            self.is_running = False
            self.after(0, lambda: self.start_button.configure(state="normal"))
            self.after(0, lambda: self.stop_button.configure(state="disabled", text="Закончить выставляние"))
            self.after(0, lambda: self.sync_start_button.configure(state="normal"))

if __name__ == "__main__":
    ctk.set_appearance_mode("Dark")
    ctk.set_default_color_theme("blue")
    app = ShafaApp()
    app.mainloop()