# User guide

The common API accepts `source="rp5"` or `source="weaclim"`; Python also accepts `"pik"` as an alias for `"weaclim"`. Provider functions are available through `from meteo_loader import rp5, weaclim`. Use docstrings for parameter types and return contracts, for example `help(rp5.load_rp5_html)`.

## Scope and terminology

The supported workflow uses WMO station IDs, for example `["23078"]`. Pass IDs with leading zeros as strings. RP5 uses five-digit WMO numbers rather than RP5 location IDs. The station-list reader and CLI `--stations-file` also require five-digit WMO IDs.

RP5 support covers SYNOP exports and their public HTML archive. PIK support covers the UTC tables at `weather.php`. The separate ICAO/METAR section, `usaweather.php`, uses local time and is not supported by the current parser. Some compatibility functions accept letter codes or select that endpoint, but this does not provide a working ICAO-to-UTC workflow. Data availability depends on the provider; an empty table does not confirm that an ID is present in its catalog.

| Term | Meaning |
|---|---|
| Raw files | Original response bytes saved from a provider |
| Native DataFrame | Parsed observations with provider field names and the source time basis |
| Common schema | Nine observation fields listed below, with common units |
| Normalized observations | Common fields with an explicit, timezone-aware UTC index |
| L0 | The prepared output stage; its schema depends on the provider and options |
| Legacy PIK L0 | PIK values stored under earlier field names such as `time`, `t_str`, `p_str` and `p0_str` |

Original field names and weather descriptions can be in Russian. They remain source data and are not translated by the library.

## Download archives

Use `download_stations(source, station_ids, start, end, out_dir)`, as in the [README quick start](../README.md#download-and-build-l0). It saves original files in `out_dir/<ID>/`, maintains `stations.csv` at the root and returns a **station report**, not an observation table.

RP5's catalog contains the station name, geographic metadata, current UTC offset, provenance and download status. PIK's catalog contains the station ID, UTC time basis, row/file counts and status; it does not add geographic metadata. Report fields beyond `station_id`, `status` and `error` are provider-specific.

Dates are ISO strings or date objects. Both boundaries are inclusive in the source calendar. Future download end dates are clipped to today.

| Provider | Original files | Request dates and observation times |
|---|---|---|
| `rp5` | CSV.GZ | Station-local dates; intervals are anchored to `start`. The default step is one calendar month; `step=12` requests yearly intervals |
| `weaclim` | HTML | UTC dates; entire calendar months intersecting the period are downloaded |

Reuse requires a validated file for a completed interval that was saved after its final day. Current intervals and files saved before their interval was complete are refreshed. `overwrite=True` requests files again regardless of the cache. Select an exact observation range when reading the files.

RP5 metadata is refreshed by default. `refresh_metadata=False` (CLI: `--reuse-metadata`) reuses catalog entries that already contain a name and UTC offset; missing metadata is still fetched.

The compatibility helper `weaclim.load_weaclim4period` writes **parsed native CSV**, rather than original HTML, and returns `None`. Use `download_stations` for the raw archive workflow.

## Read and normalize observations

Readers operate on local files. `read_raw` merges one station's files into a native DataFrame. `normalize` returns the common fields indexed by timezone-aware `DatetimeUTC`.

```python
from pathlib import Path
from meteo_loader import normalize, rp5

station_id = "23078"
station_dir = Path("meteo-data/rp5/raw") / station_id
utc_offset_hours = 7  # valid for Norilsk in the example period

native = rp5.read_raw(station_dir)
observations = normalize(native, "rp5", utc_offset_hours=utc_offset_hours)
print(observations[["t2m", "ps"]])
```

For PIK, use `weaclim.read_raw` and `normalize(native, "weaclim")`: standard source timestamps already denote UTC. Both readers accept `start` and `end` to select inclusive source-calendar dates. Native HTML timestamps are timezone-naive: local time for RP5 and UTC for PIK.

PIK readers can also retain preceding-month boundary rows. Use the date filters when an exact observation period is required.

For RP5, `UTC = local time - offset`. The offset comes from `utc_offset_hours` or the DataFrame metadata. It must apply to the full period; the current offset on a station page does not describe historical timezone or DST changes. An already timezone-aware index is converted to UTC without subtracting an offset again.

`process_rp5_data`, `process_weaclim_data` and the processed directory readers convert fields while retaining the input index. In particular, `rp5.read_rp5_dir(processed=True)` still returns station-local times. Use `normalize` for an explicit UTC index.

| Field | Quantity and unit |
|---|---|
| `t2m`, `rh2m` | Temperature, °C; relative humidity, % |
| `slp`, `ps` | Sea-level and station pressure, hPa |
| `vel10m`, `gust10m` | Wind speed and gust speed, m/s |
| `tcc`, `lcc` | Total and low cloud cover, tenths of sky cover (0–10) |
| `dir10m` | Wind-from direction, degrees |

These are common-schema units; `normalize` records them in `attrs["units"]`. Raw files retain the original response, including descriptions and any alternative HTML display units. HTML readers select consistent metric values for the parsed native fields. Normalization does not interpolate, fill gaps or correct source observations.

## Build L0 files

`build_l0(source, raw_dir)` merges periods into flat `L0/<ID>.csv` files next to raw. Supply `out_dir` for another destination outside raw, or `station_ids` to select stations. CSV files use UTF-8 and a semicolon separator. Provenance JSON files and `processing_summary.csv` are written alongside them.

RP5 L0 contains the nine common fields and an aware UTC index. Offsets come from `raw/stations.csv` or `utc_offsets={"23078": 7}`. PIK defaults to legacy fields such as `time`, `t_str`, `p0_str` and `p_str`; `time` denotes UTC without timezone metadata. To choose the common PIK schema, call:

```python
from meteo_loader import build_l0

summary = build_l0("weaclim", "meteo-data/weaclim/raw", normalized=True)
```

The PIK schema is controlled by `normalized`:

| Value | Result |
|---|---|
| `False`, the `build_l0` default | Legacy PIK field names and UTC `time` |
| `True` | Common fields with aware `DatetimeUTC`; existing legacy history is normalized too |
| `None`, the `update_archive` default | Preserve each existing station's schema; use legacy PIK fields for new stations |

This option is specific to PIK. RP5 L0 always uses the common schema. Common-schema L0 has fewer fields; requesting `normalized=False` for an existing normalized PIK file raises a batch error and preserves that file.

Read RP5 L0 with `rp5.read_l0(path)` and legacy PIK L0 with `weaclim.read_weaclim_file(path)`. Read normalized CSV from either provider with pandas:

```python
import pandas as pd

l0 = pd.read_csv("meteo-data/weaclim/L0/23078.csv", sep=";", index_col="DatetimeUTC")
l0.index = pd.to_datetime(l0.index, utc=True)
```

CSV does not preserve DataFrame `attrs`. The RP5 reader labels its result as RP5; it is not a generic PIK L0 reader.

Processing retains actual observation times and gaps. At a duplicate timestamp, the whole row from the highest-priority file wins, including NaN values. Priority is modification time, then filename. Missing, empty or invalid inputs preserve an existing station output; the report records the outcome.

## Update an archive

```python
from pathlib import Path
from meteo_loader import update_archive

source = "rp5"
station_ids = ["23078"]
raw_dir = Path("meteo-data") / source / "raw"

report = update_archive(source, station_ids, raw_dir)
print(report[["station_id", "status", "download_status", "processing_status"]])
```

An update starts from the latest stored UTC month, with an RP5 overlap for the local-date boundary, and retains earlier L0 history. A new station starts on January 1 of the end year. Supply `start` and `end` to set the period explicitly.

PIK updates preserve each station's existing schema by default (`normalized=None`). Pass `normalized=True`, or use `meteo-loader update weaclim --normalized ...`, to select the common schema for both new and existing stations. Omit this option for RP5.

The update report includes overall `status`, `download_status`, `processing_status` and `error`. Download and build reports use relevant subsets of these states:

| Status | Meaning |
|---|---|
| `complete` | The requested stage completed, including any permitted cache reuse; a complete update also rebuilt L0 |
| `empty` | No observations were parsed; this alone does not verify station availability |
| `no_data` | No local input files were found for a station during the build |
| `exists` | An existing build output was retained because `overwrite=False` |
| `source_changed` | Raw changed during processing; the previous L0 was retained and the build should be retried |
| `failed` | Station preparation, download or processing failed |
| `not_run` in stage columns | That stage was not executed |

Deferred `source_changed` processing returns a normal report. A failed update raises `BatchError` after the remaining stations have been processed; its `stations` attribute contains the combined report. This also covers failures to read one station's existing L0.

A normal RP5 build replaces L0 with the available raw snapshot. Pass `preserve_history=True` to retain older rows when raw is incomplete; archive updates enable this automatically. PIK builds retain existing history.

## Read HTML and station metadata

| Function | Result |
|---|---|
| `rp5.load_rp5(station_id, start, end)` | Original CSV.GZ bytes; no files are written |
| `rp5.load_rp5_html(station, pe=7)` | Native DataFrame for the page's 1-, 7- or 30-day selector; accepts a WMO ID or archive-page URL and writes no files |
| `rp5.get_rp5_station_info(station_id)` | Page title, map coordinates, elevation and current UTC offset |
| `rp5.get_rp5_utc_offset(station_id)` | Current local-minus-UTC offset, in hours |
| `rp5.read_rp5_file(path)` / `weaclim.read_weaclim_file(path)` | Native fields from one local file |
| `rp5.parse_rp5_html(content)` / `rp5.parse_rp5_csv(content)` | Native fields from already obtained HTML or CSV/GZ content |
| `weaclim.parse_weaclim_html(content, station_id, year, month)` | Native UTC fields from already obtained monthly HTML |
| `weaclim.load_weaclim4month(station_id, year, month)` | Native DataFrame; `return_html=True` returns `(table, original_html_bytes)` |

RP5 coordinates and elevation describe a forecast/map point. Their correspondence to the instrument site requires verification. Missing geographic fields are `None`. Batch downloads refine the station name from the native export. The numeric current UTC offset is not a historical timezone database.

Recommended archive operations use `download_stations`, `read_raw`, `normalize`, `build_l0` and `update_archive`. Existing function names remain available for compatibility. In RP5, `download_stations`, `build_l0` and `read_l0` are aliases of `load_rp5_stations`, `build_rp5_l0` and `read_rp5_l0`.

## Networking and errors

A shared session provides bounded requests, pauses and transient-error retries:

```python
from pathlib import Path
from meteo_loader import download_stations
from meteo_loader.http import create_session

source = "rp5"
station_ids = ["23078"]
start, end = "2026-01-01", "2026-01-31"
raw_dir = Path("meteo-data") / source / "raw"

with create_session(timeout=60, delay=3, retries=2) as session:
    report = download_stations(
        source, station_ids, start, end, raw_dir,
        session=session, request_delay=0,
    )
```

`request_delay=0` leaves pacing to the session. A supplied session stays open until its own `with` block exits. `allow_http_fallback=True` permits an alternate HTTP/HTTPS scheme after a connection failure for RP5 CSV.GZ downloads and PIK monthly pages. RP5 station pages and the export-form POST do not use this fallback. Responses 401/403/429 do not trigger a scheme change.

Provider download/build operations raise `RP5BatchError` or `BatchError` after attempting the remaining stations. `update_archive` combines its failures into `BatchError`. Both exception types expose the available report through `error.stations`:

```python
from meteo_loader import BatchError, RP5BatchError, update_archive

try:
    report = update_archive(
        "rp5", ["23078"], "meteo-data/rp5/raw",
        start="2026-01-01", end="2026-01-31",
    )
except (RP5BatchError, BatchError) as error:
    report = error.stations
print(report[["station_id", "status"]])
```

`RP5Error` and `WeaclimError` describe source-data errors. Low-level network functions propagate requests exceptions. Geographic metadata and archive availability are determined by the provider, not inferred by the library.

`audit_raw(source, raw_dir)` checks files in the given directory and its immediate subdirectories without modifying them. It reports `ok`, `empty` or `failed` with available SHA-256 and observation details; `stations.csv` and `processing_summary.csv` are excluded.

`weaclim.repair_html_files(paths, backup_dir)` re-fetches selected `ID_YYYYMM.html` pages and validates a nonempty response before replacing a file. Checksum-named backups preserve the originals. It reports `repaired` or `failed`; rebuild L0 separately after a repair.

## Update the library from Git

From the cloned repository root:

```sh
git pull
python -m pip install .
```

For development, use `python -m pip install -e .` to make source changes available without reinstalling.

## Command-line interface

The `download`, `build-l0`, `update`, `audit`, `repair` and `compare` commands call library operations. Use their help for available options:

```sh
meteo-loader download --help
meteo-loader compare --help
```

The CLI source names are `rp5` and `weaclim`. `--stations-file` reads one WMO ID per line, with blank lines and `#` comments allowed. `download`, `build-l0`, `update`, `audit` and `repair` support `--json`. A `failed` or `source_changed` result produces exit code 1; a valid empty result is successful. Download network options include `--timeout`, `--delay`, `--url` and `--allow-http-fallback`.

For PIK, `build-l0 --normalized` selects the common schema instead of legacy fields; `update --normalized` selects it instead of automatic schema preservation. For an archive with mixed existing schemas, use `build_l0("weaclim", raw_dir, normalized=None)` through Python.

`compare` requires the `plots` extra. It reads RP5 UTC L0 (or a legacy `Datetime`, `T`, `Po`, `P` CSV) and legacy PIK L0 with `time`, `t_str`, `p_str`, `p0_str`. `--utc-offset-hours` is required; it is not subtracted again from prepared RP5 UTC L0. Output includes CSV, JSON, PNG and HTML files, but this command has no `--json` flag. To compare common-schema tables for both providers, use the Python helpers as in [notebook 03](../examples/03_compare_sources.ipynb).
