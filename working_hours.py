"""
Рабочие часы аккаунта: недельный шаблон + точечные исключения по датам.

Хранится в working_hours.yaml рядом с проектом:

    default:
      mon: [["09:00","13:00"], ["14:00","18:00"]]
      tue: [["09:00","18:00"]]
      ...
      sat: []
      sun: []
    overrides:
      "2026-08-01": [["10:00","12:00"]]
      "2026-09-14": []

`default` - недельный шаблон, для каждого дня список интервалов (может быть
несколько в течение дня, пустой список - выходной). Редактируется вручную
пользователем в файле - меняется редко, отдельный tool для этого избыточен.

`overrides` - точечные исключения на конкретные даты (укороченный день, отпуск,
внеплановый выходной), редактируются через set_override().

Ограничение: _save() перезаписывает весь файл через yaml.safe_dump - PyYAML не
умеет сохранять комментарии, поэтому любые комментарии пользователя в файле не
переживут вызов set_override(). Это осознанное ограничение, не баг.
"""

import os
import datetime
import yaml
from typing import Any, Dict, List, Optional, Tuple

WEEKDAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

_DEFAULT_TEMPLATE: Dict[str, List[List[str]]] = {
    "mon": [["09:00", "18:00"]],
    "tue": [["09:00", "18:00"]],
    "wed": [["09:00", "18:00"]],
    "thu": [["09:00", "18:00"]],
    "fri": [["09:00", "18:00"]],
    "sat": [],
    "sun": [],
}


class WorkingHours:
    def __init__(self, config_file: Optional[str] = None):
        self.config_file = config_file or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "working_hours.yaml"
        )
        self._default: Dict[str, List[List[str]]] = {}
        self._overrides: Dict[str, List[List[str]]] = {}
        self._load()

    def _load(self):
        file_exists = os.path.exists(self.config_file)
        data: Dict[str, Any] = {}
        if file_exists:
            try:
                with open(self.config_file, "r", encoding="utf-8") as f:
                    data = yaml.safe_load(f) or {}
            except (yaml.YAMLError, OSError):
                data = {}

        self._default = data.get("default") or dict(_DEFAULT_TEMPLATE)
        self._overrides = data.get("overrides") or {}

        if not file_exists:
            # Первый запуск: создаём файл с дефолтным шаблоном, чтобы пользователь
            # видел структуру и мог сразу отредактировать под свой график
            self._save()

    def _save(self):
        try:
            with open(self.config_file, "w", encoding="utf-8") as f:
                yaml.safe_dump(
                    {"default": self._default, "overrides": self._overrides},
                    f, allow_unicode=True, sort_keys=False
                )
        except OSError as e:
            print(f"Не удалось сохранить working_hours.yaml: {e}")

    @staticmethod
    def _parse_time(value: str) -> datetime.time:
        hour, minute = map(int, str(value).split(':'))
        return datetime.time(hour, minute)

    def _parse_day_intervals(self, raw: List[List[str]]) -> List[Tuple[datetime.time, datetime.time]]:
        intervals = []
        for pair in raw or []:
            start, end = self._parse_time(pair[0]), self._parse_time(pair[1])
            intervals.append((start, end))
        return sorted(intervals)

    def get_intervals_for_date(self, date: datetime.date) -> List[Tuple[datetime.time, datetime.time]]:
        """Эффективный график на конкретную дату: override, если задан, иначе шаблон дня недели."""
        iso = date.isoformat()
        if iso in self._overrides:
            return self._parse_day_intervals(self._overrides[iso])
        weekday_key = WEEKDAY_KEYS[date.weekday()]
        return self._parse_day_intervals(self._default.get(weekday_key, []))

    def get_range(self, date_from: datetime.date, date_to: datetime.date) -> Dict[str, List[List[str]]]:
        """Эффективный график на диапазон дат: {ISO-дата: [[HH:MM, HH:MM], ...]}."""
        result: Dict[str, List[List[str]]] = {}
        day = date_from
        while day <= date_to:
            intervals = self.get_intervals_for_date(day)
            result[day.isoformat()] = [[s.strftime('%H:%M'), e.strftime('%H:%M')] for s, e in intervals]
            day += datetime.timedelta(days=1)
        return result

    def set_override(self, date: datetime.date, intervals: List[List[str]]) -> None:
        """
        Сохранить точечное исключение на дату (пустой список = выходной).
        Не трогает недельный шаблон (default).

        Raises:
            ValueError: если интервалы некорректны (неверный формат времени,
                начало не раньше конца).
        """
        for pair in intervals:
            if len(pair) != 2:
                raise ValueError(f"Интервал должен быть парой [начало, конец]: {pair}")
            start, end = self._parse_time(pair[0]), self._parse_time(pair[1])
            if start >= end:
                raise ValueError(f"Начало интервала должно быть раньше конца: {pair}")

        self._overrides[date.isoformat()] = intervals
        self._save()
