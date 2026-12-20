import concurrent.futures
import os
import re
import time
import requests
from PIL import Image
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from src.config import (
    HTTP_HEADERS,
    HTTP_IMAGE_TIMEOUT,
    HTTP_RETRY_BACKOFF_FACTOR,
    HTTP_RETRY_STATUS_FORCELIST,
    HTTP_RETRY_TOTAL,
    IMAGE_MIN_HEIGHT_PX,
    IMAGE_MIN_WIDTH_PX,
    SAVE_FOLDER,
)
from src.utils.logger import logger


def create_retry_session(
    total_retries: int = HTTP_RETRY_TOTAL,
    backoff_factor: float = HTTP_RETRY_BACKOFF_FACTOR,
    status_forcelist: tuple = HTTP_RETRY_STATUS_FORCELIST,
) -> requests.Session:
    """
    Создаёт requests.Session с настроенным HTTPAdapter и Retry
    на коды 429/500/502/503/504 и временные сетевые сбои.
    """
    session = requests.Session()
    session.headers.update(HTTP_HEADERS)

    retry_strategy = Retry(
        total=total_retries,
        connect=total_retries,
        read=total_retries,
        status=total_retries,
        backoff_factor=backoff_factor,
        status_forcelist=list(status_forcelist),
        allowed_methods=["HEAD", "GET", "OPTIONS"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry_strategy, pool_connections=8, pool_maxsize=8)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def build_item_subfolder_name(item_url: str = None, item_id: str = None) -> str:
    """Формирует безопасное имя подпапки для фотографий конкретного товара."""
    resolved_id = ""
    if item_id:
        clean_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(item_id).strip())
        if clean_id:
            resolved_id = clean_id

    if not resolved_id and item_url:
        match = re.search(r"/(\d+)-[a-zA-Z0-9_-]+", str(item_url))
        if not match:
            match = re.search(r"/p/(\d+)", str(item_url))
        if match:
            resolved_id = match.group(1)

    timestamp_ms = int(time.time() * 1000)
    if resolved_id:
        return f"item_{resolved_id}_{timestamp_ms}"
    return f"item_{timestamp_ms}"


def verify_downloaded_image(
    file_path: str,
    min_width: int = IMAGE_MIN_WIDTH_PX,
    min_height: int = IMAGE_MIN_HEIGHT_PX,
) -> bool:
    """
    Проверяет целостность скачанного изображения через Pillow:
    1. Image.open().verify() — отсеивает битые файлы и HTML-страницы ошибок вместо картинок.
    2. Повторное открытие и проверка минимальных размеров (ширина и высота).
    """
    if not file_path or not os.path.exists(file_path):
        return False

    try:
        if os.path.getsize(file_path) == 0:
            return False

        with Image.open(file_path) as img_verify:
            img_verify.verify()

        with Image.open(file_path) as img_check:
            width, height = img_check.size
            if width < min_width or height < min_height:
                logger.warning(
                    f"Отбраковано слишком маленькое фото ({width}x{height} px, "
                    f"минимум {min_width}x{min_height} px): {file_path}"
                )
                return False

        return True
    except Exception as err:
        logger.warning(f"Проверка изображения не пройдена ({file_path}): {err}")
        return False


class ImageDownloader:
    """Загрузчик фотографий товаров с донора с HTTP-ретраями, подпапками и валидацией Pillow."""

    def __init__(
        self,
        base_folder: str = SAVE_FOLDER,
        timeout: int = HTTP_IMAGE_TIMEOUT,
        min_width: int = IMAGE_MIN_WIDTH_PX,
        min_height: int = IMAGE_MIN_HEIGHT_PX,
        session: requests.Session = None,
    ):
        self.base_folder = base_folder
        self.timeout = timeout
        self.min_width = min_width
        self.min_height = min_height

        if session is not None:
            self.session = session
            self._owns_session = False
        else:
            self.session = create_retry_session()
            self._owns_session = True

    def create_item_folder(self, item_url: str = None, item_id: str = None) -> str:
        """Создаёт и возвращает путь к отдельной подпапке для фотографий одного товара."""
        os.makedirs(self.base_folder, exist_ok=True)
        subfolder_name = build_item_subfolder_name(item_url=item_url, item_id=item_id)
        target_dir = os.path.abspath(os.path.join(self.base_folder, subfolder_name))
        os.makedirs(target_dir, exist_ok=True)
        return target_dir

    def download_single_image(self, photo_url: str, target_dir: str, index: int) -> str | None:
        """
        Скачивает одно фото по URL в target_dir, проверяет его через Pillow.
        Если файл битый или меньше минимального размера — удаляет его и возвращает None.
        """
        if not photo_url:
            return None

        os.makedirs(target_dir, exist_ok=True)
        file_path = os.path.join(target_dir, f"photo_{index}.jpg")

        try:
            response = self.session.get(photo_url, timeout=self.timeout)
            if response.status_code != 200:
                logger.warning(
                    f"Не удалось скачать фото #{index} ({photo_url}): HTTP {response.status_code}"
                )
                return None

            with open(file_path, "wb") as file_obj:
                file_obj.write(response.content)

            is_valid = verify_downloaded_image(
                file_path,
                min_width=self.min_width,
                min_height=self.min_height,
            )
            if not is_valid:
                try:
                    os.remove(file_path)
                except OSError:
                    pass
                return None

            return file_path
        except Exception as err:
            logger.error(f"Не удалось скачать фото #{index} ({photo_url}): {err}")
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except OSError:
                    pass
            return None

    def download_product_images(
        self,
        urls: list,
        item_url: str = None,
        item_id: str = None,
        max_workers: int = 3,
    ) -> list[str]:
        """Скачивает все валидные фотографии товара в отдельную подпапку (параллельно с сохранением порядка)."""
        if not urls:
            return []

        target_dir = self.create_item_folder(item_url=item_url, item_id=item_id)
        total = len(urls)
        workers = max(1, min(int(max_workers or 1), total))

        if workers == 1 or total == 1:
            local_paths = []
            for idx, photo_url in enumerate(urls, start=1):
                saved_path = self.download_single_image(photo_url, target_dir, idx)
                if saved_path:
                    local_paths.append(saved_path)
            return local_paths

        results: list[str | None] = [None] * total
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_pos = {
                executor.submit(self.download_single_image, photo_url, target_dir, idx + 1): idx
                for idx, photo_url in enumerate(urls)
            }
            for future in concurrent.futures.as_completed(future_to_pos):
                pos = future_to_pos[future]
                try:
                    results[pos] = future.result()
                except Exception as err:
                    logger.error(f"Ошибка в потоке скачивания фото #{pos + 1}: {err}")

        return [path for path in results if path]

    def close(self):
        """Закрывает собственную HTTP-сессию загрузчика."""
        if self._owns_session and self.session is not None:
            try:
                self.session.close()
            except Exception:
                pass
