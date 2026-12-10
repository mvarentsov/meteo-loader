# Python API

```python
from meteo_loader import rp5, weaclim, normalize
```

## Разделение операций

| Операция | rp5 | ПИК |
|---|---|---|
| Получить месяц/интервал | `load_rp5`, `load_rp54month` → оригинальные bytes | `load_weaclim4month` → native DataFrame; `return_html=True` → также bytes |
| Прочитать HTML без сети | `parse_rp5_html(content)` | `parse_weaclim_html(content, station_id, year, month)` |
| Прочитать файл | `read_rp5_file(path)` | `read_weaclim_file(path)` |
| Прочитать папку станции | `read_raw(path)` | `read_raw(path)` |
| Сохранить пакет станций | `download_stations(...)` | `download_stations(...)` |
| Собрать L0 | `build_l0(...)` | `build_l0(...)` |

Сохраняющие функции принимают собственный каталог. Читатели и функции преобразования не выполняют сетевых запросов. `normalize(native, source, utc_offset_hours=...)` возвращает общую таблицу с UTC.

## Общие функции

- `download_stations(source, station_ids, start, end, out_dir, **options)` сохраняет raw. rp5 делит период по `step` (по умолчанию месяц); ПИК скачивает целые календарные месяцы, пересекающие период. Точную выборку дат задавайте в `read_raw`.
- `build_l0(source, raw_dir, out_dir=None, station_ids=None)` работает локально. По умолчанию выход — соседняя папка L0.
- `update_archive(source, station_ids, raw_dir, out_dir=None, end=None, start=None)` обновляет с месяца последнего срока L0. Для новой станции начало — 1 января года `end`, если не задан `start`.
- `audit_raw(source, raw_dir)` проверяет чтение и SHA-256, возвращает таблицу; входы не изменяет.
- `weaclim.repair_html_files(paths, backup_dir)` заново получает именованные `ID_YYYYMM.html`, проверяет, сохраняет старые версии с SHA в имени и атомарно заменяет. Пустой ответ не заменяет исходник.

## Ошибки

Обновление сохраняет прежнюю историю L0, даже если raw содержит только последние месяцы. Для rp5 учитывается запас на границу местной даты. Обычная сборка rp5 из полного raw по-прежнему работает как пересборка; явно сохранить старые сроки можно через `preserve_history=True`.

`RP5BatchError.stations` и `BatchError.stations` содержат полный отчёт, включая успешные станции. `RP5Error`/`WeaclimError` обозначают недопустимые данные. Сетевые ошибки низкоуровневых запросов остаются исключениями requests. Неудачная загрузка сохраняет прежние raw-файлы. При пустых исходниках сборка оставляет существующий L0.

## Совместимость

Сохранены имена и параметры функций `rp5.load_rp54period`, `rp5.load_rp5_stations`, `rp5.read_rp5_dir`, `rp5.read_rp5_l0`, `rp5.process_rp5_data`, `weaclim.load_weaclim4period`, `weaclim.read_weaclim_dir`. Загрузчики импортируются через `from meteo_loader import rp5, weaclim`. `process_rp5_data`/`process_weaclim_data` сохраняют шкалу времени входа; явный перевод выполняет `normalize`.
