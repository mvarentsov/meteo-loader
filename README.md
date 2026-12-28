# meteo-loader

Библиотека загрузки и обработки метеонаблюдений с [rp5.ru](https://rp5.ru/) и [«Погоды и климат»](https://pogodaiklimat.ru/). Сохраняет исходные ответы сайтов в **raw**, объединяет наблюдения и подготавливает **L0** с временем UTC.

## Установка

Требуется Python 3.11 или новее. В выбранном окружении Python выполните:

```sh
git clone https://github.com/mvarentsov/meteo-loader.git
cd meteo-loader
python -m pip install .
```

## Скачать и обработать данные

Пример загружает январь 2026 года для Норильска. Измените параметры в начале:

```python
from pathlib import Path
from meteo_loader import download_stations, build_l0

source = "rp5"                    # или "weaclim"
station_ids = ["23078"]            # WMO ID
start, end = "2026-01-01", "2026-01-31"
raw_dir = Path("meteo-data") / source / "raw"

report = download_stations(source, station_ids, start, end, raw_dir)
summary = build_l0(source, raw_dir)
print(summary)
```

Исходные файлы попадут в `raw/<ID>/`, обработанные — в соседнюю папку `L0/`. Различия форматов двух источников и другие операции описаны в [руководстве](docs/guide.md). Командная строка: `meteo-loader --help`.

## Учебные примеры

| Пример | Что делает |
|---|---|
| [Первое знакомство](examples/01_offline_quickstart.ipynb) | Читает включённый HTML Норильска и приводит данные к общей схеме; работает без Интернета |
| [Загрузка месяца](examples/02_download_one_month.ipynb) | Скачивает raw и создаёт L0 для обоих источников |
| [Сравнение источников](examples/03_compare_sources.ipynb) | Сопоставляет загруженные наблюдения по времени UTC |

Для запуска ноутбуков и построения отчётов установите дополнения: `python -m pip install ".[notebooks,plots]"`, затем выполните `jupyter notebook examples`. Также доступны скрипты [автономного примера](examples/offline_quickstart.py) и [загрузки месяца](examples/download_month.py).

Первую проверку без обращения к сайтам можно выполнить командой `python examples/offline_quickstart.py` из корня репозитория.

## Лицензия и источники

Код распространяется по [MIT](LICENSE). При использовании наблюдений указывайте источник: «Расписание Погоды», rp5.ru, либо «Погода и климат», pogodaiklimat.ru. Условия использования данных определяются их источниками.
