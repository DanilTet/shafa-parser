import threading
import logging
import time
import re
import webbrowser
import tkinter as tk
import tkinter.messagebox as messagebox
import customtkinter as ctk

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
from src.sync.pipeline_runner import PipelineRunner
from src.sync.profile_store import ProfileStore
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

        # Инициализация интерфейса всех вкладок
        self._setup_manual_tab()
        self._setup_sync_tab()
        self._setup_audit_tab()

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