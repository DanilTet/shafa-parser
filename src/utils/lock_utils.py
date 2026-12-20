import os
import time

try:
    import msvcrt
except ImportError:
    msvcrt = None

from src.config import CHROME_WORKER_LOCK_PATH
from src.utils.logger import logger


class InterProcessFileLock:
    """
    Межпроцессная файловая блокировка (Windows msvcrt.locking)
    для защиты профиля Chrome от одновременного запуска в main.py и tg_bot.py.
    При аварийном завершении процесса ОС автоматически снимает блокировку дескриптора.
    """

    def __init__(self, lock_path: str = None):
        if lock_path is not None:
            self.lock_path = lock_path
        else:
            self.lock_path = CHROME_WORKER_LOCK_PATH
        self._file_handle = None
        self._is_locked = False

    @property
    def is_locked(self) -> bool:
        return self._is_locked

    def _try_lock_once(self) -> bool:
        if self._is_locked:
            return True

        parent_dir = os.path.dirname(self.lock_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        handle = None
        try:
            handle = open(self.lock_path, "a+b")
            handle.seek(0)
            if msvcrt is not None:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            self._file_handle = handle
            self._is_locked = True
            return True
        except OSError:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
            return False

    def acquire(
        self,
        blocking: bool = True,
        timeout: float = None,
        poll_interval: float = 0.5,
        should_abort_fn=None,
        on_wait_fn=None,
    ) -> bool:
        """
        Захватывает межпроцессный lock-файл.
        Если blocking=False — делает одну попытку и сразу возвращает True/False.
        Если blocking=True — ждёт освобождения файла до timeout секунд (или бессрочно при timeout=None).
        """
        if self._try_lock_once():
            return True

        if not blocking:
            return False

        if on_wait_fn is not None:
            on_wait_fn()

        start_ts = time.monotonic()
        while True:
            if should_abort_fn is not None:
                if should_abort_fn():
                    return False

            if timeout is not None:
                elapsed = time.monotonic() - start_ts
                if elapsed >= timeout:
                    return False

            time.sleep(poll_interval)
            if self._try_lock_once():
                return True

    def release(self):
        """Освобождает захваченный lock-файл."""
        if not self._is_locked:
            return

        handle = self._file_handle
        self._file_handle = None
        self._is_locked = False

        if handle is None:
            return

        try:
            handle.seek(0)
            if msvcrt is not None:
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError as err:
            logger.debug(f"Предупреждение при снятии файловой блокировки {self.lock_path}: {err}")
        finally:
            try:
                handle.close()
            except OSError:
                pass

    def __enter__(self):
        acquired = self.acquire(blocking=True)
        if not acquired:
            raise RuntimeError(f"Не удалось захватить lock-файл: {self.lock_path}")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()
        return False
