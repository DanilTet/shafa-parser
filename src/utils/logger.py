import logging
import os
import sys
from logging.handlers import RotatingFileHandler

from src.config import LOG_BACKUP_COUNT, LOG_DIR, LOG_FILE_PATH, LOG_MAX_BYTES


def setup_logger():
    # Создаем логгер с именем нашего проекта
    project_logger = logging.getLogger("ShafaParser")
    project_logger.setLevel(logging.DEBUG)

    # Чтобы обработчики не дублировались при повторном импорте
    if project_logger.handlers:
        return project_logger

    # Вывод в консоль (только если поток stderr существует; при pythonw.exe он равен None)
    if sys.stderr is not None:
        console_handler = logging.StreamHandler(sys.stderr)
        console_handler.setLevel(logging.INFO)
        console_formatter = logging.Formatter(
            "%(asctime)s | %(levelname)s | %(message)s",
            datefmt="%H:%M:%S"
        )
        console_handler.setFormatter(console_formatter)
        project_logger.addHandler(console_handler)

    # Запись в ротируемый файл (до 5 МБ, 3 архивных файла, UTF-8)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        file_handler = RotatingFileHandler(
            LOG_FILE_PATH,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8"
        )
        file_handler.setLevel(logging.DEBUG)
        file_formatter = logging.Formatter(
            "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"
        )
        file_handler.setFormatter(file_formatter)
        project_logger.addHandler(file_handler)
    except OSError as error:
        project_logger.warning(f"Не удалось настроить запись логов в файл {LOG_FILE_PATH}: {error}")

    return project_logger


# Экспортируем готовый объект логгера
logger = setup_logger()
