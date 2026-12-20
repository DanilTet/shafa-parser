import os
import time
import shutil
from PIL import Image
from src.config import IMAGE_CROP_BOTTOM_PX, IMAGE_JPEG_QUALITY
from src.utils.logger import logger

def prepare_images_for_upload(input_paths: list, output_folder: str) -> list:
    """Обрезает 10 пикселей снизу у каждой картинки и сохраняет в уникальную подпапку.
    
    Использует уникальные подпапки для каждого товара, предотвращая ошибку блокировки
    файлов Windows ([WinError 32]), когда предыдущие открытые вкладки Chrome удерживают фото.
    """
    logger.debug("Подготовка фотографий для обхода антифрод-системы...")
    
    os.makedirs(output_folder, exist_ok=True)

    # 1. Безопасная очистка старых временных подпапок (не трогаем свежие < 120 сек ради prefetch)
    now_ts = time.time()
    try:
        for entry in os.scandir(output_folder):
            try:
                try:
                    if (now_ts - entry.stat().st_mtime) < 120:
                        continue
                except OSError:
                    pass
                if entry.is_dir():
                    shutil.rmtree(entry.path, ignore_errors=True)
                elif entry.is_file():
                    try:
                        os.unlink(entry.path)
                    except Exception:
                        pass
            except Exception:
                pass
    except Exception:
        pass

    # 2. Создаем уникальную подпапку под текущий товар
    batch_id = int(time.time() * 1000)
    item_folder = os.path.abspath(os.path.join(output_folder, f"item_{batch_id}"))
    os.makedirs(item_folder, exist_ok=True)

    processed_paths = []
    for path in input_paths:
        if not os.path.exists(path):
            continue
            
        try:
            filename = os.path.basename(path)
            save_path = os.path.join(item_folder, filename)
            
            with Image.open(path) as img:
                if img.mode != "RGB":
                    img = img.convert("RGB")
                width, height = img.size
                
                # Отрезаем пиксели снизу согласно настройке конфига
                new_height = max(1, height - IMAGE_CROP_BOTTOM_PX)
                cropped = img.crop((0, 0, width, new_height))
                cropped.save(save_path, "JPEG", quality=IMAGE_JPEG_QUALITY, progressive=False)
                
            processed_paths.append(save_path)
            
        except Exception as e:
            logger.error(f"Не удалось обработать фото {path}: {e}")
            
    logger.debug(f"Успешно обработано фотографий: {len(processed_paths)}")
    return processed_paths