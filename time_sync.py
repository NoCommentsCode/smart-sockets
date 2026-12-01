"""Синхронизация времени по NTP без RTC-модуля.

Время берётся из сети раз в ntp_interval_seconds и кладётся в системный RTC
ESP32. Between синхронизациями время идёт по внутреннему генератору и может
плыть — это принятый компромисс ради дешевизны конструкции.

Пока первой синхронизации не было, synced = False: планировщик не работает,
чтобы не переключать реле по мусорному времени после подачи питания.
"""

import time

try:
    import ntptime
except ImportError:
    ntptime = None

# На части портов MicroPython эпоха 2000-01-01, на части 1970-01-01.
# Определяем один раз, чтобы unix_now() всегда возвращал секунды от 1970.
_UNIX_EPOCH_OFFSET = 946684800 if time.gmtime(0)[0] == 2000 else 0


def unix_now():
    """Секунды от 1970-01-01 UTC независимо от эпохи порта."""
    return time.time() + _UNIX_EPOCH_OFFSET


class TimeSync:
    def __init__(self, host="pool.ntp.org", interval_s=10800,
                 timeout_s=2, retry_s=60):
        self.host = host
        self.interval_s = interval_s
        self.timeout_s = timeout_s
        self.retry_s = retry_s

        self.synced = False
        self.last_sync_unix = 0
        self.last_error = ""
        self.sync_count = 0
        self._next_attempt = time.ticks_ms()  # первая попытка сразу

    def configure(self, host, interval_s):
        """Подхватить новые настройки из конфига."""
        if host != self.host:
            self.host = host
            self._next_attempt = time.ticks_ms()  # новый сервер — пробуем сразу
        self.interval_s = interval_s

    def update(self):
        """Вызывается из главного цикла. Не блокирует дольше таймаута NTP."""
        if ntptime is None:
            return
        if time.ticks_diff(time.ticks_ms(), self._next_attempt) < 0:
            return
        self.sync_now()

    def sync_now(self):
        if ntptime is None:
            self.last_error = "ntptime module is not available"
            return False

        ntptime.host = self.host
        ntptime.timeout = self.timeout_s
        try:
            ntptime.settime()
        except Exception as e:
            self.last_error = str(e)
            self._next_attempt = time.ticks_add(time.ticks_ms(), self.retry_s * 1000)
            print("NTP: ошибка синхронизации (%s), повтор через %d с" % (e, self.retry_s))
            return False

        self.synced = True
        self.sync_count += 1
        self.last_sync_unix = unix_now()
        self.last_error = ""
        self._next_attempt = time.ticks_add(time.ticks_ms(), self.interval_s * 1000)
        print("NTP: время синхронизировано, UTC epoch =", self.last_sync_unix)
        return True

    def status(self, tz_offset_minutes):
        now = unix_now()
        local = now + tz_offset_minutes * 60
        return {
            "available": ntptime is not None,
            "synced": self.synced,
            "unix_time": now,
            "local_time": "%02d:%02d" % ((local % 86400) // 3600, (local % 3600) // 60),
            "last_sync_ago_seconds": (now - self.last_sync_unix) if self.synced else None,
            "next_sync_in_seconds": max(0, time.ticks_diff(self._next_attempt, time.ticks_ms()) // 1000),
            "sync_count": self.sync_count,
            "last_error": self.last_error,
        }