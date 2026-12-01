"""Планировщик суточных расписаний.

Логика: каждую секунду вычисляем, какое событие расписания последнее
наступило до текущего момента (с учётом перехода через полночь). Если
позиция изменилась — применяем её состояние к реле.

Такой подход самовосстанавливается после перезагрузки и после скачка
времени при NTP-синхронизации: событие не нужно «ловить» в нужную минуту.

Ручное переключение через API не двигает позицию планировщика, поэтому
оно держится до следующего события расписания.
"""

import time

from config_store import parse_hhmm, format_hhmm
from time_sync import unix_now


class Scheduler:
    def __init__(self, relay_controller, device_config, time_sync):
        self.relays = relay_controller
        self.cfg = device_config
        self.time = time_sync
        self._entries = {}   # rid -> (enabled, [(minute, state), ...])
        self._applied = {}   # rid -> (day, index) — что уже применено
        self._last_tick = time.ticks_ms()
        self.tick_ms = 1000
        self.reload()

    def reload(self):
        """Перечитать расписания из конфига.

        Позиция сбрасывается только у тех розеток, чьё расписание реально
        изменилось — переименование розетки не дёргает её состояние.
        """
        entries = {}
        for relay in self.cfg.public()["relays"]:
            events = [(parse_hhmm(e["time"]), e["state"]) for e in relay["schedule"]]
            entries[relay["id"]] = (relay["schedule_enabled"], events)

        for rid, entry in entries.items():
            if self._entries.get(rid) != entry:
                self._applied.pop(rid, None)
        self._entries = entries

    def update(self):
        if not self.time.synced:
            return  # без достоверного времени расписание не трогаем
        if time.ticks_diff(time.ticks_ms(), self._last_tick) < self.tick_ms:
            return
        self._last_tick = time.ticks_ms()

        local = unix_now() + self.cfg.tz_offset_minutes * 60
        day = local // 86400
        minute = (local % 86400) // 60

        for rid in self._entries:
            enabled, events = self._entries[rid]
            if not enabled or not events:
                continue

            index = -1
            for i in range(len(events)):
                if events[i][0] <= minute:
                    index = i
                else:
                    break

            if index < 0:
                # до первого события суток действует последнее вчерашнее
                key = (day - 1, len(events) - 1)
                state = events[-1][1]
            else:
                key = (day, index)
                state = events[index][1]

            if self._applied.get(rid) != key:
                self._applied[rid] = key
                if state:
                    self.relays.turn_on(rid)
                else:
                    self.relays.turn_off(rid)
                print("Schedule: реле %s -> %s (%s)"
                      % (rid, "ON" if state else "OFF", format_hhmm(events[key[1]][0])))

    def next_event(self, rid):
        entry = self._entries.get(rid)
        if not entry or not self.time.synced:
            return None
        enabled, events = entry
        if not enabled or not events:
            return None

        local = unix_now() + self.cfg.tz_offset_minutes * 60
        minute = (local % 86400) // 60
        for m, state in events:
            if m > minute:
                return {"time": format_hhmm(m), "state": state, "in_minutes": m - minute}
        m, state = events[0]
        return {"time": format_hhmm(m), "state": state, "in_minutes": 1440 - minute + m}

    def status(self):
        tz = self.cfg.tz_offset_minutes
        info = self.time.status(tz)
        info["tz_offset_minutes"] = tz
        info["tz_label"] = self.cfg.public()["tz_label"]
        info["ntp_host"] = self.cfg.ntp_host
        info["ntp_interval_seconds"] = self.cfg.ntp_interval_seconds
        info["relays"] = [
            {
                "id": relay["id"],
                "schedule_enabled": relay["schedule_enabled"],
                "events_count": len(relay["schedule"]),
                "next": self.next_event(relay["id"]),
            }
            for relay in self.cfg.public()["relays"]
        ]
        return info