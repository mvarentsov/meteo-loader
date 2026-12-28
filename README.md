# meteo-loader

Download station observations from [RP5](https://rp5.ru/) and [Pogoda i Klimat (PIK)](https://pogodaiklimat.ru/). Preserve original responses in **raw**, merge observation periods and prepare per-station **L0** files in UTC.

The supported workflow uses **WMO station IDs**: RP5 SYNOP archives and PIK's UTC archive. ICAO/METAR archives are not supported. See the [user guide](docs/guide.md) for data formats, time handling and provider limitations.

## Installation

Python 3.11 or later is required. In your chosen Python environment, run:

```sh
git clone https://github.com/mvarentsov/meteo-loader.git
cd meteo-loader
python -m pip install .
```

Check the installation without network access, from the repository root:

```sh
python examples/offline_quickstart.py
```

## Download and build L0

This example downloads January 2026 for Norilsk. Edit the settings at the top:

```python
from pathlib import Path
from meteo_loader import download_stations, build_l0

source = "rp5"                    # or "weaclim" for PIK
station_ids = ["23078"]            # WMO IDs as strings
start, end = "2026-01-01", "2026-01-31"
raw_dir = Path("meteo-data") / source / "raw"

report = download_stations(source, station_ids, start, end, raw_dir)
summary = build_l0(source, raw_dir)
print(summary)
```

Source files are saved in `raw/<ID>/`; station CSV outputs are placed in the adjacent `L0/` directory. RP5 L0 uses the common nine-field schema. PIK L0 keeps its legacy field names by default; for `source="weaclim"`, pass `normalized=True` to `build_l0` to select the common schema. Both outputs denote UTC, but only the common schema has an explicit timezone-aware index.

## Examples

| Example | Purpose |
|---|---|
| [Offline quick start](examples/01_offline_quickstart.ipynb) | Read the included Norilsk HTML excerpt and normalize its observations without Internet access |
| [Download one month](examples/02_download_one_month.ipynb) | Download raw files and build L0 for both providers |
| [Compare providers](examples/03_compare_sources.ipynb) | Compare observations at exactly matching UTC timestamps |

For the notebook interface and comparison figures, install the optional dependencies with `python -m pip install ".[notebooks,plots]"`, then run `jupyter notebook examples`. Python scripts are also provided for the [offline example](examples/offline_quickstart.py) and [monthly download](examples/download_month.py).

The [user guide](docs/guide.md) covers archive updates, caching, normalization, metadata and error handling. Command-line help is available through `meteo-loader --help`; detailed function contracts are available through Python's `help()`.

## License and data sources

The code is distributed under the [MIT license](LICENSE). Credit RP5, rp5.ru, or Pogoda i Klimat, pogodaiklimat.ru, when using observations from the respective provider. The providers' terms govern use of their data.
