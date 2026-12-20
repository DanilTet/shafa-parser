import ctypes
from ctypes import wintypes
from src.utils.logger import logger

# Windows API константы энергосбережения
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_AWAYMODE_REQUIRED = 0x00000040

AC_LINE_OFFLINE = 0
AC_LINE_ONLINE = 1


class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", wintypes.BYTE),
        ("BatteryFlag", wintypes.BYTE),
        ("BatteryLifePercent", wintypes.BYTE),
        ("SystemStatusFlag", wintypes.BYTE),
        ("BatteryLifeTime", wintypes.DWORD),
        ("BatteryFullLifeTime", wintypes.DWORD),
    ]


def is_on_ac_power() -> bool:
    """
    Проверяет через Windows API GetSystemPowerStatus, подключен ли ноутбук/ПК к сети (ACLineStatus == 1).
    При работе от батареи или ошибке чтения возвращает False.
    """
    try:
        status = SYSTEM_POWER_STATUS()
        ok = ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status))
        if not ok:
            return False
        if int(status.ACLineStatus) == AC_LINE_ONLINE:
            return True
        return False
    except Exception as err:
        logger.debug(f"Не удалось получить статус питания GetSystemPowerStatus: {err}")
        return False


class PowerSleepController:
    """
    Управляет анти-сном для фонового бота:
    держит ES_CONTINUOUS | ES_SYSTEM_REQUIRED (экран гаснет по таймеру, система не спит),
    только пока устройство работает от сети (зарядки).
    При переходе на батарею или остановке бота снимает блокировку (ES_CONTINUOUS).
    Все вызовы выполняются из одного потока (главного потока event loop).
    """

    def __init__(self, ac_check_fn=None, set_exec_state_fn=None):
        if ac_check_fn is not None:
            self._ac_check_fn = ac_check_fn
        else:
            self._ac_check_fn = is_on_ac_power

        if set_exec_state_fn is not None:
            self._set_exec_state_fn = set_exec_state_fn
        else:
            self._set_exec_state_fn = self._default_set_execution_state

        self._sleep_blocked = False
        self._last_ac_state = None

    @staticmethod
    def _default_set_execution_state(flags: int):
        ctypes.windll.kernel32.SetThreadExecutionState(flags)

    @property
    def is_sleep_blocked(self) -> bool:
        return self._sleep_blocked

    @property
    def last_ac_state(self):
        return self._last_ac_state

    def refresh(self) -> bool:
        """
        Проверяет текущий источник питания и обновляет SetThreadExecutionState.
        Возвращает True, если блокировка сна активна (питание от сети).
        """
        on_ac = bool(self._ac_check_fn())
        state_changed = self._last_ac_state != on_ac
        self._last_ac_state = on_ac

        if on_ac:
            try:
                self._set_exec_state_fn(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
                self._sleep_blocked = True
                if state_changed:
                    logger.info(
                        "🔌 Питание от сети: анти-сон активирован (ES_SYSTEM_REQUIRED, экран может гаснуть)."
                    )
            except Exception as err:
                logger.warning(f"Не удалось установить ES_SYSTEM_REQUIRED: {err}")
        else:
            if self._sleep_blocked or state_changed:
                try:
                    self._set_exec_state_fn(ES_CONTINUOUS)
                except Exception as err:
                    logger.debug(f"Не удалось сбросить SetThreadExecutionState: {err}")
                self._sleep_blocked = False
                if state_changed:
                    logger.info("🔋 Работа от батареи: блокировка сна снята (стандартный режим энергосбережения).")

        return self._sleep_blocked

    def release(self):
        """Принудительно снимает блокировку сна при завершении работы."""
        try:
            self._set_exec_state_fn(ES_CONTINUOUS)
        except Exception:
            pass
        self._sleep_blocked = False


def prevent_sleep():
    """
    Запрещает Windows уходить в спящий режим во время работы конвейера.
    При этом экран может гаснуть по таймеру для экономии энергии.
    """
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED
        )
        logger.info("🛡️ Авто-защита от сна активирована: ноутбук не уснет во время работы.")
    except Exception as e:
        logger.warning(f"Не удалось активировать защиту от сна: {e}")


def allow_sleep():
    """Восстанавливает стандартный режим энергосбережения Windows."""
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
        logger.info("🛡️ Защита от сна снята: стандартный режим энергосбережения восстановлен.")
    except Exception:
        pass


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class MONITORINFOEX(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


def get_monitors():
    """Сканирует и возвращает список всех подключенных мониторов в Windows."""
    monitors = []

    def monitor_enum_proc(hMonitor, hdcMonitor, lprcMonitor, dwData):
        info = MONITORINFOEX()
        info.cbSize = ctypes.sizeof(MONITORINFOEX)
        if ctypes.windll.user32.GetMonitorInfoW(hMonitor, ctypes.byref(info)):
            is_primary = bool(info.dwFlags & 1)  # MONITORINFOF_PRIMARY = 1
            monitors.append({
                "device": info.szDevice,
                "is_primary": is_primary,
                "x": info.rcMonitor.left,
                "y": info.rcMonitor.top,
                "width": info.rcMonitor.right - info.rcMonitor.left,
                "height": info.rcMonitor.bottom - info.rcMonitor.top,
                "work_width": info.rcWork.right - info.rcWork.left,
                "work_height": info.rcWork.bottom - info.rcWork.top,
            })
        return True

    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(RECT),
        wintypes.LPARAM,
    )

    try:
        ctypes.windll.user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(monitor_enum_proc), 0)
    except Exception:
        pass

    return monitors


def get_secondary_monitor():
    """Возвращает параметры второго (не основного) монитора, если он подключен."""
    monitors = get_monitors()
    for mon in monitors:
        if not mon.get("is_primary"):
            return mon
    return None
