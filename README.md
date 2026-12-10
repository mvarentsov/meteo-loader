# meteo-loader

Библиотека загрузки и обработки метеонаблюдений с [rp5.ru](https://rp5.ru/) и [«Погоды и климат»](https://pogodaiklimat.ru/).

Оригинальные ответы сайтов сохраняются в **raw**. Чтение, преобразование единиц и перевод времени выполняются отдельно. Доступны Python API и команда `meteo-loader`.

## Установка

Требуется Python 3.11 или новее. Для разработки из копии репозитория:

```powershell
conda activate Web
python -m pip install -e .
```

Для ноутбуков и графиков:

```powershell
python -m pip install -e ".[notebooks,plots]"
```

Проверенный локальный вариант: conda Web, Python 3.14. Для коллег можно собрать wheel командой `python -m build` после установки инструмента `build`, затем установить полученный файл из `dist`. Пакет импортируется из любого рабочего каталога.

## Первый пример без Интернета

```powershell
python examples/offline_quickstart.py
```

Он читает включённый небольшой HTML-пример Норильска. Также доступен `examples/01_offline_quickstart.ipynb`.

```python
from meteo_loader import normalize, weaclim

native = weaclim.read_weaclim_file("examples/data/23078_201101.html")
df = normalize(native, "weaclim")
print(df[["t2m", "ps"]])
```

## Загрузка и подготовка

```python
from pathlib import Path
from meteo_loader import download_stations, build_l0
from meteo_loader.http import create_session

raw_dir = Path("work/data/rp5/raw")
with create_session(delay=3) as session:
    report = download_stations(
        "rp5", ["23078"], "2026-01-01", "2026-01-31", raw_dir,
        session=session, request_delay=0,
    )
summary = build_l0("rp5", raw_dir)
```

Для ПИК укажите `"weaclim"`. Оба источника сохраняют исходные файлы, но форматы L0 различаются: rp5 — общие поля и явный UTC, ПИК — прежняя схема `time`, `t_str`, `p_str` и другие. `build_l0("weaclim", raw_dir, normalized=True)` явно выбирает общую схему.

## Командная строка

```powershell
meteo-loader --help
meteo-loader download rp5 --stations 23078 23085 --start 2026-01-01 --end 2026-01-31 --out-dir work/data/rp5/raw
meteo-loader build-l0 rp5 --raw-dir work/data/rp5/raw
meteo-loader update rp5 --stations 23078 23085 --raw-dir work/data/rp5/raw
meteo-loader audit weaclim --raw-dir work/data/weaclim/raw
meteo-loader repair work/data/weaclim/raw/23078/23078_202201.html --backup-dir work/backups
```

`--stations-file` принимает собственный файл WMO ID по одному на строку; списки станций в поставку не входят. `--json` выводит машинно-читаемый отчёт. Сетевые параметры: `--timeout`, `--delay`, `--url`; `--allow-http-fallback` разрешает другую схему только после ошибки соединения. Подробности доступны через `--help` подкоманды.

## Документация

- [Python API и операции с архивом](docs/api.md)
- [Форматы, единицы и время](docs/data-model.md)
- [Источники и сетевые особенности](docs/sources.md)
- [Разработка и сборка](docs/development.md)
- [Учебные примеры](examples/README.md)

Используйте `from meteo_loader import rp5, weaclim`. В прежних скриптах достаточно заменить `import rp5_utils` на `from meteo_loader import rp5 as rp5_utils`, а `import weaclim_utils` — на `from meteo_loader import weaclim as weaclim_utils`: имена и параметры вызываемых функций сохранены.

## Лицензия и источники

Код распространяется по MIT, см. [LICENSE](LICENSE). Исходные функции ПИК перенесены из `UClim4HSE-2026/scripts` с сохранением лицензии. Указывайте источник наблюдений: «Расписание Погоды», rp5.ru, либо «Погода и климат», pogodaiklimat.ru. Лицензия кода отдельно от условий использования данных сайтов.

Каталог `work/` — локальные тесты, личные конфиги, архивы прежних скриптов, результаты проверок и резервные копии; он исключён из Git и дистрибутивов.
