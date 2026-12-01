"""Персистентный конфиг устройства.

config.py — заводские значения (код, обновляется с прошивкой).
device_config.json — пользовательские изменения: имена, default_state,
часовой пояс, NTP и расписание каждой розетки.

Файл пишется атомарно (tmp + rename) и только если данные реально изменились.
Повреждённый файл не роняет устройство — берём заводские значения.
"""

import json
import os

import config as defaults

CONFIG_FILE = "device_config.json"
MAX_NAME_LEN = 32
MAX_SCHEDULE_EVENTS = 32
MAX_HOST_LEN = 64
TZ_MIN = -12 * 60
TZ_MAX = 14 * 60
NTP_MIN_INTERVAL = 60
NTP_MAX_INTERVAL = 86400


class ConfigError(Exception):
    """Ошибка валидации пользовательского ввода."""


# ---------- вспомогательные ----------

def _clean_name(value, field):
    if not isinstance(value, str):
        raise ConfigError("%s must be a string" % field)
    value = value.strip()
    if not value:
        raise ConfigError("%s must not be empty" % field)
    if len(value) > MAX_NAME_LEN:
        raise ConfigError("%s must be at most %d characters" % (field, MAX_NAME_LEN))
    return value


def parse_hhmm(value):
    """'8:00' / '08:00' -> минуты от начала суток."""
    if not isinstance(value, str):
        raise ConfigError("schedule time must be a string HH:MM")
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ConfigError("Invalid time format: %s (expected HH:MM)" % value)
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
    except ValueError:
        raise ConfigError("Invalid time value: %s" % value)
    if hours < 0 or hours > 23 or minutes < 0 or minutes > 59:
        raise ConfigError("Time out of range: %s" % value)
    return hours * 60 + minutes


def format_hhmm(minutes):
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def normalize_schedule(raw):
    """Сортировка по времени + удаление бессмысленных повторов.

    1. Валидация HH:MM и boolean state.
    2. Одинаковое время с разным действием — ошибка (неоднозначность).
    3. Сортировка по времени.
    4. вкл -> вкл подряд бессмысленно: оставляем только первое.
    5. Склейка через полночь: если первое и последнее события одного
       состояния, первое избыточно — состояние держится с вечера.
    """
    if not isinstance(raw, list):
        raise ConfigError("schedule must be a list")
    if len(raw) > MAX_SCHEDULE_EVENTS:
        raise ConfigError("schedule must have at most %d events" % MAX_SCHEDULE_EVENTS)

    by_minute = {}
    for item in raw:
        if not isinstance(item, dict):
            raise ConfigError("Each schedule event must be an object")
        minute = parse_hhmm(item.get("time"))
        state = item.get("state")
        if not isinstance(state, bool):
            raise ConfigError("schedule state must be a boolean")
        if minute in by_minute and by_minute[minute] != state:
            raise ConfigError("Conflicting actions at %s" % format_hhmm(minute))
        by_minute[minute] = state

    result = []
    for minute in sorted(by_minute):
        state = by_minute[minute]
        if result and result[-1]["state"] == state:
            continue  # повтор того же действия — пропускаем
        result.append({"time": format_hhmm(minute), "state": state})

    if len(result) > 1 and result[0]["state"] == result[-1]["state"]:
        result.pop(0)  # через полночь состояние уже нужное

    return result


def _copy_relay(relay):
    out = dict(relay)
    out["schedule"] = [dict(e) for e in relay.get("schedule", [])]
    return out


def _get_int(source, key, fallback):
    value = getattr(defaults, key, fallback)
    return value if isinstance(value, int) else fallback


class DeviceConfig:
    def __init__(self):
        self._data = self._factory()
        self._load()

    # ---------- заводские значения ----------

    def _factory(self):
        relays = []
        for r in defaults.RELAY_PINS:
            try:
                schedule = normalize_schedule(r.get("schedule", []))
            except ConfigError:
                schedule = []
            relays.append({
                "id": r["id"],
                "name": r["name"],
                "default_state": bool(r.get("default_state", False)),
                "schedule_enabled": bool(r.get("schedule_enabled", False)),
                "schedule": schedule,
            })
        return {
            "device_name": defaults.DEVICE_NAME,
            "tz_offset_minutes": _get_int(defaults, "TZ_OFFSET_MINUTES", 180),
            "tz_label": getattr(defaults, "TZ_LABEL", "UTC"),
            "ntp_host": getattr(defaults, "NTP_HOST", "pool.ntp.org"),
            "ntp_interval_seconds": _get_int(defaults, "NTP_INTERVAL_SECONDS", 10800),
            "relays": relays,
        }

    # ---------- чтение/запись ----------

    def _load(self):
        try:
            with open(CONFIG_FILE) as f:
                stored = json.loads(f.read())
        except OSError:
            return  # файла нет — первый запуск
        except ValueError:
            print("Config: повреждённый %s, использую заводские значения" % CONFIG_FILE)
            return

        if not isinstance(stored, dict):
            return

        if isinstance(stored.get("device_name"), str):
            self._data["device_name"] = stored["device_name"][:MAX_NAME_LEN]
        if isinstance(stored.get("tz_label"), str):
            self._data["tz_label"] = stored["tz_label"][:MAX_NAME_LEN]
        if isinstance(stored.get("ntp_host"), str) and stored["ntp_host"].strip():
            self._data["ntp_host"] = stored["ntp_host"].strip()[:MAX_HOST_LEN]

        tz = stored.get("tz_offset_minutes")
        if isinstance(tz, int) and not isinstance(tz, bool) and TZ_MIN <= tz <= TZ_MAX:
            self._data["tz_offset_minutes"] = tz

        interval = stored.get("ntp_interval_seconds")
        if (isinstance(interval, int) and not isinstance(interval, bool)
                and NTP_MIN_INTERVAL <= interval <= NTP_MAX_INTERVAL):
            self._data["ntp_interval_seconds"] = interval

        stored_relays = {}
        for item in stored.get("relays", []):
            if isinstance(item, dict) and isinstance(item.get("id"), int):
                stored_relays[item["id"]] = item

        for relay in self._data["relays"]:
            item = stored_relays.get(relay["id"])
            if not item:
                continue
            if isinstance(item.get("name"), str):
                relay["name"] = item["name"][:MAX_NAME_LEN]
            if isinstance(item.get("default_state"), bool):
                relay["default_state"] = item["default_state"]
            if isinstance(item.get("schedule_enabled"), bool):
                relay["schedule_enabled"] = item["schedule_enabled"]
            if "schedule" in item:
                try:
                    relay["schedule"] = normalize_schedule(item["schedule"])
                except ConfigError as e:
                    print("Config: расписание реле %s отброшено: %s" % (relay["id"], e))

    def _save(self):
        payload = json.dumps(self._data)
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w") as f:
            f.write(payload)
        try:
            os.remove(CONFIG_FILE)
        except OSError:
            pass
        os.rename(tmp, CONFIG_FILE)

    # ---------- публичный API ----------

    @property
    def device_name(self):
        return self._data["device_name"]

    @property
    def tz_offset_minutes(self):
        return self._data["tz_offset_minutes"]

    @property
    def ntp_host(self):
        return self._data["ntp_host"]

    @property
    def ntp_interval_seconds(self):
        return self._data["ntp_interval_seconds"]

    def get_relay(self, relay_id):
        for relay in self._data["relays"]:
            if relay["id"] == relay_id:
                return _copy_relay(relay)
        return None

    def public(self):
        """То, что отдаём наружу (пины GPIO не светим)."""
        return {
            "device_name": self._data["device_name"],
            "tz_offset_minutes": self._data["tz_offset_minutes"],
            "tz_label": self._data["tz_label"],
            "ntp_host": self._data["ntp_host"],
            "ntp_interval_seconds": self._data["ntp_interval_seconds"],
            "relays": [_copy_relay(r) for r in self._data["relays"]],
        }

    def update(self, payload):
        """Частичное обновление любых полей конфига и любых розеток."""
        if not isinstance(payload, dict):
            raise ConfigError("Body must be a JSON object")

        allowed_top = ("device_name", "tz_offset_minutes", "tz_label",
                       "ntp_host", "ntp_interval_seconds", "relays")
        if not any(key in payload for key in allowed_top):
            raise ConfigError("Nothing to update")

        new_data = {
            "device_name": self._data["device_name"],
            "tz_offset_minutes": self._data["tz_offset_minutes"],
            "tz_label": self._data["tz_label"],
            "ntp_host": self._data["ntp_host"],
            "ntp_interval_seconds": self._data["ntp_interval_seconds"],
        }
        relays = {r["id"]: _copy_relay(r) for r in self._data["relays"]}

        if "device_name" in payload:
            new_data["device_name"] = _clean_name(payload["device_name"], "device_name")
        if "tz_label" in payload:
            new_data["tz_label"] = _clean_name(payload["tz_label"], "tz_label")

        if "tz_offset_minutes" in payload:
            tz = payload["tz_offset_minutes"]
            if not isinstance(tz, int) or isinstance(tz, bool):
                raise ConfigError("tz_offset_minutes must be an integer")
            if tz < TZ_MIN or tz > TZ_MAX:
                raise ConfigError("tz_offset_minutes must be between %d and %d" % (TZ_MIN, TZ_MAX))
            new_data["tz_offset_minutes"] = tz

        if "ntp_host" in payload:
            host = payload["ntp_host"]
            if not isinstance(host, str) or not host.strip():
                raise ConfigError("ntp_host must be a non-empty string")
            if len(host.strip()) > MAX_HOST_LEN:
                raise ConfigError("ntp_host is too long")
            new_data["ntp_host"] = host.strip()

        if "ntp_interval_seconds" in payload:
            interval = payload["ntp_interval_seconds"]
            if not isinstance(interval, int) or isinstance(interval, bool):
                raise ConfigError("ntp_interval_seconds must be an integer")
            if interval < NTP_MIN_INTERVAL or interval > NTP_MAX_INTERVAL:
                raise ConfigError("ntp_interval_seconds must be between %d and %d"
                                  % (NTP_MIN_INTERVAL, NTP_MAX_INTERVAL))
            new_data["ntp_interval_seconds"] = interval

        if "relays" in payload:
            items = payload["relays"]
            if not isinstance(items, list):
                raise ConfigError("relays must be a list")
            seen = set()
            for item in items:
                if not isinstance(item, dict):
                    raise ConfigError("Each relay update must be an object")
                rid = item.get("id")
                if not isinstance(rid, int) or isinstance(rid, bool):
                    raise ConfigError("Relay id must be an integer")
                if rid not in relays:
                    raise ConfigError("Unknown relay id: %s" % rid)
                if rid in seen:
                    raise ConfigError("Duplicate relay id: %s" % rid)
                seen.add(rid)

                fields = ("name", "default_state", "schedule_enabled", "schedule")
                if not any(key in item for key in fields):
                    raise ConfigError("Relay %s: nothing to update" % rid)

                if "name" in item:
                    relays[rid]["name"] = _clean_name(item["name"], "name")
                if "default_state" in item:
                    if not isinstance(item["default_state"], bool):
                        raise ConfigError("default_state must be a boolean")
                    relays[rid]["default_state"] = item["default_state"]
                if "schedule_enabled" in item:
                    if not isinstance(item["schedule_enabled"], bool):
                        raise ConfigError("schedule_enabled must be a boolean")
                    relays[rid]["schedule_enabled"] = item["schedule_enabled"]
                if "schedule" in item:
                    relays[rid]["schedule"] = normalize_schedule(item["schedule"])

        new_data["relays"] = [relays[r["id"]] for r in self._data["relays"]]

        if json.dumps(new_data) == json.dumps(self._data):
            return self.public()  # ничего не изменилось — флеш не трогаем

        self._data = new_data
        self._save()
        return self.public()

    def reset(self):
        """Сброс к заводским значениям."""
        self._data = self._factory()
        try:
            os.remove(CONFIG_FILE)
        except OSError:
            pass
        return self.public()