import logging
import os
import re
import sys
from logging.handlers import RotatingFileHandler

from src.config import LOG_BACKUP_COUNT, LOG_DIR, LOG_FILE_PATH, LOG_MAX_BYTES

_EMOJI_PATTERN = re.compile(
    "["
    "\U0001F1E0-\U0001F1FF"
    "\U0001F300-\U0001F5FF"
    "\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\u2300-\u23FF"
    "\u2600-\u26FF"
    "\u2700-\u27BF"
    "\uFE0E\uFE0F\u200D"
    "]+",
    flags=re.UNICODE,
)


def strip_emojis(text: str) -> str:
    """Удаляет эмодзи и лишние пробелы из строки лога, делая вывод сухим и читаемым."""
    if not isinstance(text, str) or not text:
        return text
    cleaned = _EMOJI_PATTERN.sub("", text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    lines = cleaned.splitlines()
    normalized_lines = []
    for line in lines:
        normalized_lines.append(line.lstrip(" "))
    return "\n".join(normalized_lines)


class StripEmojiFilter(logging.Filter):
    """Фильтр логгера: очищает эмодзи во всех сообщениях (консоль, файл, GUI)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = strip_emojis(record.msg)
        return True


def setup_logger():
    # Создаем логгер с именем нашего проекта
    project_logger = logging.getLogger("ShafaParser")
    project_logger.setLevel(logging.DEBUG)

    has_emoji_filter = False
    for existing_filter in project_logger.filters:
        if isinstance(existing_filter, StripEmojiFilter):
            has_emoji_filter = True
            break
    if not has_emoji_filter:
        project_logger.addFilter(StripEmojiFilter())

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
